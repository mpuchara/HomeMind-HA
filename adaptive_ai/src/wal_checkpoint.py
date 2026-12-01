"""PASSIVE checkpoints and occasional WAL reclamation outside Store.lock."""
import sqlite3
import shutil
import threading
import time
from pathlib import Path

from telemetry import RUNTIME_DEBUG, TELEMETRY
from sqlite_policy import WAL_RETAIN_BYTES
from sqlite_health import is_quarantined
from storage_write_health import StorageWriteHealth


class WALCheckpointWorker:
    POLL_SECONDS = 5.0
    MAX_IDLE_SECONDS = 30.0
    THRESHOLD_PAGES = 1000
    RECLAIM_THRESHOLD_BYTES = 64 * 1024 * 1024
    RECLAIM_INTERVAL_SECONDS = 60.0
    RECLAIM_PRESSURE_INTERVAL_SECONDS = 5.0
    HAS_WAL_NOOP = sqlite3.sqlite_version_info >= (3, 51, 0)

    def __init__(self, store):
        from settings import OPTIONS
        self.store = store
        self.write_health = StorageWriteHealth()
        self.quiesce_seconds = max(0, min(500, int(OPTIONS.get('storage_wal_quiesce_ms', 100)))) / 1000.
        budget = getattr(store, 'storage_budget', None)
        self.storage_pressure_threshold_bytes = None
        if budget is not None and isinstance(getattr(budget, 'wal_limit', None), int):
            # Reclaim before admission pauses every writer. Otherwise a smaller
            # configured WAL budget could prevent the reset that restores writes.
            self.RECLAIM_THRESHOLD_BYTES = max(1, budget.wal_limit // 4)
            # Ordinary reclamation uses the minute cooldown. Only nearing the
            # admission pause (50% of the WAL budget) needs fast recovery. A
            # fixed 64 MiB threshold used to turn every large installation into
            # pressure recovery, taking SQLite's writer lock every five seconds.
            self.storage_pressure_threshold_bytes = max(1, budget.wal_limit * 2 // 5)
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        self.ready = threading.Event()
        self.thread = None
        self.active = False
        self._last_reclaim_attempt = None
        self.stats = dict(runs=0, errors=0, busy_results=0, last_busy=0, last_error=None,
                          clean_polls=0, frame_probes=0, total_duration_ms=0.0,
                          checkpoint_failures=0,
                          wal_bytes=0, log_frames=0, checkpointed_frames=0,
                          remaining_frames=0, last_duration_ms=0.0,
                          max_duration_ms=0.0, last_checkpoint_at=None,
                          db_bytes=0, disk_free_bytes=None, storage_sample_error=None,
                          reclaim_attempts=0, reclaim_successes=0, reclaim_busy=0, reclaim_errors=0,
                          reclaim_pressure_attempts=0,
                          recovery_requests=0, quiesce_runs=0,
                          reclaimed_bytes=0, last_reclaim_duration_ms=0.0,
                          last_reclaim_error=None)

    def start(self):
        with self.lock:
            if self.thread is not None and self.thread.is_alive():
                return False
            self.stop_event.clear()
            self.ready.clear()
            self.thread = threading.Thread(target=self._run,
                name="adaptive-ai-sqlite-checkpoint", daemon=True)
            try:
                self.thread.start()
            except Exception as exc:
                self.thread = None
                self._error(exc)
                self.ready.set()
                return False
        # A slow setup keeps the SQLite default policy until the worker is ready.
        self.ready.wait(1.0)
        return True

    def stop(self):
        self.stop_event.set()
        self.wake_event.set()
        thread = self.thread
        if thread is not None and thread is not threading.current_thread():
            # Do not abandon an in-flight disk operation or release the keeper under it.
            thread.join()

    def snapshot(self):
        with self.lock:
            return {**self.stats, "active": bool(self.active),
                    "alive": bool(self.thread and self.thread.is_alive()),
                    "mode": "PASSIVE", "poll_seconds": self.POLL_SECONDS,
                    "max_idle_seconds": self.MAX_IDLE_SECONDS,
                    "threshold_pages": self.THRESHOLD_PAGES,
                    "frame_probe_supported": self.HAS_WAL_NOOP,
                    "mean_duration_ms": (self.stats["total_duration_ms"] /
                                         max(1, self.stats["runs"] + self.stats["checkpoint_failures"])),
                    "wal_retain_bytes": WAL_RETAIN_BYTES,
                    "reclaim_threshold_bytes": self.RECLAIM_THRESHOLD_BYTES,
                    "reclaim_pressure_threshold_bytes": self.storage_pressure_threshold_bytes,
                    "reclaim_interval_seconds": self.RECLAIM_INTERVAL_SECONDS,
                    "reclaim_pressure_interval_seconds": self.RECLAIM_PRESSURE_INTERVAL_SECONDS,
                    "quiesce_ms": self.quiesce_seconds * 1000,
                    "reclaim_mode": "TRUNCATE", "reclaim_busy_timeout_ms": 0,
                    "write_health": self.write_health.snapshot()}

    def request_recovery(self):
        """Wake existing maintenance only; never checkpoint on an inference thread."""
        with self.lock:
            self.stats['recovery_requests'] += 1
        self.wake_event.set()

    def sample_storage(self):
        """Worker-only filesystem sampling; debug export still reads RAM only."""
        # Procfs sampling is throttled, read-only and never part of inference.
        self.write_health.sample()
        trim_cache = getattr(self.store, 'trim_runtime_cache', None)
        if callable(trim_cache):
            trim_cache()
        path = Path(self.store.path)
        wal = Path(self.store.path + "-wal")
        try:
            size = wal.stat().st_size if wal.exists() else 0
        except OSError as exc:
            with self.lock:
                self.stats["storage_sample_error"] = f"{type(exc).__name__}: {exc}"
            return None
        db_bytes, free, error = None, None, None
        try:
            db_bytes = path.stat().st_size
            free = shutil.disk_usage(path.parent).free
        except OSError as exc:
            error = f"{type(exc).__name__}: {exc}"
        with self.lock:
            self.stats.update(wal_bytes=size, db_bytes=db_bytes,
                              disk_free_bytes=free, storage_sample_error=error)
        # Optional free-space diagnostics cannot suppress ordinary checkpointing.
        return size

    def reclaim(self, connection, checkpoint_result, *, now=None):
        """Try releasing an oversized allocation only after a complete PASSIVE copy.

        SQLite owns truncation and preserves active readers/writers. A zero busy
        timeout means no lock retry; disk I/O itself has no wall-clock bound. This
        is infrequent maintenance, never a foreground durability barrier.
        """
        if is_quarantined(self.store):
            return False
        size = self.sample_storage()
        if (size is None or size < self.RECLAIM_THRESHOLD_BYTES
                or checkpoint_result.get("busy")
                or checkpoint_result.get("remaining_frames") != 0):
            return False
        now = time.monotonic() if now is None else now
        pressure = (self.storage_pressure_threshold_bytes is not None
                    and size >= self.storage_pressure_threshold_bytes)
        interval = self.RECLAIM_PRESSURE_INTERVAL_SECONDS if pressure else self.RECLAIM_INTERVAL_SECONDS
        if (self._last_reclaim_attempt is not None
                and now - self._last_reclaim_attempt < interval):
            return False
        self._last_reclaim_attempt = now
        with self.lock:
            self.stats["reclaim_attempts"] += 1
            self.stats["reclaim_pressure_attempts"] += int(pressure)
        trace = RUNTIME_DEBUG.begin("sqlite_wal_reclaim", mode="TRUNCATE", wal_bytes=size,
                                    reason="wal_budget" if pressure else "periodic")
        started = time.perf_counter()
        status, fields = "error", {}
        reclaiming = getattr(self.store, '_wal_reclaiming', None)
        if reclaiming is not None:
            reclaiming.set()
        try:
            # The marker used to be raised immediately before a zero-timeout
            # TRUNCATE. Writers already admitted had no time to finish, so a BUSY
            # result often cleared the marker before any quiet window existed.
            # Hold no Store lock, keep active transactions intact, and give retained
            # background batches a bounded opportunity to drain before trying.
            with self.lock:
                self.stats['quiesce_runs'] += 1
            if self.stop_event.wait(self.quiesce_seconds) or is_quarantined(self.store):
                status = 'cancelled'
                return False
            connection.execute("PRAGMA busy_timeout=0")
            busy, frames, copied = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            fields = dict(busy=int(busy), log_frames=int(frames), checkpointed_frames=int(copied))
            after = self.sample_storage()
            reclaimed = max(0, size - after) if after is not None else 0
            with self.lock:
                self.stats["reclaim_busy"] += int(bool(busy))
                self.stats["reclaim_successes"] += int(not busy)
                self.stats["reclaimed_bytes"] += reclaimed
                self.stats["last_reclaim_error"] = None
            fields["reclaimed_bytes"] = reclaimed
            status = "busy" if busy else "ok"
            if not busy:
                budget = getattr(self.store, 'storage_budget', None)
                if budget is not None:
                    budget.sample()  # Resume RAM-only recording admission after recovery.
            return not bool(busy)
        except Exception as exc:
            health = getattr(self.store, "sqlite_health", None)
            if health is not None:
                health.observe(exc)
            # Keep PASSIVE scheduling alive. Busy is a normal row result; an I/O
            # error here must not force every foreground commit to checkpoint.
            with self.lock:
                self.stats["reclaim_errors"] += 1
                self.stats["last_reclaim_error"] = f"{type(exc).__name__}: {exc}"
            fields = dict(error_type=type(exc).__name__,
                          sqlite_errorcode=getattr(exc, "sqlite_errorcode", None),
                          sqlite_errorname=getattr(exc, "sqlite_errorname", None))
            return False
        finally:
            if reclaiming is not None:
                reclaiming.clear()
            elapsed = (time.perf_counter() - started) * 1000
            with self.lock:
                self.stats["last_reclaim_duration_ms"] = elapsed
            TELEMETRY.observe("sqlite_wal_reclaim", elapsed)
            RUNTIME_DEBUG.end(trace, status=status, **fields)

    def _error(self, exc):
        health = getattr(self.store, "sqlite_health", None)
        if health is not None:
            health.observe(exc)
        with self.lock:
            # New foreground connections fall back to ordinary auto-checkpoints.
            self.active = False
            self.stats["errors"] += 1
            self.stats["last_error"] = f"{type(exc).__name__}: {exc}"

    def checkpoint(self, connection, *, reason="periodic"):
        trace = RUNTIME_DEBUG.begin("sqlite_wal_checkpoint", mode="PASSIVE", reason=reason)
        started = time.perf_counter()
        status, fields = "ok", {}
        try:
            # No Store lock. PASSIVE never waits for readers/writers to finish and
            # leaves incomplete work for the next turn. Disk I/O itself can be slow.
            busy, frames, copied = connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
            frames, copied = max(0, int(frames)), max(0, int(copied))
            fields = dict(busy=int(busy), log_frames=frames,
                          checkpointed_frames=copied, remaining_frames=max(0, frames - copied))
            with self.lock:
                self.active = True
                self.stats.update({key: value for key, value in fields.items() if key != "busy"})
                self.stats["last_busy"] = int(busy)
                self.stats["runs"] += 1
                self.stats["busy_results"] += int(bool(busy))
                self.stats["last_checkpoint_at"] = time.time()
            return fields
        except Exception as exc:
            status = "error"
            fields = dict(error_type=type(exc).__name__,
                          sqlite_errorcode=getattr(exc, "sqlite_errorcode", None),
                          sqlite_errorname=getattr(exc, "sqlite_errorname", None))
            self._error(exc)
            raise
        finally:
            elapsed = (time.perf_counter() - started) * 1000.0
            with self.lock:
                self.stats["checkpoint_failures"] += int(status == "error")
                self.stats["total_duration_ms"] += elapsed
                self.stats["last_duration_ms"] = elapsed
                self.stats["max_duration_ms"] = max(self.stats["max_duration_ms"], elapsed)
            TELEMETRY.observe("sqlite_wal_checkpoint", elapsed)
            RUNTIME_DEBUG.end(trace, status=status, **fields)

    def _connect(self):
        return sqlite3.connect(self.store.path, timeout=0, isolation_level=None)

    def _pending_frames(self, connection):
        # Older SQLite interprets an unrecognized mode as PASSIVE. Gate on the
        # linked version so a supposedly read-only probe never copies frames.
        if not self.HAS_WAL_NOOP:
            return None
        busy, frames, copied = connection.execute("PRAGMA main.wal_checkpoint(NOOP)").fetchone()
        valid = not busy and frames >= copied >= 0
        with self.lock:
            self.stats["frame_probes"] += 1
            if valid:
                self.stats.update(log_frames=frames, checkpointed_frames=copied,
                                  remaining_frames=frames - copied)
        return frames - copied if valid else None

    def _run(self):
        connection = None
        try:
            connection = self._connect()
            connection.execute("PRAGMA busy_timeout=0")
            connection.execute("PRAGMA synchronous=NORMAL")
            connection.execute("PRAGMA wal_autocheckpoint=0")
            connection.execute(f"PRAGMA journal_size_limit={WAL_RETAIN_BYTES}")
            if str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
                raise RuntimeError("Checkpoint worker requires WAL")
            page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
            threshold = 32 + self.THRESHOLD_PAGES * (page_size + 24)
            with self.lock:
                self.active = True
            self.ready.set()
            last_attempt = time.monotonic()
            clean_version = None
            while not self.stop_event.is_set():
                requested = self.wake_event.wait(self.POLL_SECONDS)
                self.wake_event.clear()
                if self.stop_event.is_set() or is_quarantined(self.store):
                    break
                try:
                    age = time.monotonic() - last_attempt
                    # Repeated paused inferences cannot turn pressure wakeups into
                    # an unbounded checkpoint loop on the microSD.
                    if requested and age < 1.0:
                        continue
                    size = self.sample_storage()
                    if size is None:
                        continue
                    if size <= 32:
                        continue
                    version = connection.execute("PRAGMA main.data_version").fetchone()[0]
                    if version == clean_version and not requested:
                        with self.lock:
                            self.stats["clean_polls"] += 1
                        # Reconsider a previously blocked/cooling truncation
                        # without another PASSIVE copy. SQLite arbitrates races.
                        if size >= self.RECLAIM_THRESHOLD_BYTES:
                            self.reclaim(connection, {"busy": 0, "remaining_frames": 0})
                        continue
                    pending = self._pending_frames(connection)
                    if pending == 0:
                        clean_version = version
                        with self.lock:
                            self.active = True
                            self.stats["clean_polls"] += 1
                        if size >= self.RECLAIM_THRESHOLD_BYTES:
                            self.reclaim(connection, {"busy": 0, "remaining_frames": 0})
                        continue
                    due = (pending >= self.THRESHOLD_PAGES if pending is not None
                           else size >= threshold)
                    if not (requested or due or age >= self.MAX_IDLE_SECONDS):
                        continue
                except Exception as exc:
                    self._error(exc)
                    continue
                try:
                    result = self.checkpoint(connection)
                    if not result["busy"] and not result["remaining_frames"]:
                        # Use the version read before PASSIVE. A commit racing
                        # with the copy is detected on the next poll.
                        clean_version = version
                    else:
                        clean_version = None
                    if not self.stop_event.is_set():
                        self.reclaim(connection, result)
                except Exception:
                    clean_version = None  # checkpoint() records the failure.
                finally:
                    last_attempt = time.monotonic()
            if not is_quarantined(self.store):
                try:
                    self.checkpoint(connection, reason="shutdown")
                except Exception:
                    pass  # Keeper's final close still performs SQLite's native cleanup.
        except Exception as exc:
            self._error(exc)
        finally:
            try:
                if connection is not None:
                    connection.close()
            finally:
                with self.lock:
                    self.active = False
                self.ready.set()
