from training_stages import stage_for
from urllib.error import HTTPError
from urllib.error import URLError
from collections import defaultdict, deque
from contextlib import ExitStack, closing
from datetime import datetime, timezone
import gc
import json
import math
import sqlite3
import threading
import time
import traceback
from settings import (OPTIONS, TRAINING_REVISION, clamp, iso_from_ts, now_ts, parse_ts)
from storage import STORE
from storage_budget import StoragePressure, require_storage_available, run_storage_write, _payload_bytes
from sqlite_background import is_sqlite_corruption
from ha import HA, AUTOMATION_KNOWLEDGE
from context import (archived_state, balanced_presence_driver_score, controllable_context_exclusions, default_action_interval, electrical_context_exclusions, entity_capability_tags, historical_reward, is_context_candidate_entity, is_esphome_sensor_entity, is_fast_reactive_agent, numeric_activity_driver_score, occupancy_state_bool, target_options_for_state, target_value, transition_edges)
from telemetry import HEAVY_JOBS, RUNTIME_DEBUG, rss_mb
from replay import (
    SQLiteTemporalTracker, DeferredUpdates, BoundedUsage, ReplayQueryCache,
    HistoricalContextCache, HistoricalFeatureSnapshot,
    HistoricalFeatureSnapshotCache, RAMReplayIndex,
)
from training_budget import TRAINING_BUDGET
from training_preparation import preparation_memory, preparation_profile
from training_snapshot import frozen_archive_window_fingerprint, frozen_training_history_count
from policy import MultiHorizonPolicy
from training_balance_audit import TrainingBalanceAudit
from training_evidence import evidence_weight_for, normalized_dwell_sample_mass
from training_quality import ConditionalPatternMemory, sensor_snapshot, light_dwell_reward
from fast_automation_replay import paired_numeric_baseline, threshold_event
from context import is_discrete_occupancy_entity
from frozen_validation import (
    FrozenRidgeSnapshot, empty_holdout_counts, holdout_summary,
    prediction_is_correct, record_holdout_result,
)
from long_memory import (
    collect_sparse_dwells, count_completed_dwells, filter_unseen_candidates,
    frozen_selected_history_provenance, replay_window_provenance,
)

# Recorder responses can contain many thousands of rows. Bound writer ownership,
# independently of the archive reader's fetch size or the response's entity count.
HISTORY_IMPORT_BATCH_ROWS = 128
DISCOVERY_HTTP_500_LIMIT = 32
DISCOVERY_HTTP_500_ENTITY_LIMIT = 16
TRAINING_HTTP_500_LIMIT = 32


def _can_stream_frozen_history(shared_archive, entities, start, end):
    return bool(
        shared_archive and entities and set(entities).issubset(shared_archive[2])
        and "start_ts" in (shared_archive[1].get("history_window") or {})
        and start <= end <= shared_archive[1]["end_ts"]
    )


def _group_replay_ranges(start, end, floor):
    if start < floor:
        yield start, min(floor, end), True
    lo = max(start, floor)
    while lo <= end:
        hi = min(end, lo + 3600.)
        yield lo, hi, False
        lo = math.nextafter(hi, math.inf)


def training_driver_rows(store, shared_archive, start, end, entities, *, timings=None,
                         source_metric="replay_driver_source"):
    """Stream selected entities from their frozen source in archive order."""
    from archive_reads import bounded_archive_batch, open_archive_reader
    from storage import ARCHIVE_REPLAY_PAGE_BYTES
    from training_snapshot import shared_history_group_page, shared_history_page

    path, boundary, _ = shared_archive
    entities = tuple(sorted(set(entities)))
    floor = boundary["history_window"]["start_ts"]
    previous = None
    try:
        with closing(open_archive_reader(path)) as reader:
            if len(entities) > 1:
                # Slice the SQL range so a sparse scope does not force a full-window
                # sort or scan of unrelated sensors before the first page.
                for lower, upper, seed in _group_replay_ranges(start, end, floor):
                    while True:
                        with shared_history_group_page(
                            reader, boundary, entities, lower, upper, after=previous, seed=seed,
                        ) as page:
                            rows, has_more = bounded_archive_batch(page, ARCHIVE_REPLAY_PAGE_BYTES, max_rows=256)
                        if rows:
                            previous = (float(rows[-1]["ts"]), int(rows[-1]["id"]))
                            yield from rows
                        if not has_more:
                            break
                return

            entity = entities[0]
            if start < floor:
                with shared_history_page(reader, boundary, entity, floor, floor,
                                         causal_seed=True, limit=1) as page:
                    seed = page.fetchone()
                if seed is not None and start <= seed["ts"] <= end:
                    previous = (float(seed["ts"]), int(seed["id"]))
                    yield dict(seed)
            if end < floor:
                return
            while True:
                with shared_history_page(reader, boundary, entity, max(start, floor), end,
                                         after=previous, limit=257) as page:
                    rows, has_more = bounded_archive_batch(page, ARCHIVE_REPLAY_PAGE_BYTES, max_rows=256)
                if not rows:
                    return
                previous = (float(rows[-1]["ts"]), int(rows[-1]["id"]))
                yield from rows
                if not has_more:
                    return
    except sqlite3.DatabaseError as exc:
        if not is_sqlite_corruption(exc):
            raise
        # The validated private generation can resume the same keyset after
        # new corruption. A changed input fence raises separately and aborts.
        if timings is not None:
            timings[source_metric] = (
                "frozen_shared_archive_then_generation" if previous is not None
                else "generation_after_source_corruption"
            )
        resume = start if previous is None else previous[0]
        with closing(store.archive_iter(resume, end, entities, chunk_size=256)) as rows:
            for row in rows:
                if previous is None or (float(row["ts"]), int(row["id"])) > previous:
                    yield row


def training_history_reader(store, shared_archive):
    def read(start_ts, end_ts, entity_ids, *, chunk_size):
        if _can_stream_frozen_history(shared_archive, entity_ids, start_ts, end_ts):
            return training_driver_rows(store, shared_archive, start_ts, end_ts, entity_ids)
        return store.archive_iter(start_ts, end_ts, entity_ids, chunk_size=chunk_size)

    return read


class DiscoveryRecorderIncomplete(RuntimeError):
    """A discovery scan may not classify or record completion with missing Recorder slices."""


class DiscoveryRecorderUnavailable(DiscoveryRecorderIncomplete):
    """Independent Recorder control reads could not establish availability."""


class DiscoveryRecorderHTTP500(DiscoveryRecorderIncomplete):
    """HTTP 500 persisted to the minimum slice or exhausted the split budget."""


class TrainingRecorderUnavailable(RuntimeError):
    """The training import exhausted its consecutive Recorder failure budget."""


class TrainingImportWriteCorruption(RuntimeError):
    """A local SQLite write failed while importing Recorder history."""


def _apply_stateful_continuation_seed_row(row, target_map, values, seeds):
    """Fold one target row into the exact legacy open-dwell continuation state."""
    state = archived_state(row)
    for agent in target_map.get(row["entity_id"], ()):
        aid = agent["id"]
        value = target_value(state, agent["target_property"])
        if value is None:
            continue
        previous = values.get(aid)
        if (
            previous is not None
            and abs(float(value) - float(previous))
                <= max(0.01, float(agent["deadband"]) * 0.05)
        ):
            continue
        values[aid] = float(value)
        seeds[aid] = (dict(row), float(value))


def stateful_continuation_seed_rows_from_rows(
    rows, agents, target_map, start_ts, boundary_ts
):
    """Reduce target rows to the exact open-dwell seed for one chunk boundary."""
    if float(boundary_ts) <= float(start_ts):
        return {}, 0
    values = {}
    seeds = {}
    scanned = 0
    for row in rows:
        row_ts = float(row["ts"])
        if row_ts < float(start_ts) or row_ts >= float(boundary_ts):
            continue
        scanned += 1
        _apply_stateful_continuation_seed_row(
            row, target_map, values, seeds
        )
    return seeds, scanned


def stateful_continuation_seed_rows(store, agents, target_map, start_ts, boundary_ts, *, shared_archive=None):
    """Return the exact open-target transition state the legacy overlap would leave.

    Only target rows are scanned. Context/temporal features are reconstructed later by
    SQLiteTemporalTracker as-of the selected transition, so no unrelated overlap history
    is reprocessed and rows at/after the boundary cannot leak into the seed.
    """
    start_ts, boundary_ts = float(start_ts), float(boundary_ts)
    if boundary_ts <= start_ts:
        return {}, 0
    entities = target_map.keys()
    if _can_stream_frozen_history(shared_archive, entities, start_ts, boundary_ts):
        rows = training_driver_rows(store, shared_archive, start_ts, boundary_ts, entities)
    else:
        rows = store.archive_iter(start_ts, boundary_ts, entities, chunk_size=256)
    with closing(rows):
        return stateful_continuation_seed_rows_from_rows(rows, agents, target_map, start_ts, boundary_ts)


