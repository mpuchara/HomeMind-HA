"""RAM-only SQLite error accounting and runtime corruption quarantine."""
import sqlite3
import threading
import time
from collections import Counter


class StorageQuarantined(RuntimeError):
    pass


def is_quarantined(store):
    health = getattr(store, "sqlite_health", None)
    return isinstance(health, SQLiteHealth) and health.quarantined.is_set()


class SQLiteHealth:
    OUTCOMES = {
        sqlite3.SQLITE_BUSY: ("SQLITE_BUSY", "DATABASE BUSY"),
        sqlite3.SQLITE_LOCKED: ("SQLITE_LOCKED", "DATABASE BUSY"),
        sqlite3.SQLITE_FULL: ("SQLITE_FULL", "STORAGE PRESSURE"),
        sqlite3.SQLITE_IOERR: ("SQLITE_IOERR", "IO ERROR"),
        sqlite3.SQLITE_CORRUPT: ("SQLITE_CORRUPT", "DATABASE CORRUPTED"),
        sqlite3.SQLITE_NOTADB: ("SQLITE_NOTADB", "DATABASE CORRUPTED"),
        sqlite3.SQLITE_READONLY: ("SQLITE_READONLY", "READ ONLY"),
    }

    def __init__(self):
        self.quarantined = threading.Event()
        self._lock = threading.Lock()
        self._counts = Counter()
        self._last_error = None
        self._last_error_at = None
        self._state = None
        self._integrity_error = None

    def observe(self, exc):
        if not isinstance(exc, sqlite3.DatabaseError):
            return
        code = getattr(exc, "sqlite_errorcode", None)
        if code is None:  # Application-level admission already has its own counters.
            return
        name, state = self.OUTCOMES.get(code & 255, ("OTHER", "DEGRADED"))
        with self._lock:
            if getattr(exc, "_storage_health_observer", None) is self:
                return
            exc._storage_health_observer = self
            self._counts[name] += 1
            self._last_error = name
            self._last_error_at = time.monotonic()
            self._state = state
            if state == "DATABASE CORRUPTED":
                self._integrity_error = name
                self.quarantined.set()

    def require_writable(self):
        if self.quarantined.is_set():
            raise StorageQuarantined("SQLite corruption detected; add-on persistence is paused")

    def snapshot(self, budget, write_health):
        with self._lock:
            age = None if self._last_error_at is None else time.monotonic() - self._last_error_at
            if self._integrity_error is not None:
                state = "DATABASE CORRUPTED"
            elif age is not None and age < 60 and self._state != "DEGRADED":
                state = self._state
            elif budget.get("level") == "paused":
                state = "STORAGE PRESSURE"
            elif budget.get("sample_error") or (age is not None and age < 60):
                state = "DEGRADED"
            elif (write_health.get("hour_window_seconds", 0) >= 300
                  and (write_health.get("hour_write_bytes_per_hour") or 0) >= 100 * 1048576):
                state = "HIGH WRITE RATE"
            else:
                state = "HEALTHY"
            return dict(state=state, write_blocked=self._integrity_error is not None,
                        integrity_error=self._integrity_error, error_counts=dict(self._counts),
                        last_error=self._last_error, last_error_age_seconds=age)