class HistoryManager(threading.Thread):
    """Bootstraps HA Recorder history, keeps a longer local archive, discovers active targets,
    and turns logged trajectories into offline contextual-RL experiences."""
    daemon = True

    def __init__(self, engine, worker_mode=False, session_mode=False):
        super().__init__(name="adaptive-ai-history")
        self.worker_mode = bool(worker_mode)
        self.session_mode = bool(session_mode)
        # Only fully initialized managers may switch the selected-agent pass to the
        # persistent-worker transport. Test/legacy objects created via __new__ fall back
        # to the established one-process-per-chunk path.
        self._persistent_worker_capable = True
        self.engine = engine
        self.stop_event = threading.Event()
        self.lock = threading.RLock()
        self.phase = "waiting"
        self.progress = 0.0
        self.message = "Waiting for Home Assistant"
        self.last_run = None
        self.discovered_controllable = 0
        self.discovered_active = 0
        self.discovery_eligible = 0
        self.discovery_filtered_config = 0
        self.discovery_inactive = 0
        self.auto_created = 0
        self.trained_new = 0
        self.error = None
        # Status must remain cheap while Recorder import is busy. In v0.3.3 the UI
        # could sit on “Connecting…” because /api/status waited for a COUNT() on the
        # archive while a large write transaction held the Store lock. Keep a cache
        # instead and refresh it only at safe checkpoints.
        #
        # An isolated training worker does not serve the UI and does not need global
        # archive totals. Running COUNT/MIN/MAX/COUNT(DISTINCT)/GROUP BY over the full
        # entity_history table during every child bootstrap can fault a large SQLite
        # working set into that process before its first status heartbeat. On real Pi
        # archives this can trip the worker RSS guard at 0% with phase=unknown.
        if self.worker_mode or self.session_mode:
            self.archive_cache = {
                "n": 0, "min_ts": None, "max_ts": None,
                "entities": 0, "days": 0.0, "by_source": {},
                "worker_bootstrap_skipped_global_scan": True,
            }
        else:
            from archive_overview import initial
            self.archive_cache = initial(STORE)
        self.cycle_started_at = None
        self.phase_started_at = None
        self.eta_seconds = None
        self.stage_eta_seconds = None
        self.progress_rate_per_min = None
        self._progress_samples = []
        self.chunk_done = 0
        self.chunk_total = 0
        self.work_done = 0
        self.work_total = 0
        self.work_unit = None
        self.eta_source = None
        self.phase_detail = None
        self.context_candidate_count = 0
        self.esphome_candidate_count = 0
        self.esphome_sensor_sibling_overrides = 0
        self.agent_jobs = set()
        # Main HistoryManager owns lightweight per-agent training sessions. Each session
        # has independent progress/cancel/process state while sharing the same Engine and
        # durable Store. This allows two replay workers to occupy two CPU cores without
        # making one agent's causal replay itself concurrent.
        self.training_sessions = {}
        self.training_recorder_lock = threading.RLock()
        self.training_parallel_slot_count = 1
        self.training_rows_per_second = 0.0
        self.history_rows_per_second = 0.0
        self.temporal_replay_stats = {}
        self.training_phase_timings = {}
        self.training_job_timings = {}
        # Keep the last bounded per-agent profiles after lightweight session objects are
        # released so Diagnostics can explain a completed multi-hour Train/Rebuild.
        self.recent_training_profiles = {}
        # Explicit per-agent training has a global pass progress/ETA contract separate
        # from the current Recorder/replay stage counters. The stage work may reset for
        # every 6 h chunk; these fields never do until the whole selected agent finishes.
        self.training_job_agent_id = None
        self.training_job_name = None
        self.training_job_started_at = None
        self.training_job_start_progress = 0.0
        self.training_overall_eta_seconds = None
        self.training_replay_started_at = None
        self.training_rebuild_reason = None
        self.training_stateful_replay_status = {}
        # Rebuild resets learned heads, not the expensive sensor-selection result.
        # Keep a tiny schema-only seed in RAM so repeated training does not rescan the
        # whole house archive merely because rl_models was intentionally cleared.
        self.training_schema_cache = {}
        self.training_schema_cache_hits = 0
        self.training_schema_cache_misses = 0
        self.training_replay_cache_status = {}
        self.training_home_context_cache_status = {}
        self.training_ram_replay_index_status = {}
        self.training_transition_edge_index_status = {}
        self.training_feature_snapshot_cache_status = {}
        # Persistent isolated-worker caches live for the complete selected-agent pass.
        # They are process-local, bounded by the existing adaptive RAM profile and never
        # cross agent/job boundaries.
        self._persistent_replay_query_cache = None
        self._persistent_home_context_cache = None
        self._persistent_ram_replay_index = None
        self._persistent_transition_edge_index = None
        self._persistent_home_statistics = None
        # 0.14.120: exact immutable feature snapshots may live for the whole
        # persistent selected-agent sequence. Keys already include schema/mask,
        # exact causal entity revisions and Home Context revision, so extending
        # lifetime across logical 6 h checkpoints cannot turn stale data into a hit.
        self._persistent_feature_snapshot_cache = None
        # 0.14.121: transport/dedup state may survive logical 6 h checkpoints inside
        # one selected-agent worker. These caches never drive rewards/features/policy
        # ordering; they only avoid re-reading durable facts already observed earlier in
        # the same monotonic training sequence.
        self._persistent_experience_ids = {}
        self._persistent_replay_provenance_state = None
        # 0.14.122: while replaying one chunk, fold the target rows in the *next*
        # overlap window into the exact legacy continuation seed. The next checkpoint
        # can then reuse one tiny seed/agent instead of re-reading or retaining rows.
        self._persistent_continuation_seed_state = None
        # 0.14.130: TinyMLP supervised rows are retained across the logical 6 h
        # checkpoints of one persistent selected-agent worker. Ridge checkpoints remain
        # durable every 6 h; the optional Shadow challenger is trained/tournamented only
        # once at the final checkpoint instead of repeating the same bounded optimizer
        # work for every chunk.
        self._persistent_neural_sample_state = {}
        self._persistent_replay_sqlite_connection = None
        self.neural_training_artifacts = {}
        self.training_process_status = {
            "enabled": bool(OPTIONS.get("training_process_isolation", True)),
            "state": "idle",
            "contract": "isolated_training_process_v1",
        }
        self.active_training_process = None
        # Recorder imports are global archive data, not model state. Repeated Rebuilds
        # in one process therefore reuse successful per-entity coverage and fetch only
        # a short overlap + new tail instead of downloading the same 7 days again.
        self.training_recorder_coverage = (
            self._load_training_recorder_coverage()
            if not self.worker_mode and not self.session_mode else {}
        )
        self.training_recorder_coverage_hits = 0
        self.training_recorder_coverage_misses = 0
        self.recorder_skipped_slices = 0
        # Lazily restored only for a real discovery pass, never for hot startup.
        self._discovery_recorder_failures = 0
        self.training_preparation_profile = {}
        self.job_cancel_event = None
        self.agent_jobs_lock = threading.RLock()
        self.discovery_job_lock = threading.RLock()
        self.discovery_job_active = False
        self.discovery_job_started_at = None
        self.discovery_reason_counts = {}
        self.discovery_inactive_examples = []
        self.discovery_deep_history_complete = bool(STORE.meta_get("discovery_deep_history_complete"))
        # "active=0" is not a meaningful result while Recorder discovery is still
        # collecting target history. Expose whether the activity classifier has run so
        # the UI can distinguish "pending" from a real zero-device result.
        self.discovery_classified = False
        self.discovery_recorder_report = (
            self._read_discovery_metadata(self.DISCOVERY_RESULT_KEY, {})
            if not self.worker_mode and not self.session_mode else {}
        )
        if (not self.worker_mode) and (not self.session_mode) and bool(OPTIONS.get("manual_agent_training", True)):
            paused = STORE.pause_stale_training_agents()
            if paused:
                STORE.event(None, "info", "manual_training_migration", f"Paused {paused} unfinished automatic training job(s); resume manually when ready", None)

    def status(self):
        with self.lock:
            d = {
                "phase": self.phase, "progress": self.progress, "message": self.message,
                "last_run": self.last_run, "controllable": self.discovered_controllable,
                "active": self.discovered_active, "eligible": self.discovery_eligible,
                "filtered_config": self.discovery_filtered_config, "inactive": self.discovery_inactive,
                "auto_created": self.auto_created, "trained_new": self.trained_new, "error": self.error,
                "eta_seconds": self.eta_seconds, "stage_eta_seconds": self.stage_eta_seconds,
                "elapsed_seconds": (now_ts() - self.cycle_started_at) if self.cycle_started_at else 0,
                "progress_rate_per_min": self.progress_rate_per_min,
                "chunk_done": self.chunk_done, "chunk_total": self.chunk_total,
                "work_done": self.work_done, "work_total": self.work_total, "work_unit": self.work_unit,
                "eta_source": self.eta_source, "phase_detail": self.phase_detail,
                "context_candidates": self.context_candidate_count,
                "esphome_context_candidates": self.esphome_candidate_count,
                "esphome_sensor_sibling_overrides": self.esphome_sensor_sibling_overrides,
                "archive": dict(self.archive_cache),
                "training_rows_per_second": self.training_rows_per_second,
                "history_rows_per_second": self.history_rows_per_second,
                "training_job_agent_id": self.training_job_agent_id,
                "training_job_name": self.training_job_name,
                "training_job_started_at": self.training_job_started_at,
                "training_overall_progress": (
                    self.progress if self.training_job_agent_id is not None else None
                ),
                "training_overall_eta_seconds": self.training_overall_eta_seconds,
                "training_elapsed_seconds": (
                    now_ts() - self.training_job_started_at
                    if self.training_job_started_at is not None else None
                ),
                "training_schema_cache_entries": len(getattr(self, "training_schema_cache", {}) or {}),
                "training_schema_cache_hits": int(getattr(self, "training_schema_cache_hits", 0) or 0),
                "training_schema_cache_misses": int(getattr(self, "training_schema_cache_misses", 0) or 0),
                "training_replay_cache": dict(getattr(self, "training_replay_cache_status", {}) or {}),
                "training_home_context_cache": dict(
                    getattr(self, "training_home_context_cache_status", {}) or {}
                ),
                "training_ram_replay_index": dict(
                    getattr(self, "training_ram_replay_index_status", {}) or {}
                ),
                "training_transition_edge_index": dict(
                    getattr(self, "training_transition_edge_index_status", {}) or {}
                ),
                "training_feature_snapshot_cache": dict(
                    getattr(self, "training_feature_snapshot_cache_status", {}) or {}
                ),
                "tiny_mlp_training": {
                    "enabled": bool(OPTIONS.get("tiny_mlp_supervised_training_enabled", True)),
                    "artifact_agents": sorted((getattr(self, "neural_training_artifacts", {}) or {}).keys()),
                },
                "training_process": dict(
                    getattr(self, "training_process_status", {}) or {}
                ),
                "training_recorder_coverage_entries": len(getattr(self, "training_recorder_coverage", {}) or {}),
                "training_preparation_profile": dict(self.training_preparation_profile),
                "training_recorder_coverage_hits": int(getattr(self, "training_recorder_coverage_hits", 0) or 0),
                "training_recorder_coverage_misses": int(getattr(self, "training_recorder_coverage_misses", 0) or 0),
                "training_stage_progress": (
                    (self.work_done / self.work_total) if self.work_total else None
                ),
                "training_stage_eta_seconds": self.stage_eta_seconds,
                "training_stage": stage_for(self.phase,self.message,self.phase_detail,
                    process=getattr(self,'training_process_status',{})),
                "training_rebuild_reason": self.training_rebuild_reason,
                "training_preparation_active": (
                    self.training_job_agent_id is not None
                    and (getattr(self, "training_replay_progress_mapped", None) is False
                         or self.phase == "worker_bootstrap")
                ),
                "stateful_replay": dict(self.training_stateful_replay_status or {}),
                "temporal_replay": dict(self.temporal_replay_stats),
                "training_phase_timings": dict(
                    getattr(self, "training_phase_timings", {}) or {}
                ),
                "training_job_timings": dict(
                    getattr(self, "training_job_timings", {}) or {}
                ),
                "recent_training_profiles": dict(
                    getattr(self, "recent_training_profiles", {}) or {}
                ),
                "discovery_job_active": bool(self.discovery_job_active),
                "discovery_job_started_at": self.discovery_job_started_at,
                "discovery_classified": bool(self.discovery_classified),
                "discovery_recorder": getattr(self, "discovery_recorder_report", {}),
                "discovery_deep_history_complete": bool(getattr(self, "discovery_deep_history_complete", False)),
                "discovery_reason_counts": dict(getattr(self, "discovery_reason_counts", {}) or {}),
                "discovery_inactive_examples": list(getattr(self, "discovery_inactive_examples", []) or []),
            }
        with self.agent_jobs_lock:
            sessions = list(self.training_sessions.items())
        if sessions:
            rows = []
            for aid, session in sessions:
                # The scheduler's fields still describe quiet startup. Read the active
                # session atomically so its counters, phase and ETA reach the hot UI.
                with session.lock:
                    live_status = {
                        key: getattr(session, key, None) for key in (
                            "phase", "progress", "message", "phase_detail",
                            "phase_started_at", "cycle_started_at", "eta_seconds",
                            "stage_eta_seconds", "work_done", "work_total", "work_unit",
                            "chunk_done", "chunk_total", "eta_source",
                            "history_rows_per_second", "training_rows_per_second",
                            "training_job_started_at", "training_overall_eta_seconds",
                            "training_rebuild_reason",
                        )
                    }
                    live_status["training_stage"] = stage_for(session.phase,session.message,
                        session.phase_detail,process=session.training_process_status)
                    live_status["training_preparation_active"] = (
                        getattr(session, "training_replay_progress_mapped", None) is False
                        or session.phase == "worker_bootstrap"
                    )
                rows.append({
                    "agent_id": aid,
                    "name": session.training_job_name or aid,
                    "progress": float(live_status["progress"] or 0.0),
                    "message": live_status["message"],
                    "started_at": live_status["training_job_started_at"],
                    "training_process": dict(session.training_process_status or {}),
                    "training_phase_timings": dict(
                        session.training_phase_timings or {}
                    ),
                    "training_job_timings": dict(
                        session.training_job_timings or {}
                    ),
                    "training_feature_snapshot_cache": dict(
                        session.training_feature_snapshot_cache_status or {}
                    ),
                    "status": live_status,
                })
            process_rows = [row["training_process"] for row in rows]
            worker_cpu_total = sum(
                float(process.get("cpu_total_percent_estimate") or 0.0)
                for process in process_rows
            )
            worker_one_core_total = sum(
                float(process.get("cpu_one_core_percent") or 0.0)
                for process in process_rows
            )
            worker_rss_sum = sum(
                float(process.get("rss_mb") or 0.0)
                for process in process_rows
            )
            d["parallel_training"] = {
                "contract": "adaptive_dual_agent_training_v1",
                "active_count": len(rows),
                "effective_slots": self.effective_training_slots(),
                "agents": rows,
                "aggregate_progress": sum(row["progress"] for row in rows) / len(rows),
                "worker_cpu_one_core_percent_sum": round(worker_one_core_total, 2),
                "worker_cpu_total_percent_estimate": round(worker_cpu_total, 2),
                "worker_rss_mb_sum": round(worker_rss_sum, 2),
                "recorder_serialized": True,
            }
            d["training_processes"] = {
                row["agent_id"]: row["training_process"] for row in rows
            }
            # Backwards-compatible single-process surface follows the oldest active
            # session while new UI/debug surfaces can inspect all workers.
            d["training_process"] = dict(rows[0]["training_process"] or {})
            d.update(rows[0]["status"])
            oldest_session = sessions[0][1]
            d['training_preparation_profile'] = dict(oldest_session.training_preparation_profile)
            for key, attribute in (
                ('training_phase_timings', 'training_phase_timings'),
                ('training_job_timings', 'training_job_timings'),
                ('temporal_replay', 'temporal_replay_stats'),
                ('training_ram_replay_index', 'training_ram_replay_index_status'),
                ('training_transition_edge_index', 'training_transition_edge_index_status'),
                ('training_feature_snapshot_cache', 'training_feature_snapshot_cache_status'),
                ('training_home_context_cache', 'training_home_context_cache_status'),
                ('training_replay_cache', 'training_replay_cache_status'),
            ):
                d[key] = dict(getattr(oldest_session, attribute, {}) or {})
            # Expose one complete-pass estimate consistently on both compatibility
            # and current UI surfaces. The local replay ETA remains stage_eta_seconds.
            d['eta_seconds'] = d['training_overall_eta_seconds']
            d["training_stage_progress"] = (
                d["work_done"] / d["work_total"] if d["work_total"] else None
            )
            d["training_stage_eta_seconds"] = d["stage_eta_seconds"]
            d["training_elapsed_seconds"] = (
                now_ts() - d["training_job_started_at"]
                if d["training_job_started_at"] is not None else None
            )
            d["elapsed_seconds"] = d["training_elapsed_seconds"]
            d["training_overall_progress"] = d["parallel_training"]["aggregate_progress"]
            d["training_job_agent_id"] = rows[0]["agent_id"] if len(rows) == 1 else None
            d["training_job_name"] = rows[0]["name"] if len(rows) == 1 else f"{len(rows)} agents"
        else:
            d["parallel_training"] = {
                "contract": "adaptive_dual_agent_training_v1",
                "active_count": 0,
                "effective_slots": self.effective_training_slots(),
                "agents": [],
                "aggregate_progress": None,
                "worker_cpu_one_core_percent_sum": 0.0,
                "worker_cpu_total_percent_estimate": 0.0,
                "worker_rss_mb_sum": 0.0,
                "recorder_serialized": True,
            }
            d["training_processes"] = {}
        return d

    def qualified_context_entities(self):
        """Context Recorder maintenance set after candidate qualification.

        Live state_changed events still archive the whole home, but expensive historical
        refreshes only need features consumed by qualified policies.
        """
        ids = set()
        for agent in STORE.qualified_agents():
            model = STORE.get_model(agent["id"]) or {}
            schema = model.get("schema") or {}
            ids.update(schema.get("entities") or [])
        return sorted(ids)

    def _training_bounds(self):
        bounds = getattr(STORE, 'archive_bounds', None)
        try:
            stats = bounds() if callable(bounds) else STORE.archive_stats()
        except sqlite3.DatabaseError as exc:
            if not is_sqlite_corruption(exc):
                raise
            # A corrupt extremum/index must not prevent the bounded Recorder
            # refresh or the isolated salvage path from running.
            stats = {}
        end_ts = max(float(stats.get("max_ts") or 0.0), now_ts())
        earliest = float(stats.get("min_ts") or (end_ts - 7 * 86400.0))
        # Explicit agent training intentionally uses a recent rolling window rather than
        # replaying the entire local archive. Older history remains durable for diagnostics
        # and future offline analysis, but does not multiply every interactive retrain.
        days = max(1.0, min(7.0, float(OPTIONS.get("agent_training_history_days", 7) or 7)))
        start_ts = max(earliest, end_ts - days * 86400.0)
        return start_ts, end_ts

    @staticmethod
    def _training_input_fingerprint(agent):
        inputs = tuple(sorted(str(x) for x in (agent.get("input_entities") or ("*",))))
        signal = agent.get("additional_signal")
        return inputs + ((json.dumps(signal, sort_keys=True),) if signal else ())

    def _remember_training_schema(self, agent, raw_model=None, *, rescreen=False):
        raw = raw_model
        if raw is None:
            raw = STORE.get_model(agent["id"])
        if raw is None:
            policy = self.engine.models.get(agent["id"])
            if policy is not None:
                try:
                    raw = policy.serialize()
                except Exception:
                    raw = None
        if not isinstance(raw, dict):
            return None
        if agent.get("additional_signal") != (raw.get("selection_meta") or {}).get("additional_signal"):
            return None
        if int(raw.get("version") or 0) != int(MultiHorizonPolicy.VERSION):
            return None
        schema = raw.get("schema")
        if not isinstance(schema, dict):
            return None
        seed = {
            "version": int(raw.get("version")),
            "dims": int(raw.get("dims") or OPTIONS.get("feature_dimensions", 128)),
            "actions": list(raw.get("actions") or []),
            "horizons": list(raw.get("horizons") or []),
            "schema": dict(schema),
            "selection_meta": dict(raw.get("selection_meta") or {}),
            # Empty heads are deliberate: Rebuild relearns policy values from scratch.
            "heads": {},
        }
        if rescreen:
            seed["selection_meta"].pop("training_context_assessment", None)
        if int(schema.get("version") or 0) == 12:
            # This cache contains no coefficients. Upgrade only the next rebuilt
            # generation; never reinterpret the live model's existing feature slots.
            from observation_contract import FeatureSchemaV12, FEATURE_CONTRACT_VERSION
            entities = list(schema.get("entities") or [])
            if (is_fast_reactive_agent(agent) and "*" in set(agent.get("input_entities") or ["*"])
                    and not seed["selection_meta"].get("training_context_assessment")):
                from radar_context import radar_context_entities
                with self.engine.lock:
                    states = dict(self.engine.state_map)
                    registry = dict(self.engine.entity_registry)
                from fast_local_primary import automation_baseline_entities
                _, infos = AUTOMATION_KNOWLEDGE.hints_for_target(agent["target_entity"])
                baseline = automation_baseline_entities(infos) or set(
                    seed["selection_meta"].get("automation_baseline_entities") or [])
                bundle = radar_context_entities(agent, baseline or entities, states, registry)
                # Rebuild has no coefficients to preserve. Reserve the causal radar
                # before old correlated features consume every slot.
                if baseline and bundle:
                    entities = list(dict.fromkeys(sorted(baseline) + bundle))
                    seed["selection_meta"].update({
                        "automation_baseline_entities": sorted(baseline),
                        "automation_baseline_mode": "automation_first",
                    })
                else:
                    entities = list(dict.fromkeys(entities + bundle))
                seed["selection_meta"]["radar_context_entities"] = bundle
            from additional_signal import entities as additional_entities
            entities = list(dict.fromkeys(entities + additional_entities(agent)))
            seed["schema"] = FeatureSchemaV12(
                seed["dims"], entities, feature_contract_version=FEATURE_CONTRACT_VERSION
            ).export()
        self.training_schema_cache[str(agent["id"])] = {
            "model": seed,
            "input_fingerprint": self._training_input_fingerprint(agent),
            "captured_at": now_ts(),
        }
        return seed

    def _false_activation_schema_rescreen(self, agent, seed):
        """Return strong observer suppressors missing from a preserved fast-agent schema.

        Rebuild normally preserves the previous schema to avoid an expensive whole-home
        re-screen. A sufficiently repeated/verified false-activation suppressor is the
        narrow exception: keeping the old seed would make it impossible for that newly
        relevant cross-area sensor to enter the model at all.
        """
        if not is_fast_reactive_agent(agent):
            return {}
        if "*" not in set(agent.get("input_entities") or ["*"]):
            return {}
        if not isinstance(seed, dict):
            return {}
        existing = set((seed.get("schema") or {}).get("entities") or [])
        try:
            from automatic_correct_rewards import (
                false_activation_suppressor_scores,
            )
            scores = false_activation_suppressor_scores(
                STORE, agent["id"]
            )
        except Exception:
            return {}
        threshold = float(
            OPTIONS.get("fast_causal_driver_min_score", 0.50)
        )
        with self.engine.lock:
            states = dict(self.engine.state_map)
            registry = dict(self.engine.entity_registry)
        excluded_control, _ = controllable_context_exclusions(
            states, registry
        )
        excluded_electrical, _ = electrical_context_exclusions(
            states, registry
        )
        excluded = excluded_control | excluded_electrical
        missing = {}
        for entity_id, score in scores.items():
            if (
                float(score) < threshold
                or entity_id in existing
                or entity_id == agent.get("target_entity")
            ):
                continue
            state = states.get(entity_id)
            if state is None or not is_context_candidate_entity(
                entity_id, state, excluded
            ):
                continue
            missing[str(entity_id)] = float(score)
        return dict(
            sorted(
                missing.items(),
                key=lambda item: (-item[1], item[0]),
            )[:4]
        )

    def training_schema_seed(self, agent_id, agent=None):
        aid = str(agent_id)
        lock = getattr(self, "agent_jobs_lock", None)
        if lock is not None:
            with lock:
                active = aid in set(getattr(self, "agent_jobs", set()) or set())
            if not active:
                return None
        item = self.training_schema_cache.get(aid)
        if not item:
            self.training_schema_cache_misses += 1
            return None
        if agent is not None and item.get("input_fingerprint") != self._training_input_fingerprint(agent):
            self.training_schema_cache_misses += 1
            return None
        self.training_schema_cache_hits += 1
        return item.get("model")

    def effective_training_slots(self):
        """Return safe concurrent agent replay slots for the current host headroom."""
        configured = max(
            1, min(2, int(OPTIONS.get("training_parallel_agent_workers", 2) or 2))
        )
        if configured <= 1:
            return 1
        try:
            import os
            cpu_count = max(1, int(os.cpu_count() or 1))
        except Exception:
            cpu_count = 1
        if cpu_count < 4:
            return 1
        try:
            from training_process import _host_memory_mb
            memory = _host_memory_mb()
            available = memory.get("available_mb")
        except Exception:
            available = None
        minimum = max(
            1024.0,
            float(OPTIONS.get("training_parallel_min_available_mb", 2048) or 1800),
        )
        if isinstance(available, (int, float)) and float(available) < minimum:
            return 1
        # Unknown-memory hosts remain conservative. Raspberry Pi/Linux exposes
        # MemAvailable, so the normal product path can safely select two slots.
        if available is None:
            return 1
        return configured

    def training_session_for(self, agent_id):
        with self.agent_jobs_lock:
            return self.training_sessions.get(str(agent_id))

    def cancel_agent_training(self, agent_id):
        session = self.training_session_for(agent_id)
        if session is None:
            return False
        event = getattr(session, "job_cancel_event", None)
        if event is None:
            event = threading.Event()
            session.job_cancel_event = event
        event.set()
        return True

    def _new_training_session(self, agent_id, slots):
        session = HistoryManager(self.engine, worker_mode=False, session_mode=True)
        session.stop_event = self.stop_event
        session.training_parallel_slot_count = int(max(1, slots))
        session.training_recorder_lock = self.training_recorder_lock
        # Recorder coverage is immutable enough under the shared Recorder lock and can
        # therefore be reused by sibling sessions without repeating already imported
        # target/context slices.
        session.training_recorder_coverage = self.training_recorder_coverage
        session.agent_jobs.add(str(agent_id))
        cached = self.training_schema_cache.get(str(agent_id))
        if cached:
            session.training_schema_cache[str(agent_id)] = dict(cached)
        return session

    def _start_agent_job(self, agent_id, rebuild=False, rebuild_reason=None):
        require_storage_available(STORE)
        agent_id = str(agent_id)
        agent = STORE.get_agent_config(agent_id)
        if not agent:
            return False
        slots = self.effective_training_slots()
        with self.agent_jobs_lock:
            if agent_id in self.agent_jobs:
                return False
            if len(self.agent_jobs) >= slots:
                return False
            if not self.agent_jobs:
                if not HEAVY_JOBS.acquire("agent_pool"):
                    return False
            elif HEAVY_JOBS.owner != "agent_pool":
                return False
            self.agent_jobs.add(agent_id)

        session = None
        try:
            with self.engine.executor.target_lock(agent["target_entity"]):
                if not rebuild:
                    STORE.set_training_state(
                        agent_id, "training", score=agent.get("benchmark_score"),
                        samples=agent.get("benchmark_samples") or 0,
                        source=agent.get("benchmark_source"),
                        detail=agent.get("benchmark_detail") or {},
                    )
            session = self._new_training_session(agent_id, slots)
            with self.agent_jobs_lock:
                self.training_sessions[agent_id] = session
            started_at = now_ts()
            start_progress = (
                0.0 if rebuild else clamp(
                    float(agent.get("training_progress") or 0.0), 0.0, 1.0
                )
            )
            session.phase = "training"
            session.phase_started_at = started_at
            session.cycle_started_at = started_at
            session.progress = start_progress
            session._progress_samples = [(started_at, start_progress)]
            session.eta_source = "measuring end-to-end training rate"
            session.phase_detail = "Preparing Recorder history for the selected agent"
            session.message = f"Training {agent['name']}: preparing history"
            session.training_job_agent_id = agent_id
            session.training_job_name = agent.get("name") or agent_id
            session.training_job_started_at = started_at
            session.training_job_start_progress = start_progress
            session.training_rebuild_reason = rebuild_reason if rebuild else None
            with self.lock:
                self.phase = "training"
                self.message = (
                    f"Training {len(self.agent_jobs)} agent(s) in parallel"
                    if len(self.agent_jobs) > 1 else session.message
                )
        except Exception:
            with self.agent_jobs_lock:
                self.agent_jobs.discard(agent_id)
                self.training_sessions.pop(agent_id, None)
                empty = not self.agent_jobs
            if empty:
                HEAVY_JOBS.release("agent_pool")
            raise

        def worker():
            TRAINING_BUDGET.begin()
            failure_text = None
            try:
                def check_cancelled():
                    if session.stop_event.is_set() or (session.job_cancel_event and session.job_cancel_event.is_set()):
                        raise InterruptedError("Training preparation cancelled")

                check_cancelled()
                if rebuild:
                    session.phase_detail = "Selecting sensors for rebuild"
                    session.message = f"Training {agent['name']}: selecting sensors"
                    # Capture schema/input selection before deleting learned weights.
                    seed = session._remember_training_schema(agent, rescreen=True)
                    suppressors = session._false_activation_schema_rescreen(
                        agent, seed
                    )
                    if suppressors:
                        # Deliberately drop only the in-RAM schema seed. The normal
                        # rebuild path will broad-refresh Recorder context and perform
                        # the established causal/behavioural feature screen from scratch.
                        session.training_schema_cache.pop(agent_id, None)
                        STORE.event(
                            agent_id, "info",
                            "false_activation_schema_rescreen",
                            (
                                "Rebuild will re-screen context because "
                                "new false-activation suppressors were learned"
                            ),
                            {
                                "suppressor_scores": suppressors,
                                "reward_effect": "none",
                                "policy_update": False,
                            },
                        )
                check_cancelled()
                session._run_agent_indexing(
                    agent_id, rebuild=rebuild, rebuild_reason=rebuild_reason
                )
            except Exception as exc:
                failure_text = f"{type(exc).__name__}: {exc}"
                print("[training] Agent indexing failed:\n" + traceback.format_exc(limit=12), flush=True)
                STORE.event(
                    agent_id, "warning" if isinstance(exc, StoragePressure) else "error",
                    "agent_storage_paused" if isinstance(exc, StoragePressure) else "agent_index_failed", str(exc),
                    {"trace": (getattr(session,'training_process_status',{}) or {}).get('failure_trace') or traceback.format_exc(limit=12)},
                )
                preserve = bool(getattr(exc, "preserve_training_state", False))
                current = (STORE.get_agent_config(agent_id) or agent) if not preserve or not rebuild else None
                if current is not None and (not preserve or current.get("training_state") == "training"):
                    # Resume marks the live lifecycle as training on admission.
                    # Release that temporary state even when publication was refused.
                    STORE.set_training_state(
                        agent_id, "paused", score=current.get("benchmark_score"),
                        samples=current.get("benchmark_samples") or 0,
                        source=current.get("benchmark_source"),
                        detail={**(current.get("benchmark_detail") or {}), "reason": str(exc),
                            "storage_pressure": isinstance(exc, StoragePressure),
                            "storage_reason": getattr(exc, 'reason', None),
                            "rebuild_reset_completed": bool(getattr(session, 'training_reset_completed', False))}
                    )
            finally:
                try:
                    TRAINING_BUDGET.checkpoint("pre_training_gc", force=True)
                    gc.collect()
                    TRAINING_BUDGET.checkpoint("post_training_gc", force=True)
                finally:
                    TRAINING_BUDGET.end()
                    session.agent_jobs.discard(agent_id)
                    # Bring reusable per-agent schema metadata back to the scheduler.
                    # The Store/model is already durable; this only avoids a later
                    # whole-home feature-selection rescan after the lightweight session
                    # object is released.
                    schema_item = session.training_schema_cache.get(agent_id)
                    if schema_item:
                        self.training_schema_cache[agent_id] = dict(schema_item)
                    final_agent = STORE.get_agent_config(agent_id)
                    final_progress = clamp(
                        float((final_agent or {}).get("training_progress") or session.progress or 0.0),
                        0.0, 1.0,
                    )
                    final_state = str((final_agent or {}).get("training_state") or "paused")
                    completed = (
                        final_progress >= 0.999
                        and final_state in ("qualified", "paused")
                        and failure_text is None
                    )
                    finished_profile = {
                        "agent_id": agent_id,
                        "name": agent.get("name") or agent_id,
                        "finished_at": now_ts(),
                        "completed": bool(completed),
                        "state": final_state,
                        "progress": float(final_progress),
                        "training_job_timings": dict(
                            session.training_job_timings or {}
                        ),
                        "training_phase_timings": dict(
                            session.training_phase_timings or {}
                        ),
                        "training_process": dict(
                            session.training_process_status or {}
                        ),
                        "training_feature_snapshot_cache": dict(
                            session.training_feature_snapshot_cache_status or {}
                        ),
                        "temporal_replay": dict(
                            session.temporal_replay_stats or {}
                        ),
                    }
                    with self.lock:
                        self.recent_training_profiles.pop(agent_id, None)
                        self.recent_training_profiles[agent_id] = finished_profile
                        while len(self.recent_training_profiles) > 8:
                            oldest = next(iter(self.recent_training_profiles))
                            self.recent_training_profiles.pop(oldest, None)
                        # Backwards-compatible single-result surfaces follow the most
                        # recently completed training session.
                        self.training_job_timings = dict(
                            session.training_job_timings or {}
                        )
                        self.training_phase_timings = dict(
                            session.training_phase_timings or {}
                        )
                        self.training_feature_snapshot_cache_status = dict(
                            session.training_feature_snapshot_cache_status or {}
                        )
                        self.temporal_replay_stats = dict(
                            session.temporal_replay_stats or {}
                        )
                        self.training_process_status = dict(
                            session.training_process_status or {}
                        )
                    with self.agent_jobs_lock:
                        self.agent_jobs.discard(agent_id)
                        self.training_sessions.pop(agent_id, None)
                        remaining = len(self.agent_jobs)
                    if remaining == 0:
                        HEAVY_JOBS.release("agent_pool")
                    with self.lock:
                        if remaining:
                            self.phase = "training"
                            self.message = f"Training {remaining} agent(s)"
                        else:
                            self.progress = final_progress
                            self.phase = "ready"
                            self.phase_started_at = now_ts()
                            self.message = (
                                f"Training finished: {agent.get('name') or agent_id}"
                                if completed else
                                f"Training stopped before completion: {agent.get('name') or agent_id}"
                            )
                            self.phase_detail = (
                                f"Agent training finished in state {final_state}"
                                if completed else
                                f"Agent training stopped at {final_progress:.0%} in state {final_state}"
                                + (f": {failure_text}" if failure_text else "")
                            )
                            self.eta_source = "complete" if completed else "incomplete"
                            self.training_job_agent_id = None
                            self.training_job_name = None
                            self.training_job_started_at = None
                            self.training_overall_eta_seconds = None

        threading.Thread(
            target=worker,
            name=f"adaptive-ai-index-{agent_id}",
            daemon=True,
        ).start()
        return True

    def _eligible_rebuild_context(self):
        with self.engine.lock:
            current = dict(self.engine.state_map)
            registry = dict(self.engine.entity_registry)
        excluded_control, control_meta = controllable_context_exclusions(current, registry)
        excluded_electrical, _ = electrical_context_exclusions(current, registry)
        excluded = excluded_control | excluded_electrical
        out = []
        esphome = 0
        for eid, st in current.items():
            if not is_context_candidate_entity(eid, st, excluded):
                continue
            out.append(eid)
            if is_esphome_sensor_entity(eid, registry):
                esphome += 1
        out = sorted(set(out))
        with self.lock:
            self.context_candidate_count = len(out)
            self.esphome_candidate_count = esphome
            self.esphome_sensor_sibling_overrides = int(control_meta.get("esphome_sensor_sibling_overrides") or 0)
        return out

    def _eligible_presence_context(self):
        """Small high-resolution refresh set for fast behavioural driver discovery.

        Kept under the historical method name for compatibility. It includes classic
        occupancy plus non-diagnostic ESPHome radar/AI activity scores.
        """
        with self.engine.lock:
            current = dict(self.engine.state_map)
        eligible = set(self._eligible_rebuild_context())
        return sorted(
            eid for eid in eligible
            if entity_capability_tags(eid, current.get(eid) or {}) & {"occupancy", "activity"}
        )

    RECORDER_COVERAGE_META_KEY = "training_recorder_coverage_v1"
    RECORDER_COVERAGE_MAX_ROWS = 4096

    @classmethod
    def _decode_training_recorder_coverage(cls, raw):
        """Decode bounded persisted Recorder coverage; invalid data is only a cache miss."""
        if not raw:
            return {}
        try:
            payload = json.loads(raw) if isinstance(raw, str) else dict(raw)
        except Exception:
            return {}
        if str(payload.get("contract") or "") != cls.RECORDER_COVERAGE_META_KEY:
            return {}
        out = {}
        for row in list(payload.get("rows") or ())[: cls.RECORDER_COVERAGE_MAX_ROWS]:
            try:
                source = str(row["source"])
                entity_id = str(row["entity_id"])
                start = float(row["start_ts"])
                end = float(row["end_ts"])
            except (KeyError, TypeError, ValueError):
                continue
            if not source or not entity_id or not math.isfinite(start) or not math.isfinite(end):
                continue
            if end <= start:
                continue
            out[(source, entity_id)] = (start, end)
        return out

    def _load_training_recorder_coverage(self):
        try:
            return self._decode_training_recorder_coverage(
                STORE.meta_get(self.RECORDER_COVERAGE_META_KEY)
            )
        except Exception:
            return {}

    def _persist_training_recorder_coverage(self):
        """Persist only the performance watermark; archive rows remain authoritative."""
        rows = []
        for (source, entity_id), bounds in (
            getattr(self, "training_recorder_coverage", {}) or {}
        ).items():
            try:
                start, end = float(bounds[0]), float(bounds[1])
            except (TypeError, ValueError, IndexError):
                continue
            if end <= start:
                continue
            rows.append({
                "source": str(source),
                "entity_id": str(entity_id),
                "start_ts": start,
                "end_ts": end,
            })
        # This is a cache, never semantic state. Keep the most recently extended ranges
        # if a pathological installation exceeds the bounded metadata budget.
        rows.sort(key=lambda row: (float(row["end_ts"]), row["source"], row["entity_id"]), reverse=True)
        rows = rows[: self.RECORDER_COVERAGE_MAX_ROWS]
        try:
            STORE.meta_set(
                self.RECORDER_COVERAGE_META_KEY,
                json.dumps(
                    {"contract": self.RECORDER_COVERAGE_META_KEY, "rows": rows},
                    separators=(",", ":"),
                    sort_keys=True,
                ),
            )
        except Exception as exc:
            if is_sqlite_corruption(exc):
                raise TrainingImportWriteCorruption(
                    "SQLite corruption while saving Recorder coverage"
                ) from exc
            # Coverage persistence may only affect performance. Never fail explicit Train
            # after Recorder data has already been imported successfully.
            return False
        return True

    def _training_recorder_import(self, entity_ids, start_ts, end_ts, *, batch_size,
                                  minimal, no_attributes, source, label, max_hours,
                                  progress_lo=None, progress_hi=None):
        """Reuse successful Recorder coverage inside one process and fetch only deltas.

        The local entity_history archive is shared by Live and Candidate generations.
        Re-downloading the same seven-day Recorder interval on every Rebuild adds wall
        clock time without adding training evidence. Successful coverage is persisted as
        a performance watermark so restart fetches only a short overlap + new tail. The
        local archive remains authoritative, and any skipped Recorder slice prevents the
        attempted range from being cached.
        """
        ids = sorted(set(str(eid) for eid in (entity_ids or ()) if eid))
        if not ids or float(end_ts) <= float(start_ts):
            return 0
        overlap = max(
            60.0,
            float(OPTIONS.get("training_recorder_refresh_overlap_minutes", 30) or 30) * 60.0,
        )
        full_ids, head, tail = [], [], []
        for eid in ids:
            item = self.training_recorder_coverage.get((str(source), eid))
            if (not item or float(item[1]) < float(start_ts)
                    or float(item[0]) > float(end_ts)):
                full_ids.append(eid)
                self.training_recorder_coverage_misses += 1
                continue
            covered_end = float(item[1])
            if float(item[0]) <= float(start_ts) + 1.0 and covered_end >= float(end_ts) - 1.0:
                self.training_recorder_coverage_hits += 1
                continue
            if float(item[0]) > float(start_ts) + 1.0:
                head.append((eid, min(float(end_ts), float(item[0]) + overlap)))
            if covered_end < float(end_ts) - 1.0:
                tail.append((eid, max(float(start_ts), covered_end - overlap)))
            self.training_recorder_coverage_hits += 1

        plans = []
        if full_ids:
            plans.append((full_ids, float(start_ts), float(end_ts), "full"))
        if head:
            plans.append(([eid for eid, _ in head], float(start_ts), max(ts for _, ts in head), "older delta"))
        if tail:
            tail_ids = [eid for eid, _ in tail]
            tail_start = min(ts for _, ts in tail)
            plans.append((tail_ids, tail_start, float(end_ts), "delta"))
        if not plans:
            return 0

        inserted = 0
        coverage_changed = False
        def committed_chunk(batch, chunk_start, chunk_end):
            # Windows arrive newest first. Save their contiguous suffix after each
            # complete response, so cancellation/restart reuses already durable work.
            for eid in batch:
                key = (str(source), eid)
                previous = self.training_recorder_coverage.get(key)
                if previous and float(previous[0]) <= chunk_end and float(previous[1]) >= chunk_start:
                    self.training_recorder_coverage[key] = (
                        min(float(previous[0]), chunk_start), max(float(previous[1]), chunk_end))
                else:
                    self.training_recorder_coverage[key] = (chunk_start, chunk_end)
            from recorder_metrics import timed
            with timed('coverage_persistence_seconds'):
                self._persist_training_recorder_coverage()
        plan_weights = [
            max(1, math.ceil((end - start) / (max(1, int(max_hours)) * 3600)))
            * max(1, math.ceil(len(plan_ids) / batch_size))
            for plan_ids, start, end, _ in plans
        ]
        weight_done = 0
        for (plan_ids, plan_start, plan_end, plan_kind), weight in zip(plans, plan_weights):
            lo = self.progress if progress_lo is None else (
                progress_lo + (progress_hi - progress_lo) * weight_done / sum(plan_weights)
            )
            hi = self.progress if progress_hi is None else (
                progress_lo + (progress_hi - progress_lo) * (weight_done + weight) / sum(plan_weights)
            )
            skipped_before = int(getattr(self, "recorder_skipped_slices", 0) or 0)
            previous_bounds = {eid: self.training_recorder_coverage.get((str(source), eid))
                               for eid in plan_ids}
            from recorder_metrics import scope
            if not hasattr(self,'training_job_timings'):
                self.training_job_timings={}
            metrics=self.training_job_timings.setdefault('recorder_costs',{})
            with scope(metrics):
                imported = self._timed_recorder_section(
                    plan_ids, plan_start, plan_end,
                batch_size=batch_size, minimal=minimal, no_attributes=no_attributes,
                source=source, progress_lo=lo, progress_hi=hi,
                label=f"{label} · {plan_kind}", max_hours=max_hours, parallel_requests=1,
                inter_chunk_pause_ms=int(OPTIONS.get("agent_training_pause_ms", 0)),
                    on_successful_chunk=committed_chunk,
                )
            inserted += imported
            weight_done += weight
            skipped_after = int(getattr(self, "recorder_skipped_slices", 0) or 0)
            if (skipped_after == skipped_before and not self.stop_event.is_set()
                    and not (self.job_cancel_event and self.job_cancel_event.is_set())):
                for eid in plan_ids:
                    key = (str(source), eid)
                    previous = previous_bounds[eid]
                    if (previous and float(previous[1]) >= plan_start
                            and float(previous[0]) <= plan_end):
                        self.training_recorder_coverage[key] = (
                            min(float(previous[0]), plan_start),
                            max(float(previous[1]), plan_end),
                        )
                    else:
                        self.training_recorder_coverage[key] = (plan_start, plan_end)
                    coverage_changed = True
        if coverage_changed:
            self._persist_training_recorder_coverage()
        return inserted

    def _timed_recorder_section(self, *args, **kwargs):
        from recorder_metrics import timed
        with timed('section_wall_seconds'):
            return self._import_section(*args, **kwargs)

    def _refresh_agent_history(self, agent, start_ts, end_ts, rebuild=False, replay_start=None):
        """Explicit jobs backfill only what they need from Recorder.

        Resume is cheap: target + already selected feature entities from the saved cursor.
        Rebuild is intentionally broader so a newly added sensor can enter feature selection.
        Concurrent CPU replay is allowed, but Recorder backfill remains serialized so two
        training slots never hammer Home Assistant history endpoints at the same time.
        """
        recorder_lock = getattr(self, "training_recorder_lock", None)
        if recorder_lock is not None and not getattr(self, "_training_recorder_lock_held", False):
            with recorder_lock:
                self._training_recorder_lock_held = True
                try:
                    return self._refresh_agent_history(
                        agent, start_ts, end_ts, rebuild=rebuild, replay_start=replay_start
                    )
                finally:
                    self._training_recorder_lock_held = False
        if end_ts <= start_ts:
            return
        target = agent["target_entity"]
        seed = self.training_schema_seed(agent["id"], agent) if rebuild else None
        if rebuild and seed:
            # The schema has already survived the previous pass in RAM. Recorder refresh
            # only the selected entities instead of downloading every eligible HA sensor.
            context_ids = [
                eid for eid in ((seed.get("schema") or {}).get("entities") or [])
                if eid != target
            ]
        elif rebuild:
            context_ids = [eid for eid in self._eligible_rebuild_context() if eid != target]
        else:
            model = STORE.get_model(agent["id"]) or self.training_schema_seed(agent["id"], agent) or {}
            context_ids = [eid for eid in ((model.get("schema") or {}).get("entities") or []) if eid != target]
        with self.engine.lock:
            live_states = dict(self.engine.state_map)
            live_registry = dict(self.engine.entity_registry)
        if rebuild and seed and is_fast_reactive_agent(agent) and "*" in set(agent.get("input_entities") or ["*"]):
            from training_context_selection import candidates
            context_ids = candidates(agent, seed.get("selection_meta") or {},
                                     live_states, live_registry, context_ids)
        if replay_start is not None and not OPTIONS.get("training_process_isolation", True):
            inputs = set(agent.get("input_entities") or ())
            self._require_agent_history({target, *context_ids, *inputs}, replay_start, end_ts)
        fast_ids = [eid for eid in context_ids if entity_capability_tags(eid, live_states.get(eid) or {}) & {"occupancy", "activity"}]
        fast_set = set(fast_ids)
        regular_ids = [eid for eid in context_ids if eid not in fast_set]
        weights = [
            max(1, math.ceil((end_ts - start_ts) / (hours * 3600)))
            * math.ceil(len(ids) / batch)
            for ids, batch, hours in (([target], 1, 6), (fast_ids, 30, 6), (regular_ids, 50, 12))
        ]
        start_progress = clamp(float(getattr(self, "training_job_start_progress", 0) or 0), 0, 1)
        preparation_end = 0.10 + 0.90 * start_progress
        ranges = []
        done = 0
        for weight in weights:
            ranges.append((
                start_progress + (preparation_end - start_progress) * done / sum(weights),
                start_progress + (preparation_end - start_progress) * (done + weight) / sum(weights),
            ))
            done += weight
        try:
            self._training_recorder_failures = 0
            self._training_recorder_import(
                [target], start_ts, end_ts,
                batch_size=1, minimal=False, no_attributes=False,
                source="ha_history_full",
                label=f"Agent {agent['id']} · target history", max_hours=6,
                progress_lo=ranges[0][0], progress_hi=ranges[0][1],
            )
            if context_ids:
                if fast_ids:
                    self._training_recorder_import(
                        fast_ids, start_ts, end_ts,
                        batch_size=30, minimal=True, no_attributes=True,
                        source="ha_history_fast_context",
                        label=f"Agent {agent['id']} · high-resolution behavioural context",
                        max_hours=6,
                        progress_lo=ranges[1][0], progress_hi=ranges[1][1],
                    )
                if regular_ids:
                    self._training_recorder_import(
                        regular_ids, start_ts, end_ts,
                        batch_size=50, minimal=True, no_attributes=True,
                        source="ha_history_minimal",
                        label=f"Agent {agent['id']} · context history", max_hours=12,
                        progress_lo=ranges[2][0], progress_hi=ranges[2][1],
                    )
            self.refresh_archive_cache()
        except (StoragePressure, TrainingRecorderUnavailable, TrainingImportWriteCorruption,
                InterruptedError, OSError):
            raise
        except Exception as exc:
            # A failed Recorder request can leave a usable local archive. A
            # corrupt local database cannot be treated as partial Recorder coverage.
            if is_sqlite_corruption(exc):
                raise
            # A Recorder backfill failure must not destroy resumability. Train from the
            # locally available archive and leave a diagnostic event.
            STORE.event(agent["id"], "warning", "agent_history_refresh_partial", str(exc), None)

    def _run_agent_indexing(self, agent_id, rebuild=False, rebuild_reason=None):
        self.training_generation_rebuild = bool(rebuild)
        agent = STORE.get_agent_config(agent_id)
        if not agent:
            return
        if OPTIONS.get('training_process_isolation',True):
            from training_process import resume_deferred_training
            if resume_deferred_training(self,agent_id):
                return
        archive_start, archive_end = self._training_bounds()
        persisted_start = agent.get("training_window_start_ts")
        # Upgrade-safe clamp: an interrupted 10+ day job resumes inside the new rolling
        # window instead of dragging the obsolete older portion forward forever.
        start_ts = archive_start if rebuild or persisted_start is None else max(archive_start, float(persisted_start))
        cursor = start_ts if rebuild or agent.get("training_cursor_ts") is None else max(start_ts, float(agent["training_cursor_ts"]))
        # Explicit Resume/Rebuild reaches current Recorder time, not merely the previous
        # local archive maximum. Resume backfills only selected features; Rebuild scans
        # the broader eligible sensor pool so newly added sensors can be discovered.
        target_end = max(now_ts(), archive_end, float(agent.get("training_window_end_ts") or archive_end))
        start_ts = max(start_ts, target_end - min(7., max(1., float(OPTIONS.get("agent_training_history_days", 7) or 7))) * 86400.)
        cursor = max(start_ts, cursor)
        refresh_start = start_ts if rebuild else max(start_ts, cursor - max(60.0, float(OPTIONS.get("agent_training_overlap_hours", 12)) * 3600.0))
        recorder_wall_started = time.perf_counter()
        self.training_job_timings = {
            "contract": "single_agent_training_job_timing_v1",
            "rebuild": bool(rebuild),
            "history_window_hours": round(max(0.0, target_end - refresh_start) / 3600.0, 3),
        }
        self.training_replay_progress_mapped = False
        self.set_status(
            "training", progress=float(getattr(self, "training_job_start_progress", 0) or 0),
            message=f"Training {agent['name']}: preparing Recorder history",
            work_done=0, work_total=0, stage_eta_seconds=0,
            eta_source="measuring Recorder import", phase_detail="Preparing Recorder history for the selected agent",
        )
        try:
            from training_snapshot import protect_training_inputs
            # Retention must not race the explicit Recorder import either.
            with protect_training_inputs(STORE):
                self._refresh_agent_history(
                    agent, refresh_start, target_end, rebuild=rebuild, replay_start=start_ts
                )
        except TrainingImportWriteCorruption as exc:
            # The read path can still work when the import touches a damaged index
            # or other page only needed by writes. Keep a working model on Rebuild.
            print(f"[history] {exc}", flush=True)
            if not OPTIONS.get("training_process_isolation", True) and rebuild and STORE.get_model(agent_id) is not None:
                raise TrainingImportWriteCorruption(
                    f"{exc}; use Resume to keep the existing model"
                ) from exc
            target = agent["target_entity"]
            # The isolated generation validates and salvages target rows before any
            # reset. A direct read here would hit the same damaged table again.
            if not OPTIONS.get('training_process_isolation', True):
                with closing(STORE.archive_iter(start_ts, target_end, [target], chunk_size=100)) as rows:
                    if next(rows,None) is None or next(rows,None) is None:
                        raise TrainingImportWriteCorruption(f'{exc}; insufficient readable local target history') from exc
            self.training_job_timings["recorder_import_fallback"] = "local_archive"
            STORE.event(
                agent_id, "warning", "agent_training_local_archive",
                f"{exc}; replay will use the committed local archive",
                {"trace": traceback.format_exc(limit=8)},
            )
        self.set_status(
            progress=0.10 + 0.90 * float(getattr(self, "training_job_start_progress", 0) or 0),
            message=f"Training {agent['name']}: history prepared; starting replay",
            work_done=0, work_total=0, phase_detail="Recorder preparation complete; chronological replay follows",
        )
        self.training_replay_progress_mapped = True
        self.training_replay_started_at = now_ts()
        self.training_overall_eta_seconds = None
        run_storage_write(STORE, lambda: require_storage_available(STORE),
            self.stop_event, getattr(self, 'job_cancel_event', None))
        if rebuild and not OPTIONS.get("training_process_isolation", True):
            with self.engine.executor.target_lock(agent['target_entity']):
                STORE.clear_learning(agent_id)
                self.engine.models.pop(agent_id, None)
                self.engine.runtime.pop(agent_id, None)
                self.training_reset_completed = True
        self.training_job_timings["recorder_refresh_seconds"] = round(
            time.perf_counter() - recorder_wall_started, 4
        )
        self.training_job_timings["recorder_coverage_hits"] = int(
            getattr(self, "training_recorder_coverage_hits", 0) or 0
        )
        self.training_job_timings["recorder_coverage_misses"] = int(
            getattr(self, "training_recorder_coverage_misses", 0) or 0
        )
        # Recorder refresh may extend the archive, but the requested pass still ends at
        # the captured current time for deterministic progress.
        if not OPTIONS.get("training_process_isolation", True):
            STORE.set_training_progress(agent_id, start_ts, cursor, target_end)
        STORE.event(agent_id, "info", "agent_rebuild_started" if rebuild else "agent_resume_started",
                    "Historical rebuild started (up to 7 days)" if rebuild else
                    "Training resumed from saved historical cursor",
                    {"start_ts": start_ts, "cursor_ts": cursor, "end_ts": target_end,
                     "rebuild_reason": rebuild_reason if rebuild else None})

        if cursor >= target_end - 0.5:
            # Nothing new to index. A completed persisted model returns to Shadow even
            # when it is not Control-qualified; PAUSED training_state still blocks Control.
            score = float(agent.get("benchmark_score") or 0.0)
            threshold = float(OPTIONS.get("candidate_benchmark_threshold", 0.78))
            state = "qualified" if score > threshold else "paused"
            STORE.set_training_state(
                agent_id, state, score=agent.get("benchmark_score"),
                samples=agent.get("benchmark_samples") or 0, source=agent.get("benchmark_source"),
                detail=agent.get("benchmark_detail") or {}, shadow_after_completion=True,
            )
            STORE.set_training_progress(agent_id, start_ts, target_end, target_end)
            self.engine.wake_event.set()
            return

        chunk_s = max(6.0, float(OPTIONS.get("agent_training_chunk_hours", 48))) * 3600.0
        overlap_s = max(0.0, min(chunk_s * 0.5, float(OPTIONS.get("agent_training_overlap_hours", 12)) * 3600.0))
        stateful_continuation = bool(
            OPTIONS.get("agent_training_stateful_continuation", True)
        )
        replay_summary = {
            "contract": "stateful_chunk_continuation_v1",
            "enabled": stateful_continuation,
            "chunks": 0,
            "logical_hours": 0.0,
            "unique_hours_scanned": 0.0,
            "overlap_hours_avoided": 0.0,
            "continuation_seed_target_rows": 0,
            "continuation_seed_agents": 0,
        }
        self.training_stateful_replay_status = dict(replay_summary)
        chunks = []
        planned_cursor = float(cursor)
        while planned_cursor < target_end - 0.5:
            boundary_ts = float(planned_cursor)
            chunk_end = min(target_end, planned_cursor + chunk_s)
            chunk_start = (
                max(start_ts, planned_cursor - overlap_s)
                if planned_cursor > start_ts else start_ts
            )
            continuation_from_ts = (
                boundary_ts
                if stateful_continuation and boundary_ts > chunk_start + 0.5
                else None
            )
            final = chunk_end >= target_end - 0.5
            scan_start = (
                float(continuation_from_ts)
                if continuation_from_ts is not None else float(chunk_start)
            )
            progress = (chunk_end - start_ts) / max(1.0, target_end - start_ts)
            chunks.append({
                "start_ts": float(chunk_start),
                "end_ts": float(chunk_end),
                "sequence_start_ts": float(start_ts),
                "sequence_target_end_ts": float(target_end),
                "checkpoint_cursor_ts": float(chunk_end),
                "checkpoint_meta": {
                    "message": f"Historical indexing checkpoint {progress:.0%}",
                    "cursor_ts": float(chunk_end),
                    "end_ts": float(target_end),
                    "final": bool(final),
                    "stateful_continuation": continuation_from_ts is not None,
                    "logical_chunk_start_ts": float(chunk_start),
                    "scan_start_ts": float(scan_start),
                    "overlap_hours_avoided": max(
                        0.0, float(scan_start) - float(chunk_start)
                    ) / 3600.0,
                },
                "train_kwargs": {
                    "qualify": bool(final),
                    "agent_ids": {agent_id},
                    "include_candidates": True,
                    "benchmark": True,
                    "accumulate_benchmark": True,
                    "progress_lo": (
                        (planned_cursor - start_ts) / max(1, target_end - start_ts)
                    ),
                    "progress_hi": (
                        (chunk_end - start_ts) / max(1, target_end - start_ts)
                    ),
                    "progress_label": f"Training {agent['name']}",
                    "continuation_from_ts": continuation_from_ts,
                    # Keep the established source/semantic contract explicit:
                    # include_long_memory=(boundary_ts <= start_ts + 0.5)
                    # long_memory_recent_start_ts=start_ts
                    # long_memory_reference_end_ts=target_end
                    "include_long_memory": bool(boundary_ts <= start_ts + 0.5),
                    "long_memory_recent_start_ts": float(start_ts),
                    "long_memory_reference_end_ts": float(target_end),
                },
            })
            replay_summary["chunks"] += 1
            replay_summary["logical_hours"] += max(
                0.0, float(chunk_end) - float(chunk_start)
            ) / 3600.0
            replay_summary["unique_hours_scanned"] += max(
                0.0, float(chunk_end) - float(scan_start)
            ) / 3600.0
            replay_summary["overlap_hours_avoided"] += max(
                0.0, float(scan_start) - float(chunk_start)
            ) / 3600.0
            planned_cursor = float(chunk_end)

        persistent = bool(
            getattr(self, "_persistent_worker_capable", False)
            and not getattr(self, "worker_mode", False)
            and OPTIONS.get("training_process_isolation", True)
            and (OPTIONS.get("training_persistent_worker_enabled", True) or rebuild)
        )
        if persistent:
            # Ridge remains checkpointed every 6 h for crash recovery and exact
            # continuation. The optional neural Shadow challenger keeps a bounded sample
            # reservoir in this same child process and is finalized only once, after the
            # complete selected-agent pass.
            for index, chunk in enumerate(chunks):
                chunk["train_kwargs"]["finalize_neural"] = (
                    index == len(chunks) - 1
                )
                chunk["checkpoint_meta"]["neural_finalization"] = (
                    "final" if index == len(chunks) - 1 else "deferred"
                )
        if persistent and not self.stop_event.is_set():
            from training_process import run_isolated_training_sequence
            run_isolated_training_sequence(self, chunks)
            # The child persists each logical checkpoint before continuing. Aggregate
            # continuation counters from the per-chunk reports returned by the worker.
            reports = list(
                (self.training_process_status or {}).get(
                    "sequence_chunk_reports", ()
                ) or ()
            )
            replay_summary["continuation_seed_target_rows"] = sum(
                int(((row.get("temporal_replay") or {}).get("continuation") or {}).get(
                    "seed_target_rows_scanned"
                ) or 0)
                for row in reports
            )
            replay_summary["continuation_seed_agents"] = sum(
                int(((row.get("temporal_replay") or {}).get("continuation") or {}).get(
                    "seed_agents"
                ) or 0)
                for row in reports
            )
            replay_summary["persistent_worker"] = True
            replay_summary["worker_processes"] = 1
            cursor = float(target_end)
            self.training_stateful_replay_status = dict(replay_summary)
        else:
            # Compatibility/fallback path retains the original one-process-per-chunk
            # behavior and exact checkpoint semantics.
            replay_summary["persistent_worker"] = False
            replay_summary["worker_processes"] = 0
            for chunk in chunks:
                if self.stop_event.is_set():
                    break
                kwargs = dict(chunk["train_kwargs"])
                self._run_training_chunk(
                    float(chunk["start_ts"]), float(chunk["end_ts"]), **kwargs
                )
                continuation_stats = dict(
                    (self.temporal_replay_stats or {}).get("continuation") or {}
                )
                replay_summary["continuation_seed_target_rows"] += int(
                    continuation_stats.get("seed_target_rows_scanned") or 0
                )
                replay_summary["continuation_seed_agents"] += int(
                    continuation_stats.get("seed_agents") or 0
                )
                replay_summary["worker_processes"] += int(
                    bool(OPTIONS.get("training_process_isolation", True))
                )
                cursor = float(chunk["checkpoint_cursor_ts"])
                STORE.set_training_progress(agent_id, start_ts, cursor, target_end)
                meta = dict(chunk.get("checkpoint_meta") or {})
                message = str(meta.pop(
                    "message", "Historical indexing checkpoint"
                ))
                STORE.event(
                    agent_id, "info", "agent_index_checkpoint", message, meta
                )
                self.training_stateful_replay_status = dict(replay_summary)
                if cursor < target_end - 0.5:
                    pause_ms = max(
                        0.0,
                        float(OPTIONS.get("agent_training_pause_ms", 0) or 0),
                    )
                    if pause_ms:
                        self.stop_event.wait(pause_ms / 1000.0)

    def _run_training_chunk(self, start_ts, end_ts, **kwargs):
        """Run one CPU-heavy replay chunk, isolated from realtime when supported."""
        if self.worker_mode or not bool(OPTIONS.get("training_process_isolation", True)):
            return self.train_from_archive(start_ts, end_ts, **kwargs)
        from training_process import run_isolated_training_chunk
        return run_isolated_training_chunk(
            self, start_ts, end_ts, **kwargs
        )

    def request_agent_rebuild(self, agent_id, rebuild_reason="explicit_manual_rebuild"):
        return self._start_agent_job(
            agent_id, rebuild=True, rebuild_reason=rebuild_reason
        )

    def request_agent_resume(self, agent_id):
        agent = STORE.get_agent_config(agent_id)
        if not agent or agent.get("training_state") not in ("paused", "training", "waiting", "qualified"):
            return False
        return self._start_agent_job(agent_id, rebuild=False)

    def resume_incomplete_jobs(self):
        # Legacy entry point intentionally inert: restart never launches heavy jobs.
        return 0

    def start_cycle(self):
        with self.lock:
            self.cycle_started_at = now_ts()
            self.phase_started_at = self.cycle_started_at
            self.eta_seconds = None
            self.stage_eta_seconds = None
            self.progress_rate_per_min = None
            self._progress_samples = []
            self.chunk_done = 0
            self.chunk_total = 0
            self.discovery_classified = False

    def refresh_archive_cache(self):
        # Per-agent training sessions never expose global archive totals. Avoid making
        # each concurrent session run the expensive whole-table archive_stats() query.
        if getattr(self, "session_mode", False):
            return
        # Called by the history thread only, never synchronously from the UI.
        try:
            stats = STORE.archive_stats()
        except Exception:
            return
        with self.lock:
            self.archive_cache = stats

    def set_status(self, phase=None, progress=None, message=None, chunk_done=None, chunk_total=None,
                   stage_eta_seconds=None, work_done=None, work_total=None, work_unit=None,
                   eta_source=None, phase_detail=None):
        now = now_ts()
        with self.lock:
            if phase is not None and phase != self.phase:
                self.phase = phase
                self.phase_started_at = now
                self.stage_eta_seconds = None
                self.eta_seconds = None
                self.progress_rate_per_min = None
                self._progress_samples = []
                self.chunk_done = 0
                self.chunk_total = 0
                self.work_done = 0
                self.work_total = 0
                self.work_unit = None
                self.eta_source = None
                self.phase_detail = None
            if progress is not None:
                p = clamp(float(progress), 0, 1)
                # UI-only stage weighting. Durable replay cursors and worker inputs
                # retain their original 0..1 history-window contract.
                if getattr(self, "training_replay_progress_mapped", False):
                    p = 0.10 + 0.90 * p
                self.progress = p
                if self.cycle_started_at is not None:
                    self._progress_samples.append((now, p))
                    cutoff = now - 600
                    self._progress_samples = [x for x in self._progress_samples if x[0] >= cutoff][-60:]
                    base = None
                    for sample in self._progress_samples:
                        if now - sample[0] >= 12 and p - sample[1] >= 0.005:
                            base = sample
                            break
                    if base is not None and getattr(self, "training_replay_progress_mapped", True):
                        dt = max(1.0, now - base[0])
                        dp = max(1e-6, p - base[1])
                        rate = dp / dt
                        eta = (1.0 - p) / rate if p < 0.999 else 0.0
                        eta = clamp(eta, 0.0, 24 * 3600.0)
                        self.eta_seconds = eta if self.eta_seconds is None else (0.72 * self.eta_seconds + 0.28 * eta)
                        self.progress_rate_per_min = rate * 60.0
                # Global ETA is based on real wall-clock throughput for the complete
                # selected-agent pass, not on a local chunk counter. It therefore
                # includes Recorder waits, Pi-safe throttling and every completed chunk.
                if self.training_job_agent_id is not None and self.training_job_started_at is not None:
                    start_p = clamp(float(self.training_job_start_progress or 0.0), 0.0, 0.999999)
                    replay_started = getattr(self, 'training_replay_started_at', None)
                    if replay_started is not None:
                        # Recorder's 10% UI allocation is not replay work. Extrapolate
                        # only actual replay progress, including worker startup/reset
                        # and later checkpoint/finalization work in its elapsed time.
                        start_p = 0.10 + 0.90 * start_p
                    effective = (p - start_p) / max(1e-9, 1.0 - start_p)
                    elapsed = max(0.0, now - float(
                        replay_started if replay_started is not None else self.training_job_started_at
                    ))
                    if (getattr(self, "training_replay_progress_mapped", True)
                            and effective >= 0.005 and elapsed >= 5.0):
                        raw_eta = elapsed * max(0.0, 1.0 - effective) / max(effective, 1e-9)
                        raw_eta = clamp(raw_eta, 0.0, 24 * 3600.0)
                        self.training_overall_eta_seconds = (
                            raw_eta if self.training_overall_eta_seconds is None
                            else 0.78 * self.training_overall_eta_seconds + 0.22 * raw_eta
                        )
            if message is not None:
                self.message = message
            if chunk_done is not None:
                self.chunk_done = int(chunk_done)
            if chunk_total is not None:
                self.chunk_total = int(chunk_total)
            if stage_eta_seconds is not None:
                self.stage_eta_seconds = max(0.0, float(stage_eta_seconds))
            if work_done is not None:
                self.work_done = max(0, int(work_done))
            if work_total is not None:
                self.work_total = max(0, int(work_total))
            if work_unit is not None:
                self.work_unit = str(work_unit)
            if eta_source is not None:
                self.eta_source = str(eta_source)
            if phase_detail is not None:
                self.phase_detail = str(phase_detail)

    def close_persistent_training_resources(self):
        connection = getattr(self, "_persistent_replay_sqlite_connection", None)
        self._persistent_replay_sqlite_connection = None
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass
        self._persistent_replay_query_cache = None
        self._persistent_home_context_cache = None
        self._persistent_ram_replay_index = None
        self._persistent_transition_edge_index = None
        self._persistent_home_statistics = None
        self._persistent_feature_snapshot_cache = None
        self._persistent_experience_ids = {}
        self._persistent_replay_provenance_state = None
        self._persistent_continuation_seed_state = None
        self._persistent_neural_sample_state = {}

    def _training_home_statistics(self, connection, start, end, persistent_cache, ram_index=None):
        from causal_home_statistics import CausalHomeStatistics
        cached = getattr(self, '_persistent_home_statistics', None) if persistent_cache else None
        shared_archive = getattr(self.engine, "shared_training_archive", None)
        reader = None
        resources = getattr(self, "_training_chunk_resources", None)
        if shared_archive is not None and resources is not None:
            from archive_reads import open_archive_reader
            try:
                reader = resources.enter_context(closing(open_archive_reader(shared_archive[0])))
            except sqlite3.DatabaseError as exc:
                if not is_sqlite_corruption(exc):
                    raise
                shared_archive = None
        if cached is not None and cached.ram_index is not None and cached.ram_index is not ram_index:
            cached = None
        if cached is not None:
            cached.shared_reader = reader
        started = time.perf_counter()
        reused = bool(cached is not None and cached.reusable_for(
            connection, self.engine.context, start, end, shared_archive=shared_archive))
        self.training_phase_timings['causal_home_statistics_validation_seconds'] = round(
            time.perf_counter() - started, 6)
        started = time.perf_counter()
        if reused:
            cached.begin_chunk()
        else:
            cached = CausalHomeStatistics(connection, self.engine.context, start, end,
                                          shared_archive=shared_archive, shared_reader=reader, ram_index=ram_index)
        if resources is not None:
            resources.callback(setattr, cached, "shared_reader", None)
        if persistent_cache:
            self._persistent_home_statistics = cached
        self.training_phase_timings['causal_home_statistics_reused'] = reused
        self.training_phase_timings['causal_home_statistics_build_seconds'] = round(
            time.perf_counter() - started, 6)
        return cached

    def _persistent_neural_train_buffer(self, agent_id, identity, maxlen):
        """Return one bounded session buffer, resetting it on schema/mask changes."""
        aid = str(agent_id)
        identity = tuple(identity or ())
        maxlen = max(1, int(maxlen))
        state = getattr(self, "_persistent_neural_sample_state", None)
        if not isinstance(state, dict):
            state = {}
            self._persistent_neural_sample_state = state
        item = state.get(aid)
        if (
            not isinstance(item, dict)
            or tuple(item.get("identity") or ()) != identity
            or getattr(item.get("train"), "maxlen", None) != maxlen
        ):
            item = {"identity": identity, "train": deque(maxlen=maxlen)}
            state[aid] = item
        return item["train"]

    @staticmethod
    def _continuation_scope(agents):
        return tuple(sorted(
            (
                str(agent["id"]),
                str(agent["target_entity"]),
                str(agent["target_property"]),
                float(agent["deadband"]),
            )
            for agent in (agents or ())
        ))

    def _persistent_continuation_seed_rows_for(
        self, agents, target_map, start_ts, boundary_ts
    ):
        """Return a pre-reduced seed only for an exactly covered monotonic window."""
        state = getattr(self, "_persistent_continuation_seed_state", None)
        if not isinstance(state, dict):
            return None
        scope = self._continuation_scope(agents)
        if tuple(state.get("scope") or ()) != scope:
            return None
        start_ts = float(start_ts)
        boundary_ts = float(boundary_ts)
        if (
            abs(start_ts - float(state.get("start_ts", start_ts))) > 1e-9
            or abs(boundary_ts - float(state.get("end_ts", boundary_ts))) > 1e-9
        ):
            return None
        # 0.14.123: an exact scope/window match is insufficient when checkpointed
        # archive reads allow the parent process to commit late Recorder rows between
        # logical chunks. Compare the fingerprint of the rows that actually built the
        # cached seed with the current target-window fingerprint. Newer rows outside the
        # overlap do not invalidate the cache.
        cached_fingerprint = state.get("history_fingerprint")
        if cached_fingerprint is not None:
            current_fingerprint = frozen_archive_window_fingerprint(
                STORE, getattr(getattr(self, "engine", None), "shared_training_archive", None),
                target_map.keys(), start_ts, boundary_ts,
            )
            if tuple(cached_fingerprint) != tuple(current_fingerprint):
                return None
        seeds = {
            str(aid): (dict(item[0]), float(item[1]))
            for aid, item in dict(state.get("seeds") or {}).items()
        }
        return seeds, int(state.get("rows") or 0)

    def _remember_persistent_continuation_seed(
        self, agents, seeds, row_count, start_ts, end_ts,
        history_fingerprint=None,
    ):
        state = {
            "scope": self._continuation_scope(agents),
            "start_ts": float(start_ts),
            "end_ts": float(end_ts),
            "rows": int(row_count),
            "seeds": {
                str(aid): (dict(item[0]), float(item[1]))
                for aid, item in dict(seeds or {}).items()
            },
        }
        if history_fingerprint is not None:
            state["history_fingerprint"] = tuple(
                int(value) for value in history_fingerprint
            )
        self._persistent_continuation_seed_state = state

    def _persistent_experience_ids_for(self, agent_id, loader):
        """Reuse durable historical-experience ids across one worker sequence.

        The returned set contains only ids that are already durable. Per-chunk excluded
        own-command rows remain chunk-local so this cache preserves the old boundary
        semantics exactly.
        """
        cache = getattr(self, "_persistent_experience_ids", None)
        if cache is None:
            cache = {}
            self._persistent_experience_ids = cache
        aid = str(agent_id)
        ids = cache.get(aid)
        if ids is not None:
            return ids, True
        ids = set(loader(aid))
        cache[aid] = ids
        return ids, False

    def _persistent_replay_provenance_for(
        self, loader, start_ts, end_ts, entity_ids
    ):
        """Incrementally extend the target-provenance window for a monotonic sequence.

        Logical chunks overlap for crash/checkpoint equivalence. Query only the uncovered
        tail while keeping a contiguous in-memory map keyed by target history id. A
        backwards range or target-scope change falls back to a full exact reload.
        """
        scope = tuple(sorted(set(str(x) for x in (entity_ids or ()) if x)))
        start_ts = float(start_ts)
        end_ts = float(end_ts)
        state = getattr(self, "_persistent_replay_provenance_state", None)
        reload_full = bool(
            not isinstance(state, dict)
            or tuple(state.get("scope") or ()) != scope
            or start_ts < float(state.get("start_ts", start_ts)) - 1e-9
        )
        loaded = {}
        db_loads = 0
        reused = False
        if reload_full:
            loaded = dict(loader(start_ts, end_ts, scope) or {})
            db_loads = 1
            state = {
                "scope": scope,
                "start_ts": start_ts,
                "end_ts": end_ts,
                "rows": dict(loaded),
            }
            self._persistent_replay_provenance_state = state
        else:
            reused = True
            covered_end = float(state.get("end_ts", start_ts))
            if end_ts > covered_end + 1e-9:
                # Inclusive overlap at covered_end is intentional and idempotent; it
                # avoids floating-point timestamp gaps at chunk boundaries.
                loaded = dict(loader(covered_end, end_ts, scope) or {})
                db_loads = 1
                state["rows"].update(loaded)
                state["end_ts"] = end_ts
            self._persistent_replay_provenance_state = state
        rows = state["rows"]
        return rows, {
            "reused": bool(reused),
            "db_loads": int(db_loads),
            "loaded_rows": len(loaded),
            "cached_rows": len(rows),
            "coverage_start_ts": float(state["start_ts"]),
            "coverage_end_ts": float(state["end_ts"]),
        }

    def request_discovery_rescan(self, *, threshold_override=1, reason="manual"):
        """Run the bounded Recorder/discovery job outside the caller thread.

        Fresh installs and explicit Rescan share this path so they cannot diverge in
        classification semantics.  Ordinary restarts stay quiet: release_016_guard
        schedules this automatically only while the durable initial-discovery marker is
        absent.  The job remains serialized by the existing HEAVY_JOBS discovery slot
        and the TrainingQueue priority bridge.
        """
        with self.discovery_job_lock:
            if self.discovery_job_active:
                return False
            self.discovery_job_active = True
            self.discovery_job_started_at = now_ts()

        def worker():
            try:
                self.bootstrap_and_train(threshold_override=threshold_override)
            except Exception as exc:
                self.error = f"{type(exc).__name__}: {exc}"
                self.set_status("error", message=self.error)
                STORE.event(
                    None, "error", "manual_discovery_error", self.error,
                    {"trace": traceback.format_exc(limit=6)},
                )
            finally:
                with self.discovery_job_lock:
                    self.discovery_job_active = False

        threading.Thread(
            target=worker,
            name="adaptive-ai-discovery",
            daemon=True,
        ).start()
        return True

    def run(self):
        while not self.stop_event.is_set():
            try:
                if not self.engine.state_map:
                    self.stop_event.wait(2)
                    continue
                self.bootstrap_and_train()
                self.error = None
            except Exception as exc:
                self.error = f"{type(exc).__name__}: {exc}"
                self.set_status("error", message=self.error)
                STORE.event(None, "error", "history_manager_error", self.error, {"trace": traceback.format_exc(limit=6)})
            mins = max(5, int(OPTIONS["history_maintenance_minutes"]))
            self.stop_event.wait(mins * 60)

    def _archive_history_payload(self, data, source):
        rows = []
        buffered_bytes = 0
        explicit = bool(getattr(self, 'training_job_agent_id', None))
        profile = self.training_preparation_profile if explicit else {}
        batch_rows = int(profile.get('batch_rows', HISTORY_IMPORT_BATCH_ROWS))
        batch_bytes = int(profile.get('batch_bytes', 1024 * 1024))
        staged = batch_rows > HISTORY_IMPORT_BATCH_ROWS
        written = 0
        batches = 0
        max_batch_rows = 0
        scanned = 0
        source_rows = sum(len(group) for group in (data or []) if group)
        report = getattr(self, "_recorder_chunk_report", None)
        last_report_at = time.monotonic()
        numeric_min_interval = max(5.0, float(OPTIONS.get("history_context_import_interval_seconds", 60)))

        def check_cancelled():
            if self.stop_event.is_set() or (self.job_cancel_event and self.job_cancel_event.is_set()):
                raise InterruptedError("History import cancelled")

        def flush():
            nonlocal written, batches, max_batch_rows, last_report_at, buffered_bytes
            if not rows:
                return
            check_cancelled()
            count = len(rows)
            def waiting(status):
                self.set_status(
                    message='Recorder response retained in RAM; waiting for diagnostic cleanup',
                    phase_detail='Waiting for storage headroom; committed history is preserved',
                    eta_source='waiting for storage recovery', stage_eta_seconds=None,
                )
            write_batch = (lambda: STORE.archive_packed_batch(rows)) if staged else (lambda: STORE.archive_batch(rows))
            try:
                if explicit and profile.get('capacity_wait_seconds', 0) > 0:
                    written += run_storage_write(STORE, write_batch,
                        self.stop_event, self.job_cancel_event,
                        capacity_timeout=profile['capacity_wait_seconds'], on_wait=waiting,
                        busy_timeout=30.)
                elif explicit:
                    written += run_storage_write(STORE, write_batch,
                        self.stop_event, self.job_cancel_event, busy_timeout=30.)
                else:
                    written += run_storage_write(STORE, write_batch,
                        self.stop_event, self.job_cancel_event)
            except sqlite3.DatabaseError as exc:
                if explicit and is_sqlite_corruption(exc):
                    raise TrainingImportWriteCorruption(
                        "SQLite corruption while writing Recorder rows to entity_history"
                    ) from exc
                raise
            batches += 1
            max_batch_rows = max(max_batch_rows, count)
            rows.clear()
            buffered_bytes = 0
            if report and time.monotonic() - last_report_at >= 1.0:
                report(scanned / max(1, source_rows), scanned, source_rows, written)
                last_report_at = time.monotonic()
            # archive_batch has committed and released Store.lock. Never throttle
            # while holding the SQLite writer; other writers can use this pause.
            TRAINING_BUDGET.checkpoint("history_import_committed_batch", force=True)

        def append(row):
            nonlocal buffered_bytes
            # Bound encoded input as well as rows, including one large attribute map.
            if staged:
                row = STORE.pack_archive_row(row)
            size = _payload_bytes(row) + 16 if staged else 0  # mutation revision
            if rows and buffered_bytes + size > batch_bytes:
                flush()
            rows.append(row)
            buffered_bytes += size
            if len(rows) >= batch_rows or buffered_bytes >= batch_bytes:
                flush()

        use_updated_at = source == "ha_history_full" and HEAVY_JOBS.owner == "discovery"

        def import_groups():
            nonlocal scanned
            for group in data or []:
                check_cancelled()
                if not group:
                    continue
                group_entity = group[0].get("entity_id")
                last_kept_ts = None
                last_item = None
                for item in group:
                    scanned += 1
                    check_cancelled()
                    TRAINING_BUDGET.checkpoint("history_import_parse_row")
                    eid = item.get("entity_id") or group_entity
                    timestamp = item.get("last_updated") if use_updated_at else None
                    ts = parse_ts(timestamp or item.get("last_changed") or item.get("last_updated"))
                    if not eid or not ts:
                        continue
                    keep = True
                    # Preserve existing numeric sampling and every categorical row.
                    if source == "ha_history_minimal":
                        raw_state = item.get("state")
                        try:
                            float(raw_state)
                            is_numeric = True
                        except (TypeError, ValueError):
                            is_numeric = False
                        if is_numeric and last_kept_ts is not None and ts - last_kept_ts < numeric_min_interval:
                            keep = False
                    if keep:
                        append((eid, ts, item.get("state"), item.get("attributes") or {},
                                (item.get("context") or {}).get("user_id"), source))
                        last_kept_ts = ts
                    last_item = (eid, ts, item)
                # Retain the final numeric state even across a commit boundary.
                if source == "ha_history_minimal" and last_item:
                    eid, ts, item = last_item
                    if last_kept_ts != ts:
                        append((eid, ts, item.get("state"), item.get("attributes") or {},
                                (item.get("context") or {}).get("user_id"), source))
            flush()

        trace = RUNTIME_DEBUG.begin("history_archive_import", source=source,
                                    batch_rows=batch_rows)
        status = "ok"
        error_type = None
        try:
            # Reuse connection setup across these short, independent transactions.
            # This session owns no writer lock or transaction between flushes.
            with STORE.connection_session():
                import_groups()
            return written
        except BaseException as exc:
            status = "error"
            error_type = type(exc).__name__
            raise
        finally:
            RUNTIME_DEBUG.end(trace, status=status, rows=written, batches=batches,
                              max_batch_rows=max_batch_rows, error_type=error_type)


    # Successful Recorder coverage is an optimization, not the discovery completion
    # marker. It is written *after* the archive rows, per entity and exact interval.
    # A crash may duplicate a fetch, but can never certify an uncommitted fragment.
    DISCOVERY_COVERAGE_META_KEY = "discovery_recorder_coverage_v1"
    DISCOVERY_COVERAGE_MAX_ROWS = 4096
    DISCOVERY_RESULT_KEY = "discovery_recorder_result_v1"
    DISCOVERY_GAPS_KEY = "discovery_recorder_gaps_v1"

    @staticmethod
    def _read_discovery_metadata(key, default):
        raw = STORE.meta_get(key)
        try:
            data = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            data = None
        if isinstance(data, type(default)):
            return data
        if raw is None or isinstance(default, dict):
            return default
        raise DiscoveryRecorderIncomplete("Recorder gap metadata cannot be read safely")

    def _save_discovery_gaps(self, gaps):
        STORE.meta_set(self.DISCOVERY_GAPS_KEY, json.dumps(gaps, separators=(",", ":")))

    def _save_discovery_result(self, status, **details):
        result = {"status": status, **details}
        STORE.meta_set(self.DISCOVERY_RESULT_KEY, json.dumps(result, separators=(",", ":")))
        self.discovery_recorder_report = result

    def _discovery_control_reads(self, entity, lo, hi, source, minimal, no_attributes):
        cycle = self._discovery_recorder_cycle
        alternatives = [eid for eid in cycle["targets"] if eid != entity]
        if len(alternatives) > 2:
            alternatives = [alternatives[0], alternatives[-1]]
        # Check another entity in the failing window and the same entity in a
        # disjoint window. Neither control contributes rows or coverage.
        other_window = min(cycle["end"], lo)
        if cycle["end"] - hi >= 1800:
            other_window = cycle["end"]
        controls = [(eid, lo, min(hi, lo + 1800)) for eid in alternatives] + [
            (entity, other_window - 1800, other_window)
        ]
        results = []
        for eid, start, end in controls:
            if self.stop_event.is_set() or (self.job_cancel_event and self.job_cancel_event.is_set()):
                raise InterruptedError("Discovery cancelled before Recorder control read")
            try:
                data = HA.history(
                    [eid], datetime.fromtimestamp(start, timezone.utc).isoformat(),
                    datetime.fromtimestamp(end, timezone.utc).isoformat(),
                    minimal=minimal, no_attributes=no_attributes,
                    significant=(source != "ha_history_full"), timeout=20, skip_initial_state=True,
                )
                status = 200 if isinstance(data, list) else "invalid_response"
            except HTTPError as exc:
                status = exc.code
            except (URLError, TimeoutError, OSError) as exc:
                status = type(exc).__name__
            results.append({"entity_id": eid, "start": start, "end": end, "result": status})
        STORE.event(None, "info", "discovery_recorder_controls", "Independent Recorder control reads", {
            "source": source, "controls": results,
        })
        if not any(row["result"] == 200 for row in results):
            raise DiscoveryRecorderUnavailable(
                "RECORDER_UNAVAILABLE: independent history reads did not establish availability"
            )
        cycle["confirmed"].add(source)
        cycle["consecutive_skips"] = 0

    def _record_discovery_gap(self, entity, lo, hi, source, reason):
        cycle = self._discovery_recorder_cycle
        cycle["skipped"] += 1
        matching, remaining = [], []
        for row in cycle["gaps"]:
            if (row["source"], row["entity_id"]) != (source, entity):
                remaining.append(row)
            elif row["reason"] == reason:
                matching.append((row["start"], row["end"]))
            elif row["end"] <= lo or row["start"] >= hi:
                remaining.append(row)
            else:
                if row["start"] < lo:
                    remaining.append(dict(row, end=lo))
                if row["end"] > hi:
                    remaining.append(dict(row, start=hi))
        for start, end in self._merge_discovery_intervals(matching + [(lo, hi)]):
            remaining.append({"source": source, "entity_id": entity, "start": start,
                              "end": end, "reason": reason})
        self._save_discovery_gaps(remaining)
        cycle["gaps"] = remaining
        STORE.event(None, "warning", "discovery_recorder_slice_skipped", reason, {
            "source": source, "entity_id": entity, "start": lo, "end": hi,
        })

    def _clear_recovered_discovery_gaps(self, source, entities, start, end):
        cycle = getattr(self, "_discovery_recorder_cycle", None)
        if cycle is None or not cycle["gaps"]:
            return
        gaps = cycle["gaps"]
        remaining = []
        for row in gaps:
            lo, hi = row["start"], row["end"]
            if row["source"] != source or row["entity_id"] not in entities or hi <= start or lo >= end:
                remaining.append(row)
            else:
                if lo < start:
                    remaining.append(dict(row, end=start))
                if hi > end:
                    remaining.append(dict(row, start=end))
        if remaining != gaps:
            self._save_discovery_gaps(remaining)
            cycle["gaps"] = remaining

    def _discovery_coverage_report(self, cycle):
        seconds = {}
        for source, ids, start, end in cycle["sections"]:
            for eid in ids:
                missing = self._discovery_missing_intervals(source, eid, start, end)
                totals = seconds.setdefault(eid, [0.0, 0.0])
                totals[0] += end - start
                totals[1] += sum(hi - lo for lo, hi in missing)
        return {eid: round(100 * max(0.0, total - missing) / total, 2)
                for eid, (total, missing) in seconds.items()}

    def _find_discovery_gap(self, entities, start, end):
        return next((
            row for row in self._read_discovery_metadata(self.DISCOVERY_GAPS_KEY, [])
            if row["entity_id"] in entities and row["start"] < end and row["end"] > start
        ), None)

    def _require_agent_history(self, entities, start, end):
        gap = self._find_discovery_gap(entities, start, end)
        if gap is not None:
            raise DiscoveryRecorderIncomplete(
                f"Additional Recorder history required for {gap['entity_id']}; "
                "run Discovery Rescan after the skipped interval is readable"
            )


    @staticmethod
    def _merge_discovery_intervals(intervals):
        merged = []
        for lo, hi in sorted(intervals):
            lo, hi = float(lo), float(hi)
            if not math.isfinite(lo) or not math.isfinite(hi) or hi <= lo:
                continue
            if merged and lo <= merged[-1][1] + 1e-6:
                merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
            else:
                merged.append((lo, hi))
        return merged

    def _load_discovery_coverage(self):
        try:
            raw = STORE.meta_get(self.DISCOVERY_COVERAGE_META_KEY)
            data = json.loads(raw) if isinstance(raw, str) else raw
            if not isinstance(data, dict) or data.get("contract") != self.DISCOVERY_COVERAGE_META_KEY:
                return {}
            rows = data.get("rows")
            if not isinstance(rows, list) or len(rows) > self.DISCOVERY_COVERAGE_MAX_ROWS:
                return {}
            ranges = {}
            for row in rows:
                key = (str(row["source"]), str(row["entity_id"]))
                if not all(key):
                    continue
                ranges.setdefault(key, []).append((float(row["start"]), float(row["end"])))
            return {key: self._merge_discovery_intervals(part) for key, part in ranges.items()}
        except (TypeError, ValueError, KeyError, AttributeError):
            return {}

    def _discovery_missing_intervals(self, source, entity_id, start, end):
        cursor = float(start)
        missing = []
        for lo, hi in (getattr(self, "discovery_recorder_coverage", {}) or {}).get(
            (str(source), str(entity_id)), ()
        ):
            if hi <= cursor:
                continue
            if lo >= end:
                break
            if lo > cursor + 1e-6:
                missing.append((cursor, min(lo, float(end))))
            cursor = max(cursor, min(float(end), hi))
            if cursor >= end - 1e-6:
                break
        if cursor < end - 1e-6:
            missing.append((cursor, float(end)))
        return [(lo, hi) for lo, hi in missing if hi > lo + 1e-6]

    def _mark_discovery_coverage(self, source, entities, start, end):
        # The archive commit already succeeded. Resolve gaps before writing the
        # optional resume hint so a restart cannot hide an unresolved gap behind it.
        self._clear_recovered_discovery_gaps(source, entities, start, end)
        training_gaps = self._read_discovery_metadata('training_history_gaps_v1', [])
        remaining = []
        for gap in training_gaps:
            if gap['entity_id'] not in entities or gap['source'] != source or gap['start'] >= end or gap['end'] <= start:
                remaining.append(gap)
                continue
            if gap['start'] < start:
                remaining.append(dict(gap, end=start))
            if gap['end'] > end:
                remaining.append(dict(gap, start=end))
        if remaining != training_gaps:
            STORE.meta_set('training_history_gaps_v1', json.dumps(remaining))
        coverage = self.discovery_recorder_coverage
        for eid in entities:
            key = (str(source), str(eid))
            coverage[key] = self._merge_discovery_intervals(
                list(coverage.get(key, ())) + [(float(start), float(end))]
            )
        rows = [
            {"source": source_key, "entity_id": eid, "start": lo, "end": hi}
            for (source_key, eid), ranges in coverage.items()
            for lo, hi in ranges
        ]
        # Dropping oldest *cache* ranges only increases subsequent HTTP work.
        # Never drop archive rows, discovery markers or user models.
        rows.sort(key=lambda r: (-r["end"], r["source"], r["entity_id"]))
        rows = rows[:self.DISCOVERY_COVERAGE_MAX_ROWS]
        try:
            STORE.meta_set(
                self.DISCOVERY_COVERAGE_META_KEY,
                json.dumps({"contract": self.DISCOVERY_COVERAGE_META_KEY,
                            "rows": rows}, separators=(",", ":"), sort_keys=True),
            )
        except Exception:
            # Loss of a progress hint means safe re-fetch after restart.
            return False
        return True

    def _fetch_history_resilient(self, entity_ids, start_ts, end_ts, *, minimal, no_attributes,
                                 source, depth=0, on_successful_leaf=None,
                                 http_500_budget=None, skip_initial_state=False):
        """Fetch Recorder history without allowing one large query to kill bootstrap.

        A Raspberry Pi can legitimately need >45 s for a multi-day multi-entity Recorder query.
        We therefore request short windows and, on timeout/server errors, automatically split
        first by entity list and then by time. Successful pieces are committed immediately,
        so a restart resumes safely thanks to the archive UNIQUE(entity_id, ts) constraint.
        """
        if self.stop_event.is_set() or (self.job_cancel_event and self.job_cancel_event.is_set()):
            raise InterruptedError('History import cancelled')
        memory = rss_mb()
        explicit = bool(getattr(self, 'training_job_agent_id', None))
        if explicit:
            self.training_preparation_profile = preparation_profile(OPTIONS, preparation_memory(), memory)
        memory_limit = self.training_preparation_profile.get('memory_limit_mb', 500) if explicit else 500
        if memory is not None and memory > memory_limit:
            raise MemoryError(f'{memory_limit} MB training preparation memory limit reached')
        if not entity_ids or end_ts <= start_ts:
            return 0
        discovery = HEAVY_JOBS.owner == "discovery"
        if explicit:
            known = self._read_discovery_metadata('training_history_gaps_v1', [])
            # A known unavailable range stays quarantined until a successful rescan
            # or an explicit metadata reset. Do not restart a recursive HTTP storm.
            blocked = [g for g in known if g['entity_id'] in entity_ids
                       and g['start'] < end_ts and g['end'] > start_ts]
            if blocked:
                self.recorder_skipped_slices = int(getattr(self, 'recorder_skipped_slices', 0)) + 1
                # Fetch the complement, keeping healthy neighbours and independent
                # entities. Known gaps must not expand to the whole request window.
                if len(entity_ids) > 1:
                    return sum(self._fetch_history_resilient([eid], start_ts, end_ts,
                        minimal=minimal,no_attributes=no_attributes,source=source,
                        depth=depth+1,on_successful_leaf=on_successful_leaf,
                        skip_initial_state=True) for eid in entity_ids)
                cursor, recovered = start_ts, 0
                for lo, hi in self._merge_discovery_intervals([(g['start'],g['end']) for g in blocked]):
                    if lo > cursor:
                        recovered += self._fetch_history_resilient(entity_ids, cursor, min(lo,end_ts),
                            minimal=minimal,no_attributes=no_attributes,source=source,
                            depth=depth+1,on_successful_leaf=on_successful_leaf,skip_initial_state=True)
                    cursor = max(cursor, hi)
                if cursor < end_ts:
                    recovered += self._fetch_history_resilient(entity_ids,cursor,end_ts,
                        minimal=minimal,no_attributes=no_attributes,source=source,
                        depth=depth+1,on_successful_leaf=on_successful_leaf,skip_initial_state=True)
                return recovered
            if int(getattr(self, '_training_recorder_http500_total', 0)) >= TRAINING_HTTP_500_LIMIT:
                self._record_training_gap(entity_ids, start_ts, end_ts, source, 'HTTP500_BUDGET')
                self.recorder_skipped_slices = int(getattr(self, 'recorder_skipped_slices', 0)) + 1
                return 0
        skip_initial_state = discovery or explicit or skip_initial_state
        cycle = getattr(self, "_discovery_recorder_cycle", None) if discovery else None
        filtered = False
        if cycle is not None and cycle["exhausted"]:
            remaining = []
            for eid in entity_ids:
                if (source, eid) in cycle["exhausted"]:
                    filtered = True
                    self._record_discovery_gap(eid, start_ts, end_ts, source, "UNPROBED_HTTP500_BUDGET")
                else:
                    remaining.append(eid)
            entity_ids = remaining
            if not entity_ids:
                return 0
        if discovery and http_500_budget is None:
            http_500_budget = [DISCOVERY_HTTP_500_LIMIT]
        recorder_response_received = False
        try:
            history_options = {}
            if skip_initial_state:
                # Import recorded changes without the additional Recorder SQL
                # lookup for a synthetic start state. Keep exact boundary events.
                start = datetime.fromtimestamp(start_ts, timezone.utc)
                start -= start.resolution
                history_options["skip_initial_state"] = True
                request_start = start.isoformat()
                request_end = datetime.fromtimestamp(end_ts, timezone.utc).isoformat()
            else:
                request_start = iso_from_ts(start_ts)
                request_end = iso_from_ts(end_ts)
            data = HA.history(
                entity_ids, request_start, request_end,
                minimal=minimal, no_attributes=no_attributes, **history_options,
                # Controllable-device history needs attribute-only changes too (e.g.
                # brightness 30% → 50% while light.state stays "on"). Using
                # significant_changes_only here hid exactly the activity required for
                # auto-discovery in v0.3.3. Whole-home context remains significant-only.
                significant=(source != "ha_history_full"), timeout=20,
            ) or []
            recorder_response_received = True
            from recorder_metrics import timed
            with timed('archive_normalization_and_write_seconds'):
                written = self._archive_history_payload(data, source)
            if explicit:
                self._training_recorder_failures = 0
            if HEAVY_JOBS.owner == "discovery":
                # Count consecutive 5xx/429 requests, not failures separated by
                # successful Recorder reads in a long-running discovery.
                self._discovery_recorder_failures = 0
                if cycle is not None:
                    cycle["consecutive_skips"] = 0
            # The top-level chunk is marked by _import_section. Recursive successful
            # children are also checkpointed: a later failing sibling must not
            # erase their progress when the scan is resumed after restart.
            if (depth > 0 or filtered) and on_successful_leaf is not None:
                on_successful_leaf(entity_ids, start_ts, end_ts)
            return written
        except InterruptedError:
            # Cancellation during a committed-batch pause is not a Recorder timeout.
            # InterruptedError also inherits OSError; propagate it before that handler.
            raise
        except HTTPError as exc:
            # Authentication / malformed-request errors will not improve by splitting.
            status = getattr(exc, "code", 500)
            if explicit and status == 500:
                self._training_recorder_http500_total = int(getattr(self, '_training_recorder_http500_total', 0)) + 1
                failures = getattr(self, "_training_recorder_failures", 0) + 1
                self._training_recorder_failures = failures
                if failures >= TRAINING_HTTP_500_LIMIT:
                    self._record_training_gap(entity_ids, start_ts, end_ts, source, 'HTTP500_BUDGET')
                    self.recorder_skipped_slices = int(getattr(self, 'recorder_skipped_slices', 0)) + 1
                    return 0
            if status in (400, 401, 403, 404):
                if HEAVY_JOBS.owner == "discovery":
                    # HTTPError.__str__ can include a full URL/query. The guard
                    # already classified the status; discovery must not log it.
                    raise DiscoveryRecorderIncomplete(
                        f"Recorder rejected discovery with HTTP {status}; manual Rescan required"
                    ) from None
                raise
            if discovery and status == 500:
                if cycle is not None and len(entity_ids) == 1:
                    eid = entity_ids[0]
                    key = (source, eid)
                    failures = cycle["entity_failures"].get(key, 0) + 1
                    cycle["entity_failures"][key] = failures
                    cycle["single_failures"] += 1
                    if cycle["single_failures"] > DISCOVERY_HTTP_500_LIMIT * 2:
                        self._discovery_control_reads(eid, start_ts, end_ts, source, minimal, no_attributes)
                        raise DiscoveryRecorderHTTP500("Recorder HTTP 500 discovery budget exhausted") from None
                    if failures >= DISCOVERY_HTTP_500_ENTITY_LIMIT and end_ts - start_ts > 1800:
                        self._discovery_control_reads(eid, start_ts, end_ts, source, minimal, no_attributes)
                        cycle["exhausted"].add((source, eid))
                        self._record_discovery_gap(
                            eid, start_ts, end_ts, source, "UNRESOLVED_HTTP500_BUDGET"
                        )
                        return 0
                else:
                    http_500_budget[0] -= 1
                    if http_500_budget[0] <= 0:
                        if cycle is not None:
                            self._discovery_control_reads(
                                entity_ids[0], start_ts, end_ts, source, minimal, no_attributes
                            )
                        raise DiscoveryRecorderHTTP500(
                            "Recorder HTTP 500 split budget exhausted; see history_http_error in add-on logs"
                        ) from None
            elif discovery and (status >= 500 or status == 429):
                failures = int(getattr(self, "_discovery_recorder_failures", 0)) + 1
                self._discovery_recorder_failures = failures
                # With the 120s circuit breaker, recursive 5xx splitting must not
                # become an hours-long retry storm for a broken HA Recorder.
                if failures >= 3:
                    raise DiscoveryRecorderIncomplete(
                        f"Recorder returned HTTP {status} repeatedly; "
                        "discovery remains incomplete and will retry later"
                    ) from None
            err = exc
        except (URLError, TimeoutError, OSError) as exc:
            if recorder_response_received:
                # Import/staging disk failures are not unavailable HTTP history.
                # Never quarantine ENOSPC/EIO as an ordinary Recorder gap.
                raise
            err = exc

        span = end_ts - start_ts
        split_options = {
            "minimal": minimal, "no_attributes": no_attributes, "source": source,
            "depth": depth + 1, "on_successful_leaf": on_successful_leaf,
            "http_500_budget": http_500_budget,
        }
        # Split the entity set first, then reduce the time window.
        if len(entity_ids) > 1 and depth <= 8:
            mid = len(entity_ids) // 2
            return (
                self._fetch_history_resilient(entity_ids[:mid], start_ts, end_ts,
                                              skip_initial_state=skip_initial_state, **split_options)
                + self._fetch_history_resilient(entity_ids[mid:], start_ts, end_ts,
                                                skip_initial_state=skip_initial_state, **split_options)
            )
        if span > 1800 and depth <= 14:
            mid_ts = start_ts + span / 2.0
            return (
                self._fetch_history_resilient(entity_ids, start_ts, mid_ts,
                                              skip_initial_state=skip_initial_state, **split_options)
                + self._fetch_history_resilient(entity_ids, mid_ts, end_ts,
                                                skip_initial_state=skip_initial_state, **split_options)
            )

        if discovery and isinstance(err, HTTPError) and err.code == 500:
            if cycle is not None and len(entity_ids) == 1 and span <= 1800:
                eid = entity_ids[0]
                exhausted = cycle["entity_failures"][(source, eid)] >= DISCOVERY_HTTP_500_ENTITY_LIMIT
                if exhausted or source not in cycle["confirmed"] or cycle["consecutive_skips"] >= 4:
                    self._discovery_control_reads(eid, start_ts, end_ts, source, minimal, no_attributes)
                cycle["consecutive_skips"] += 1
                if exhausted:
                    cycle["exhausted"].add((source, eid))
                self._record_discovery_gap(eid, start_ts, end_ts, source, "SKIPPED_HTTP500")
                return 0
            raise DiscoveryRecorderHTTP500(
                "Recorder returned HTTP 500 for a minimum slice; see history_http_error in add-on logs"
            ) from None

        # Explicit selected-agent training retains its historical skip policy;
        # discovery, below, treats even one such skip as incomplete (fail closed).
        # Never log URLs, tokens or entity identifiers from an HTTPError.
        status = getattr(err, "code", None)
        msg = (f"Recorder slice incomplete: {len(entity_ids)} entity/entities, "
               f"{int(span)} seconds, {type(err).__name__}"
               + (f", HTTP {status}" if isinstance(status, int) else ""))
        print(f"[history] {msg}", flush=True)
        STORE.event(None, "warning", "history_slice_skipped", msg, {
            "entity_count": len(entity_ids), "window_seconds": int(span),
            "http_status": status if isinstance(status, int) else None,
            "source": str(source),
        })
        self.recorder_skipped_slices = int(getattr(self, "recorder_skipped_slices", 0) or 0) + 1
        if explicit:
            self._record_training_gap(entity_ids, start_ts, end_ts, source, 'HTTP500' if status == 500 else 'RECORDER_UNAVAILABLE')
        return 0

    def _record_training_gap(self, entities, start, end, source, reason):
        gaps = self._read_discovery_metadata('training_history_gaps_v1', [])
        for eid in entities:
            lo, hi = float(start), float(end)
            remaining = []
            for gap in gaps:
                if gap['entity_id'] == eid and gap['source'] == source and gap['start'] <= hi and gap['end'] >= lo:
                    lo, hi = min(lo, gap['start']), max(hi, gap['end'])
                else:
                    remaining.append(gap)
            gaps = remaining + [dict(entity_id=eid, start=lo, end=hi, source=source, failure_reason=reason, recovery_attempts=0)]
        if len(gaps) > 4096:
            raise TrainingRecorderUnavailable('History quarantine metadata budget exceeded')
        STORE.meta_set('training_history_gaps_v1', json.dumps(gaps))
        STORE.event(getattr(self, 'training_job_agent_id', None), 'warning', 'training_history_range_skipped',
                    'Recorder history quarantined; local recovery will evaluate remaining history',
                    dict(entities=list(entities), start_ts=start, end_ts=end, source=source, reason=reason))

    @staticmethod
    def _time_windows(start_ts, end_ts, max_hours=24):
        step = max(1, int(max_hours)) * 3600.0
        cursor = float(end_ts)
        while cursor > start_ts:
            previous = max(float(start_ts), cursor-step)
            yield previous, cursor
            cursor = previous

    def _import_section(self, entity_ids, start_ts, end_ts, *, batch_size, minimal, no_attributes, source,
                        progress_lo, progress_hi, label, max_hours=24, parallel_requests=None, inter_chunk_pause_ms=0,
                        on_chunk=None, on_successful_chunk=None,
                        require_complete=False, resume_discovery=False):
        if not entity_ids or end_ts <= start_ts:
            return 0
        windows = self._time_windows(start_ts, end_ts, max_hours=max_hours)
        batches = [entity_ids[i:i + batch_size] for i in range(0, len(entity_ids), batch_size)]
        window_count = max(1, math.ceil((end_ts-start_ts)/(max(1,int(max_hours))*3600)))
        cycle = getattr(self, "_discovery_recorder_cycle", None) if resume_discovery else None
        if resume_discovery:
            if cycle is not None:
                cycle["sections"].append((source, entity_ids, start_ts, end_ts))
            if not hasattr(self, "discovery_recorder_coverage"):
                self.discovery_recorder_coverage = self._load_discovery_coverage()
            # Exact interval subtraction, not merely "last successful timestamp":
            # a hole between two successful chunks must survive every restart.
            tasks = []
            for wi, (ws, we) in enumerate(windows, start=1):
                for bi, batch in enumerate(batches, start=1):
                    missing_groups = {}
                    for eid in batch:
                        for lo, hi in self._discovery_missing_intervals(source, eid, ws, we):
                            missing_groups.setdefault((lo, hi), []).append(eid)
                    for (lo, hi), missing_ids in sorted(missing_groups.items(), reverse=True):
                        tasks.append((lo, hi, missing_ids, wi, bi))
            total = max(1, len(tasks))
        else:
            tasks = ((ws, we, batch, wi, bi)
                     for wi, (ws, we) in enumerate(windows, start=1)
                     for bi, batch in enumerate(batches, start=1))
            total = max(1, window_count * len(batches))
        inserted = 0
        done = 0
        workers = 1

        def fetch(task):
            ws, we, batch, wi, bi = task
            self.set_status(
                progress=progress_lo + (progress_hi - progress_lo) * done / total,
                message=f"{label}: requesting Recorder chunk {done + 1}/{total}",
                chunk_done=done, chunk_total=total, work_done=done, work_total=total,
                work_unit="Recorder chunks", stage_eta_seconds=0,
                eta_source="awaiting Recorder response", phase_detail=f"Recorder: fetching chunk {done + 1}/{total}",
            )
            def report(fraction, scanned, response_total, written):
                self.set_status(
                    progress=max(self.progress, progress_lo + (progress_hi - progress_lo) * (done + min(0.99, fraction)) / total),
                    message=f"{label}: writing Recorder chunk {done + 1}/{total}",
                    work_done=scanned, work_total=response_total, work_unit="Recorder response rows",
                    eta_source="measuring Recorder writes",
                    phase_detail=f"Recorder chunk {done + 1}/{total}: {written:,} archive rows committed",
                )
            self._recorder_chunk_report = report
            skipped_before = int(getattr(self, "recorder_skipped_slices", 0) or 0)
            http500_before = cycle["skipped"] if cycle is not None else 0
            try:
                fetch_kwargs = {}
                if resume_discovery:
                    fetch_kwargs["on_successful_leaf"] = (
                        lambda ids, lo, hi: self._mark_discovery_coverage(source, ids, lo, hi)
                    )
                count = self._fetch_history_resilient(
                    batch, ws, we, minimal=minimal, no_attributes=no_attributes,
                    source=source, **fetch_kwargs
                )
            finally:
                self._recorder_chunk_report = None
            skipped = int(getattr(self, "recorder_skipped_slices", 0) or 0) != skipped_before
            if skipped and require_complete:
                raise DiscoveryRecorderIncomplete(
                    "A Recorder slice could not be retrieved; no discovery completion marker was written"
                )
            has_http500_gap = cycle is not None and cycle["skipped"] != http500_before
            if not skipped and not has_http500_gap:
                if on_successful_chunk is not None:
                    on_successful_chunk(batch, ws, we)
                if resume_discovery:
                    self._mark_discovery_coverage(source, batch, ws, we)
            return count, wi, bi, batch

        iterator = map(fetch, tasks)
        pool = None

        stage_started = now_ts()
        try:
            for count, wi, bi, batch in iterator:
                if self.stop_event.is_set():
                    break
                inserted += count
                done += 1
                frac = done / total
                elapsed = max(0.001, now_ts() - stage_started)
                self.history_rows_per_second = inserted / elapsed
                stage_eta = (elapsed / done) * (total - done) if done else None
                self.set_status(
                    progress=progress_lo + (progress_hi - progress_lo) * frac,
                    message=(f"{label}: chunk {done}/{total} · "
                             f"window {wi}/{window_count} · batch {bi}/{len(batches)}"),
                    chunk_done=done, chunk_total=total, stage_eta_seconds=stage_eta,
                    work_done=done, work_total=total, work_unit="Recorder chunks",
                    eta_source="measured chunk throughput",
                    phase_detail=f"Recorder: {done}/{total} chunks complete",
                )
                if on_chunk is not None:
                    try:
                        on_chunk(batch)
                    except Exception as exc:
                        print(f"[history] on_chunk callback failed: {exc}", flush=True)
                if workers == 1 and inter_chunk_pause_ms and not self.stop_event.is_set():
                    # Yield CPU/IO to Home Assistant between background Recorder chunks.
                    # This deliberately trades background completion time for a responsive HA UI.
                    from recorder_metrics import timed
                    with timed('inter_chunk_pause_seconds'):
                        self.stop_event.wait(max(0.0, float(inter_chunk_pause_ms)) / 1000.0)
        finally:
            if pool is not None:
                pool.shutdown(wait=False, cancel_futures=True)
        if require_complete and (
            self.stop_event.is_set()
            or (self.job_cancel_event is not None and self.job_cancel_event.is_set())
            or done != (len(tasks) if resume_discovery else total)
        ):
            raise InterruptedError("Discovery Recorder scan stopped before all chunks completed")
        return inserted

    def _manual_lightweight_cycle(self, current, controllable, end_ts, threshold_override=None):
        cycle = {
            "targets": controllable, "end": end_ts, "sections": [],
            "gaps": self._read_discovery_metadata(self.DISCOVERY_GAPS_KEY, []),
            "confirmed": set(), "skipped": 0, "consecutive_skips": 0,
            "entity_failures": {}, "single_failures": 0, "exhausted": set(),
        }
        self._discovery_recorder_cycle = cycle
        try:
            self._scan_discovery_history(current, controllable, end_ts, threshold_override=threshold_override)
        except DiscoveryRecorderIncomplete as exc:
            self._save_discovery_result(
                "BLOCKED", reason=str(exc), skipped=cycle["gaps"],
                coverage_pct=self._discovery_coverage_report(cycle),
            )
            raise
        finally:
            self._discovery_recorder_cycle = None

    def _scan_discovery_history(self, current, controllable, end_ts, threshold_override):
        cycle = self._discovery_recorder_cycle
        start_ts = end_ts - float(OPTIONS["history_bootstrap_days"]) * 86400.0
        last = parse_ts(STORE.meta_get("manual_discovery_refresh"))
        retry_gaps = any(r["end"] > start_ts and r["entity_id"] in controllable for r in cycle["gaps"])
        if last and not retry_gaps:
            refresh_start = max(end_ts - 2 * 3600.0, float(last) - 300.0)
        else:
            refresh_start = max(start_ts, end_ts - max(6.0, float(OPTIONS.get("manual_discovery_hours", 24))) * 3600.0)

        # Discovery classifies activity across history_bootstrap_days (14 d by default).
        # The previous low-memory path imported only the last 24 h on a clean database,
        # so targets used on days 2..14 were impossible to discover even though the
        # classifier advertised a 14-day window. Backfill that older slice exactly once.
        #
        # Most actuator activity is encoded in the entity state. Fetch those targets with
        # minimal/no-attribute Recorder responses and 24 h windows. Only targets whose
        # action is attribute-only (HVAC setpoint, cover position, humidity, etc.) need the
        # more expensive full-attribute history. Selected-agent Train later refreshes its
        # own full training-quality history as before.
        deep_marker = STORE.meta_get("discovery_deep_history_complete")
        deep_needed = (not deep_marker or retry_gaps) and refresh_start > start_ts + 1.0
        recent_progress_lo = 0.10
        if deep_needed and controllable:
            state_props = {"power", "value", "option_index"}
            state_targets = []
            attribute_only_targets = []
            for eid in controllable:
                options = target_options_for_state(current.get(eid) or {})
                if any(str(opt.get("property")) in state_props for opt in options):
                    state_targets.append(eid)
                else:
                    attribute_only_targets.append(eid)

            if state_targets:
                self.set_status(
                    "manual_ready", 0.10,
                    "Deep discovery: checking older controllable-device activity",
                    phase_detail="One-time low-bandwidth scan fills the full discovery window; no training starts",
                )
                self._import_section(
                    state_targets, start_ts, refresh_start, batch_size=32, minimal=True, no_attributes=True,
                    source="ha_history_discovery_coarse", progress_lo=0.10, progress_hi=0.30,
                    label="Deep target activity discovery", max_hours=24, parallel_requests=1,
                    inter_chunk_pause_ms=int(OPTIONS.get("history_background_pause_ms", 500)),
                    require_complete=True, resume_discovery=True,
                )
            if attribute_only_targets:
                self.set_status(
                    "manual_ready", 0.30,
                    "Deep discovery: checking older setpoint/position activity",
                    phase_detail="Attribute-only targets use a bounded full-state scan; no training starts",
                )
                self._import_section(
                    attribute_only_targets, start_ts, refresh_start, batch_size=8, minimal=False, no_attributes=False,
                    source="ha_history_full", progress_lo=0.30, progress_hi=0.42,
                    label="Deep attribute target discovery", max_hours=24, parallel_requests=1,
                    inter_chunk_pause_ms=int(OPTIONS.get("history_background_pause_ms", 500)),
                    require_complete=True, resume_discovery=True,
                )
            # Do not certify the deep window while the adjacent recent portion
            # is still missing; a restart advances refresh_start with the clock.
            recent_progress_lo = 0.42

        self.set_status(
            "manual_ready", recent_progress_lo,
            "Low-memory discovery: refreshing recent controllable-device history",
            phase_detail="Discovery only; detected agents remain waiting until you choose Train",
        )
        if controllable and end_ts > refresh_start:
            self._import_section(
                controllable, refresh_start, end_ts, batch_size=8, minimal=False, no_attributes=False,
                source="ha_history_full", progress_lo=recent_progress_lo, progress_hi=0.75,
                label="Recent target discovery", max_hours=3, parallel_requests=1,
                inter_chunk_pause_ms=int(OPTIONS.get("history_background_pause_ms", 500)),
                require_complete=True, resume_discovery=True,
            )
        if self.stop_event.is_set() or (self.job_cancel_event and self.job_cancel_event.is_set()):
            raise InterruptedError("Discovery cancelled before classification")
        relevant_gaps = [r for r in cycle["gaps"] if r["end"] > start_ts
                         and r["start"] < end_ts and r["entity_id"] in controllable]
        partial = bool(relevant_gaps)
        coverage_pct = self._discovery_coverage_report(cycle)
        if partial and not any(coverage_pct.values()):
            raise DiscoveryRecorderIncomplete("No requested Recorder history was successfully imported")
        # Do not run full-table archive_stats() here. At this exact point the Recorder
        # import has just written the hottest pages in entity_history; COUNT(DISTINCT) and
        # GROUP BY source used to stall Raspberry Pi for long enough to starve Ingress and
        # the HA websocket. Archive diagnostics are cached and may refresh during explicit
        # heavy work, but they are never a prerequisite for discovering/serving agents.
        self.set_status(
            "manual_ready", 0.76,
            "Classifying controllable targets from imported Recorder history",
            work_done=0, work_total=max(1, len(controllable)), work_unit="targets",
            eta_source="single-pass local archive scan",
            phase_detail="Activity classification is now running; agents may appear after this pass",
        )
        created = self.auto_discover_agents(
            current, start_ts, threshold_override=threshold_override
        )
        self.auto_created += created
        if self.stop_event.is_set() or (self.job_cancel_event and self.job_cancel_event.is_set()):
            raise InterruptedError("Discovery cancelled before completion marker")
        with self.lock:
            self.discovery_classified = True
        self.error = None
        # A completed classification is the durable cold-start boundary even when it
        # legitimately creates zero agents.  This prevents every normal restart from
        # paying Recorder/discovery cost again for an empty or inactive home.
        self._save_discovery_result(
            "PARTIAL" if partial else "COMPLETE", skipped=relevant_gaps,
            coverage_pct=coverage_pct,
        )
        if not partial:
            if not deep_marker:
                STORE.meta_set("discovery_deep_history_complete", iso_from_ts(end_ts))
                with self.lock:
                    self.discovery_deep_history_complete = True
            STORE.meta_set("initial_discovery_complete", iso_from_ts(end_ts))
            STORE.meta_set("manual_discovery_refresh", iso_from_ts(end_ts))
        # Populate diagnostics from current state only; this does not import context history.
        self._eligible_rebuild_context()
        STORE.meta_set("training_revision", TRAINING_REVISION)
        self.last_run = now_ts()
        q = len(STORE.qualified_agents())
        waiting = len([
            a for a in STORE.list_agent_configs()
            if a.get("enabled") and a.get("training_state") in ("waiting", "paused", "needs_retrain")
        ])
        self.set_status(
            "ready", 1.0,
            f"Discovery {'PARTIAL' if partial else 'ready'} · {q} trained / {waiting} waiting for manual selection",
            stage_eta_seconds=0, work_done=0, work_total=0, work_unit="agents",
            eta_source="idle",
            phase_detail="Choose which discovered devices to train; no agent starts automatically",
        )

    def bootstrap_and_train(self, threshold_override=None):
        with self.engine.lock:
            current = dict(self.engine.state_map)
        if not current:
            return

        # Device-level actuator exclusion needs Entity Registry device_id metadata. On a
        # healthy realtime connection this normally arrives immediately; give it a brief
        # head start before rebuilding the v0.7.4 policy schemas. Direct controllable
        # entities are filtered even if registry metadata is unavailable.
        if self.engine.ws_connected:
            deadline = time.monotonic() + 5.0
            while not self.stop_event.is_set() and time.monotonic() < deadline:
                with self.engine.lock:
                    if self.engine.entity_registry:
                        break
                self.stop_event.wait(0.10)

        self.start_cycle()
        end_ts = now_ts()
        controllable = [eid for eid, st in current.items() if target_options_for_state(st)]
        self.discovered_controllable = len(controllable)

        training_rebuild = STORE.meta_get("training_revision", "") != TRAINING_REVISION

        # Read existing automations as a feature prior. This never creates rewards or
        # labels; it only identifies upstream trigger/condition entities likely to matter.
        if OPTIONS.get("automation_scan_enabled", True):
            last_scan = AUTOMATION_KNOWLEDGE.status().get("last_scan") or 0
            if training_rebuild or now_ts() - float(last_scan) > 900:
                self.set_status("automation_scan", 0.005, "Reading Home Assistant automations for predictive context hints")
                with self.engine.lock:
                    registry = dict(self.engine.entity_registry)
                AUTOMATION_KNOWLEDGE.scan(current, registry)

        if HEAVY_JOBS.acquire('discovery'):
            try:
                self._discovery_recorder_failures = 0
                self._manual_lightweight_cycle(
                    current, controllable, end_ts,
                    threshold_override=threshold_override,
                )
            finally:
                HEAVY_JOBS.release('discovery')

    def replay_live_feedback_all(self):
        # Deliberately disabled across feature-schema revisions. Raw entity_history is the
        # canonical source for deterministic policy rebuilds.
        return 0

    def usage_for(self, entity_id, prop, start_ts):
        rows = STORE.archive_iter(start_ts=start_ts, entity_ids=[entity_id])
        values = BoundedUsage()
        last = None
        for r in rows:
            v = target_value(archived_state(r), prop)
            if v is None:
                continue
            if last is None or abs(float(v) - float(last)) > 1e-6:
                values.append((r, float(v)))
                last = float(v)
        return values

    def _discovery_usage_summary(self, current, start_ts):
        """Return usage_for-equivalent change counts in one bounded archive stream.

        Previous discovery opened one archive iterator for every property of every
        controllable entity. Small iterators repeatedly reset the Raspberry-Pi background
        throttle and created an N-query/N-scan CPU burst immediately after Recorder import.
        This pass preserves usage_for's exact change semantics (>1e-6), but streams all
        controllable targets together so the shared archive throttle can actually yield.
        """
        specs = {}
        for entity_id, state in current.items():
            opts = target_options_for_state(state)
            if opts:
                specs[str(entity_id)] = tuple(opts)
        if not specs:
            return {}

        summary = {
            eid: {
                str(opt["property"]): {
                    "samples": 0,
                    "last_value": None,
                    "last_ts": 0.0,
                }
                for opt in opts
            }
            for eid, opts in specs.items()
        }
        cycle = getattr(self, "_discovery_recorder_cycle", None)
        gaps = {}
        for gap in cycle["gaps"] if cycle is not None else ():
            gaps.setdefault(gap["entity_id"], []).append((gap["start"], gap["end"]))
        gaps = {eid: iter(self._merge_discovery_intervals(part)) for eid, part in gaps.items()}
        next_gap = {eid: next(part, None) for eid, part in gaps.items()}
        rows = 0
        for row in STORE.archive_iter(
            start_ts=start_ts,
            entity_ids=specs.keys(),
            chunk_size=512,
        ):
            eid = str(row["entity_id"])
            opts = specs.get(eid)
            if not opts:
                continue
            ts = float(row["ts"])
            gap = next_gap.get(eid)
            while gap is not None and ts >= gap[1]:
                for stat in summary[eid].values():
                    stat["last_value"] = None
                gap = next_gap[eid] = next(gaps[eid], None)
            if gap is not None and ts >= gap[0]:
                continue
            archived = archived_state(row)
            for opt in opts:
                prop = str(opt["property"])
                value = target_value(archived, prop)
                # Coarse deep discovery deliberately omits attributes. Select/input_select
                # still encode their controlled value directly in state, so count option
                # transitions by their stable string label when the options attribute is
                # absent. The live state still supplies the option list used by the agent.
                if value is None and prop == "option_index":
                    raw_state = str(row.get("state") or "")
                    if raw_state.lower() not in ("", "unknown", "unavailable"):
                        value = raw_state
                if value is None:
                    continue
                if not isinstance(value, str):
                    try:
                        value = float(value)
                    except (TypeError, ValueError):
                        continue
                stat = summary[eid][prop]
                previous = stat["last_value"]
                if previous is None and stat["samples"]:
                    stat["last_value"] = value
                    continue
                try:
                    changed = previous is None or abs(float(value) - float(previous)) > 1e-6
                except (TypeError, ValueError):
                    changed = str(value) != str(previous)
                if changed:
                    stat["samples"] += 1
                    stat["last_value"] = value
                    stat["last_ts"] = float(row["ts"])
            rows += 1

        self.discovery_usage_rows = rows
        return summary

    def auto_discover_agents(self, current, start_ts, threshold_override=None, update_active=True):
        threshold = int(threshold_override if threshold_override is not None else OPTIONS["auto_agent_min_changes"])
        recent_days = max(float(OPTIONS["auto_agent_recent_days"]), min(30.0, float(OPTIONS["history_bootstrap_days"])))
        recent_cutoff = now_ts() - recent_days * 86400
        active = 0
        eligible = 0
        filtered_config = 0
        inactive = 0
        created = 0
        reason_counts = {
            "active": 0,
            "registry_filtered": 0,
            "no_transition": 0,
            "history_incomplete": 0,
            "below_threshold": 0,
            "stale_transition": 0,
        }
        inactive_examples = []
        max_agents = max(1, int(OPTIONS.get("max_auto_agents", 250)))
        # Remove only stale auto-created agents that the Entity Registry now identifies
        # as configuration/diagnostic/hidden/disabled. Manual agents are never touched.
        existing = STORE.list_agent_configs()
        cleaned = 0
        for old_agent in list(existing):
            if not old_agent.get("auto_created"):
                continue
            reg = self.engine.registry_entry(old_agent["target_entity"]) or {}
            invalid = (
                reg.get("disabled_by") is not None
                or reg.get("hidden_by") is not None
                or reg.get("entity_category") in ("config", "diagnostic")
            )
            if invalid:
                STORE.set_training_state(old_agent['id'], 'paused', detail={'reason': 'Registry marks this target as config/diagnostic/hidden/disabled'})
                self.engine.models.pop(old_agent["id"], None)
                self.engine.runtime.pop(old_agent["id"], None)
                cleaned += 1
        if cleaned:
            STORE.event(None, "info", "auto_agent_cleanup",
                        f"Paused {cleaned} auto-agent(s) for config/diagnostic/hidden entities; data retained",
                        {"removed": cleaned})
        existing = STORE.list_agent_configs()
        # One primary policy per physical/logical controllable entity. Manual agents also
        # suppress auto-creation for that entity so discovery cannot create duplicates.
        existing_entities = {a["target_entity"] for a in existing}
        usage_summary = self._discovery_usage_summary(current, start_ts)
        cycle = getattr(self, "_discovery_recorder_cycle", None)
        incomplete = {row["entity_id"] for row in cycle["gaps"] if row["end"] > start_ts} if cycle else set()
        for entity_id, state in current.items():
            opts = target_options_for_state(state)
            if not opts:
                continue
            reg = self.engine.registry_entry(entity_id) or {}
            if reg.get("disabled_by") is not None or reg.get("hidden_by") is not None or reg.get("entity_category") in ("config", "diagnostic"):
                filtered_config += 1
                reason_counts["registry_filtered"] += 1
                continue
            eligible += 1
            candidates = []
            entity_usage = usage_summary.get(str(entity_id), {})
            for opt in opts:
                stat = entity_usage.get(str(opt["property"])) or {}
                samples = int(stat.get("samples") or 0)
                last_ts = float(stat.get("last_ts") or 0.0)
                score = max(0, samples - 1)
                candidates.append((score, last_ts, opt, None))
            # Existing automations that act on this target are evidence that a device is
            # intentionally controlled, so one observed historical transition is enough
            # to include it in Shadow. It is still trained only from rewards.
            _, automation_infos = AUTOMATION_KNOWLEDGE.hints_for_target(entity_id)
            effective_threshold = 1 if automation_infos else threshold
            candidates.sort(
                key=lambda x: (
                    x[0] >= effective_threshold and x[1] >= recent_cutoff,
                    x[2]["property"] not in ("power", "option_index"),
                    x[0],
                ),
                reverse=True,
            )
            score, last_ts, opt, _ = candidates[0]
            if score < effective_threshold or last_ts < recent_cutoff:
                if entity_id not in incomplete:
                    inactive += 1
                if entity_id in incomplete:
                    reason = "history_incomplete"
                elif score <= 0:
                    reason = "no_transition"
                elif score < effective_threshold:
                    reason = "below_threshold"
                else:
                    reason = "stale_transition"
                reason_counts[reason] += 1
                if len(inactive_examples) < 24:
                    inactive_examples.append({
                        "entity_id": entity_id,
                        "property": opt["property"],
                        "transitions": int(score),
                        "threshold": int(effective_threshold),
                        "last_transition_ts": float(last_ts or 0.0),
                        "reason": reason,
                    })
                continue
            active += 1
            reason_counts["active"] += 1
            if entity_id in existing_entities or len(existing_entities) >= max_agents:
                continue
            attrs = state.get("attributes") or {}
            name = attrs.get("friendly_name") or entity_id
            payload = {
                "name": name,
                "mode": "paused",
                "target_entity": entity_id,
                "target_property": opt["property"],
                "min_value": opt["min"], "max_value": opt["max"],
                "deadband": opt["deadband"], "exploration_step": opt["exploration_step"],
                "confidence_threshold": 0.78, "action_interval": default_action_interval(entity_id, opt["property"]),
                "auto_created": True, "micro_exploration": False, "exploration_interval": 21600,
            }
            STORE.create_agent(payload)
            existing_entities.add(entity_id)
            created += 1
        if update_active:
            self.discovered_active = active
            self.discovery_eligible = eligible
            self.discovery_filtered_config = filtered_config
            self.discovery_inactive = inactive
            self.discovery_reason_counts = reason_counts
            self.discovery_inactive_examples = inactive_examples
        return created

    def train_from_archive(self, start_ts, end_ts, **kwargs):
        ids = set(kwargs.get('agent_ids') or [a['id'] for a in STORE.list_agent_configs()])
        # A process crash may have committed audit rows before the model checkpoint.
        for aid in ids:
            STORE.discard_uncommitted_experiences(aid)
        try:
            with ExitStack() as resources:
                self._training_chunk_resources = resources
                return self._train_from_archive(start_ts, end_ts, **kwargs)
        except Exception:
            for aid in ids:
                STORE.discard_uncommitted_experiences(aid)
                self.engine.models.pop(aid, None)
            raise
        finally:
            self._training_chunk_resources = None

    def _train_from_archive(self, start_ts, end_ts, *, qualify=False, agent_ids=None, include_candidates=False, benchmark=None, accumulate_benchmark=False, progress_lo=None, progress_hi=None, progress_label=None, continuation_from_ts=None, include_long_memory=False, long_memory_recent_start_ts=None, long_memory_reference_end_ts=None, finalize_neural=True):
        chunk_wall_started = time.perf_counter()
        shared_archive = getattr(self.engine, "shared_training_archive", None)
        benchmark = bool(qualify) if benchmark is None else bool(benchmark)
        self.temporal_replay_stats = {}
        self.training_phase_timings = {
            "contract": "single_agent_training_phase_timing_v1",
            "start_ts": float(start_ts),
            "end_ts": float(end_ts),
            "neural_finalize_requested": bool(finalize_neural),
        }
        agents = [a for a in STORE.list_agent_configs() if a["enabled"]]
        if agent_ids is not None:
            wanted = set(agent_ids)
            agents = [a for a in agents if a["id"] in wanted]
        elif STORE.meta_get("candidate_qualification_complete", "0") == "1" and not qualify and not include_candidates:
            # Once the full-history benchmark has run, only proven agents consume CPU
            # in periodic offline training. PAUSED agents wait for explicit Resume.
            agents = [a for a in agents if a.get("training_state") == "qualified"]
        if not agents:
            return 0
        target_map = {}
        for a in agents:
            target_map.setdefault(a["target_entity"], []).append(a)

        logical_start_ts = float(start_ts)
        scan_start_ts = float(start_ts)
        if continuation_from_ts is not None:
            scan_start_ts = max(
                float(start_ts),
                min(float(end_ts), float(continuation_from_ts)),
            )

        # Learned checkpoints are authoritative. An empty Rebuild seed preserves
        # slots for Recorder preparation, but must recheck their relevance once.
        saved_models = {
            a["id"]: (STORE.get_model(a["id"]) or self.training_schema_seed(a["id"], a))
            for a in agents
        }
        with self.engine.lock:
            screening_states = dict(self.engine.state_map)
            screening_registry = dict(self.engine.entity_registry)
        from training_context_selection import candidates as training_candidates
        seeded_screen_entities = set()
        seeded_screen_agents = set()
        for agent in agents:
            raw = saved_models.get(agent["id"])
            if (raw and not raw.get("heads") and is_fast_reactive_agent(agent)
                    and not (raw.get("selection_meta") or {}).get("training_context_assessment")
                    and "*" in set(agent.get("input_entities") or ["*"])):
                seeded_screen_agents.add(agent["id"])
                seeded_screen_entities.update(training_candidates(
                    agent, raw.get("selection_meta") or {}, screening_states,
                    screening_registry, (raw.get("schema") or {}).get("entities") or []))
        screen_agents = [
            a for a in agents
            if (saved_models.get(a["id"]) is None or a["id"] in seeded_screen_agents)
            and ("*" in set(a.get("input_entities") or ["*"]))
        ]
        scoped_screening = bool(screen_agents) and len(seeded_screen_agents) == len(screen_agents)
        screen_target_map = {}
        for a in screen_agents:
            screen_target_map.setdefault(a["target_entity"], []).append(a)
        screening_required = bool(screen_agents)
        self.training_phase_timings["context_screening_scope"] = (
            "seeded_context" if scoped_screening else "whole_home" if screening_required else "persisted_schema")

        # A full-archive COUNT is required only while feature screening is unresolved.
        # Once a persisted/explicit schema exists, replay below counts only target rows.
        # Avoid repeating a range COUNT over every unrelated HA sensor on each 6 h
        # logical checkpoint of a seven-day selected-agent pass.
        if screening_required:
            archive_row_count = frozen_training_history_count(
                STORE, shared_archive,
                start_ts=start_ts, end_ts=end_ts,
                entity_ids=(seeded_screen_entities | set(screen_target_map)) if scoped_screening else None,
            )
            if archive_row_count <= 0:
                return 0
            screening_row_count = archive_row_count
        else:
            archive_row_count = 0
            screening_row_count = 0
        self.training_phase_timings["full_archive_count_skipped"] = bool(
            not screening_required
        )
        progress_enabled = progress_lo is not None and progress_hi is not None and float(progress_hi) > float(progress_lo)
        progress_label = progress_label or "Historical policy rebuild"
        if progress_enabled:
            self.set_status(
                progress=float(progress_lo),
                message=(
                    f"{progress_label}: screening context candidates"
                    if screening_required else
                    f"{progress_label}: reusing persisted feature schema"
                ),
                work_done=0,
                work_total=screening_row_count if screening_required else 0,
                work_unit="history rows" if screening_required else "schema cache",
                eta_source="measured replay throughput" if screening_required else "persisted schema",
                phase_detail=(
                    "Finding causal precursors and behavioural drivers"
                    if screening_required else
                    "Historical feature screening skipped: persisted/explicit schema is already authoritative"
                ),
            )

        # Historical precursor relevance: every usable HA entity is considered. Entities
        # that repeatedly change shortly before a real target action receive a structural
        # boost in that agent's explicit context schema. This is feature selection only,
        # never a reward or supervised label.
        recent_change = {}
        activity_counts = {}
        relevance_raw = {a["id"]: {} for a in screen_agents}
        target_action_counts = {a["id"]: 0 for a in screen_agents}
        last_target_value = {}
        precursor_window = max(300.0, float(OPTIONS.get("temporal_long_seconds", 300)) * 2.0)
        archive_span = max(1.0, float(end_ts) - float(start_ts))
        selection_end = (float(end_ts) - max(1800.0, archive_span * float(OPTIONS.get("confidence_validation_fraction", .2)))) if screening_required else float(start_ts)

        # Build a small edge index for fast-light causal driver discovery.  This does not
        # depend on HA area metadata or direct automation target mapping: every eligible
        # occupancy/presence or radar/AI activity sensor is compared with the real ON/OFF transitions of each
        # fast target.  Only the pre-validation slice participates in feature selection.
        with self.engine.lock:
            discovery_states = dict(self.engine.state_map)
            discovery_registry = dict(self.engine.entity_registry)
        excluded_control, _ = controllable_context_exclusions(discovery_states, discovery_registry)
        excluded_electrical, _ = electrical_context_exclusions(discovery_states, discovery_registry)
        discovery_excluded = excluded_control | excluded_electrical
        fast_agents = [a for a in screen_agents if is_fast_reactive_agent(a)]
        context_candidates = {
            eid for eid, st in discovery_states.items()
            if is_context_candidate_entity(eid, st, discovery_excluded)
        }
        if scoped_screening:
            context_candidates &= seeded_screen_entities
        behaviour_candidates = {
            eid for eid in context_candidates
            if entity_capability_tags(eid, discovery_states.get(eid) or {}) & {"occupancy", "activity"}
        }
        screening_entities = set(context_candidates) | set(screen_target_map)
        if screening_required:
            self._require_agent_history(screening_entities, start_ts, selection_end)
            screening_row_count = max(
                1, frozen_training_history_count(
                    STORE, shared_archive,
                    start_ts=start_ts, end_ts=selection_end,
                    entity_ids=screening_entities,
                )
            )
        fast_targets = {a["target_entity"] for a in fast_agents}
        edge_limit = max(8, min(2048, 32768 // max(1, len(behaviour_candidates | fast_targets))))
        fast_edge_rows = {eid: deque(maxlen=edge_limit) for eid in (behaviour_candidates | fast_targets)}

        # One chronological streaming pass now serves both consumers:
        #   1. raw bounded rows for fast occupancy/activity driver scoring;
        #   2. effective state/attribute changes for generic precursor screening.
        #
        # The previous implementation first scanned fast-edge history and then executed a
        # SQLite LAG()/PARTITION window query for the whole screening interval. On Pi the
        # window query could spend a long time building temp B-trees before yielding its
        # first row, leaving the UI at 0% and holding the only HEAVY_JOBS slot. Streaming
        # by the existing ts index starts yielding immediately and stays cooperative.
        screening_wall_started = time.perf_counter()
        screening_end_inclusive = math.nextafter(selection_end, -math.inf)
        use_shared_screening = screening_required and _can_stream_frozen_history(
            shared_archive, screening_entities, start_ts, screening_end_inclusive,
        )
        self.training_phase_timings["screening_history_source"] = (
            "frozen_shared_archive" if use_shared_screening else ("generation" if screening_required else "skipped")
        )
        if use_shared_screening:
            screening_rows = training_driver_rows(
                STORE, shared_archive, start_ts, screening_end_inclusive, screening_entities,
                timings=self.training_phase_timings, source_metric="screening_history_source",
            )
        elif screening_required:
            screening_rows = STORE.archive_iter(
                start_ts=start_ts, end_ts=selection_end,
                entity_ids=screening_entities, chunk_size=512,
            )
        else:
            screening_rows = ()
        resources = getattr(self, "_training_chunk_resources", None)
        close_screening = getattr(screening_rows, "close", None)
        if close_screening is not None and resources is not None:
            resources.callback(close_screening)
        screening_checkpoint_rows = max(
            8, min(128, int(OPTIONS.get("training_archive_batch_rows", 64)))
        )
        screening_status_rows = max(128, screening_checkpoint_rows * 8)
        screening_rows_done = 0
        screening_last_signature = {}
        screening_progress_end = (
            float(progress_lo) + (float(progress_hi) - float(progress_lo)) * 0.20
            if progress_enabled else None
        )
        for row in screening_rows:
            ts = float(row["ts"]); eid = row["entity_id"]
            if ts >= selection_end:
                break

            screening_rows_done += 1
            if eid in fast_edge_rows:
                fast_edge_rows[eid].append(row)

            signature = (row.get("state"), row.get("attributes_json"))
            previous_signature = screening_last_signature.get(eid)
            screening_last_signature[eid] = signature
            effective_change = (
                previous_signature is None or signature != previous_signature
            )

            if effective_change:
                activity_counts[eid] = activity_counts.get(eid, 0) + 1
                for agent in screen_target_map.get(eid, []):
                    st = archived_state(row)
                    val = target_value(st, agent["target_property"])
                    if val is None:
                        continue
                    prev = last_target_value.get(agent["id"])
                    changed = prev is None or abs(float(val) - float(prev)) > max(0.01, float(agent["deadband"]) * 0.05)
                    if changed:
                        target_action_counts[agent["id"]] += 1
                        scores = relevance_raw[agent["id"]]
                        for ceid, cts in recent_change.items():
                            if ceid == eid:
                                continue
                            age = ts - cts
                            if is_fast_reactive_agent(agent):
                                agent_window = float(OPTIONS.get("fast_precursor_on_seconds", 8) if float(val) >= 0.5 else OPTIONS.get("fast_precursor_off_seconds", 120))
                            else:
                                agent_window = precursor_window
                            if 0.0 <= age <= agent_window:
                                # Fast lights use a much sharper precursor kernel: a kitchen
                                # sensor one minute old should not outrank the dedicated stair
                                # sensor that just changed. Slow plants keep the broad window.
                                tau = float(OPTIONS.get("fast_recent_change_seconds", 3)) if is_fast_reactive_agent(agent) else max(30.0, precursor_window / 2.0)
                                scores[ceid] = scores.get(ceid, 0.0) + math.exp(-age / max(0.5, tau))
                        # One target edge can fan out across hundreds of recent context
                        # entities. Keep a checkpoint inside that one expensive row.
                        TRAINING_BUDGET.checkpoint("context_screen_target_edge")
                        last_target_value[agent["id"]] = float(val)
                recent_change[eid] = ts

            if progress_enabled and (
                screening_rows_done == 1
                or screening_rows_done % screening_status_rows == 0
            ):
                frac = min(1.0, screening_rows_done / max(1, screening_row_count))
                self.set_status(
                    progress=float(progress_lo) + (
                        float(screening_progress_end) - float(progress_lo)
                    ) * frac,
                    message=f"{progress_label}: screening context candidates",
                    work_done=screening_rows_done,
                    work_total=screening_row_count,
                    work_unit="history rows",
                    eta_source="streaming indexed history scan",
                    phase_detail="Finding causal precursors and behavioural drivers",
                )

            # archive_iter is additionally wrapped by the low-power runtime on Pi; this
            # cheap checkpoint catches one unusually expensive consumer row without
            # adding a second forced sleep every batch.
            TRAINING_BUDGET.checkpoint("context_screen_change_row")

        if screening_required:
            if close_screening is not None:
                close_screening()
            TRAINING_BUDGET.checkpoint("context_screen_complete", force=True)
        self.training_phase_timings["screening_seconds"] = round(
            time.perf_counter() - screening_wall_started, 4
        )
        self.training_phase_timings["screening_rows"] = int(screening_rows_done)

        occupancy_edge_index = {
            eid: transition_edges(fast_edge_rows.get(eid) or [], occupancy_state_bool)
            for eid in behaviour_candidates
            if "occupancy" in entity_capability_tags(eid, discovery_states.get(eid) or {})
        }
        activity_candidates = {
            eid for eid in behaviour_candidates
            if "activity" in entity_capability_tags(eid, discovery_states.get(eid) or {})
            and "distance" not in eid.lower()
        }
        fast_driver_scores = {}
        for agent in fast_agents:
            midpoint = (float(agent["min_value"]) + float(agent["max_value"])) / 2.0
            target_edges = transition_edges(
                fast_edge_rows.get(agent["target_entity"]) or [],
                lambda st, a=agent, mid=midpoint: (None if target_value(st, a["target_property"]) is None else target_value(st, a["target_property"]) >= mid),
            )
            scores = {}
            for eid, sensor_edges in occupancy_edge_index.items():
                score = balanced_presence_driver_score(sensor_edges, target_edges)
                if score > 0:
                    scores[eid] = score
            for eid in activity_candidates:
                score = numeric_activity_driver_score(fast_edge_rows.get(eid) or [], target_edges)
                if score > 0:
                    scores[eid] = max(scores.get(eid, 0.0), score)
            fast_driver_scores[agent["id"]] = scores

        for agent in screen_agents:
            raw = relevance_raw.get(agent["id"], {})
            actions_n = max(1, int(target_action_counts.get(agent["id"], 0)))
            adjusted = {}
            for eid, hit_score in raw.items():
                # hit_strength is roughly the share of target actions preceded by this
                # entity, weighted towards close-in-time changes. expected_presence is the
                # chance of seeing at least one change in the precursor window solely from
                # its normal reporting rate (Poisson approximation). Their ratio is a
                # simple temporal lift estimate.
                hit_strength = clamp(float(hit_score) / actions_n, 0.0, 1.0)
                rate = float(activity_counts.get(eid, 0)) / archive_span
                # With exponentially distributed background updates and the same
                # exp(-age/tau) precursor kernel, E[kernel] = lambda/(lambda+1/tau).
                # This is much stricter than merely asking whether an update happened
                # somewhere inside the window and strongly suppresses high-rate sensors.
                tau = float(OPTIONS.get("fast_recent_change_seconds", 3)) if is_fast_reactive_agent(agent) else max(30.0, precursor_window / 2.0)
                expected_recency = clamp(rate / max(rate + 1.0 / max(0.5, tau), 1e-9), 0.0, 1.0)
                lift = hit_strength / max(0.03, expected_recency)
                specificity = clamp((lift - 1.0) / 2.0, 0.0, 1.0)
                adjusted[eid] = hit_strength * (0.10 + 0.90 * specificity)
            peak = max(adjusted.values()) if adjusted else 0.0
            normalized = ({k: v / peak for k, v in adjusted.items()} if peak > 0 else {})
            # Edge association is deliberately merged *after* generic normalization so a
            # true one-sensor behavioural rule can reach relevance ~=1 even when geography/name based
            # precursor heuristics missed it.  This fixes ESPHome LD24xx presence radars
            # used through group/device/script automations.
            for eid, driver_score in (fast_driver_scores.get(agent["id"]) or {}).items():
                normalized[eid] = max(float(normalized.get(eid, 0.0)), float(driver_score))

            # False-activation observer evidence is feature-selection context only.
            # It must never become a reward or direct policy update. Repeated cross-area
            # suspected episodes, or an explicit user-verified episode, can keep the
            # corresponding behavioural sensor in a future compact fast-light schema so
            # the normal learner can model interactions such as:
            # local bathroom radar × hallway motion -> remain OFF.
            suppressor_scores = {}
            try:
                from automatic_correct_rewards import (
                    false_activation_suppressor_scores,
                )
                suppressor_scores = {
                    eid: float(score)
                    for eid, score in false_activation_suppressor_scores(
                        STORE, agent["id"]
                    ).items()
                    if eid in context_candidates
                }
            except Exception:
                suppressor_scores = {}
            for eid, suppressor_score in suppressor_scores.items():
                normalized[eid] = max(
                    float(normalized.get(eid, 0.0)),
                    float(suppressor_score),
                )
            if not hasattr(self.engine, "context_suppressor_relevance"):
                self.engine.context_suppressor_relevance = {}
            self.engine.context_suppressor_relevance[agent["id"]] = dict(
                suppressor_scores
            )
            self.engine.context_relevance[agent["id"]] = normalized
            # If this training revision is being rebuilt, force schema creation after the
            # precursor scores are known.
            if STORE.get_model(agent["id"]) is None:
                self.engine.models.pop(agent["id"], None)

        if progress_enabled:
            screening_end = float(progress_lo) + (float(progress_hi) - float(progress_lo)) * 0.20
            self.set_status(
                progress=screening_end,
                message=(
                    f"{progress_label}: context screening complete; replaying recorded behaviour"
                    if screening_required else
                    f"{progress_label}: persisted feature schema reused; replaying recorded behaviour"
                ),
                work_done=0,
                work_total=archive_row_count,
                work_unit="history rows",
                eta_source="measured replay throughput",
                phase_detail=(
                    f"Screened context for {len(screen_agents)} unresolved-schema agent(s); starting chronological replay"
                    if screening_required else
                    "No full context rescan required for this checkpoint; starting chronological replay"
                ),
            )
        policies = {a["id"]: self.engine.policy(a) for a in agents}
        for agent in agents:
            if agent["id"] in seeded_screen_agents:
                meta = policies[agent["id"]].selection_meta
                scores = fast_driver_scores.get(agent["id"]) or {}
                meta["causal_behaviour_scores"] = scores
                meta["causal_presence_scores"] = {eid: score for eid, score in scores.items()
                                                  if eid in occupancy_edge_index}
        from training_context_selection import select_training_context
        assessment_started = time.perf_counter()
        assessment_end = float(end_ts) - max(
            1800.0, archive_span * float(OPTIONS.get("confidence_validation_fraction", .2)))
        if assessment_end > float(start_ts):
            read_history = training_history_reader(STORE, shared_archive)
            for agent in agents:
                if select_training_context(policies[agent["id"]], agent,
                                           discovery_states, discovery_registry, STORE,
                                           float(start_ts), assessment_end,
                                           archive_reader=read_history, shared_archive=shared_archive):
                    assessment = policies[agent["id"]].selection_meta["training_context_assessment"]
                    STORE.event(agent["id"], "info", "training_context_assessed",
                                "Assessed pre-action lighting dependency and radar context before learning",
                                assessment)
        self.training_phase_timings["context_assessment_seconds"] = round(
            time.perf_counter() - assessment_started, 4)
        quality_registry = self.engine.context.resolved_registry()
        quality_memory = {}
        quality_outcomes = {}
        automation_infos_by_agent = {
            a["id"]: list(AUTOMATION_KNOWLEDGE.hints_for_target(a["target_entity"])[1] or [])
            for a in agents
        }
        benchmark_stats = {}
        frozen_benchmark_stats = {}
        frozen_chunk_stats = {}
        frozen_dwell_stats = {}
        prior_models = {}
        for a in agents:
            prior_model = STORE.get_model(a["id"]) or {} if accumulate_benchmark else {}
            prior_models[str(a["id"])] = prior_model
            aid = str(a["id"])
            identity = [list(policies[a["id"]].schema.entities), list(policies[a["id"]].actions)]
            prior_quality = prior_model.get("_training_quality_state") or {}
            quality_memory[aid] = ConditionalPatternMemory(
                len(policies[a["id"]].actions),
                prior_quality.get("memory") if prior_quality.get("identity") == identity else None,
                min_days=int(OPTIONS.get("training_pattern_min_days", 3)),
            )
            quality_outcomes[aid] = {}
            prior = (prior_model.get("_benchmark_counts") or (a.get("benchmark_detail") or {}).get("counts") or {}) if accumulate_benchmark else {}
            benchmark_stats[a["id"]] = {
                "samples": int(prior.get("samples") or 0),
                "correct": int(prior.get("correct") or 0),
                "per_action": {str(k): {"samples": int(v.get("samples") or 0), "correct": int(v.get("correct") or 0)}
                               for k, v in (prior.get("per_action") or {}).items()},
                "automation_rules": max(int(prior.get("automation_rules") or 0), len(automation_infos_by_agent[a["id"]])),
                "origin_counts": {str(k): int(v or 0) for k, v in (prior.get("origin_counts") or {}).items()},
            }
            prior_frozen = (
                prior_model.get("_frozen_holdout_counts")
                or ((a.get("benchmark_detail") or {}).get("frozen_holdout") or {}).get("counts")
                or {}
            ) if accumulate_benchmark else {}
            frozen_benchmark_stats[str(a["id"])] = empty_holdout_counts(prior_frozen)
            frozen_chunk_stats[str(a["id"])] = empty_holdout_counts()
            frozen_dwell_stats[aid] = empty_holdout_counts(
                prior_model.get("_frozen_dwell_counts") if accumulate_benchmark else None
            )

        # Stage 4 trains a tiny supervised challenger beside the established Ridge model.
        # It is deliberately tied to explicit benchmarked historical training only:
        # no periodic reward update, no live feedback mutation, no Control authority.
        persistent_session_cache = bool(
            self.worker_mode
            and OPTIONS.get("training_persistent_worker_enabled", True)
            and OPTIONS.get("training_persistent_worker_cache_enabled", True)
        )
        neural_enabled = bool(
            benchmark
            and OPTIONS.get("tiny_mlp_supervised_training_enabled", True)
            and len(agents) <= 16
        )
        neural_masks = {}
        neural_backends = {}
        neural_train_samples = {}
        neural_holdout_samples = {}
        neural_chunk_benchmark = {}
        if neural_enabled:
            import hashlib
            from observation_space import ObservationMask, select_observation_mask
            from policy_tiny_mlp import TinyMLPBackend
            from tiny_mlp_shadow import load_training_record

            registry_snapshot = self.engine.context.resolved_registry()
            agent_count = max(1, len(agents))
            configured_train_cap = max(
                64, int(OPTIONS.get("tiny_mlp_train_max_samples", 4096) or 4096)
            )
            configured_holdout_cap = max(
                64, int(OPTIONS.get("tiny_mlp_holdout_max_samples", 4096) or 4096)
            )
            # Bound total retained Python observation rows across a multi-agent pass.
            # Explicit Train normally has one agent and therefore keeps the full cap.
            train_cap = min(
                configured_train_cap, max(64, 4096 // agent_count)
            )
            holdout_cap = min(
                configured_holdout_cap, max(64, 2048 // agent_count)
            )
            hidden = tuple(
                int(x.strip()) for x in str(
                    OPTIONS.get("tiny_mlp_hidden_layers", "32,16")
                ).split(",") if x.strip()
            )
            base_seed = int(OPTIONS.get("tiny_mlp_init_seed", 1482) or 1482)
            for a in agents:
                aid = str(a["id"])
                policy = policies[aid]
                source_revision = str(
                    getattr(policy, "tournament_revision", None)
                    or getattr(policy, "model_revision", None)
                    or "unknown"
                )
                record = load_training_record(STORE, aid)
                mask = None
                if (
                    record
                    and record.get("mask")
                    and record.get("source_policy_revision") == source_revision
                ):
                    try:
                        mask = ObservationMask.from_export(record["mask"])
                    except Exception:
                        mask = None
                if mask is None:
                    mask, _diag = select_observation_mask(
                        a,
                        self.engine.state_map,
                        registry_snapshot,
                        list(getattr(policy.schema, "entities", ()) or ()),
                        relevance_scores=dict(
                            self.engine.context_relevance.get(aid) or {}
                        ),
                    )
                backend = None
                if finalize_neural:
                    if (
                        record
                        and record.get("model")
                        and record.get("source_policy_revision") == source_revision
                    ):
                        try:
                            backend = TinyMLPBackend.deserialize(
                                record["model"],
                                expected_schema_id=mask.schema_id,
                                expected_mask_id=mask.mask_id,
                                expected_feature_ids=mask.feature_ids,
                                expected_actions=policy.actions,
                                expected_horizons=policy.horizons,
                            )
                            if tuple(backend.hidden) != tuple(hidden):
                                backend = None
                        except Exception:
                            backend = None
                    if backend is None:
                        seed_material = (
                            f"{base_seed}|{aid}|{mask.schema_id}|{mask.mask_id}"
                        ).encode("utf-8")
                        seed = int.from_bytes(
                            hashlib.sha256(seed_material).digest()[:8], "big"
                        ) & 0x7FFFFFFFFFFFFFFF
                        backend = TinyMLPBackend(
                            actions=policy.actions,
                            horizons=policy.horizons,
                            feature_ids=mask.feature_ids,
                            schema_id=mask.schema_id,
                            mask_id=mask.mask_id,
                            hidden=hidden,
                            init_seed=seed,
                        )
                neural_masks[aid] = mask
                neural_backends[aid] = backend
                if persistent_session_cache:
                    identity = (
                        str(mask.schema_id), str(mask.mask_id),
                        tuple(mask.feature_ids), tuple(float(x) for x in policy.actions),
                        tuple(int(x) for x in policy.horizons), int(train_cap),
                    )
                    neural_train_samples[aid] = self._persistent_neural_train_buffer(
                        aid, identity, train_cap
                    )
                else:
                    neural_train_samples[aid] = deque(maxlen=train_cap)
                # Tournament rows remain the exact current chunk holdout so Ridge and
                # MLP are compared on identical paired examples. Only training evidence
                # is accumulated across the persistent sequence.
                neural_holdout_samples[aid] = deque(maxlen=holdout_cap)
                neural_chunk_benchmark[aid] = {
                    "samples": 0,
                    "correct": 0,
                    "per_action": {},
                }

        # Historical features are reconstructed causally as-of each requested timestamp.
        # 0.14.25 keeps two bounded incremental cursor roles (onset/anticipation and dwell
        # persistence) so chronological work advances forward instead of repeatedly
        # rebuilding selected-input history from SQLite. Prediction heads still receive
        # the exact same feature timestamp/reward semantics as before.
        horizons = sorted({h for p in policies.values() for h in p.horizons})
        watched_entities = {eid for p in policies.values() for eid in p.schema.entities}
        # Ambient pre-action photometry needs causal lamp chronology. The target
        # remains excluded from policy inputs, but must be reconstructed alongside
        # the sensor; otherwise every historical illumination value is "unknown".
        from lighting_conditions import illumination_sensor
        photometric_dependencies = {}
        for a in agents:
            p = policies[a["id"]]
            if (getattr(p.schema, "feature_contract_version", 0) >= 4
                    and a.get("target_property") == "power"
                    and is_fast_reactive_agent(a)
                    and any(illumination_sensor(e, discovery_states.get(e)) for e in p.schema.entities)):
                photometric_dependencies[str(a["id"])] = (a["target_entity"],)
                watched_entities.add(a["target_entity"])
        # Fast-light anchor/dwell semantics repeatedly ask for directional edges from a
        # tiny subset of the selected schema. Preindex exactly those sources in Stage 2.
        edge_entities = set()
        for policy in policies.values():
            meta = dict(getattr(policy, "selection_meta", {}) or {})
            primary = (
                meta.get("primary_occupancy_sensor")
                or meta.get("primary_local_sensor")
                or next(iter(meta.get("primary_local_sensors") or ()), None)
            )
            if primary:
                edge_entities.add(str(primary))
            edge_entities.update(
                str(eid) for eid in (meta.get("upstream_sensors") or ()) if eid
            )
        # The chronological driver loop consumes only target transitions. Historical
        # context is reconstructed independently by SQLiteTemporalTracker at the exact
        # causal timestamps requested by policy.features()/observation_as_of(). Feeding
        # watched sensor rows through this outer loop therefore only deserialized rows
        # that immediately hit `if not agents_for_target: continue`. On chatty radar,
        # illuminance and air-quality inputs that can dominate a seven-day Pi replay.
        replay_entities = set(target_map.keys())
        self._require_agent_history(watched_entities | replay_entities, logical_start_ts, end_ts)
        self.training_phase_timings.update({
            "replay_stream_contract": "target_only_driver_v1",
            "target_entities": len(replay_entities),
            "context_entities_reconstructed_by_trackers": len(watched_entities),
            "legacy_outer_stream_entity_count": len(set(watched_entities) | set(target_map.keys())),
        })
        use_shared_driver = _can_stream_frozen_history(shared_archive, replay_entities, scan_start_ts, end_ts)
        self.training_phase_timings["replay_driver_source"] = (
            "frozen_shared_archive" if use_shared_driver else "generation"
        )
        rows = (training_driver_rows(STORE, shared_archive, scan_start_ts, end_ts, replay_entities,
                                     timings=self.training_phase_timings)
                if use_shared_driver else STORE.archive_iter(
                    scan_start_ts, end_ts, replay_entities, chunk_size=256,
                ))
        # Separate onset/anticipation and dwell-persistence cursors. 0.14.24 used one
        # mutable as-of tracker for both roles, so persistence sampling near the end of a
        # dwell was immediately followed by a rewind to the next action's precursor.
        # Incremental cursors stay forward-moving far more often when these roles do not
        # fight over one timestamp.
        replay_cache_rows = int(
            OPTIONS.get("training_replay_ram_cache_rows", 8192) or 0
        )
        replay_cache_entry_rows = int(
            OPTIONS.get("training_replay_ram_cache_entry_rows", 1024) or 1024
        )
        home_cache_entries = int(
            OPTIONS.get("training_home_context_cache_entries", 32) or 0
        )
        home_cache_units = int(
            OPTIONS.get("training_home_context_cache_units", 8192) or 0
        )
        feature_cache_entries = int(
            OPTIONS.get("training_feature_snapshot_cache_entries", 512) or 0
        )
        feature_cache_units = int(
            OPTIONS.get("training_feature_snapshot_cache_units", 65536) or 0
        )
        if self.worker_mode:
            # 0.14.96 receives a bounded RAM-first resource profile from the parent
            # supervisor. Cache capacity is a performance hint only: causal replay,
            # labels, rewards and model publication are unchanged. Direct worker/test
            # invocation without a profile falls back to the former conservative caps.
            replay_cache_rows = int(OPTIONS.get(
                "training_worker_effective_replay_cache_rows",
                min(replay_cache_rows, 4096),
            ) or 0)
            replay_cache_entry_rows = int(OPTIONS.get(
                "training_worker_effective_replay_cache_entry_rows",
                min(replay_cache_entry_rows, 512),
            ) or 512)
            home_cache_entries = int(OPTIONS.get(
                "training_worker_effective_home_context_cache_entries",
                min(home_cache_entries, 8),
            ) or 0)
            home_cache_units = int(OPTIONS.get(
                "training_worker_effective_home_context_cache_units",
                min(home_cache_units, 2048),
            ) or 0)
            feature_cache_entries = int(OPTIONS.get(
                "training_worker_effective_feature_snapshot_cache_entries",
                min(feature_cache_entries, 64),
            ) or 0)
            feature_cache_units = int(OPTIONS.get(
                "training_worker_effective_feature_snapshot_cache_units",
                min(feature_cache_units, 8192),
            ) or 0)

        persistent_cache = persistent_session_cache
        replay_query_cache = (
            self._persistent_replay_query_cache if persistent_cache else None
        )
        if replay_query_cache is None:
            replay_query_cache = ReplayQueryCache(
                max_rows=replay_cache_rows,
                max_entry_rows=replay_cache_entry_rows,
                copy_rows=not persistent_cache,
            )
            if persistent_cache:
                self._persistent_replay_query_cache = replay_query_cache
        # RoomBelief/AdaptivePresence reconstruction is identical for trackers that ask
        # for the same causal home state. Share only immutable exact-as-of snapshots; the
        # onset and persistence cursors still own separate mutable tracker/model state.
        replay_home_context_cache = (
            self._persistent_home_context_cache if persistent_cache else None
        )
        if replay_home_context_cache is None:
            replay_home_context_cache = HistoricalContextCache(
                max_entries=home_cache_entries,
                max_units=home_cache_units,
            )
            if persistent_cache:
                self._persistent_home_context_cache = replay_home_context_cache
        context_cache_contract = "|".join(sorted({
            "policy:%s:schema:%s:dims:%s:feature:%s" % (
                int(getattr(policy, "VERSION", 0) or 0),
                int(getattr(policy.schema, "VERSION", 0) or 0),
                int(getattr(policy, "dims", 0) or 0),
                int(
                    (getattr(policy, "selection_meta", {}) or {}).get(
                        "feature_contract_version", 0
                    ) or 0
                ),
            )
            for policy in policies.values()
        }))
        # Exact feature snapshots are immutable and keyed by policy/schema/mask plus
        # the exact causal source revision and Home Context revision. In a persistent
        # worker those contracts remain authoritative across logical chunk boundaries,
        # so retain the bounded LRU for the whole selected-agent sequence instead of
        # throwing it away every 6 h. A capacity change starts a fresh cache.
        feature_snapshot_cache_reused = False
        feature_snapshot_cache = (
            getattr(self, "_persistent_feature_snapshot_cache", None)
            if persistent_cache else None
        )
        if feature_snapshot_cache is not None and (
            int(getattr(feature_snapshot_cache, "max_entries", -1))
                != int(feature_cache_entries)
            or int(getattr(feature_snapshot_cache, "max_units", -1))
                != int(feature_cache_units)
        ):
            feature_snapshot_cache = None
        if feature_snapshot_cache is None:
            feature_snapshot_cache = HistoricalFeatureSnapshotCache(
                max_entries=feature_cache_entries,
                max_units=feature_cache_units,
            )
            if persistent_cache:
                self._persistent_feature_snapshot_cache = feature_snapshot_cache
        else:
            feature_snapshot_cache_reused = True
        feature_snapshot_cache_baseline = feature_snapshot_cache.status()

        replay_connection = None
        if persistent_cache:
            replay_connection = self._persistent_replay_sqlite_connection
            if replay_connection is None:
                replay_connection = STORE.open_archive_reader()
                sqlite_cache_mb = max(2, min(128, int(OPTIONS.get(
                    "training_worker_effective_sqlite_cache_mb",
                    OPTIONS.get("training_sqlite_cache_mb", 32),
                ) or 32)))
                replay_connection.execute(f"PRAGMA cache_size=-{sqlite_cache_mb * 1024}")
                self._persistent_replay_sqlite_connection = replay_connection

        # 0.14.111 materializes only this selected agent's causal replay sources.  Target
        # rows drive the outer loop; policy schema entities and admitted Home Context
        # sources are the only entity_history streams repeatedly reconstructed by the
        # temporal trackers.  Priority ordering keeps target/schema entities in RAM first
        # when a chatty home exceeds the adaptive budget.
        ram_budget_mb = int(
            OPTIONS.get("training_ram_replay_index_mb", 192) or 0
        )
        if self.worker_mode:
            ram_budget_mb = int(OPTIONS.get(
                "training_worker_effective_ram_replay_index_mb",
                min(ram_budget_mb, 32),
            ) or 0)
        home_replay_entities = list(self.engine.context.relevant_entities())
        ordered_ram_entities = list(dict.fromkeys([
            *sorted(target_map.keys()),
            *sorted(edge_entities),
            *sorted(watched_entities),
            *home_replay_entities,
        ]))
        ram_guard_seconds = max(
            30.0,
            max([float(value) for value in horizons] or [0.0]),
            float(OPTIONS.get("temporal_long_seconds", 300) or 300),
            float(OPTIONS.get("fast_precursor_off_seconds", 120) or 120),
        )
        ram_logical_start = min(
            float(logical_start_ts),
            float(long_memory_recent_start_ts)
            if long_memory_recent_start_ts is not None
            else float(logical_start_ts),
        )
        ram_cover_start = max(0.0, ram_logical_start - ram_guard_seconds)
        ram_cover_end = max(
            float(end_ts),
            float(long_memory_reference_end_ts)
            if long_memory_reference_end_ts is not None
            else float(end_ts),
        )
        ram_replay_index = (
            self._persistent_ram_replay_index if persistent_cache else None
        )
        ram_index_reused = bool(
            ram_replay_index is not None
            and ram_replay_index.covers(ram_cover_start, ram_cover_end)
            and set(ordered_ram_entities).issubset(
                set(ram_replay_index.requested_entities)
            )
        )
        if not ram_index_reused:
            ram_replay_index = None
        ram_index_started = time.perf_counter()
        if ram_replay_index is None and ram_budget_mb > 0 and ordered_ram_entities:
            index_connection = replay_connection
            owns_index_connection = False
            if index_connection is None:
                index_connection = STORE.open_archive_reader()
                owns_index_connection = True
            try:
                ram_replay_index = RAMReplayIndex.build(
                    index_connection,
                    ordered_ram_entities,
                    ram_cover_start,
                    ram_cover_end,
                    max_bytes=ram_budget_mb * 1024 * 1024,
                    shared_archive=shared_archive,
                )
            finally:
                if owns_index_connection:
                    index_connection.close()
            if persistent_cache:
                self._persistent_ram_replay_index = ram_replay_index
        ram_index_construction_seconds = (
            0.0 if ram_index_reused
            else time.perf_counter() - ram_index_started
        )
        self.training_ram_replay_index_status = (
            ram_replay_index.status() if ram_replay_index is not None else {
                "contract": RAMReplayIndex.CONTRACT,
                "requested_entities": len(ordered_ram_entities),
                "indexed_entities": 0,
                "fallback_entities": len(ordered_ram_entities),
                "rows": 0,
                "max_bytes": max(0, ram_budget_mb) * 1024 * 1024,
                "estimated_bytes": 0,
                "actual_bytes": 0,
                "budget_exhausted": False,
                "disabled": True,
            }
        )
        self.training_ram_replay_index_status["reused"] = bool(ram_index_reused)
        self.training_phase_timings.update({
            "ram_index_construction_seconds": round(
                float(ram_index_construction_seconds), 4
            ),
            "ram_replay_estimated_bytes": int(
                self.training_ram_replay_index_status.get("estimated_bytes") or 0
            ),
            "ram_replay_actual_bytes": int(
                self.training_ram_replay_index_status.get("actual_bytes") or 0
            ),
            "ram_replay_entities": int(
                self.training_ram_replay_index_status.get("indexed_entities") or 0
            ),
            "ram_replay_rows": int(
                self.training_ram_replay_index_status.get("rows") or 0
            ),
            "ram_replay_fallback": bool(
                self.training_ram_replay_index_status.get("fallback_entities")
            ),
            "ram_replay_fallback_entities": int(
                self.training_ram_replay_index_status.get("fallback_entities") or 0
            ),
            "ram_replay_index_reused": bool(ram_index_reused),
        })


        transition_edge_index = (
            self._persistent_transition_edge_index if persistent_cache else None
        )
        edge_index_reused = bool(
            transition_edge_index is not None
            and transition_edge_index.covers(ram_cover_start, ram_cover_end)
            and set(edge_entities).issubset(
                set(getattr(transition_edge_index, "requested_entities", ()) or ())
            )
        )
        if not edge_index_reused:
            transition_edge_index = None

        edge_index_started = time.perf_counter()
        edge_builder = getattr(SQLiteTemporalTracker, "build_transition_edge_index", None)
        if (
            transition_edge_index is None
            and edge_entities
            and callable(edge_builder)
        ):
            transition_edge_index = edge_builder(
                STORE,
                edge_entities,
                ram_cover_start,
                ram_cover_end,
                ram_replay_index=ram_replay_index,
                connection=replay_connection,
                shared_archive=shared_archive,
            )
            if persistent_cache:
                self._persistent_transition_edge_index = transition_edge_index
        # Keep the full-window sparse index persistent; only dense overflows get
        # a bounded chunk overlay. Never retain one chunk's incomplete coverage as
        # the index for a later chunk.
        if transition_edge_index is not None:
            overlay = getattr(transition_edge_index, "for_chunk", None)
            if callable(overlay):
                transition_edge_index = overlay(
                    STORE, start_ts, end_ts, connection=replay_connection,
                    shared_archive=shared_archive,
                )
        edge_index_construction_seconds = (
            0.0 if edge_index_reused and not getattr(transition_edge_index, "chunk_overlay", False)
            else time.perf_counter() - edge_index_started
        )
        self.training_transition_edge_index_status = (
            transition_edge_index.status()
            if transition_edge_index is not None
            else {
                "contract": "observation_transition_edge_index_v1",
                "requested_entities": len(edge_entities),
                "indexed_entities": 0,
                "fallback_entities": len(edge_entities),
                "source_rows": 0,
                "estimated_bytes": 0,
                "disabled": not bool(edge_entities),
            }
        )
        self.training_transition_edge_index_status["reused"] = bool(
            edge_index_reused
        )
        self.training_phase_timings.update({
            "transition_edge_index_construction_seconds": round(
                float(edge_index_construction_seconds), 4
            ),
            "transition_edge_entities": int(
                self.training_transition_edge_index_status.get("indexed_entities") or 0
            ),
            "transition_edge_source_rows": int(
                self.training_transition_edge_index_status.get("source_rows") or 0
            ),
            "transition_edge_estimated_bytes": int(
                self.training_transition_edge_index_status.get("estimated_bytes") or 0
            ),
            "transition_edge_fallback_entities": int(
                self.training_transition_edge_index_status.get("fallback_entities") or 0
            ),
            "transition_edge_index_reused": bool(edge_index_reused),
        })

        tracker_init_started = time.perf_counter()
        timeline = SQLiteTemporalTracker(
            STORE, watched_entities, self.engine.context, start_ts, end_ts,
            query_cache=replay_query_cache,
            home_context_cache=replay_home_context_cache,
            context_cache_contract=context_cache_contract,
            connection=replay_connection,
            ram_replay_index=ram_replay_index,
            transition_edge_index=transition_edge_index,
            shared_archive=getattr(self.engine, "shared_training_archive", None),
        )
        home_statistics = self._training_home_statistics(
            timeline.conn, ram_cover_start, ram_cover_end, persistent_cache, ram_replay_index)
        timeline.home_statistics = home_statistics
        self.training_phase_timings['causal_home_statistics'] = home_statistics.status()
        persistence_timeline = SQLiteTemporalTracker(
            STORE, watched_entities, self.engine.context, start_ts, end_ts,
            query_cache=replay_query_cache,
            home_context_cache=replay_home_context_cache,
            context_cache_contract=context_cache_contract,
            connection=replay_connection,
            ram_replay_index=ram_replay_index,
            transition_edge_index=transition_edge_index,
            shared_archive=getattr(self.engine, "shared_training_archive", None),
            home_statistics=home_statistics,
        )
        self.training_phase_timings["tracker_init_seconds"] = round(
            time.perf_counter() - tracker_init_started, 6
        )

        if neural_enabled:
            from observation_space import observation_as_of

        def neural_observation(agent, tracker, sample_ts, home_forecast=None):
            if not neural_enabled:
                return None
            mask = neural_masks.get(str(agent["id"]))
            if mask is None:
                return None
            raw = observation_as_of(
                mask,
                tracker.state_map,
                tracker,
                float(sample_ts),
                agent,
                home_forecast=home_forecast,
                compact=True,
            )
            # Historical supervised queues only consume feature order + dense values.
            # Do not retain the live-debug sparse map, missing-id list and repeated
            # Python float/list structures for thousands of samples. The mask tuple is
            # shared and float32 arrays cut retained sample memory by an order of magnitude
            # without changing the numeric inputs seen by TinyMLPBackend.
            return {
                "feature_ids": mask.feature_ids,
                "values": raw.get("values"),
            }


        feature_snapshot_namespaces = {}
        feature_snapshot_entities = {}
        for _agent in agents:
            _aid = str(_agent["id"])
            _policy = policies[_aid]
            _mask = neural_masks.get(_aid)
            _schema_entities = tuple(
                str(eid) for eid in (getattr(_policy.schema, "entities", ()) or ())
            )
            _mask_entities = tuple(
                str(eid) for eid in (
                    getattr(_mask, "selected_entities", ()) or ()
                )
            )
            feature_snapshot_entities[_aid] = tuple(dict.fromkeys(
                [*_schema_entities, *_mask_entities, *photometric_dependencies.get(_aid, ())]
            ))
            feature_snapshot_namespaces[_aid] = (
                "historical_training_feature_snapshot_v1",
                int(getattr(_policy, "VERSION", 0) or 0),
                int(getattr(_policy.schema, "VERSION", 0) or 0),
                int(getattr(_policy, "dims", 0) or 0),
                int(getattr(
                    _policy.schema, "feature_contract_version", 0
                ) or 0),
                _schema_entities,
                str(_agent.get("target_entity") or ""),
                str(_agent.get("target_property") or ""),
                str(_agent.get("additional_signal")),
                (
                    str(getattr(_mask, "schema_id", "") or ""),
                    str(getattr(_mask, "mask_id", "") or ""),
                    tuple(getattr(_mask, "feature_ids", ()) or ()),
                ) if _mask is not None else None,
                context_cache_contract,
            )

        feature_snapshot_cache_enabled = bool(
            feature_cache_entries > 0 and feature_cache_units > 0
        )

        def feature_snapshot_cache_diagnostics():
            status = dict(feature_snapshot_cache.status())
            baseline = dict(feature_snapshot_cache_baseline or {})
            counter_keys = (
                "hits", "misses", "duplicate_hits", "puts", "evictions",
                "builds", "neural_builds", "unique_feature_timestamps",
                "unique_feature_timestamp_overflow",
            )
            chunk = {
                key: max(
                    0,
                    int(status.get(key) or 0) - int(baseline.get(key) or 0),
                )
                for key in counter_keys
            }
            chunk["build_seconds"] = round(
                max(
                    0.0,
                    float(status.get("build_seconds") or 0.0)
                    - float(baseline.get("build_seconds") or 0.0),
                ),
                6,
            )
            requests = int(chunk["hits"]) + int(chunk["misses"])
            chunk["hit_rate"] = (
                float(chunk["hits"]) / requests if requests else None
            )
            status["session_persistent"] = bool(persistent_cache)
            status["session_reused"] = bool(feature_snapshot_cache_reused)
            status["chunk"] = chunk
            return status

        def historical_feature_snapshot(
            agent, policy, tracker, sample_ts, *, include_neural=False
        ):
            aid = str(agent["id"])
            sample_ts = float(sample_ts)
            tracker.advance(sample_ts)
            if not feature_snapshot_cache_enabled:
                build_started = time.perf_counter()
                features, _, meta = policy.features(
                    tracker.state_map,
                    tracker.history,
                    at_ts=sample_ts,
                )
                compact_meta = {
                    "home_forecast": dict(
                        (meta or {}).get("home_forecast") or {}
                    ),
                    "home_known": bool((meta or {}).get("home_known")),
                    "reconstruction_complete": bool(
                        (meta or {}).get("reconstruction_complete", True)
                    ),
                }
                neural = None
                if include_neural:
                    neural = neural_observation(
                        agent,
                        tracker,
                        sample_ts,
                        home_forecast=compact_meta["home_forecast"],
                    )
                feature_snapshot_cache.record_build(
                    time.perf_counter() - build_started,
                    neural=bool(neural is not None),
                )
                return dict(features), compact_meta, neural

            source_revision = tracker.feature_snapshot_revision(
                feature_snapshot_entities.get(aid, ()),
                sample_ts,
            )
            cache_key = (
                feature_snapshot_namespaces[aid],
                source_revision,
            )
            cached = feature_snapshot_cache.get(cache_key)
            if cached is not None:
                features, compact_meta, neural = cached.restore()
                if include_neural and neural is None:
                    neural = neural_observation(
                        agent,
                        tracker,
                        sample_ts,
                        home_forecast=compact_meta["home_forecast"],
                    )
                    upgraded = HistoricalFeatureSnapshot.capture(
                        features,
                        compact_meta,
                        neural,
                    )
                    feature_snapshot_cache.record_neural_build()
                    feature_snapshot_cache.put(
                        cache_key,
                        upgraded,
                        timestamp=sample_ts,
                    )
                    return upgraded.restore()
                return features, compact_meta, neural

            build_started = time.perf_counter()
            features, _, meta = policy.features(
                tracker.state_map,
                tracker.history,
                at_ts=sample_ts,
            )
            # Current training consumers require only the causal Home Context payload
            # from feature meta. Do not retain the large per-entity debug/audit structure
            # in every cache entry.
            compact_meta = {
                "home_forecast": dict((meta or {}).get("home_forecast") or {}),
                "home_known": bool((meta or {}).get("home_known")),
                "reconstruction_complete": bool(
                    (meta or {}).get("reconstruction_complete", True)
                ),
            }
            neural = None
            if include_neural:
                neural = neural_observation(
                    agent,
                    tracker,
                    sample_ts,
                    home_forecast=compact_meta["home_forecast"],
                )
            snapshot = HistoricalFeatureSnapshot.capture(
                features,
                compact_meta,
                neural,
            )
            feature_snapshot_cache.record_build(
                time.perf_counter() - build_started,
                neural=bool(neural is not None),
            )
            feature_snapshot_cache.put(
                cache_key,
                snapshot,
                timestamp=sample_ts,
            )
            # Return private mutable copies on misses too, matching cache-hit behavior.
            return snapshot.restore()

        pending = {}
        last_value = {}
        new_count = 0
        continuation_seed_target_rows = 0
        continuation_seed_agents = 0

        # Replay used to commit one SQLite transaction per completed dwell. Keep the same
        # uniqueness semantics, but a persistent selected-agent worker now loads durable
        # ids once per sequence instead of rebuilding the growing set every 6 h chunk.
        dedup_load_started = time.perf_counter()
        existing_experience_ids = {}
        chunk_seen_experience_ids = {}
        dedup_db_loads = 0
        dedup_cache_hits = 0
        for agent in agents:
            aid = str(agent["id"])
            if persistent_cache:
                ids, reused = self._persistent_experience_ids_for(
                    aid, STORE.historical_experience_target_ids
                )
                dedup_cache_hits += int(reused)
                dedup_db_loads += int(not reused)
                existing_experience_ids[aid] = ids
                chunk_seen_experience_ids[aid] = set()
            else:
                existing_experience_ids[aid] = (
                    STORE.historical_experience_target_ids(aid)
                )
        self.training_phase_timings.update({
            "experience_dedup_load_seconds": round(
                time.perf_counter() - dedup_load_started, 6
            ),
            "experience_dedup_db_loads": int(dedup_db_loads),
            "experience_dedup_cache_hits": int(dedup_cache_hits),
            "experience_dedup_cached_ids": sum(
                len(ids) for ids in existing_experience_ids.values()
            ),
        })

        provenance_loader = getattr(STORE, "historical_replay_provenance", None)
        worker_provenance = (not callable(provenance_loader)
                             and getattr(STORE, "training_worker_process", False))
        if worker_provenance:
            def provenance_loader(lo, hi, entities):
                return replay_window_provenance(
                    STORE, lo, hi, entities, getattr(self.engine, "shared_training_archive", None),
                )
        provenance_started = time.perf_counter()
        provenance_diag = {
            "reused": False, "db_loads": 0, "loaded_rows": 0, "cached_rows": 0,
        }
        if callable(provenance_loader):
            if persistent_cache:
                replay_provenance, provenance_diag = (
                    self._persistent_replay_provenance_for(
                        provenance_loader, start_ts, end_ts, target_map.keys()
                    )
                )
            else:
                replay_provenance = provenance_loader(
                    start_ts, end_ts, target_map.keys()
                )
                provenance_diag = {
                    "reused": False,
                    "db_loads": 1,
                    "loaded_rows": len(replay_provenance or {}),
                    "cached_rows": len(replay_provenance or {}),
                }
        else:
            replay_provenance = {}
        self.training_phase_timings.update({
            "provenance_load_seconds": round(
                time.perf_counter() - provenance_started, 6
            ),
            "provenance_db_loads": int(provenance_diag.get("db_loads") or 0),
            "provenance_cache_hits": int(bool(provenance_diag.get("reused"))),
            "provenance_loaded_rows": int(
                provenance_diag.get("loaded_rows") or 0
            ),
            "provenance_cached_rows": int(
                provenance_diag.get("cached_rows") or 0
            ),
        })
        experience_batch = []
        experience_batch_rows = max(
            8, min(512, int(OPTIONS.get("training_experience_batch_rows", 256)))
        )

        def flush_experience_batch(force=False):
            if not experience_batch:
                return 0
            if not force and len(experience_batch) < experience_batch_rows:
                return 0
            batch = list(experience_batch)
            accepted = [
                row for row in batch
                if str((row.get("_provenance") or {}).get("origin") or "unknown") != "own_command"
            ]
            expected_inserted = len(accepted)
            writable = accepted if worker_provenance else batch
            inserted = run_storage_write(STORE,
                lambda: STORE.add_historical_experiences_batch(writable),
                self.stop_event, self.job_cancel_event) if writable else 0
            if inserted != expected_inserted:
                # A concurrent duplicate would make the in-memory policy diverge from the
                # durable audit log. Abort rather than silently checkpoint inconsistent
                # learning. The single-heavy-job contract should make this unreachable.
                raise RuntimeError(
                    f"Historical experience batch mismatch: inserted {inserted}/{expected_inserted}"
                )
            if persistent_cache and inserted:
                for row in accepted:
                    existing_experience_ids.setdefault(
                        str(row["agent_id"]), set()
                    ).add(int(row["target_history_id"]))
            experience_batch.clear()
            TRAINING_BUDGET.checkpoint("historical_experience_batch_flush", force=True)
            return inserted

        heldout_updates = DeferredUpdates(policies)
        validation_fraction = clamp(float(OPTIONS.get("confidence_validation_fraction", 0.20)), 0.05, 0.40)
        validation_span = max(1800.0, (float(end_ts) - float(start_ts)) * validation_fraction)
        validation_start = max(float(start_ts), float(end_ts) - validation_span)

        # Keep the established prequential test-then-learn validation intact, but also
        # freeze Ridge exactly at the train/validation boundary. The frozen snapshot is
        # read-only and never receives validation updates; it therefore measures genuine
        # future generalization while the live policy remains free to adapt prequentially.
        frozen_policy_snapshots = {}
        frozen_boundary_captured = False

        def capture_frozen_validation_boundary():
            nonlocal frozen_boundary_captured
            if frozen_boundary_captured:
                return
            for frozen_agent in agents:
                frozen_aid = str(frozen_agent["id"])
                for head in policies[frozen_agent["id"]].heads.values():
                    if getattr(head, "state_classifier", None) and head.state_classifier.pending:
                        head.state_classifier.fit()
                frozen_policy_snapshots[frozen_aid] = FrozenRidgeSnapshot(
                    policies[frozen_agent["id"]]
                )
            frozen_boundary_captured = True

        training_audits = {}
        for a in agents:
            aid = str(a["id"])
            prior_audit = (
                (prior_models.get(aid) or {}).get("_training_balance_audit_state")
                if accumulate_benchmark else None
            )
            audit = TrainingBalanceAudit(a, policies[a["id"]], prior_state=prior_audit)
            audit.begin_chunk()
            training_audits[aid] = audit

        def _publish_temporal_replay_stats():
            onset = timeline.stats()
            persistence = persistence_timeline.stats()
            numeric = (
                "advances", "same_ts_hits", "forward_advances", "bulk_rebuilds",
                "rewinds", "sql_queries", "rows_loaded", "home_rebuilds",
                "home_render_executes", "home_context_cache_hits",
                "home_context_cache_misses", "legacy_asof_queries_estimate",
                "ram_index_lookups", "ram_index_rows", "sqlite_fallback_lookups", "shared_history_lookups",
                "shared_history_delta_pages", "shared_feature_lookups",
                "transition_edge_index_lookups", "transition_edge_index_hits",
                "transition_edge_index_fallbacks", "transition_edge_cursor_rewinds",
                "transition_edge_rows_applied",
                "transition_edge_scan_rows_avoided_estimate",
            )
            totals = {
                key: int(onset.get(key) or 0) + int(persistence.get(key) or 0)
                for key in numeric
            }
            legacy = totals["legacy_asof_queries_estimate"]
            totals["query_reduction_ratio"] = (
                max(0.0, 1.0 - totals["sql_queries"] / legacy) if legacy else None
            )
            self.training_phase_timings.update({
                'causal_home_statistics': home_statistics.status(),
                "ram_replay_lookup_seconds": round(
                    float(onset.get("ram_index_lookup_seconds") or 0.0)
                    + float(persistence.get("ram_index_lookup_seconds") or 0.0),
                    6,
                ),
                "sqlite_fallback_seconds": round(
                    float(onset.get("sqlite_fallback_seconds") or 0.0)
                    + float(persistence.get("sqlite_fallback_seconds") or 0.0),
                    6,
                ),
                "ram_replay_lookups": int(totals.get("ram_index_lookups") or 0),
                "sqlite_fallback_lookups": int(
                    totals.get("sqlite_fallback_lookups") or 0
                ),
                "transition_edge_index_lookups": int(
                    totals.get("transition_edge_index_lookups") or 0
                ),
                "transition_edge_index_hits": int(
                    totals.get("transition_edge_index_hits") or 0
                ),
                "transition_edge_index_fallbacks": int(
                    totals.get("transition_edge_index_fallbacks") or 0
                ),
                "transition_edge_cursor_rewinds": int(
                    totals.get("transition_edge_cursor_rewinds") or 0
                ),
                "transition_edge_rows_applied": int(
                    totals.get("transition_edge_rows_applied") or 0
                ),
                "transition_edge_scan_rows_avoided_estimate": int(
                    totals.get("transition_edge_scan_rows_avoided_estimate") or 0
                ),
            })
            feature_cache_status = feature_snapshot_cache_diagnostics()
            self.training_feature_snapshot_cache_status = dict(
                feature_cache_status
            )
            feature_cache_chunk = dict(feature_cache_status.get("chunk") or {})
            self.training_phase_timings.update({
                # Preserve the old per-chunk meaning of these counters even though the
                # physical cache now survives across a persistent worker sequence.
                "feature_snapshot_unique_timestamps": int(
                    feature_cache_chunk.get("unique_feature_timestamps") or 0
                ),
                "feature_snapshot_cache_hits": int(
                    feature_cache_chunk.get("hits") or 0
                ),
                "feature_snapshot_cache_misses": int(
                    feature_cache_chunk.get("misses") or 0
                ),
                "feature_snapshot_duplicate_hits": int(
                    feature_cache_chunk.get("duplicate_hits") or 0
                ),
                "feature_snapshot_builds": int(
                    feature_cache_chunk.get("builds") or 0
                ),
                "feature_snapshot_build_seconds": float(
                    feature_cache_chunk.get("build_seconds") or 0.0
                ),
                "feature_snapshot_session_reused": bool(
                    feature_snapshot_cache_reused
                ),
                "feature_snapshot_session_hits_total": int(
                    feature_cache_status.get("hits") or 0
                ),
                "feature_snapshot_session_builds_total": int(
                    feature_cache_status.get("builds") or 0
                ),
            })
            self.temporal_replay_stats = {
                # Preserve the established incremental replay contract: 0.14.79 changes
                # only how duplicate rendered home contexts are reused across cursors.
                "contract": "incremental_bulk_v1",
                "home_context_contract": "shared_immutable_v1",
                "onset": onset,
                "persistence": persistence,
                "totals": totals,
                "home_context_cache": replay_home_context_cache.status(),
                "feature_snapshot_cache": feature_cache_status,
                "ram_replay_index": (
                    ram_replay_index.status()
                    if ram_replay_index is not None
                    else dict(self.training_ram_replay_index_status or {})
                ),
                "transition_edge_index": (
                    transition_edge_index.status()
                    if transition_edge_index is not None
                    else dict(self.training_transition_edge_index_status or {})
                ),
                "ram_index_lookup_seconds": round(
                    float(onset.get("ram_index_lookup_seconds") or 0.0)
                    + float(persistence.get("ram_index_lookup_seconds") or 0.0),
                    6,
                ),
                "sqlite_fallback_seconds": round(
                    float(onset.get("sqlite_fallback_seconds") or 0.0)
                    + float(persistence.get("sqlite_fallback_seconds") or 0.0),
                    6,
                ),
                "continuation": {
                    "contract": "stateful_chunk_continuation_v1",
                    "enabled": bool(scan_start_ts > logical_start_ts + 0.5),
                    "logical_start_ts": logical_start_ts,
                    "scan_start_ts": scan_start_ts,
                    "end_ts": float(end_ts),
                    "overlap_seconds_avoided": max(
                        0.0, scan_start_ts - logical_start_ts
                    ),
                    "seed_target_rows_scanned": int(
                        continuation_seed_target_rows
                    ),
                    "seed_agents": int(continuation_seed_agents),
                },
            }
            return self.temporal_replay_stats

        def _primary_occupancy_sensor(policy):
            meta = policy.selection_meta or {}
            # Stored policies can predate the discrete-vs-numeric occupancy fix.
            # Never interpret numeric distance/energy as binary presence edges.
            for eid in (
                meta.get("primary_occupancy_sensor"),
                meta.get("primary_local_sensor"),
                *(meta.get("primary_local_sensors") or ()),
            ):
                if eid and is_discrete_occupancy_entity(eid):
                    return eid
            return None

        def _fast_anchor(agent, policy, action_value, action_ts, tracker=None):
            tracker = tracker or timeline
            if not is_fast_reactive_agent(agent):
                return float(action_ts), None
            positive = float(action_value) >= 0.5
            def eligible_anchor(edge, sensor=None, numeric_threshold=None):
                if edge is not None and sensor:
                    tracker.advance(float(edge))
                    state = tracker.state_map.get(sensor) or {}
                    if numeric_threshold is not None:
                        try:
                            value = float(state.get("state"))
                            visible = value > numeric_threshold if positive else value < numeric_threshold
                        except (ValueError, TypeError):
                            visible = False
                    else:
                        from context import occupancy_state_bool
                        visible = occupancy_state_bool(state) is positive
                    # An event-time edge can precede its received-time visibility.
                    # Sampling that point would teach OFF from the prior occupant's
                    # ON context (and falsely penalize a correct vacancy OFF).
                    if not visible:
                        return float(action_ts)
                if positive and edge is not None:
                    from lighting_conditions import lighting_context
                    tracker.advance(float(edge))
                    if lighting_context(policy.selection_meta, tracker.state_map, tracker.current_ts, tracker.history).get("need") is not True:
                        return float(action_ts)
                return float(edge if edge is not None else action_ts)
            window = float(OPTIONS.get(
                "fast_precursor_on_seconds" if positive else "fast_precursor_off_seconds",
                8 if positive else 120,
            ))
            # Numeric HA automations are threshold crossings (e.g. ON >22, OFF <12
            # sustained 3 s), not zero/nonzero occupancy transitions.
            pair = paired_numeric_baseline(policy.selection_meta)
            if pair is not None:
                edge = threshold_event(
                    tracker, pair["sensor"], action_ts - window, action_ts,
                    pair["on_threshold"] if positive else pair["off_threshold"],
                    above=positive,
                    hold_seconds=pair["on_hold"] if positive else pair["off_hold"],
                    latest=True,
                )
                if edge is not None:
                    return eligible_anchor(edge, pair["sensor"],
                        pair["on_threshold"] if positive else pair["off_threshold"]), None
            primary = _primary_occupancy_sensor(policy)
            local_ts = (
                tracker.directional_transition_before(primary, action_ts, positive, window)
                if primary else None
            )
            upstream_ts = None
            if positive:
                for eid in (policy.selection_meta or {}).get("upstream_sensors") or []:
                    # Weak upstream anticipation is legal only for discrete occupancy.
                    # A distance sensor's 0->positive crossing is not an arrival.
                    if not is_discrete_occupancy_entity(eid):
                        continue
                    ts = tracker.directional_transition_before(
                        eid, action_ts, True, window
                    )
                    if ts is not None and (upstream_ts is None or ts > upstream_ts):
                        upstream_ts = ts
            local_anchor = eligible_anchor(local_ts, primary)
            if local_anchor == float(action_ts) and local_ts is not None and local_anchor != float(local_ts):
                upstream_ts = None
            if upstream_ts is not None:
                from lighting_conditions import lighting_context
                tracker.advance(float(upstream_ts))
                if lighting_context(policy.selection_meta, tracker.state_map, tracker.current_ts, tracker.history).get("need") is not True:
                    upstream_ts = None
            return local_anchor, upstream_ts

        def _quality_snapshot(agent, policy, tracker):
            from lighting_conditions import lighting_context
            pair = paired_numeric_baseline(policy.selection_meta)
            return sensor_snapshot(
                agent, policy.schema.entities, tracker.state_map, quality_registry,
                local_radars=(pair["sensor"],) if pair else (),
                lighting=lighting_context(policy.selection_meta, tracker.state_map, tracker.current_ts, tracker.history),
            )

        def _safe_presence_boundary(agent, policy, action_value, edge, end_ts, tracker):
            from radar_context import retain_observed_on_dwell
            if (not OPTIONS.get("training_light_outcome_enabled", True)
                    or not is_fast_reactive_agent(agent)
                    or float(action_value) < .5):
                return min(float(end_ts), float(edge))
            tracker.advance(float(edge))
            snapshot = _quality_snapshot(agent, policy, tracker)
            if retain_observed_on_dwell(snapshot):
                return float(end_ts)
            occupied = set(snapshot.get("active") or ()) & set(snapshot.get("reliable") or ())
            if not occupied:
                return min(float(end_ts), float(edge))
            # A motion timeout must not truncate stationary occupancy evidence.
            # Follow the persistent sources already known active at that boundary.
            ends = [tracker.first_directional_transition_after(eid, edge, end_ts, False)
                    for eid in sorted(occupied)]
            if any(ts is None for ts in ends):
                return float(end_ts)
            candidate = max(float(ts) for ts in ends)
            tracker.advance(candidate)
            final = _quality_snapshot(agent, policy, tracker)
            still_occupied = set(final.get("active") or ()) & set(final.get("reliable") or ())
            return candidate if occupied <= set(final.get("absent") or ()) and not still_occupied else float(end_ts)

        def _effective_fast_dwell_end(agent, policy, action_value, start_ts, end_ts, tracker=None):
            tracker = tracker or timeline
            if not is_fast_reactive_agent(agent):
                return float(end_ts)
            pair = paired_numeric_baseline(policy.selection_meta)
            if pair is not None:
                # Do not reinforce an observed dwell after the *opposite* legacy
                # automation condition was satisfied. OFF hold is honored: a brief
                # sensor fluctuation below the threshold must not end an ON dwell.
                next_positive = float(action_value) < 0.5
                edge = threshold_event(
                    tracker, pair["sensor"], start_ts, end_ts,
                    pair["on_threshold"] if next_positive else pair["off_threshold"],
                    above=next_positive,
                    hold_seconds=pair["on_hold"] if next_positive else pair["off_hold"],
                )
                if edge is not None:
                    if float(action_value) < .5:
                        from lighting_conditions import lighting_context
                        tracker.advance(float(edge))
                        if lighting_context(policy.selection_meta, tracker.state_map, tracker.current_ts, tracker.history).get("need") is not True:
                            return float(end_ts)
                    return _safe_presence_boundary(agent, policy, action_value, edge, end_ts, tracker)
            primary = _primary_occupancy_sensor(policy)
            if not primary:
                return float(end_ts)
            opposite_positive = float(action_value) < 0.5
            edge = tracker.first_directional_transition_after(
                primary, start_ts, end_ts, opposite_positive
            )
            if edge is not None and float(action_value) < .5:
                from lighting_conditions import lighting_context
                tracker.advance(float(edge))
                if lighting_context(policy.selection_meta, tracker.state_map, tracker.current_ts, tracker.history).get("need") is not True:
                    return float(end_ts)
            return _safe_presence_boundary(agent, policy, action_value, edge, end_ts, tracker) if edge is not None else float(end_ts)

        def learn_or_validate(
            policy, horizon, action_idx, features, reward, sample_ts,
            *, sample_mass=1.0, evidence_weight=1.0,
        ):
            head = policy.heads[int(horizon)]
            if float(sample_ts) >= validation_start:
                head.validate(
                    action_idx, features, reward, sample_ts,
                    sample_mass=sample_mass, evidence_weight=evidence_weight,
                )
                heldout_updates.append((
                    policy, int(horizon), int(action_idx), features, float(reward),
                    float(sample_ts), float(sample_mass), float(evidence_weight),
                ))
            else:
                policy.update(
                    horizon, action_idx, features, reward, sample_ts,
                    sample_mass=sample_mass, evidence_weight=evidence_weight,
                )

        def quality_reward(agent, policy, old, end_time, reward, tracker, origin):
            aid = str(agent["id"])
            reason = "historical_prior"
            if (OPTIONS.get("training_light_outcome_enabled", True)
                    and is_fast_reactive_agent(agent)
                    and agent.get("target_property") == "power" and reward > 0):
                before = old.get("quality_sensors") or {}
                after, positive, complete = before, False, False
                # A normal confirmed-use ON and an occupied OFF need no extra
                # end-of-dwell reconstruction. Only candidate vacancy/conflict
                # evidence requires later outcome reads; keep the hot replay bounded.
                if (float(old["action_value"]) >= .5 and before.get("reliable")
                        and (not before.get("active") or
                             set(before["reliable"]) <= set(before.get("absent") or ()))):
                    tracker.advance(float(end_time))
                    after = _quality_snapshot(agent, policy, tracker)
                    positive = any(tracker.first_directional_transition_after(
                        eid, float(old["ts"]), float(end_time), True
                    ) is not None for eid in before["reliable"])
                    complete = tracker.observation_known_between(
                        before["reliable"], old["ts"], end_time
                    )
                reward, reason = light_dwell_reward(
                    old["action_value"], reward, before, after, positive,
                    explicit_user=bool(old.get("user_id") or origin in (
                        "user", "user_intent", "manual", "manual_feedback", "manual_demonstration"
                    )),
                    observation_complete=complete,
                )
            counts = quality_outcomes[aid]
            counts[reason] = int(counts.get(reason) or 0) + 1
            old["quality_reason"] = reason
            return reward

        def record_behavior_benchmark(agent, policy, old, reward):
            """Chronological held-out benchmark against the target's recorded behaviour.

            v0.7.7 required every scored transition to be attributable to a directly
            discovered Home Assistant automation. That can collapse a genuinely good
            light policy to 0% when the rule reaches the lamp through a group, device
            target, helper, script, or when Recorder no longer exposes enough provenance.

            The authoritative benchmark is therefore the *observed target behaviour*:
            what state the device actually entered under the historical context. Existing
            automations remain the strongest structural prior for feature selection and
            are counted for diagnostics, but they are no longer a gate for whether a
            held-out transition is scoreable. Explicit user changes are also legitimate
            preference evidence and are included rather than silently discarded.

            Binary targets use balanced per-action accuracy so an always-OFF policy still
            cannot qualify merely because OFF dominates wall-clock time.
            """
            if not benchmark or float(reward) <= 0.0:
                return
            if float(old.get("anchor_ts", old["ts"])) < validation_start:
                return
            h = min(old["features_by_horizon"])
            features = old["features_by_horizon"][h]
            head = policy.heads[int(h)]
            arms = head.evaluate(features)
            predicted = max(arms, key=lambda a: a["mean"])["index"]
            actual = int(old["action_idx"])
            predicted_value = float(policy.actions[predicted])
            actual_value = float(policy.actions[actual])
            if len(policy.actions) <= 2 or agent.get("target_property") == "power":
                correct = predicted == actual
            else:
                tolerance = max(float(agent.get("deadband") or 0.0), (float(agent["max_value"]) - float(agent["min_value"])) * 0.03)
                correct = abs(predicted_value - actual_value) <= tolerance
            stat = benchmark_stats[agent["id"]]
            stat["samples"] += 1
            stat["correct"] += 1 if correct else 0
            slot = stat["per_action"].setdefault(str(actual), {"samples": 0, "correct": 0})
            slot["samples"] += 1
            slot["correct"] += 1 if correct else 0

            aid = str(agent["id"])
            frozen = frozen_policy_snapshots.get(aid)
            if frozen is None:
                # Normally captured globally on the first archive row at/after the
                # boundary. Keep this lazy guard for sparse/filtered replay fixtures.
                frozen = FrozenRidgeSnapshot(policy)
                frozen_policy_snapshots[aid] = frozen
            frozen_predicted = frozen.predict(h, features)
            frozen_correct = prediction_is_correct(
                agent, policy.actions, frozen_predicted, actual
            )
            # This is an explicit configured objective, never an observed OFF label.
            # The behavioural benchmark above continues to score recorded actions.
            if agent.get("additional_signal") and not old.get("user_id"):
                from additional_signal import apply as apply_signal, goal_transition
                signal = ((old.get("quality_sensors") or {}).get("lighting_context") or {}).get("additional_signal") or {}
                if signal.get("purpose") == "avoid_bright_on" and signal.get("need") in (True, False):
                    objective, source = goal_transition(signal, actual_value)
                    proposed, _ = apply_signal(agent, 0 if actual_value >= .5 else 1,
                                               policy.actions[frozen_predicted], signal)
                    key = "daylight" if source == "configured_daylight_preference" else "ordinary"
                    slot = stat.setdefault("additional_signal_objective", {}).setdefault(key, {"samples": 0, "correct": 0})
                    slot["samples"] += 1
                    slot["correct"] += int(abs(proposed-objective) < .5)
            record_holdout_result(
                frozen_benchmark_stats[aid], actual, frozen_correct
            )
            record_holdout_result(
                frozen_chunk_stats[aid], actual, frozen_correct
            )

            if neural_enabled:
                observation = old.get("neural_anchor_observation")
                if observation is not None:
                    # Ridge and MLP tournament rows must be identical. Score the frozen
                    # Ridge snapshot only for rows that have the exact MLP observation.
                    row = {
                        "observation": observation,
                        "action_idx": actual,
                        "weight": float(reward),
                        "timestamp": float(old.get("anchor_ts", old["ts"])),
                        "source": "heldout_onset",
                        "ridge_correct": bool(frozen_correct),
                        "paired_holdout_id": int(old.get("history_id") or 0),
                    }
                    if getattr(policy.schema, "feature_contract_version", 0) >= 3 and is_fast_reactive_agent(agent):
                        old["_neural_heldout_onset"] = row
                    else:
                        record_holdout_result(neural_chunk_benchmark[aid], actual, frozen_correct)
                        neural_holdout_samples[aid].append(row)
            infos = automation_infos_by_agent.get(agent["id"]) or []
            origin = "manual" if old.get("user_id") else ("automation_assisted" if infos else "anonymous_external")
            stat["origin_counts"][origin] = int(stat["origin_counts"].get(origin) or 0) + 1

        def replay_completed_dwell(agent, policy, old, end_time, next_user_id=None):
            """Train desired-state value, not merely the next transition.

            The transition onset remains useful for anticipation: context at t-H learns
            the state that becomes desirable at t. Stable dwells additionally contribute
            a few contexts from *inside* the dwell, so presence/lux/etc. while a light is
            ON reinforce ON rather than making ON look like a precursor to OFF.
            """
            nonlocal new_count
            effective_end = _effective_fast_dwell_end(agent, policy, old["action_value"], old["ts"], end_time)
            dwell = max(0.0, float(effective_end) - old["ts"])
            reward = historical_reward(
                agent, dwell, old.get("user_id"), next_user_id,
                observed_dwell_seconds=max(0.0, float(end_time) - old["ts"]),
            )
            primary_h = min(old["features_by_horizon"])
            target_history_id = int(old["history_id"])
            aid = str(agent["id"])
            seen = existing_experience_ids.setdefault(aid, set())
            chunk_seen = chunk_seen_experience_ids.setdefault(aid, set())
            if target_history_id in seen or target_history_id in chunk_seen:
                return False

            provenance = dict(replay_provenance.get(target_history_id) or {
                "origin": "unknown", "source": "unknown", "event_id": None,
            })
            origin = str(provenance.get("origin") or "unknown")
            if origin == "unknown" and old.get("user_id"):
                origin = "user"
            reward = quality_reward(agent, policy, old, end_time, reward, timeline, origin)
            signature = (old.get("quality_sensors") or {}).get("signature") or []
            pattern_factor = quality_memory[aid].factor(
                signature, old["action_idx"], float(old.get("anchor_ts", old["ts"])), origin
            ) if OPTIONS.get("training_pattern_weighting_enabled", True) and reward > 0 else 1.0
            onset_evidence_weight = evidence_weight_for(origin, "onset")
            upstream_evidence_weight = evidence_weight_for(origin, "upstream")
            persistence_evidence_weight = evidence_weight_for(origin, "persistence")
            onset_evidence_weight *= pattern_factor
            upstream_evidence_weight *= pattern_factor
            persistence_evidence_weight *= pattern_factor
            audit = training_audits.get(str(agent["id"]))
            if audit is not None:
                audit.record_dwell(
                    old["action_idx"], dwell,
                    excluded_reason="own_command" if origin == "own_command" else None,
                )
            experience_batch.append({
                "agent_id": agent["id"],
                "target_history_id": target_history_id,
                "action_index": old["action_idx"],
                "action_value": old["action_value"],
                "reward": reward,
                "dwell_seconds": dwell,
                "features": old["features_by_horizon"][primary_h],
                "user_id": old.get("user_id"),
                "_provenance": provenance,
            })
            if persistent_cache:
                # Keep excluded own-command ids local to this logical chunk. Accepted
                # rows move into the durable/session set only after batch persistence.
                chunk_seen.add(target_history_id)
            else:
                seen.add(target_history_id)
            flush_experience_batch()

            # Preserve the Stage-06 provenance boundary before any policy mutation:
            # our own command acknowledgements are chronology, never independent
            # demonstrations. They are still written to the excluded audit journal by
            # the batched persistence adapter.
            if origin == "own_command":
                return False
            if reward == 0.0:
                if audit is not None:
                    audit.record_excluded(
                        "ambiguous_user_override" if old.get("quality_reason") == "historical_prior"
                        else "unknown_sensor_outcome"
                    )
                return False
            quality_memory[aid].observe(
                signature, old["action_idx"], old["ts"], end_time, reward
            )

            # Score the held-out transition before it is folded into training. This is
            # the behavioural benchmark against the legacy HA automations.
            record_behavior_benchmark(agent, policy, old, reward)

            # 1) Onset samples. Context is taken at the action boundary. The runtime
            # is event-driven, so it can reach this same environmental context as soon
            # as a precursor state_changed event arrives, before a human acts.
            crosses_validation = old["ts"] < validation_start <= effective_end
            anchor_sample_ts = float(old.get("anchor_ts", old["ts"]))
            if (
                neural_enabled
                and float(reward) > 0.0
                and not crosses_validation
                and anchor_sample_ts < validation_start
                and old.get("neural_anchor_observation") is not None
            ):
                neural_train_samples[str(agent["id"])].append({
                    "observation": old["neural_anchor_observation"],
                    "action_idx": int(old["action_idx"]),
                    "weight": onset_evidence_weight,
                    "reward": float(reward),
                    "evidence_weight": onset_evidence_weight,
                    "timestamp": anchor_sample_ts,
                    "source": "onset",
                })
            for h, features in old["features_by_horizon"].items():
                if crosses_validation:
                    if audit is not None:
                        audit.record_excluded("validation_boundary")
                    continue  # purge rewards whose outcomes cross the validation boundary
                if audit is not None:
                    audit.record_sample(
                        "onset", old["action_idx"], reward, anchor_sample_ts,
                        policy.heads[int(h)],
                        split="validation" if anchor_sample_ts >= validation_start else "train",
                        provenance=origin, horizon=h,
                        evidence_weight=onset_evidence_weight,
                    )
                learn_or_validate(
                    policy, h, old["action_idx"], features, reward, anchor_sample_ts,
                    evidence_weight=onset_evidence_weight,
                )

            # Optional upstream ON cue: neighbouring-room sensors may legitimately fire
            # a few seconds before the dedicated local sensor. Teach that cue weakly so
            # it can accelerate ON, but never let it define OFF/occupancy persistence.
            raw_upstream_ts = old.get("upstream_anchor_ts")
            upstream_ts = float(
                old["ts"] if raw_upstream_ts is None else raw_upstream_ts
            )
            if (
                neural_enabled
                and float(reward) > 0.0
                and upstream_ts < validation_start
                and old.get("neural_upstream_observation") is not None
            ):
                neural_train_samples[str(agent["id"])].append({
                    "observation": old["neural_upstream_observation"],
                    "action_idx": int(old["action_idx"]),
                    "weight": upstream_evidence_weight,
                    "reward": float(reward),
                    "evidence_weight": upstream_evidence_weight,
                    "timestamp": upstream_ts,
                    "source": "upstream",
                })
            for h, features in (old.get("upstream_features_by_horizon") or {}).items():
                if audit is not None:
                    # Keep utility intact and express the precursor's weaker reliability
                    # only as evidence. b keeps the old 0.35*reward influence while
                    # counts/support now correctly see 0.35 of a sample.
                    audit.record_sample(
                        "upstream", old["action_idx"], float(reward), float(old["ts"]),
                        policy.heads[int(h)],
                        split="deferred_train" if upstream_ts >= validation_start else "train",
                        provenance=origin, horizon=h,
                        evidence_weight=upstream_evidence_weight,
                    )
                if upstream_ts >= validation_start:
                    heldout_updates.append((
                        policy, int(h), old["action_idx"], features, float(reward),
                        float(old["ts"]), 1.0, upstream_evidence_weight,
                    ))
                else:
                    policy.update(
                        h, old["action_idx"], features, float(reward), old["ts"],
                        evidence_weight=upstream_evidence_weight,
                    )

            # 2) Persistence samples: learn what should remain true while the state is
            # accepted. At most three uniform samples and one dip/head; long stays cannot dominate
            # the policy merely because it lasted longer. Only sample contexts that are
            # safely inside the dwell for that prediction horizon.
            settle = min(20.0, max(3.0, float(OPTIONS.get("temporal_short_seconds", 60)) * 0.10))
            dip_time = None
            pair = paired_numeric_baseline(policy.selection_meta)
            if (pair and float(old["action_value"]) >= .5 and reward > 0
                    and getattr(policy.schema, "feature_contract_version", 0) >= 3):
                # Uniform interior samples can miss every short stationary dropout.
                # Sample one observed below-entry signal inside an accepted ON stay.
                # The existing causal lags distinguish it from a sustained exit.
                dip_time = threshold_event(
                    persistence_timeline, pair["sensor"], old["ts"] + settle,
                    float(effective_end) - settle, pair["on_threshold"],
                    above=False, hold_seconds=0,
                ) if float(effective_end) - old["ts"] > 2 * settle else None
            persistence_tasks = []
            for h in policy.horizons:
                h = int(h)
                earliest_target = old["ts"] + h + settle
                latest_target = float(effective_end) - settle
                if latest_target <= earliest_target:
                    continue
                span = latest_target - earliest_target
                target_times = [earliest_target]
                if span >= max(20.0, h * 0.5):
                    target_times.append(earliest_target + span * 0.5)
                if span >= max(60.0, h):
                    target_times.append(latest_target)
                seen = set()
                for target_time in target_times:
                    key = int(target_time)
                    if key in seen:
                        continue
                    seen.add(key)
                    persistence_tasks.append((float(target_time), h))
                if (dip_time is not None and earliest_target < dip_time < latest_target
                        and int(dip_time) not in seen):
                    persistence_tasks.append((float(dip_time), h))

            # Correlated persistence contexts share one bounded mass budget per dwell/head.
            # We keep all selected contexts, but 1/2/3 samples contribute 1/.5/~.333 each
            # instead of allowing a long dwell to gain weight from sample count alone.
            persistence_count_by_horizon = {}
            for _target_time, h in persistence_tasks:
                persistence_count_by_horizon[h] = int(
                    persistence_count_by_horizon.get(h) or 0
                ) + 1

            # Heads are independent. Sorting their observation timestamps does not change
            # reward/order within any head, but avoids artificial cursor rewinds between
            # horizons of the same dwell.
            dwell_correctness = []
            dwell_neural = []
            evaluate_dwell = bool(
                benchmark and reward > 0 and old["ts"] >= validation_start
                and is_fast_reactive_agent(agent)
                and getattr(policy.schema, "feature_contract_version", 0) >= 3
            )
            for target_time, h in sorted(persistence_tasks, key=lambda item: (item[0], item[1])):
                sample_mass = normalized_dwell_sample_mass(
                    persistence_count_by_horizon.get(h, 0)
                )
                context_ts = target_time
                include_neural_snapshot = bool(
                    neural_enabled
                    and float(reward) > 0.0
                    and (target_time < validation_start or (evaluate_dwell and h == min(policy.horizons)))
                )
                features, persistence_meta, persistence_neural = (
                    historical_feature_snapshot(
                        agent,
                        policy,
                        persistence_timeline,
                        context_ts,
                        include_neural=include_neural_snapshot,
                    )
                )
                if target_time < validation_start <= effective_end:
                    if audit is not None:
                        audit.record_excluded("validation_boundary")
                    continue
                if evaluate_dwell and h == min(policy.horizons):
                    frozen = frozen_policy_snapshots.get(aid)
                    if frozen is None:
                        frozen = FrozenRidgeSnapshot(policy)
                        frozen_policy_snapshots[aid] = frozen
                    dwell_correctness.append(prediction_is_correct(
                        agent, policy.actions, frozen.predict(h, features), old["action_idx"]
                    ))
                    if persistence_neural is not None:
                        dwell_neural.append(persistence_neural)
                if audit is not None:
                    audit.record_sample(
                        "persistence", old["action_idx"], reward, target_time,
                        policy.heads[int(h)],
                        split="deferred_train" if target_time >= validation_start else "train",
                        provenance=origin, horizon=h, raw_mass=sample_mass,
                        evidence_weight=persistence_evidence_weight,
                    )
                if target_time >= validation_start:
                    # Score the whole dwell once above, before any prequential update.
                    heldout_updates.append((
                        policy, h, old["action_idx"], features, float(reward),
                        float(target_time), sample_mass, persistence_evidence_weight,
                    ))
                else:
                    policy.update(
                        h, old["action_idx"], features, reward, target_time,
                        sample_mass=sample_mass,
                        evidence_weight=persistence_evidence_weight,
                    )
                    if neural_enabled and float(reward) > 0.0:
                        if persistence_neural is not None:
                            neural_train_samples[str(agent["id"])].append({
                                "observation": persistence_neural,
                                "action_idx": int(old["action_idx"]),
                                "weight": sample_mass * persistence_evidence_weight,
                                "reward": float(reward),
                                "sample_mass": sample_mass,
                                "evidence_weight": persistence_evidence_weight,
                                "timestamp": float(target_time),
                                "source": "persistence",
                            })

            if dwell_correctness:
                record_holdout_result(frozen_dwell_stats[aid], old["action_idx"], all(dwell_correctness))
            neural_row = old.get("_neural_heldout_onset")
            if neural_row is not None:
                if dwell_neural and len(dwell_neural) == len(dwell_correctness):
                    neural_row["observations"] = [neural_row["observation"]] + dwell_neural
                    neural_row["maintenance_observations"] = dwell_neural
                    neural_row["ridge_maintenance_correct"] = all(dwell_correctness)
                    neural_row["ridge_correct"] = neural_row["ridge_correct"] and all(dwell_correctness)
                record_holdout_result(neural_chunk_benchmark[aid], old["action_idx"], neural_row["ridge_correct"])
                neural_holdout_samples[aid].append(neural_row)
            new_count += 1
            return True

        def _pending_from_row(agent, policy, row, value, tracker=None):
            """Reconstruct an open dwell from the current schema at one causal timestamp."""
            tracker = tracker or timeline
            anchor_ts, upstream_anchor_ts = _fast_anchor(
                agent, policy, value, float(row["ts"]), tracker=tracker
            )
            upstream_valid = (
                upstream_anchor_ts is not None
                and upstream_anchor_ts < anchor_ts
                and anchor_ts - upstream_anchor_ts
                    <= float(OPTIONS.get("fast_upstream_lead_seconds", 4))
            )
            early_times = {}
            query_times = {float(anchor_ts)}
            if upstream_valid:
                query_times.add(float(upstream_anchor_ts))
            if is_fast_reactive_agent(agent) and value >= .5:
                for h in policy.horizons:
                    early_ts = float(anchor_ts) - max(1, int(h))
                    early_times[int(h)] = early_ts
                    query_times.add(early_ts)

            snapshots = {}
            neural_snapshots = {}
            quality_snapshots = {}
            for query_ts in sorted(query_times):
                features, meta, neural_snapshot = historical_feature_snapshot(
                    agent,
                    policy,
                    tracker,
                    query_ts,
                    include_neural=bool(neural_enabled),
                )
                snapshots[query_ts] = (dict(features), dict(meta or {}))
                quality_snapshots[query_ts] = _quality_snapshot(agent, policy, tracker)
                if neural_enabled:
                    neural_snapshots[query_ts] = neural_snapshot

            anchor_features = snapshots[float(anchor_ts)][0]
            features_by_horizon = {
                h: dict(anchor_features) for h in policy.horizons
            }
            upstream_features_by_horizon = {}
            if upstream_valid:
                upstream_features = snapshots[float(upstream_anchor_ts)][0]
                for h in policy.horizons:
                    upstream_features_by_horizon[h] = dict(upstream_features)

            if early_times:
                for h in policy.horizons:
                    early_ts = early_times[int(h)]
                    early, early_meta = snapshots[early_ts]
                    forecast = early_meta.get("home_forecast", {})
                    if (
                        forecast.get("arrival_probability", 0) > .1
                        and forecast.get("occupancy_now", 0) < .5
                    ):
                        upstream_features_by_horizon[h] = dict(early)
                        upstream_anchor_ts = early_ts

            actions = policy.actions
            action_idx = min(
                range(len(actions)),
                key=lambda i: abs(actions[i] - float(value)),
            )
            return {
                "history_id": row["id"],
                "ts": float(row["ts"]),
                "anchor_ts": anchor_ts,
                "upstream_anchor_ts": upstream_anchor_ts,
                "features_by_horizon": features_by_horizon,
                "upstream_features_by_horizon": upstream_features_by_horizon,
                "neural_anchor_observation": neural_snapshots.get(float(anchor_ts)),
                "neural_upstream_observation": (
                    neural_snapshots.get(float(upstream_anchor_ts))
                    if upstream_anchor_ts is not None else None
                ),
                "action_idx": action_idx,
                "action_value": actions[action_idx],
                "user_id": row.get("context_user_id"),
                "quality_sensors": quality_snapshots.get(float(anchor_ts), {}),
            }


        # Stage 5: use older history only as bounded train evidence. Selection scans
        # target transitions alone; expensive feature/home reconstruction happens only
        # for the selected dwells under the *current* schema. It never enters validation.
        self.training_long_memory_status = {
            "contract": "sparse_long_memory_v1",
            "enabled": bool(include_long_memory),
            "agents": {},
        }
        if include_long_memory:
            reference_end = float(
                long_memory_reference_end_ts
                if long_memory_reference_end_ts is not None else end_ts
            )
            recent_start = float(
                long_memory_recent_start_ts
                if long_memory_recent_start_ts is not None else logical_start_ts
            )
            recent_days = max(
                1.0,
                min(7.0, float(OPTIONS.get("agent_training_history_days", 7) or 7)),
            )
            long_days = max(
                recent_days,
                min(
                    7.0,
                    float(OPTIONS.get("agent_training_long_memory_days", 7) or 7),
                ),
            )
            max_long_samples = max(
                0,
                min(
                    1024,
                    int(OPTIONS.get("agent_training_long_memory_max_samples", 96) or 0),
                ),
            )
            max_mass_ratio = clamp(
                float(
                    OPTIONS.get(
                        "agent_training_long_memory_max_mass_ratio", 0.50
                    ) or 0.0
                ),
                0.0,
                1.0,
            )
            long_start = max(0.0, reference_end - long_days * 86400.0)
            long_end = min(recent_start, reference_end)

            if max_long_samples > 0 and long_end > long_start + 1.0:
                read_sparse_archive = training_history_reader(STORE, shared_archive)
                for agent in agents:
                    aid = str(agent["id"])
                    policy = policies[agent["id"]]
                    long_entities = {agent["target_entity"], *policy.schema.entities}
                    if self._find_discovery_gap(long_entities, long_start, long_end):
                        self.training_long_memory_status["agents"][aid] = {"reason": "recorder_history_gap"}
                        continue
                    selected, selection = collect_sparse_dwells(
                        STORE,
                        agent,
                        policy.actions,
                        long_start,
                        long_end - 1e-6,
                        reference_end,
                        max_long_samples,
                        checkpoint=TRAINING_BUDGET.checkpoint,
                        archive_reader=read_sparse_archive,
                    )
                    recent_scan = count_completed_dwells(
                        STORE,
                        agent,
                        policy.actions,
                        recent_start,
                        reference_end,
                        checkpoint=TRAINING_BUDGET.checkpoint,
                        archive_reader=read_sparse_archive,
                    )
                    aid = str(agent["id"])
                    seen = existing_experience_ids.setdefault(aid, set())
                    if persistent_cache and chunk_seen_experience_ids.get(aid):
                        seen_for_selection = (
                            set(seen) | set(chunk_seen_experience_ids[aid])
                        )
                    else:
                        seen_for_selection = seen
                    unseen = filter_unseen_candidates(
                        selected, seen_for_selection
                    )
                    provenance = frozen_selected_history_provenance(
                        STORE, {agent["target_entity"]: [row["history_id"] for row in unseen]},
                        shared_archive,
                    )
                    eligible = []
                    own_command_excluded = 0
                    for candidate in unseen:
                        item = dict(
                            provenance.get(int(candidate["history_id"])) or {}
                        )
                        if str(item.get("origin") or "unknown") == "own_command":
                            own_command_excluded += 1
                            audit = training_audits.get(aid)
                            if audit is not None:
                                audit.record_excluded("own_command")
                            continue
                        eligible.append((candidate, item))

                    # Recent full-resolution replay remains dominant before time decay:
                    # older onset mass is capped to a fraction of the number of recent
                    # completed dwells. With no recent transitions, allow at most one
                    # unit of sparse evidence so old history can seed rather than rule.
                    recent_dwells = int(recent_scan.get("completed_dwells") or 0)
                    long_mass_budget = min(
                        float(len(eligible)),
                        max(
                            1.0 if eligible else 0.0,
                            float(recent_dwells) * max_mass_ratio,
                        ),
                    )
                    per_sample_mass = (
                        long_mass_budget / len(eligible) if eligible else 0.0
                    )

                    trained_dwells = 0
                    long_tracker = None
                    before_advances = 0
                    try:
                        if eligible:
                            guard_seconds = max(
                                300.0,
                                max(
                                    [float(value) for value in policy.horizons]
                                    or [1.0]
                                ),
                                float(OPTIONS.get("fast_precursor_off_seconds", 120) or 120),
                            )
                            long_tracker = SQLiteTemporalTracker(
                                STORE,
                                watched_entities,
                                self.engine.context,
                                max(0.0, long_start - guard_seconds),
                                long_end,
                                query_cache=replay_query_cache,
                                home_context_cache=replay_home_context_cache,
                                context_cache_contract=context_cache_contract,
                                ram_replay_index=ram_replay_index,
                                transition_edge_index=transition_edge_index,
                            )
                            before_advances = int(
                                long_tracker.stats().get("advances") or 0
                            )

                        for candidate, prov in eligible:
                            target_history_id = int(candidate["history_id"])
                            if target_history_id in seen:
                                continue
                            old = _pending_from_row(
                                agent,
                                policy,
                                candidate["row"],
                                candidate["action_value"],
                                tracker=long_tracker,
                            )
                            effective_end = _effective_fast_dwell_end(
                                agent,
                                policy,
                                old["action_value"],
                                old["ts"],
                                candidate["end_ts"],
                                tracker=long_tracker,
                            )
                            dwell = max(0.0, float(effective_end) - float(old["ts"]))
                            reward = historical_reward(
                                agent,
                                dwell,
                                candidate.get("user_id"),
                                candidate.get("next_user_id"),
                                observed_dwell_seconds=max(
                                    0.0, float(candidate["end_ts"]) - float(old["ts"])
                                ),
                            )
                            origin = str(prov.get("origin") or "unknown")
                            if origin == "unknown" and candidate.get("user_id"):
                                origin = "user"
                            reward = quality_reward(
                                agent, policy, old, candidate["end_ts"], reward, long_tracker, origin
                            )
                            signature = (old.get("quality_sensors") or {}).get("signature") or []
                            factor = quality_memory[aid].factor(
                                signature, old["action_idx"], old["anchor_ts"], origin
                            ) if OPTIONS.get("training_pattern_weighting_enabled", True) and reward > 0 else 1.0
                            evidence = evidence_weight_for(origin, "onset")
                            evidence *= factor
                            primary_h = min(old["features_by_horizon"])

                            experience_batch.append({
                                "agent_id": agent["id"],
                                "target_history_id": target_history_id,
                                "action_index": old["action_idx"],
                                "action_value": old["action_value"],
                                "reward": reward,
                                "dwell_seconds": dwell,
                                "features": old["features_by_horizon"][primary_h],
                                "user_id": candidate.get("user_id"),
                                "_provenance": prov,
                            })
                            seen.add(target_history_id)
                            flush_experience_batch()

                            audit = training_audits.get(aid)
                            if reward == 0.0:
                                if audit is not None:
                                    audit.record_excluded(
                                        "ambiguous_user_override" if old.get("quality_reason") == "historical_prior"
                                        else "unknown_sensor_outcome"
                                    )
                                continue
                            quality_memory[aid].observe(
                                signature, old["action_idx"], old["ts"], candidate["end_ts"], reward
                            )
                            for horizon, features in old["features_by_horizon"].items():
                                policy.update(
                                    horizon,
                                    old["action_idx"],
                                    features,
                                    reward,
                                    old["anchor_ts"],
                                    sample_mass=per_sample_mass,
                                    evidence_weight=evidence,
                                )
                                if audit is not None:
                                    audit.record_sample(
                                        "long_memory_onset",
                                        old["action_idx"],
                                        reward,
                                        old["anchor_ts"],
                                        policy.heads[int(horizon)],
                                        split="train",
                                        provenance=origin,
                                        horizon=horizon,
                                        raw_mass=per_sample_mass,
                                        evidence_weight=evidence,
                                        memory_tier="long_memory",
                                        memory_meta=candidate.get("stratum_meta"),
                                    )

                            if (
                                neural_enabled
                                and float(reward) > 0.0
                                and old.get("neural_anchor_observation") is not None
                            ):
                                time_decay = policy.heads[int(primary_h)].sample_weight(
                                    old["anchor_ts"]
                                )
                                neural_train_samples[aid].append({
                                    "observation": old["neural_anchor_observation"],
                                    "action_idx": int(old["action_idx"]),
                                    "weight": (
                                        float(per_sample_mass)
                                        * float(evidence)
                                        * float(time_decay)
                                    ),
                                    "reward": float(reward),
                                    "evidence_weight": float(evidence),
                                    "timestamp": float(old["anchor_ts"]),
                                    "source": "long_memory_onset",
                                })
                            trained_dwells += 1
                            new_count += 1
                            TRAINING_BUDGET.checkpoint(
                                "long_memory_selected_dwell"
                            )
                    finally:
                        tracker_stats = (
                            long_tracker.stats() if long_tracker is not None else {}
                        )
                        if long_tracker is not None:
                            long_tracker.close()

                    selection = {
                        **dict(selection or {}),
                        "recent_full_days": float(recent_days),
                        "long_memory_days": float(long_days),
                        "recent_target_rows_scanned": int(
                            recent_scan.get("target_rows_scanned") or 0
                        ),
                        "recent_completed_dwells": recent_dwells,
                        "already_learned": len(selected) - len(unseen),
                        "own_command_excluded": int(own_command_excluded),
                        "eligible_dwells": len(eligible),
                        "trained_dwells": int(trained_dwells),
                        "raw_mass_budget": float(long_mass_budget),
                        "per_selected_dwell_mass": float(per_sample_mass),
                        "max_mass_ratio_to_recent_dwell_count": float(max_mass_ratio),
                        "context_reconstructions": max(
                            0,
                            int(tracker_stats.get("advances") or 0) - before_advances,
                        ),
                        "context_sql_queries": int(
                            tracker_stats.get("sql_queries") or 0
                        ),
                        "train_only": True,
                        "validation_rows": 0,
                        "current_schema_reconstruction": True,
                    }
                    self.training_long_memory_status["agents"][aid] = selection
                    audit = training_audits.get(aid)
                    if audit is not None:
                        audit.record_long_memory_selection(selection)

        if scan_start_ts > logical_start_ts + 0.5:
            # The previous logical chunk already streamed the exact target rows covering
            # this overlap. Reuse that bounded RAM tail when its scope/window matches
            # exactly; otherwise retain the existing SQLite scan as the authoritative
            # fallback (restart, changed agent topology or non-monotonic invocation).
            continuation_seed_started = time.perf_counter()
            cached_seed = (
                self._persistent_continuation_seed_rows_for(
                    agents, target_map, logical_start_ts, scan_start_ts
                )
                if persistent_cache else None
            )
            continuation_seed_cache_hit = cached_seed is not None
            if cached_seed is not None:
                seed_rows, continuation_seed_target_rows = cached_seed
            else:
                seed_rows, continuation_seed_target_rows = (
                    stateful_continuation_seed_rows(
                        STORE, agents, target_map,
                        logical_start_ts, scan_start_ts,
                        shared_archive=shared_archive,
                    )
                )
            self.training_phase_timings.update({
                "continuation_seed_load_seconds": round(
                    time.perf_counter() - continuation_seed_started, 6
                ),
                "continuation_seed_cache_hits": int(continuation_seed_cache_hit),
                "continuation_seed_db_loads": int(not continuation_seed_cache_hit),
                "continuation_seed_rows": int(continuation_seed_target_rows),
                "continuation_seed_avoided_db_rows": int(
                    continuation_seed_target_rows
                    if continuation_seed_cache_hit else 0
                ),
            })

            # The monotonic provenance cache loads only the new replay tail. The sole
            # older target fact that can still affect this chunk is the reconstructed
            # open-dwell seed, so refresh provenance for exactly those bounded ids. This
            # preserves the old per-chunk own-command classification even if provenance
            # for a seed was durably linked after an earlier logical checkpoint.
            seed_provenance_started = time.perf_counter()
            seed_history_ids = defaultdict(set)
            for item in seed_rows.values():
                if item:
                    row, _ = item
                    seed_history_ids[row["entity_id"]].add(int(row["id"]))
            if persistent_cache and seed_history_ids:
                refreshed_seed_provenance = frozen_selected_history_provenance(
                    STORE, seed_history_ids, shared_archive,
                )
                replay_provenance.update(refreshed_seed_provenance)
                provenance_state = getattr(
                    self, "_persistent_replay_provenance_state", None
                )
                if isinstance(provenance_state, dict):
                    provenance_state.setdefault("rows", {}).update(
                        refreshed_seed_provenance
                    )
            self.training_phase_timings.update({
                "provenance_seed_refresh_seconds": round(
                    time.perf_counter() - seed_provenance_started, 6
                ),
                "provenance_seed_refresh_rows": int(
                    sum(map(len, seed_history_ids.values())) if persistent_cache else 0
                ),
            })

            for seed_agent in agents:
                seed_aid = seed_agent["id"]
                item = seed_rows.get(seed_aid)
                if item is None:
                    continue
                seed_row, seed_value = item
                pending[seed_aid] = _pending_from_row(
                    seed_agent, policies[seed_aid], seed_row, seed_value
                )
                last_value[seed_aid] = float(seed_value)
                continuation_seed_agents += 1

        continuation_overlap_s = max(
            0.0,
            min(
                max(
                    6.0,
                    float(OPTIONS.get("agent_training_chunk_hours", 48) or 48),
                ) * 3600.0 * 0.5,
                float(OPTIONS.get("agent_training_overlap_hours", 12) or 12)
                * 3600.0,
            ),
        )
        continuation_capture_start = max(
            float(scan_start_ts), float(end_ts) - continuation_overlap_s
        )
        continuation_capture_values = {}
        continuation_capture_seeds = {}
        continuation_capture_rows = 0
        continuation_capture_revision = 0

        def tracker_query_count():
            return sum(int(tracker.stats().get("sql_queries") or 0)
                       for tracker in (timeline, persistence_timeline))

        initial_tracker_queries = tracker_query_count()
        replay_wall_started = time.perf_counter()
        replay_started = now_ts()
        replay_last_report = replay_started
        replay_total_raw = frozen_training_history_count(
            STORE, shared_archive, scan_start_ts, end_ts, replay_entities,
        )
        replay_total = max(1, replay_total_raw)
        self.training_phase_timings["replay_driver_rows_planned"] = int(replay_total_raw)
        replay_done = 0
        if progress_enabled:
            screening_end = float(progress_lo) + (float(progress_hi) - float(progress_lo)) * 0.20
            replay_end = float(progress_lo) + (float(progress_hi) - float(progress_lo)) * 0.90
        for row in rows:
            if (
                persistent_cache
                and continuation_overlap_s > 0.0
                and row["entity_id"] in target_map
                and continuation_capture_start <= float(row["ts"]) < float(end_ts)
            ):
                # Fingerprint exactly the target rows consumed by this seed reducer.
                # Computing it from the streamed rows, rather than re-querying SQLite at
                # chunk end, closes the race where a late row lands after the cursor has
                # passed but before the cache is remembered.
                continuation_capture_rows += 1
                continuation_capture_revision = max(
                    continuation_capture_revision,
                    int(row.get("mutation_revision") or 0),
                )
                _apply_stateful_continuation_seed_row(
                    row,
                    target_map,
                    continuation_capture_values,
                    continuation_capture_seeds,
                )
            if replay_done % 256 == 0:
                memory = rss_mb()
                if self.stop_event.is_set():
                    raise InterruptedError("Training interrupted")
                rss_limit = float(OPTIONS.get("training_worker_effective_memory_limit_mb", 500) or 500)
                if memory is not None and memory > rss_limit:
                    raise MemoryError(
                        f"Training replay exceeded {rss_limit:g} MB RSS at row "
                        f"{replay_done}/{replay_total}"
                    )
                self.stop_event.wait(.001)
            replay_done += 1
            now_report = now_ts()
            if progress_enabled and (replay_done == replay_total or replay_done % 5000 == 0 or now_report - replay_last_report >= 2.0):
                elapsed_replay = max(0.01, now_report - replay_started)
                rate = replay_done / elapsed_replay
                self.training_rows_per_second = rate
                remaining = (replay_total - replay_done) / max(rate, 1e-9)
                frac = replay_done / replay_total
                p = screening_end + (replay_end - screening_end) * frac
                _publish_temporal_replay_stats()
                self.set_status(progress=p, message=f"{progress_label}: replay {replay_done:,}/{replay_total:,} target history rows",
                                stage_eta_seconds=remaining, work_done=replay_done, work_total=replay_total,
                                work_unit="target history rows", eta_source="measured replay throughput",
                                phase_detail=f"Chronological reward replay for {len(agents)} agent(s) · {rate:,.2f} rows/s")
                replay_last_report = now_report
            if (
                not frozen_boundary_captured
                and float(row["ts"]) >= validation_start
            ):
                capture_frozen_validation_boundary()
            agents_for_target = target_map.get(row["entity_id"], [])
            if not agents_for_target:
                continue
            st = archived_state(row)
            for agent in agents_for_target:
                aid = agent["id"]
                policy = policies[aid]
                value = target_value(st, agent["target_property"])
                if value is None:
                    continue
                prev = last_value.get(aid)
                if prev is not None and abs(float(value) - float(prev)) <= max(0.01, float(agent["deadband"]) * 0.05):
                    continue

                if aid in pending:
                    old = pending[aid]
                    replay_completed_dwell(agent, policy, old, float(row["ts"]), row.get("context_user_id"))

                pending[aid] = _pending_from_row(
                    agent, policy, row, value
                )
                last_value[aid] = float(value)

        if persistent_cache:
            self._remember_persistent_continuation_seed(
                agents,
                continuation_capture_seeds,
                continuation_capture_rows,
                continuation_capture_start,
                float(end_ts),
                history_fingerprint=(
                    continuation_capture_rows,
                    continuation_capture_revision,
                ),
            )
        self.training_phase_timings["replay_seconds"] = round(
            time.perf_counter() - replay_wall_started, 4
        )
        self.training_phase_timings["replay_driver_rows_processed"] = int(replay_done)
        self.training_phase_timings["replay_tracker_sql_queries"] = (
            tracker_query_count() - initial_tracker_queries
        )
        self.training_phase_timings["rewarded_dwells"] = int(new_count)
        self.training_phase_timings["continuation_cached_rows"] = int(
            continuation_capture_rows if persistent_cache else 0
        )
        finalization_wall_started = time.perf_counter()

        for agent in agents:
            aid = agent["id"]
            policy = policies[aid]
            old = pending.get(aid)
            # The last open dwell is right-censored: wait for its actual end.
            # Otherwise its unique history id freezes a premature reward forever.
            if old:
                pass

        if progress_enabled:
            progress_span = float(progress_hi) - float(progress_lo)
            replay_end = float(progress_lo) + progress_span * 0.90
            validation_end = float(progress_lo) + progress_span * 0.92
            model_end = float(progress_lo) + progress_span * 0.96
            benchmark_end = float(progress_lo) + progress_span * 0.98
            self.set_status(progress=replay_end, message=f"{progress_label}: replay complete; yielding before finalization",
                            stage_eta_seconds=0, work_done=replay_total, work_total=replay_total,
                            work_unit="history rows", eta_source="bounded finalization",
                            phase_detail=f"Replay complete · {new_count:,} new rewarded experiences")
        else:
            validation_end = model_end = benchmark_end = None

        # Flush every accepted replay fact before the model watermark is advanced.
        # This preserves crash rollback while reducing WAL commits by roughly the batch
        # size compared with the previous per-dwell write path.
        flush_experience_batch(force=True)

        # 0.14.18: replay used to stop at exactly this point and the next expensive
        # finalization work ran outside the archive-iterator throttle. Force a yield
        # before any serialization/benchmark/qualification work begins.
        TRAINING_BUDGET.checkpoint("replay_complete", force=True)

        # Stage 4 supervised challenger is trained before Ridge heldout rows are folded
        # back into the final checkpoint. Tournament therefore sees the exact untouched
        # chronological holdout used by the established recorded-behaviour benchmark.
        tiny_mlp_finalize_started = time.perf_counter()
        self.neural_training_artifacts = {}
        self.training_phase_timings["tiny_mlp_finalization_deferred"] = bool(
            neural_enabled and not finalize_neural
        )
        self.training_phase_timings["neural_train_samples_buffered"] = int(
            sum(len(rows) for rows in neural_train_samples.values())
            if neural_enabled else 0
        )
        if neural_enabled and finalize_neural:
            import json
            from policy_tiny_mlp_training import (
                build_training_artifact,
                evaluate_supervised,
                tournament_result,
                train_supervised,
            )

            if progress_enabled:
                self.set_status(
                    progress=float(replay_end) + (float(validation_end) - float(replay_end)) * 0.35,
                    message=f"{progress_label}: training tiny MLP Shadow challenger",
                    stage_eta_seconds=0,
                    work_done=replay_total,
                    work_total=replay_total,
                    work_unit="offline supervised batches",
                    eta_source="bounded epochs + early stopping",
                    phase_detail="Ridge remains baseline · MLP has no physical authority",
                )
            tournament_threshold = clamp(
                float(OPTIONS.get("candidate_benchmark_threshold", 0.78)), 0.0, 1.0
            )
            tournament_min_samples = max(
                1, int(OPTIONS.get("candidate_benchmark_min_samples", 12))
            )
            train_min_samples = max(
                4, int(OPTIONS.get("tiny_mlp_train_min_samples", 24) or 24)
            )
            for agent in agents:
                aid = str(agent["id"])
                backend = neural_backends.get(aid)
                mask = neural_masks.get(aid)
                if backend is None or mask is None:
                    continue
                train_rows = list(neural_train_samples.get(aid) or ())
                holdout_rows = list(neural_holdout_samples.get(aid) or ())
                trainer_report = {
                    "trained": bool(backend.trained),
                    "samples": 0,
                    "reason": "warm_start_no_new_supervised_batch",
                }
                distinct_actions = {int(row["action_idx"]) for row in train_rows}
                if len(train_rows) >= train_min_samples and len(distinct_actions) >= 2:
                    trainer_report = train_supervised(
                        backend,
                        train_rows,
                        max_samples=int(
                            OPTIONS.get("tiny_mlp_train_max_samples", 4096) or 4096
                        ),
                        max_epochs=int(
                            OPTIONS.get("tiny_mlp_train_max_epochs", 12) or 12
                        ),
                        batch_size=int(
                            OPTIONS.get("tiny_mlp_train_batch_size", 16) or 16
                        ),
                        learning_rate=float(
                            OPTIONS.get("tiny_mlp_learning_rate", 0.012) or 0.012
                        ),
                        l2=float(OPTIONS.get("tiny_mlp_l2", 0.0001) or 0.0001),
                        gradient_clip=float(
                            OPTIONS.get("tiny_mlp_gradient_clip", 1.0) or 1.0
                        ),
                        early_stop_patience=int(
                            OPTIONS.get("tiny_mlp_early_stop_patience", 3) or 3
                        ),
                        early_stop_min_delta=float(
                            OPTIONS.get("tiny_mlp_early_stop_min_delta", 0.001)
                            or 0.001
                        ),
                        checkpoint=TRAINING_BUDGET.checkpoint,
                    )
                if not backend.trained:
                    continue

                mlp_metrics = evaluate_supervised(backend, agent, holdout_rows)
                preview = backend.serialize()
                serialized_bytes = len(
                    json.dumps(
                        preview, sort_keys=True, separators=(",", ":"), allow_nan=False
                    ).encode("utf-8")
                )
                tournament = tournament_result(
                    agent=agent,
                    actions=policy.actions if (policy := policies[aid]) else (),
                    ridge_stats=neural_chunk_benchmark.get(aid) or {},
                    mlp_metrics=mlp_metrics,
                    threshold=tournament_threshold,
                    minimum_samples=tournament_min_samples,
                    minimum_gain=float(
                        OPTIONS.get("tiny_mlp_tournament_min_gain", 0.03)
                    ),
                    significance_alpha=float(
                        OPTIONS.get("tiny_mlp_tournament_significance_alpha", 0.05)
                    ),
                    minimum_discordant_pairs=int(
                        OPTIONS.get("tiny_mlp_tournament_min_discordant_pairs", 8)
                        or 8
                    ),
                    parameter_count=backend.parameter_count,
                    serialized_bytes=serialized_bytes,
                    max_parameters=int(
                        OPTIONS.get("tiny_mlp_max_parameters", 50000) or 50000
                    ),
                    max_serialized_bytes=int(
                        OPTIONS.get("tiny_mlp_max_serialized_bytes", 524288)
                        or 524288
                    ),
                )
                if getattr(policy.schema, "feature_contract_version", 0) >= 3 and is_fast_reactive_agent(agent):
                    maintenance_rows = [
                        {**row, "observations": row["maintenance_observations"],
                         "ridge_correct": row.get("ridge_maintenance_correct", False)}
                        for row in holdout_rows if row.get("maintenance_observations")
                    ]
                    maintenance = evaluate_supervised(backend, agent, maintenance_rows)
                    maintenance_passed = bool(
                        maintenance["samples"] >= tournament_min_samples and maintenance["class_coverage"]
                        and all(value > tournament_threshold for value in maintenance["per_action_accuracy"].values())
                    )
                    tournament["maintenance_holdout"] = maintenance
                    tournament["maintenance_passed"] = maintenance_passed
                    if not maintenance_passed:
                        tournament["selected_backend"] = "diagonal_linucb"
                        tournament["passed"] = False
                        tournament["reason"] = "maintenance_holdout_not_qualified"
                artifact = build_training_artifact(
                    agent=agent,
                    policy=policy,
                    mask=mask,
                    backend=backend,
                    trainer=trainer_report,
                    tournament=tournament,
                )
                self.neural_training_artifacts[aid] = artifact
                TRAINING_BUDGET.checkpoint("tiny_mlp_tournament", force=True)

        self.training_phase_timings["tiny_mlp_finalization_seconds"] = round(
            time.perf_counter() - tiny_mlp_finalize_started, 6
        )

        heldout_fold_started = time.perf_counter()
        # The newest slice was held out while confidence was calibrated. Once its
        # out-of-sample score is recorded, fold it into the final policy so no history is
        # wasted. Calibration remains a genuine chronological backtest.
        for policy, horizon, action_idx, features, reward, sample_ts in heldout_updates:
            policy.update(horizon, action_idx, features, reward, sample_ts)
            TRAINING_BUDGET.checkpoint("heldout_update")

        self.training_phase_timings["heldout_fold_seconds"] = round(
            time.perf_counter() - heldout_fold_started, 6
        )
        for policy in policies.values():
            for head in policy.heads.values():
                if getattr(head, "state_classifier", None) and head.state_classifier.pending:
                    head.state_classifier.fit()

        if progress_enabled:
            self.set_status(progress=validation_end, message=f"{progress_label}: serializing policy model",
                            stage_eta_seconds=0, work_done=replay_total, work_total=replay_total,
                            work_unit="finalization", eta_source="bounded finalization",
                            phase_detail="Replay complete · applying bounded model checkpoint")

        policy_persist_started = time.perf_counter()
        training_audit_summaries = {}
        for agent in agents:
            TRAINING_BUDGET.checkpoint("before_policy_serialize")
            policy = policies[agent["id"]]
            aid = str(agent["id"])
            audit = training_audits.get(aid)
            audit_summary = audit.finalize(
                policy,
                benchmark=benchmark_stats.get(agent["id"]) or {},
                neural_train_rows=(
                    list(neural_train_samples.get(aid) or ())
                    if neural_enabled and finalize_neural else ()
                ),
                neural_holdout_rows=(
                    list(neural_holdout_samples.get(aid) or ())
                    if neural_enabled and finalize_neural else ()
                ),
                neural_artifact=self.neural_training_artifacts.get(aid),
            ) if audit is not None else {}
            training_audit_summaries[aid] = audit_summary
            exported = policy.serialize()
            TRAINING_BUDGET.checkpoint("after_policy_serialize")
            exported['_benchmark_counts'] = benchmark_stats.get(agent['id'], {})
            exported['_frozen_holdout_counts'] = frozen_benchmark_stats.get(aid, {})
            exported['_frozen_dwell_counts'] = frozen_dwell_stats.get(aid, {})
            exported['_training_quality_state'] = {
                "identity": [list(policy.schema.entities), list(policy.actions)],
                "memory": quality_memory[aid].export(),
            }
            exported['_training_quality'] = {
                "patterns": quality_memory[aid].status(), "outcomes": quality_outcomes[aid],
                "historical_accuracy_is_superiority_proof": False,
            }
            audit_summary["quality"] = exported['_training_quality']
            if audit is not None:
                exported['_training_balance_audit_state'] = audit.export_state()
                exported['_training_balance_audit'] = audit_summary
            STORE.save_model(agent["id"], exported)
            self._remember_training_schema(agent, exported)
            TRAINING_BUDGET.checkpoint("after_model_save")

        self.training_phase_timings["policy_serialize_persist_seconds"] = round(
            time.perf_counter() - policy_persist_started, 6
        )

        if progress_enabled:
            self.set_status(progress=model_end, message=f"{progress_label}: saving held-out benchmark",
                            stage_eta_seconds=0, work_done=replay_total, work_total=replay_total,
                            work_unit="finalization", eta_source="bounded finalization",
                            phase_detail="Policy model saved · finalizing benchmark")

        benchmark_persist_started = time.perf_counter()
        if benchmark:
            for agent in agents:
                TRAINING_BUDGET.checkpoint("before_partial_benchmark")
                STORE.set_partial_benchmark(agent["id"], benchmark_stats.get(agent["id"]) or {})
                TRAINING_BUDGET.checkpoint("after_partial_benchmark")

        self.training_phase_timings["benchmark_persist_seconds"] = round(
            time.perf_counter() - benchmark_persist_started, 6
        )

        if progress_enabled:
            self.set_status(progress=benchmark_end, message=f"{progress_label}: final qualification checks",
                            stage_eta_seconds=0, work_done=replay_total, work_total=replay_total,
                            work_unit="finalization", eta_source="bounded finalization",
                            phase_detail="Benchmark saved · checking qualification")

        qualification_started = time.perf_counter()
        qualification_summary = None
        if qualify:
            threshold = clamp(float(OPTIONS.get("candidate_benchmark_threshold", 0.78)), 0.0, 1.0)
            min_samples = max(1, int(OPTIONS.get("candidate_benchmark_min_samples", 12)))
            qualified_count = 0
            paused_count = 0
            for agent in agents:
                TRAINING_BUDGET.checkpoint("qualification_agent")
                stat = benchmark_stats.get(agent["id"]) or {}
                samples = int(stat.get("samples") or 0)
                per_action = stat.get("per_action") or {}
                per_action_accuracy = {
                    key: (float(v.get("correct") or 0) / max(1, int(v.get("samples") or 0)))
                    for key, v in per_action.items() if int(v.get("samples") or 0) > 0
                }
                binary = len(policies[agent["id"]].actions) <= 2 or agent.get("target_property") == "power"
                class_coverage = (len(per_action_accuracy) >= 2) if binary else bool(per_action_accuracy)
                if binary and per_action_accuracy:
                    # Balanced transition accuracy: ON and OFF count equally. An agent
                    # that simply predicts the dominant OFF state cannot pass 78%.
                    score = sum(per_action_accuracy.values()) / len(per_action_accuracy)
                else:
                    score = float(stat.get("correct") or 0) / samples if samples else 0.0
                enough = samples >= min_samples and class_coverage
                prequential_summary = holdout_summary(
                    agent, policies[agent["id"]].actions, stat,
                    minimum_samples=min_samples,
                )
                frozen_summary = holdout_summary(
                    agent, policies[agent["id"]].actions,
                    frozen_benchmark_stats.get(str(agent["id"])) or {},
                    minimum_samples=min_samples,
                )
                frozen_gate_enabled = bool(
                    OPTIONS.get("candidate_frozen_holdout_gate_enabled", False)
                    or (
                        is_fast_reactive_agent(agent)
                        and bool(automation_infos_by_agent.get(agent["id"]))
                    )
                )
                frozen_score = frozen_summary.get("score")
                frozen_gate_passed = bool(
                    frozen_summary.get("status") == "ok"
                    and frozen_score is not None
                    and float(frozen_score) > threshold
                )
                dwell_gate_enabled = bool(is_fast_reactive_agent(agent) and
                    getattr(policies[agent["id"]].schema, "feature_contract_version", 0) >= 3)
                dwell_summary = holdout_summary(agent, policies[agent["id"]].actions,
                    frozen_dwell_stats.get(str(agent["id"])) or {}, minimum_samples=min_samples)
                dwell_gate_passed = bool(dwell_summary["status"] == "ok" and
                    all(value > threshold for value in dwell_summary["per_action_accuracy"].values()))
                if dwell_gate_enabled:
                    score = min(score, float(dwell_summary.get("balanced_accuracy") or 0.0))
                passed = bool(
                    enough
                    and score > threshold
                    and (not frozen_gate_enabled or frozen_gate_passed)
                    and (not dwell_gate_enabled or dwell_gate_passed)
                )
                state = "qualified" if passed else "paused"
                origin_counts = {str(k): int(v or 0) for k, v in (stat.get("origin_counts") or {}).items()}
                automation_rules = int(stat.get("automation_rules") or 0)
                if passed:
                    reason = "recorded-behaviour benchmark passed"
                elif not enough:
                    reason = f"insufficient held-out behaviour samples ({samples}/{min_samples})"
                elif dwell_gate_enabled and not dwell_gate_passed:
                    reason = "held-out state maintenance has insufficient evidence or failed ON/OFF accuracy"
                elif score <= threshold:
                    reason = f"recorded-behaviour benchmark {score:.1%} below {threshold:.0%}"
                elif frozen_gate_enabled and frozen_summary.get("status") != "ok":
                    reason = "frozen holdout has insufficient evidence"
                elif frozen_gate_enabled:
                    reason = (
                        f"frozen holdout {float(frozen_score or 0.0):.1%} "
                        f"below {threshold:.0%}"
                    )
                else:
                    reason = "recorded-behaviour benchmark did not qualify"
                prequential_score = prequential_summary.get("score")
                validation_delta = (
                    float(prequential_score) - float(frozen_score)
                    if prequential_score is not None and frozen_score is not None
                    else None
                )
                detail = {
                    "threshold": threshold, "minimum_samples": min_samples,
                    "balanced": bool(binary), "class_coverage": bool(class_coverage),
                    "per_action_accuracy": per_action_accuracy,
                    "automation_rules": automation_rules,
                    "origin_counts": origin_counts,
                    "additional_signal_objective": stat.get("additional_signal_objective") or {},
                    "training_balance_audit": training_audit_summaries.get(str(agent["id"])) or {},
                    "counts": {"samples": samples, "correct": int(stat.get("correct") or 0),
                               "per_action": stat.get("per_action") or {},
                               "automation_rules": automation_rules,
                               "origin_counts": origin_counts},
                    "prequential_holdout": prequential_summary,
                    "frozen_holdout": frozen_summary,
                    "maintenance_holdout": {**dwell_summary, "enabled": dwell_gate_enabled,
                                            "passed": dwell_gate_passed if dwell_gate_enabled else None,
                                            "unit": "one completed dwell; all bounded interior predictions correct"},
                    "prequential_minus_frozen": validation_delta,
                    "frozen_holdout_gate": {
                        "enabled": frozen_gate_enabled,
                        "passed": frozen_gate_passed if frozen_gate_enabled else None,
                        "mode": (
                            "automation_fast_target_required"
                            if frozen_gate_enabled
                            and is_fast_reactive_agent(agent)
                            and bool(automation_infos_by_agent.get(agent["id"]))
                            else "qualification_gate" if frozen_gate_enabled
                            else "audit_only"
                        ),
                    },
                    "reason": reason,
                }
                detail["mode_after_training"] = "shadow"
                detail["control_qualified"] = bool(passed)
                STORE.set_training_state(
                    agent["id"], state, score=score, samples=samples,
                    source="recorded-behaviour", detail=detail, demote_control=True,
                    shadow_after_completion=True,
                )
                STORE.set_training_progress(agent["id"], float(start_ts), float(end_ts), float(end_ts))
                if passed:
                    qualified_count += 1
                else:
                    paused_count += 1
                STORE.event(
                    agent["id"], "info" if passed else "warning",
                    "candidate_qualified" if passed else "candidate_shadow_observing",
                    (
                        f"Behaviour benchmark {score:.1%} over {samples} held-out transition(s): {reason}. "
                        + ("Control qualification passed; Shadow is active."
                           if passed else "Control remains blocked; Shadow stays active to collect future evidence.")
                    ),
                    detail,
                )
            qualification_summary = {
                "qualified": qualified_count, "paused": paused_count,
                "shadow_active": qualified_count + paused_count,
                "threshold": threshold, "minimum_samples": min_samples,
            }
            if qualified_count or paused_count:
                self.engine.wake_event.set()
            if agent_ids is None:
                STORE.meta_set("candidate_qualification_complete", "1")

        self.training_phase_timings["qualification_seconds"] = round(
            time.perf_counter() - qualification_started, 6
        )

        TRAINING_BUDGET.checkpoint("before_training_event")
        if new_count or qualification_summary:
            STORE.event(
                None, "info", "offline_rl_training",
                f"Added {new_count} selective temporal RL experiences across {len(horizons)} prediction horizons",
                {"experiences": new_count, "prediction_horizons_seconds": horizons,
                 "feature_dimensions": int(OPTIONS.get("feature_dimensions", 128)),
                 "validation_fraction": validation_fraction, "heldout_updates": len(heldout_updates),
                 "qualification": qualification_summary,
                 "temporal_replay": _publish_temporal_replay_stats(),
                 "long_memory": dict(self.training_long_memory_status or {})},
            )
        if self.neural_training_artifacts and not self.worker_mode:
            from tiny_mlp_shadow import publish_training_artifact
            service = getattr(self.engine, "tiny_mlp_shadow", None)
            for aid, artifact in list(self.neural_training_artifacts.items()):
                try:
                    published = publish_training_artifact(STORE, artifact)
                    if service is not None and callable(getattr(service, "invalidate", None)):
                        service.invalidate(aid)
                    STORE.event(
                        aid,
                        "info",
                        "tiny_mlp_supervised_tournament",
                        "Offline supervised Tiny MLP tournament completed; physical authority unchanged",
                        {
                            "selected_backend": published.get("selected_backend"),
                            "trained": published.get("trained"),
                            "tournament": artifact.get("tournament"),
                            "trainer": artifact.get("trainer"),
                            "shadow_only": True,
                            "physical_authority": False,
                        },
                    )
                except Exception as exc:
                    STORE.event(
                        aid,
                        "warning",
                        "tiny_mlp_supervised_publish_failed",
                        "Ridge training completed but the optional Tiny MLP Shadow artifact was not published",
                        {"error": f"{type(exc).__name__}: {exc}", "physical_authority": False},
                    )

        heldout_updates.close()
        _publish_temporal_replay_stats()
        self.training_replay_cache_status = replay_query_cache.status()
        self.training_home_context_cache_status = replay_home_context_cache.status()
        self.training_ram_replay_index_status = (
            ram_replay_index.status() if ram_replay_index is not None
            else dict(self.training_ram_replay_index_status or {})
        )
        self.training_transition_edge_index_status = (
            transition_edge_index.status() if transition_edge_index is not None
            else dict(self.training_transition_edge_index_status or {})
        )
        self.training_feature_snapshot_cache_status = (
            feature_snapshot_cache_diagnostics()
        )
        timeline.close()
        persistence_timeline.close()
        TRAINING_BUDGET.checkpoint("finalization_complete", force=True)
        if progress_enabled:
            self.set_status(progress=float(progress_hi), message=f"{progress_label}: training checkpoint complete",
                            stage_eta_seconds=0, work_done=replay_total, work_total=replay_total,
                            work_unit="finalization", eta_source="complete",
                            phase_detail="Replay, model save, benchmark and qualification complete")
        self.training_phase_timings["finalization_seconds"] = round(
            time.perf_counter() - finalization_wall_started, 4
        )
        self.training_phase_timings["total_seconds"] = round(
            time.perf_counter() - chunk_wall_started, 4
        )
        return new_count
