"""Single-process historical training isolation for Raspberry Pi deployments.

The realtime process remains authoritative for HA ingress, HTTP, queue admission and
physical control. One clean Python child at a time executes a versioned historical replay
chunk against the same WAL database. The parent supervises progress, RSS/CPU/I/O and only
accepts the result if the agent/runtime contract still matches the submitted job.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from storage_files import atomic_text, start_log_drain, worker_storage_environment
import threading
import time
import traceback
import uuid

from settings import (
    APP_VERSION, DATA_DIR, OPTIONS, TRAINING_REVISION, now_ts,
)
from storage_budget import StoragePressure
from sqlite_background import is_sqlite_busy
from training_status_transport import (
    STATUS_ENV, StatusWriter, volatile_status_path, worker_status_path, latest_status,
)

class WorkerBootstrapRequired(RuntimeError):
    """Request one fresh parent bootstrap after a retained checkpoint changed."""


class WorkerSQLiteBusy(RuntimeError):
    """Native transient lock failure in an isolated, unpublished child."""
    pass

def worker_sqlite_error(exc):
    return dict(sqlite_busy=is_sqlite_busy(exc),
                sqlite_errorcode=getattr(exc,'sqlite_errorcode',None),
                sqlite_errorname=getattr(exc,'sqlite_errorname',None))


JOB_FORMAT = "homemind-isolated-training-job"
JOB_VERSION = 1
RESULT_FORMAT = "homemind-isolated-training-result"
RESULT_VERSION = 1
RESOURCE_PROFILE_CONTRACT = "adaptive_ram_first_worker_profile_v1"

AGENT_CONFIG_KEYS = (
    "id", "enabled", "input_entities", "additional_signal", "target_entity", "target_property",
    "min_value", "max_value", "confidence_threshold", "deadband",
    "action_interval", "exploration_step", "exploration_interval",
    "micro_exploration", "ack_timeout", "settling_seconds",
    "manual_hold_seconds",
)
STATE_METADATA_KEYS = (
    "device_class", "unit_of_measurement", "friendly_name", "supported_features",
    "supported_color_modes", "options", "min", "max", "step",
    "min_temp", "max_temp", "target_temp_step", "min_humidity", "max_humidity",
)
TRAINING_STATE_ATTRIBUTE_KEYS = STATE_METADATA_KEYS + (
    # Current target-property attributes are needed to interpret the snapshot, but they
    # are deliberately excluded from runtime_context_fingerprint: normal device changes
    # during a multi-minute replay must not make a finished worker stale.
    "brightness", "temperature", "current_position", "percentage", "volume_level",
    "humidity",
)
REGISTRY_METADATA_KEYS = ("device_id", "area_id", "platform", "integration",
                          "area_mapping_origin", "boundary_for", "arrival_precursor_for",
                          "original_device_class", "disabled_by", "entity_category")

# These knobs affect only worker scheduling/cache pressure. Changing them while a job is
# running must not invalidate a semantically identical model at publication time.
NON_SEMANTIC_TRAINING_OPTION_KEYS = frozenset({
    "background_cpu_duty_cycle",
    "history_background_pause_ms",
    "process_nice",
    "training_archive_batch_rows",
    "training_cpu_duty_cycle",
    "training_experience_batch_rows",
    "training_feature_snapshot_cache_entries",
    "training_feature_snapshot_cache_units",
    "training_home_context_cache_entries",
    "training_home_context_cache_units",
    "training_max_continuous_work_ms",
    "training_process_isolation",
    "training_persistent_worker_enabled",
    "training_persistent_worker_cache_enabled",
    "max_concurrent_training_jobs",
    "training_parallel_agent_workers",
    "training_parallel_worker_memory_limit_mb",
    "training_parallel_min_available_mb",
    "training_replay_ram_cache_entry_rows",
    "training_replay_ram_cache_rows",
    "training_ram_replay_index_mb",
    "training_transition_edge_max_rows_per_entity",
    "training_sqlite_cache_mb",
    "training_preparation_memory_limit_mb",
    "training_recorder_batch_rows",
    "training_recorder_capacity_wait_seconds",
    "training_throttle_max_sleep_seconds",
    "training_worker_memory_available_fraction",
    "training_worker_memory_floor_mb",
    "training_worker_memory_limit_mb",
    "training_worker_memory_reserve_mb",
    "training_worker_memory_total_fraction",
    "training_worker_memory_unknown_fallback_mb",
    "training_worker_nice",
    "training_worker_poll_ms",
    "training_worker_terminate_grace_seconds",
})


class StaleTrainingJob(RuntimeError):
    preserve_training_state = True

    def __init__(self, message, *, preserve_lifecycle=True):
        super().__init__(message)
        self.preserve_lifecycle = bool(preserve_lifecycle)


def _canonical(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        default=str,
    )


def _digest(value):
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def agent_config_fingerprint(agent):
    agent = dict(agent or {})
    return _digest({key: agent.get(key) for key in AGENT_CONFIG_KEYS})


def _compact_training_state_map(state_map):
    """Keep only fields consumed by offline feature selection/replay.

    Home Assistant state attributes can contain very large payloads (maps, media metadata,
    forecasts, device-specific blobs). Shipping the full realtime state snapshot into each
    isolated 6 h worker duplicates those payloads in JSON and again in Python objects.
    The trainer only needs the scalar state, timestamps and the small metadata set below.
    """
    out = {}
    for entity_id, state in (state_map or {}).items():
        state = dict(state or {})
        attrs = dict(state.get("attributes") or {})
        compact_attrs = {
            key: attrs.get(key) for key in TRAINING_STATE_ATTRIBUTE_KEYS if key in attrs
        }
        out[str(entity_id)] = {
            "entity_id": str(state.get("entity_id") or entity_id),
            "state": state.get("state"),
            "attributes": compact_attrs,
            "last_changed": state.get("last_changed"),
            "last_updated": state.get("last_updated"),
        }
    return out


def _compact_training_registry(registry):
    out = {}
    for entity_id, row in (registry or {}).items():
        row = dict(row or {})
        out[str(entity_id)] = {
            key: row.get(key) for key in REGISTRY_METADATA_KEYS if row.get(key) is not None
        }
    return out


def _state_contract(state_map):
    out = {}
    for entity_id, state in sorted((state_map or {}).items()):
        attrs = dict((state or {}).get("attributes") or {})
        out[str(entity_id)] = {
            key: attrs.get(key) for key in STATE_METADATA_KEYS if key in attrs
        }
    return out


def runtime_context_fingerprint(state_map, registry, options):
    """Fingerprint structural training inputs, deliberately ignoring live state values."""
    return _digest({
        "state_metadata": _state_contract(state_map),
        "registry": _compact_training_registry(registry),
        # Full descriptor fingerprint retained for diagnostics/backward compatibility.
        "options": options or {},
        "training_revision": TRAINING_REVISION,
    })


def _semantic_training_options(options):
    out = dict(options or {})
    for key in list(out):
        if (
            key in NON_SEMANTIC_TRAINING_OPTION_KEYS
            or str(key).startswith("training_worker_effective_")
        ):
            out.pop(key, None)
    return out


def training_options_fingerprint(options):
    return _digest({
        "options": _semantic_training_options(options),
        "training_revision": TRAINING_REVISION,
    })


def _payload_training_entities(payload):
    payload = dict(payload or {})
    out = set()
    schema = dict(payload.get("schema") or {})
    out.update(str(x) for x in (schema.get("entities") or ()) if x)
    mask = dict(payload.get("mask") or {})
    out.update(str(x) for x in (mask.get("selected_entities") or ()) if x)
    out.update(str(x) for x in (payload.get("selected_entities") or ()) if x)
    model = payload.get("model")
    if isinstance(model, dict) and model is not payload:
        out.update(_payload_training_entities(model))
    return out


def training_relevant_entities(agent, model=None, schema_item=None, neural_artifact=None):
    """Entities whose structural topology can affect the model being published."""
    agent = dict(agent or {})
    out = set()
    target = agent.get("target_entity")
    if target:
        out.add(str(target))
    out.update(
        str(x) for x in (agent.get("input_entities") or ())
        if x and str(x) != "*"
    )
    out.update(_payload_training_entities(model))
    out.update(_payload_training_entities(schema_item))
    out.update(_payload_training_entities(neural_artifact))
    return out


def training_history_scope(job, store):
    """Use the existing schema/context admission rules, not every HA entity.

    An unrelated diagnostic or retired actuator must not turn its damaged rows
    into a trust boundary for this agent. Wildcard feature screening still gets
    its established eligible candidate pool; learning/selection rules are unchanged.
    """
    from context_engine import ContextEngine
    from context import is_context_candidate_entity, is_fast_reactive_agent
    agent = store.get_agent_config(str(job['agent_id']))
    states, registry = dict(job.get('state_map') or {}), dict(job.get('entity_registry') or {})
    seed = dict(job.get('schema_cache_item') or {})
    raw = store.get_model(agent['id']) or {}
    entities = training_relevant_entities(agent, model=raw, schema_item=seed)
    from additional_signal import entities as additional_entities
    entities.update(additional_entities(agent))
    # Metadata-only construction: no Store means no DDL or history reads on the
    # original database. configure() uses the same mapping/admission implementation.
    context = ContextEngine(OPTIONS)
    context.configure(states, entities=registry)
    entities.update(context.relevant_entities())
    schema = (seed.get('model') or raw).get('schema') or seed.get('schema') or {}
    if '*' in set(agent.get('input_entities') or ('*',)):
        if schema.get('entities'):
            if job.get('generation_rebuild') and is_fast_reactive_agent(agent):
                from training_context_selection import candidates
                entities.update(candidates(agent, (seed.get('model') or raw).get('selection_meta') or {},
                    states, registry, schema['entities']))
        else:
            entities.update(eid for eid, state in states.items()
                            if is_context_candidate_entity(eid, state, context.excluded))
    return entities


def _expand_topology_scope(entity_ids, *registries):
    """Include device siblings because actuator exclusion is device-level."""
    scope = {str(x) for x in (entity_ids or ()) if x}
    device_ids = set()
    compact_registries = []
    for registry in registries:
        compact = _compact_training_registry(registry)
        compact_registries.append(compact)
        for entity_id in list(scope):
            device_id = (compact.get(entity_id) or {}).get("device_id")
            if device_id:
                device_ids.add(str(device_id))
    if device_ids:
        for compact in compact_registries:
            for entity_id, row in compact.items():
                if str((row or {}).get("device_id") or "") in device_ids:
                    scope.add(str(entity_id))
    return scope


def runtime_topology_fingerprint(state_map, registry, entity_ids):
    scope = sorted({str(x) for x in (entity_ids or ()) if x})
    state_map = dict(state_map or {})
    registry = _compact_training_registry(registry)
    return _digest({
        "entity_ids": scope,
        "state_metadata": {
            entity_id: _state_contract({
                entity_id: state_map.get(entity_id)
            }).get(entity_id)
            for entity_id in scope
        },
        "registry": {
            entity_id: registry.get(entity_id)
            for entity_id in scope
        },
        "training_revision": TRAINING_REVISION,
    })


def topology_changed_entities(before_state, before_registry, after_state, after_registry, entity_ids):
    changed = []
    before_state = dict(before_state or {})
    after_state = dict(after_state or {})
    before_registry = _compact_training_registry(before_registry)
    after_registry = _compact_training_registry(after_registry)
    for entity_id in sorted({str(x) for x in (entity_ids or ()) if x}):
        before_contract = _state_contract({
            entity_id: before_state.get(entity_id)
        }).get(entity_id)
        after_contract = _state_contract({
            entity_id: after_state.get(entity_id)
        }).get(entity_id)
        if (
            before_contract != after_contract
            or before_registry.get(entity_id) != after_registry.get(entity_id)
        ):
            changed.append(entity_id)
    return changed


def descriptor_checksum(payload):
    clean = {k: v for k, v in dict(payload or {}).items() if k != "checksum"}
    return _digest(clean)


def _windows_process_start_token(pid):
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    file_time = ctypes.POINTER(wintypes.FILETIME)
    kernel.GetProcessTimes.argtypes = (wintypes.HANDLE, file_time, file_time, file_time, file_time)
    handle = kernel.OpenProcess(0x00101000, False, pid)  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        if kernel.WaitForSingleObject(handle, 0) != 258:  # WAIT_TIMEOUT: process is alive
            return None
        started, exited, cpu_kernel, cpu_user = (wintypes.FILETIME() for _ in range(4))
        if kernel.GetProcessTimes(handle, started, exited, cpu_kernel, cpu_user):
            return str((started.dwHighDateTime << 32) | started.dwLowDateTime)
        return None
    finally:
        kernel.CloseHandle(handle)


def _process_start_token(pid):
    """Return the OS process creation token when available."""
    try:
        pid = int(pid)
        if os.name == 'nt':
            return _windows_process_start_token(pid)
        # QEMU user mode synthesizes /proc/<self>/stat with a different
        # starttime. Read the actual thread-group leader from both processes.
        stat = Path(f"/proc/{pid}/task/{pid}/stat").read_text(encoding="utf-8")
        return stat.rpartition(')')[2].split()[19]
    except (OSError, ValueError, IndexError):
        return None


def _same_process_alive(pid, start_token=None):
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        if os.name == 'nt':
            # On Windows signal 0 is CTRL_C_EVENT, which sends a console signal.
            current = _windows_process_start_token(pid)
            return current is not None and (start_token is None or str(start_token) == current)
        os.kill(pid, 0)
    except (OSError, ValueError):
        return False
    if start_token is None:
        return True
    current = _process_start_token(pid)
    return current is not None and str(current) == str(start_token)


def _atomic_json(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(6):
        try:
            atomic_text(path, _canonical(payload))
            break
        except PermissionError as exc:
            # Windows may briefly deny replacement while the supervisor reads a
            # heartbeat. This is transport contention, not a training/data failure.
            if os.name != 'nt' or getattr(exc,'winerror',None) not in (5,32) or attempt == 5:
                raise
            time.sleep(.01)


def _read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return default


def _host_memory_mb():
    """Reuse the runtime's effective host and container headroom calculation."""
    from runtime_sqlite_cache import memory_headroom
    total, available = memory_headroom()
    return {"total_mb": total, "available_mb": available}


def resolve_training_resource_profile(options=None, memory=None):
    """Resolve a bounded RAM-first worker profile from current host headroom.

    The configured values remain hard ceilings. The effective worker RSS limit is also
    capped by fractions of MemTotal/MemAvailable, leaving explicit memory for HA and the
    realtime parent. Cache sizes are performance-only hints and scale in four tiers.
    """
    options = dict(options or {})
    memory = dict(memory or _host_memory_mb())

    ceiling = max(
        128.0, float(options.get("training_worker_memory_limit_mb", 1536) or 1536)
    )
    floor = max(
        128.0, min(
            ceiling,
            float(options.get("training_worker_memory_floor_mb", 256) or 256),
        )
    )
    total_fraction = max(
        0.10, min(
            0.50,
            float(options.get("training_worker_memory_total_fraction", 0.30) or 0.30),
        )
    )
    available_fraction = max(
        0.20, min(
            0.80,
            float(
                options.get("training_worker_memory_available_fraction", 0.50)
                or 0.50
            ),
        )
    )
    reserve = max(
        128.0, float(options.get("training_worker_memory_reserve_mb", 512) or 512)
    )
    unknown_fallback = max(
        floor, min(
            ceiling,
            float(
                options.get("training_worker_memory_unknown_fallback_mb", 520)
                or 520
            ),
        )
    )

    total_mb = memory.get("total_mb")
    available_mb = memory.get("available_mb")
    candidates = [ceiling]
    if isinstance(total_mb, (int, float)) and float(total_mb) > 0.0:
        candidates.append(max(floor, float(total_mb) * total_fraction))
    if isinstance(available_mb, (int, float)) and float(available_mb) >= 0.0:
        available = float(available_mb)
        by_fraction = available * available_fraction
        by_reserve = max(floor, available - reserve)
        candidates.append(max(floor, min(by_fraction, by_reserve)))
    elif not (isinstance(total_mb, (int, float)) and float(total_mb) > 0.0):
        candidates.append(unknown_fallback)

    effective = int(max(floor, min(candidates)))

    if effective >= 1408:
        tier = "large_ram"
        target = {
            "replay_rows": 65536, "replay_entry_rows": 2048,
            "ram_index_mb": 192,
            "feature_entries": 512, "feature_units": 65536,
            "home_entries": 64, "home_units": 32768, "sqlite_mb": 128,
        }
    elif effective >= 896:
        tier = "large"
        target = {
            "replay_rows": 65536, "replay_entry_rows": 2048,
            "ram_index_mb": 192,
            "feature_entries": 512, "feature_units": 65536,
            "home_entries": 64, "home_units": 32768, "sqlite_mb": 64,
        }
    elif effective >= 640:
        tier = "medium_plus"
        target = {
            "replay_rows": 32768, "replay_entry_rows": 1536,
            "ram_index_mb": min(192, effective // 4),
            "feature_entries": 256, "feature_units": 32768,
            "home_entries": 32, "home_units": 16384, "sqlite_mb": 24,
        }
    elif effective >= 448:
        tier = "medium"
        target = {
            "replay_rows": 16384, "replay_entry_rows": 1024,
            "ram_index_mb": 64,
            "feature_entries": 128, "feature_units": 16384,
            "home_entries": 16, "home_units": 8192, "sqlite_mb": 16,
        }
    else:
        tier = "small"
        target = {
            "replay_rows": 8192, "replay_entry_rows": 512,
            "ram_index_mb": 24,
            "feature_entries": 64, "feature_units": 8192,
            "home_entries": 8, "home_units": 4096, "sqlite_mb": 8,
        }

    def bounded_int(key, default, target_value, *, minimum=0):
        configured = int(options.get(key, default) or 0)
        if configured <= 0 and minimum <= 0:
            return 0
        return max(minimum, min(configured, int(target_value)))

    edge_rows = int(options.get("training_transition_edge_max_rows_per_entity", 65536) or 65536)
    if edge_rows == 65536 and effective >= 768:
        edge_rows = 262144
    worker_options = {
        "training_worker_effective_transition_edge_max_rows_per_entity": edge_rows,
        "training_worker_effective_memory_limit_mb": int(effective),
        "training_worker_effective_replay_cache_rows": bounded_int(
            "training_replay_ram_cache_rows", 65536, target["replay_rows"]
        ),
        "training_worker_effective_replay_cache_entry_rows": bounded_int(
            "training_replay_ram_cache_entry_rows", 2048, target["replay_entry_rows"],
            minimum=64,
        ),
        "training_worker_effective_ram_replay_index_mb": bounded_int(
            "training_ram_replay_index_mb", 192, target["ram_index_mb"]
        ),
        "training_worker_effective_feature_snapshot_cache_entries": bounded_int(
            "training_feature_snapshot_cache_entries", 512, target["feature_entries"]
        ),
        "training_worker_effective_feature_snapshot_cache_units": bounded_int(
            "training_feature_snapshot_cache_units", 65536, target["feature_units"]
        ),
        "training_worker_effective_home_context_cache_entries": bounded_int(
            "training_home_context_cache_entries", 64, target["home_entries"]
        ),
        "training_worker_effective_home_context_cache_units": bounded_int(
            "training_home_context_cache_units", 32768, target["home_units"]
        ),
        "training_worker_effective_sqlite_cache_mb": bounded_int(
            "training_sqlite_cache_mb", 128, target["sqlite_mb"], minimum=2
        ),
    }
    return {
        "contract": RESOURCE_PROFILE_CONTRACT,
        "tier": tier,
        "host_memory_mb": {
            "total": None if total_mb is None else round(float(total_mb), 1),
            "available": (
                None if available_mb is None else round(float(available_mb), 1)
            ),
        },
        "configured_memory_ceiling_mb": round(ceiling, 1),
        "effective_memory_limit_mb": int(effective),
        "reserved_for_parent_mb": round(reserve, 1),
        "worker_options": worker_options,
    }


def parallel_profile_options(options, slots, memory):
    """Share available RAM while retaining the parent's reserve and user ceilings."""
    result = dict(options)
    if slots <= 1:
        return result
    cap = max(448, int(options.get("training_parallel_worker_memory_limit_mb", 1536) or 1536))
    available = memory.get("available_mb")
    if isinstance(available, (int, float)) and available > 0:
        reserve = max(128., float(options.get("training_worker_memory_reserve_mb", 512) or 512))
        cap = min(cap, max(128, int((available - reserve) / slots)))
    result["training_worker_memory_limit_mb"] = min(
        int(options.get("training_worker_memory_limit_mb", 1536) or 1536), cap)
    return result


def _proc_metrics(pid):
    result = {
        "rss_mb": None,
        "rss_anon_mb": None,
        "rss_file_mb": None,
        "rss_shmem_mb": None,
        "vm_size_mb": None,
        "cpu_seconds": None,
        "read_bytes": None,
        "write_bytes": None,
    }
    try:
        status = Path(f"/proc/{int(pid)}/status").read_text(encoding="utf-8")
        wanted = {
            "VmRSS": "rss_mb",
            "RssAnon": "rss_anon_mb",
            "RssFile": "rss_file_mb",
            "RssShmem": "rss_shmem_mb",
            "VmSize": "vm_size_mb",
        }
        for line in status.splitlines():
            key, _, raw = line.partition(":")
            field = wanted.get(key)
            if field is None:
                continue
            parts = raw.split()
            if parts:
                result[field] = float(parts[0]) / 1024.0
    except (OSError, ValueError, IndexError):
        pass
    try:
        fields = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8").split()
        ticks = float(os.sysconf("SC_CLK_TCK"))
        result["cpu_seconds"] = (float(fields[13]) + float(fields[14])) / ticks
    except (OSError, ValueError, IndexError):
        pass
    try:
        io = Path(f"/proc/{int(pid)}/io").read_text(encoding="utf-8")
        for line in io.splitlines():
            key, _, raw = line.partition(":")
            if key == "read_bytes":
                result["read_bytes"] = int(raw.strip())
            elif key == "write_bytes":
                result["write_bytes"] = int(raw.strip())
    except (OSError, ValueError):
        pass
    return result


def _job_dir():
    path = Path(DATA_DIR) / "training_jobs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _generation_path(job):
    # SQLite data has its own quota; it must not consume the 128 MiB JSON/log
    # transport directory budget while a valid large generation is prepared.
    result=Path(job['result_path']).resolve()
    directory = result.parent / 'history_generations'
    if job.get('generation_storage') == 'tmpfs':
        from training_scratch import generation_directory

        directory = generation_directory(result.parent)
    return directory / result.with_suffix('.generation.db').name


def _checked_generation_path(job, result):
    from history_recovery import RecoveryUnavailable

    generation = _generation_path(job)
    reported_path = result.get('generation_path')
    if not reported_path or Path(reported_path).resolve() != generation or generation.is_symlink():
        raise RecoveryUnavailable('Worker reported an unexpected training generation path')
    if job.get('generation_storage') == 'tmpfs' and generation.exists():
        from training_scratch import verify_directory

        verify_directory(generation.parent)
    return generation


def _prune_job_files(keep=12):
    try:
        files = sorted(
            (p for p in _job_dir().glob("*") if p.is_file() and not p.is_symlink() and not p.name.startswith(('.','resume-'))),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        job_ids = []
        for path in files:
            stem = path.name.split(".", 1)[0]
            if stem not in job_ids:
                job_ids.append(stem)
        for old in job_ids[int(keep):]:
            for path in _job_dir().glob(old + ".*"):
                try:
                    path.unlink()
                except OSError:
                    pass
    except OSError:
        pass


def _snapshot_parent_context(history, agent_id):
    refresh = getattr(history.engine, 'refresh_automation_context', None)
    if callable(refresh):
        refresh()
    with history.engine.lock:
        state_map = _compact_training_state_map(history.engine.state_map)
        registry = _compact_training_registry(history.engine.entity_registry)
        relevance = dict(history.engine.context_relevance.get(agent_id) or {})
    return state_map, registry, relevance


def _build_job(history, start_ts, end_ts, kwargs):
    from storage import STORE
    from storage_budget import require_storage_available, run_storage_write
    run_storage_write(STORE, lambda: require_storage_available(STORE),
        getattr(history, 'stop_event', threading.Event()), getattr(history, 'job_cancel_event', None))
    from ha import AUTOMATION_KNOWLEDGE

    agent_ids = sorted(set(kwargs.get("agent_ids") or ()))
    if len(agent_ids) != 1:
        raise ValueError("isolated training requires exactly one agent")
    agent_id = str(agent_ids[0])
    agent = STORE.get_agent_config(agent_id)
    if not agent:
        raise ValueError("agent not found")

    state_map, registry, relevance = _snapshot_parent_context(history, agent_id)
    hints, automation_infos = AUTOMATION_KNOWLEDGE.hints_for_target(agent["target_entity"])
    schema_item = dict(
        (getattr(history, "training_schema_cache", {}) or {}).get(agent_id) or {}
    )
    job_id = uuid.uuid4().hex[:16]
    root = _job_dir()
    job = {
        "format": JOB_FORMAT,
        "version": JOB_VERSION,
        "job_id": job_id,
        "app_version": APP_VERSION,
        "training_revision": TRAINING_REVISION,
        "created_at": now_ts(),
        "parent_pid": os.getpid(),
        "parent_start_token": _process_start_token(os.getpid()),
        "agent_id": agent_id,
        "generation_rebuild": bool(getattr(history, 'training_generation_rebuild', False)),
        "training_generation": True,
        "agent_fingerprint": agent_config_fingerprint(agent),
        "context_fingerprint": runtime_context_fingerprint(
            state_map, registry, dict(OPTIONS)
        ),
        "options_fingerprint": training_options_fingerprint(dict(OPTIONS)),
        "state_map": state_map,
        "entity_registry": registry,
        "context_relevance": relevance,
        "automation_hints": list(hints or ()),
        "automation_infos": list(automation_infos or ()),
        "schema_cache_item": schema_item,
        "options": dict(OPTIONS),
        "context_snapshot": {
            "state_entities": len(state_map),
            "registry_entities": len(registry),
            "contract": "compact_training_context_v1",
        },
        "start_ts": float(start_ts),
        "end_ts": float(end_ts),
        "train_kwargs": {
            "qualify": bool(kwargs.get("qualify", False)),
            "include_candidates": bool(kwargs.get("include_candidates", False)),
            "benchmark": bool(kwargs.get("benchmark", False)),
            "accumulate_benchmark": bool(kwargs.get("accumulate_benchmark", False)),
            "progress_lo": kwargs.get("progress_lo"),
            "progress_hi": kwargs.get("progress_hi"),
            "progress_label": kwargs.get("progress_label"),
            "continuation_from_ts": kwargs.get("continuation_from_ts"),
            "include_long_memory": bool(kwargs.get("include_long_memory", False)),
            "long_memory_recent_start_ts": kwargs.get("long_memory_recent_start_ts"),
            "long_memory_reference_end_ts": kwargs.get("long_memory_reference_end_ts"),
            "finalize_neural": bool(kwargs.get("finalize_neural", True)),
        },
        "status_path": str(root / f"{job_id}.status.json"),
        "result_path": str(root / f"{job_id}.result.json"),
        "log_path": str(root / f"{job_id}.log"),
    }
    job["checksum"] = descriptor_checksum(job)
    job["job_path"] = str(root / f"{job_id}.job.json")
    # job_path is transport metadata and is intentionally outside the checksum contract.
    return job


def _build_sequence_job(history, chunks):
    """Build one isolated descriptor containing the existing logical 6 h chunks."""
    chunks = list(chunks or ())
    if not chunks:
        raise ValueError("persistent training sequence requires at least one chunk")
    first = dict(chunks[0])
    first_kwargs = dict(first.get("train_kwargs") or {})
    job = _build_job(
        history,
        float(first["start_ts"]),
        float(first["end_ts"]),
        first_kwargs,
    )
    root = Path(job["job_path"]).parent
    normalized = []
    for index, raw in enumerate(chunks):
        row = dict(raw or {})
        kwargs = dict(row.get("train_kwargs") or {})
        if sorted(set(kwargs.get("agent_ids") or ())) != [str(job["agent_id"])]:
            raise ValueError("persistent sequence chunks must target the same agent")
        normalized.append({
            "index": int(index),
            "start_ts": float(row["start_ts"]),
            "end_ts": float(row["end_ts"]),
            "train_kwargs": {
                key: value for key, value in kwargs.items()
                if key != "agent_ids"
            },
            "checkpoint_cursor_ts": float(
                row.get("checkpoint_cursor_ts", row["end_ts"])
            ),
            "checkpoint_meta": dict(row.get("checkpoint_meta") or {}),
        })
    job["sequence_chunks"] = normalized
    job["sequence_start_ts"] = float(
        chunks[0].get("sequence_start_ts", normalized[0]["start_ts"])
    )
    job["sequence_target_end_ts"] = float(
        chunks[-1].get("sequence_target_end_ts", normalized[-1]["end_ts"])
    )
    job["rollback_path"] = str(root / f"{job['job_id']}.rollback.json")
    job["sequence_contract"] = "persistent_agent_training_worker_v1"
    job["checksum"] = descriptor_checksum(job)
    return job


def _apply_status(history, payload):
    if not isinstance(payload, dict) or not payload:
        return
    allowed = {
        "phase", "progress", "message", "chunk_done", "chunk_total",
        "stage_eta_seconds", "work_done", "work_total", "work_unit",
        "eta_source", "phase_detail",
    }
    kwargs = {key: payload[key] for key in allowed if key in payload}
    if kwargs:
        history.set_status(**kwargs)
    if payload.get('training_stage'):
        history.training_process_status['stage']=payload['training_stage']
    if isinstance(payload.get('preparation'),dict):
        history.training_process_status['preparation'] = dict(payload['preparation'])
    # Worker status is an observation, not authority to change the parent job's
    # clock, progress mapping or model. Keep fractional throughput and live profiling
    # while allowing the parent to calculate its complete-pass ETA exactly once.
    with history.lock:
        for field in ('training_rows_per_second', 'history_rows_per_second'):
            if field in payload:
                setattr(history, field, max(0.0, float(payload[field] or 0.0)))
        for field, attribute in (
            ('training_phase_timings', 'training_phase_timings'),
            ('temporal_replay', 'temporal_replay_stats'),
            ('training_ram_replay_index', 'training_ram_replay_index_status'),
            ('training_transition_edge_index', 'training_transition_edge_index_status'),
            ('training_feature_snapshot_cache', 'training_feature_snapshot_cache_status'),
            ('training_home_context_cache', 'training_home_context_cache_status'),
            ('training_replay_cache', 'training_replay_cache_status'),
        ):
            if isinstance(payload.get(field), dict):
                setattr(history, attribute, dict(payload[field]))
        if payload.get('training_preparation_active'):
            history.eta_seconds = history.stage_eta_seconds = history.training_overall_eta_seconds = None
        if payload.get('updated_at') is not None:
            history.training_process_status['status_updated_at'] = float(payload['updated_at'])


def _terminate(process, grace_seconds=2.0):
    if process.poll() is not None:
        return
    process.terminate()
    deadline = time.monotonic() + max(0.1, float(grace_seconds))
    while process.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    if process.poll() is None:
        process.kill()
        try:
            process.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass


def _restore_rejected_chunk(
    store, agent_id, agent_before, model_before, *, preserve_lifecycle=False
):
    if preserve_lifecycle:
        # A concurrent configuration edit is authoritative. Restore only the previous
        # model checkpoint, then explicitly invalidate training authority. The child may
        # have reached benchmark/qualification after the edit, so keeping whichever
        # lifecycle row happens to be latest is not safe.
        store.restore_model_snapshot(agent_id, model_before)
        store.set_training_state(
            agent_id,
            "needs_retrain",
            score=None,
            samples=0,
            source=None,
            detail={
                "reason": (
                    "Configuration changed during isolated training; "
                    "stale worker result rejected"
                )
            },
        )
    else:
        restore = getattr(store, "restore_training_chunk_snapshot", None)
        if callable(restore):
            restore(agent_id, agent_before, model_before)
        else:
            store.restore_model_snapshot(agent_id, model_before)
    store.discard_uncommitted_experiences(agent_id)
    store.touch_agent_index()


def aggregate_training_sequence_profile(chunk_reports):
    """Aggregate one selected-agent persistent-worker pass for diagnostics.

    Timers in training_phase_timings are deliberately reported as observed metrics,
    not an additive flame graph: feature-build/SQLite timers are nested inside replay.
    Per-chunk timings remain authoritative and this summary makes the complete job
    visible without retaining unbounded trace entries.
    """
    reports = list(chunk_reports or ())
    seconds = {}
    counters = {}
    for report in reports:
        timings = dict((report or {}).get("training_phase_timings") or {})
        for key, value in timings.items():
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            if str(key).endswith("_seconds"):
                seconds[key] = float(seconds.get(key, 0.0)) + float(value)
            elif str(key).endswith((
                "_rows", "_lookups", "_hits", "_misses", "_builds",
                "_loads", "_ids", "_timestamps", "_dwells", "_processed",
                "_planned", "_sql_queries",
            )):
                counters[key] = float(counters.get(key, 0.0)) + float(value)

    elapsed = sum(float((row or {}).get("elapsed_seconds") or 0.0) for row in reports)
    slowest = sorted(
        (
            {
                "index": int((row or {}).get("index") or 0),
                "elapsed_seconds": float((row or {}).get("elapsed_seconds") or 0.0),
                "replay_seconds": float(
                    ((row or {}).get("training_phase_timings") or {}).get(
                        "replay_seconds"
                    ) or 0.0
                ),
                "finalization_seconds": float(
                    ((row or {}).get("training_phase_timings") or {}).get(
                        "finalization_seconds"
                    ) or 0.0
                ),
            }
            for row in reports
        ),
        key=lambda row: row["elapsed_seconds"],
        reverse=True,
    )[:5]
    final_cache = dict(
        (reports[-1].get("training_feature_snapshot_cache") or {})
        if reports else {}
    )
    neural_deferred_chunks = 0
    neural_executed_chunks = 0
    for report in reports:
        timings = dict((report or {}).get("training_phase_timings") or {})
        requested = bool(timings.get("neural_finalize_requested"))
        deferred = bool(timings.get("tiny_mlp_finalization_deferred"))
        if deferred:
            neural_deferred_chunks += 1
        elif requested:
            neural_executed_chunks += 1
    final_neural_rows = int(
        (((reports[-1] if reports else {}).get("training_phase_timings") or {}).get(
            "neural_train_samples_buffered"
        )) or 0
    )
    steps = counters.get("replay_driver_rows_processed", 0)
    duration = seconds.get("replay_seconds", 0)
    queries = counters.get("replay_tracker_sql_queries")
    rates = {
        "driver_rows_per_second": round(steps / duration, 4) if duration else None,
        "tracker_sql_per_1000_driver_rows": (
            round(1000 * queries / steps, 4) if steps and queries is not None else None
        ),
    }
    return {
        "contract": "persistent_training_session_profile_v1",
        "replay_rates": rates,
        "chunks": len(reports),
        "chunk_elapsed_seconds": round(elapsed, 4),
        "phase_seconds": {
            key: round(value, 6) for key, value in sorted(seconds.items())
        },
        "counters": {
            key: int(value) if float(value).is_integer() else float(value)
            for key, value in sorted(counters.items())
        },
        "slowest_chunks": slowest,
        "neural_finalization": {
            "deferred_chunks": int(neural_deferred_chunks),
            "executed_chunks": int(neural_executed_chunks),
            "final_buffered_train_rows": int(final_neural_rows),
            "contract": "final_chunk_neural_finalize_v1",
        },
        "feature_snapshot_session": {
            "persistent": bool(final_cache.get("session_persistent")),
            "entries": int(final_cache.get("entries") or 0),
            "units": int(final_cache.get("units") or 0),
            "hits": int(final_cache.get("hits") or 0),
            "misses": int(final_cache.get("misses") or 0),
            "builds": int(final_cache.get("builds") or 0),
            "evictions": int(final_cache.get("evictions") or 0),
            "build_seconds": float(final_cache.get("build_seconds") or 0.0),
            "hit_rate": final_cache.get("hit_rate"),
        },
        "note": "phase timers can be nested; do not sum them as exclusive CPU time",
    }


def run_isolated_training_sequence(history, chunks):
    """Run all logical chunks for one agent in one supervised child process."""
    chunks = list(chunks or ())
    if not chunks:
        return 0
    first = dict(chunks[0])
    kwargs = dict(first.get("train_kwargs") or {})
    kwargs["_persistent_sequence_chunks"] = chunks
    return run_isolated_training_chunk(
        history,
        float(first["start_ts"]),
        float(chunks[-1]["end_ts"]),
        **kwargs,
    )


def run_isolated_training_chunk(history, start_ts, end_ts, **kwargs):
    """Supervise one clean worker process while realtime remains in the parent."""
    from storage import STORE

    sequence_chunks = kwargs.pop("_persistent_sequence_chunks", None)
    if sequence_chunks:
        job = _build_sequence_job(history, sequence_chunks)
    else:
        job = _build_job(history, start_ts, end_ts, kwargs)
    job_path = Path(job.pop("job_path"))
    return _supervise_generation(history, start_ts, end_ts, job, job_path)


def _resume_path(agent_id):
    return _job_dir() / ('resume-'+hashlib.sha256(str(agent_id).encode()).hexdigest()[:24]+'.json')


def pending_training_agents(store):
    from history_recovery import generation_already_published
    for path in _job_dir().glob('resume-*.json'):
        item=_read_json(path,{}) or {}
        if item.get('source')==str(Path(store.path).resolve()) and item.get('state') in ('running','waiting_wal','waiting_sqlite'):
            job = item['job']
            agent_id = str(job['agent_id'])
            if generation_already_published(store, agent_id, job.get('job_id')):
                path.unlink(missing_ok=True)
            else:
                yield agent_id


def _retire_legacy_preparation(item):
    """Remove only a verified v5 scratch file after its recorded child is dead.

    Unknown/live owners are retained. Versioned filenames already prevent reuse.
    No archive, coverage, candidate, model or Correct path is accepted here.
    """
    import sqlite3
    from contextlib import closing
    job=item['job']
    status=_read_json(job.get('status_path',''),{}) or {}
    pid=status.get('worker_pid')
    if not pid or _same_process_alive(int(pid)):
        return False
    source=str(Path(item['source']).resolve())
    key=hashlib.sha256((source+'|'+str(job['agent_id'])+'|training-history-generation-v5').encode()).hexdigest()[:24]
    path=_generation_path(job).parent/('.preparing-'+key+'.db')
    if path.is_symlink() or not path.is_file():
        return False
    try:
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as conn:
            payload=json.loads(conn.execute('SELECT payload FROM __training_copy_state WHERE id=1').fetchone()[0])
        identity=payload['identity']
        if identity.get('source')!=source or identity.get('agent_id')!=job['agent_id'] or identity.get('contract')!='training-history-generation-v5':
            return False
    except (sqlite3.Error,ValueError,TypeError,KeyError):
        return False
    try:
        for suffix in ('','-journal','-wal','-shm'):
            Path(str(path)+suffix).unlink(missing_ok=True)
    except OSError:
        return False  # An unproven/open owner is retained, never blocks fresh v6.
    return True


def _recover_01510_preparation(history, agent_id, store):
    """Adopt an exact, abandoned v6 job after the 0.15.10 watchdog failure.

    Never reinterpret its cursor against a new end time. Reuse the old frozen
    interval only after checking the descriptor, dead owner, source fence, scope
    and current agent/model. If any proof is missing, normal rebuild is safer.
    """
    import sqlite3
    from contextlib import closing
    from training_generation import CONTRACT
    from training_snapshot import validate
    root = _job_dir().resolve()
    source = Path(store.path).resolve()
    for path in sorted(root.glob('*.job.json'), key=lambda x:x.stat().st_mtime, reverse=True):
        if path.is_symlink():
            continue
        job = _read_json(path,{}) or {}
        job_id = str(job.get('job_id',''))
        if (len(job_id)!=16 or any(c not in '0123456789abcdef' for c in job_id)
                or path.name!=job_id+'.job.json' or job.get('agent_id')!=agent_id
                or job.get('app_version')!='0.15.10' or job.get('training_revision')!=TRAINING_REVISION
                or not job.get('training_generation') or not job.get('sequence_chunks')
                or bool(job.get('generation_rebuild'))!=bool(getattr(history,'training_generation_rebuild',False))
                or job.get('agent_fingerprint')!=agent_config_fingerprint(store.get_agent_config(agent_id))
                or job.get('options_fingerprint')!=training_options_fingerprint(dict(OPTIONS))
                or job.get('checksum')!=descriptor_checksum(job)):
            continue
        status_path = root/(job_id+'.status.json')
        result_path = root/(job_id+'.result.json')
        if (Path(job.get('status_path','')).resolve()!=status_path
                or Path(job.get('result_path','')).resolve()!=result_path
                or Path(job.get('log_path','')).resolve()!=root/(job_id+'.log')
                or status_path.is_symlink() or result_path.exists()):
            continue
        status = _read_json(status_path,{}) or {}
        pid = status.get('worker_pid')
        if not status.get('training_preparation_active') or not pid or _same_process_alive(pid):
            continue
        key=hashlib.sha256((str(source)+'|'+str(agent_id)+'|'+CONTRACT).encode()).hexdigest()[:24]
        working=root/'history_generations'/('.preparing-'+key+'.db')
        if not working.is_file() or working.is_symlink():
            continue
        try:
            with closing(sqlite3.connect(working,timeout=.2)) as scratch:
                state=json.loads(scratch.execute('SELECT payload FROM __training_copy_state WHERE id=1').fetchone()[0])
            identity=dict(contract=CONTRACT,source=str(source),entities=sorted(training_history_scope(job,store)),
                start=float(job['sequence_start_ts']),end=float(job['sequence_target_end_ts']),
                agent_id=agent_id,rebuild=bool(job.get('generation_rebuild')))
            if state.get('identity')!=identity or not state.get('bootstrap_complete'):
                continue
            with closing(sqlite3.connect(source.as_uri()+'?mode=ro',uri=True,timeout=.2)) as live:
                validate(live,state['boundary'])
                model=live.execute('SELECT model_json FROM rl_models WHERE agent_id=?',(agent_id,)).fetchone()
                digest=hashlib.sha256(model[0].encode()).hexdigest() if model else None
                if digest!=state.get('model_fingerprint'):
                    continue
                if live.execute("SELECT 1 FROM sqlite_master WHERE name='tiny_mlp_shadow_models'").fetchone():
                    neural=live.execute('SELECT * FROM tiny_mlp_shadow_models WHERE agent_id=?',(agent_id,)).fetchone()
                    digest=hashlib.sha256(json.dumps(tuple(neural),default=str).encode()).hexdigest() if neural else None
                    if digest!=state.get('neural_fingerprint'):
                        continue
        except (sqlite3.Error,RuntimeError,OSError,ValueError,TypeError,KeyError):
            continue
        job['app_version']=APP_VERSION
        job['checksum']=descriptor_checksum(job)
        return dict(source=str(source),state='retry_preparation',attempts=0,job=job,job_path=str(path))
    return None


def resume_deferred_training(history, agent_id):
    from storage import STORE
    item=_read_json(_resume_path(agent_id),{}) or {}
    if not item and getattr(history,'training_generation_rebuild',False):
        item=_recover_01510_preparation(history,agent_id,STORE) or {}
        if item:
            STORE.event(agent_id,'info','training_preparation_resumed',
                        'Resuming committed preparation from the original frozen history interval',
                        {'job_id':item['job']['job_id'],'previous_version':'0.15.10'})
    if item.get('source')!=str(Path(STORE.path).resolve()) or item.get('state') not in ('running','waiting_wal','waiting_sqlite','retry_preparation','exhausted'):
        return False
    job=item['job']
    from history_recovery import generation_already_published
    if generation_already_published(STORE, agent_id, job.get('job_id')):
        _resume_path(agent_id).unlink(missing_ok=True)
        return False
    if item.get('state') in ('retry_preparation','exhausted'):
        if bool(job.get('generation_rebuild'))!=bool(getattr(history,'training_generation_rebuild',False)):
            return False
        if job.get('options_fingerprint')!=training_options_fingerprint(dict(OPTIONS)):
            _resume_path(agent_id).unlink(missing_ok=True)
            return False
        if item['state']=='exhausted':
            item['attempts']=0  # An explicit retry starts a new stall budget.
    previous_version = job.get('app_version')
    compatible_upgrade = APP_VERSION == '0.16.0' and (
        previous_version == '0.15.28'
        or (previous_version == '0.15.27' and item['state'] == 'exhausted')
    )
    if (compatible_upgrade and job.get('training_generation') is True
            and job.get('training_revision') == TRAINING_REVISION
            and job.get('checksum') == descriptor_checksum(job)
            and bool(job.get('generation_rebuild')) == bool(getattr(history, 'training_generation_rebuild', False))
            and job.get('options_fingerprint') == training_options_fingerprint(dict(OPTIONS))):
        # The worker still validates the frozen source prefix and model contracts.
        job['app_version'] = APP_VERSION
        job['checksum'] = descriptor_checksum(job)
    if item.get('state')=='running':
        item['attempts']=int(item.get('attempts',0))+1
    if job.get('app_version')!=APP_VERSION or job.get('agent_fingerprint')!=agent_config_fingerprint(STORE.get_agent_config(agent_id)):
        # Retire the stale descriptor. The caller builds a fresh job from the
        # durable archive and coverage cache; it must not execute old SQL contracts.
        _resume_path(agent_id).unlink(missing_ok=True)
        if job.get('app_version') != APP_VERSION:
            _retire_legacy_preparation(item)
            return False
        raise StaleTrainingJob('Deferred training descriptor no longer matches agent/version',preserve_lifecycle=True)
    job['parent_pid']=os.getpid()
    job['parent_start_token']=_process_start_token(os.getpid())
    _supervise_generation(history,job['start_ts'],job['end_ts'],job,Path(item['job_path']),item)
    return True


def _supervise_generation(history,start_ts,end_ts,job,job_path,saved=None):
    from storage import STORE
    from storage_budget import run_storage_write, require_storage_available
    from telemetry import RUNTIME_DEBUG
    if not job.get('training_generation'):
        return _run_isolated_training_attempt(history,start_ts,end_ts,job,job_path)
    marker=_resume_path(job['agent_id'])
    state=dict(saved or {},source=str(Path(STORE.path).resolve()),job=job,job_path=str(job_path))
    attempts=int(state.get('attempts',0))
    best_progress=tuple(state.get('wal_copy_progress') or (0,0))
    wal_stall_limit=5
    busy_attempts=int(state.get('busy_attempts',0))
    bootstrap_retried = False
    stop=getattr(history,'stop_event',threading.Event())
    cancel=getattr(history,'job_cancel_event',None)
    def trace_pressure(reason):
        if not RUNTIME_DEBUG.enabled:
            return
        RUNTIME_DEBUG.instant(
            'training_storage_pressure', reason=reason, stall_attempts=attempts,
            checkpointed_rows=best_progress[0], completed_queries=best_progress[1],
            wal_bytes=getattr(history, 'training_process_status', {}).get('wal_bytes'),
            wal_limit_bytes=STORE.storage_budget.wal_limit,
        )

    while True:
        if attempts>=wal_stall_limit:
            state.update(state='exhausted',attempts=attempts)
            _atomic_json(marker,state)
            history.training_process_status={**getattr(history,'training_process_status',{}),
                'state':'paused','storage_pressure_reason':'wal_retry_exhausted'}
            exc=StoragePressure('WAL deferral limit without durable preparation progress exhausted; previous model retained; explicit retry required')
            trace_pressure('wal_retry_exhausted')
            exc.reason='wal_retry_exhausted'
            raise exc
        state.update(state='running',attempts=attempts)
        _atomic_json(marker,state)
        try:
            result=_run_isolated_training_attempt(history,start_ts,end_ts,job,job_path)
            marker.unlink(missing_ok=True)
            return result
        except WorkerBootstrapRequired as exc:
            if bootstrap_retried:
                from history_recovery import RecoveryUnavailable
                marker.unlink(missing_ok=True)
                raise RecoveryUnavailable(str(exc)) from exc
            bootstrap_retried = True
        except WorkerSQLiteBusy as exc:
            # The failed child has exited; no source connection or publication
            # remains active. Retry the original frozen descriptor, not Recorder.
            busy_attempts+=1
            if busy_attempts>=5:
                state.update(state='retry_preparation',busy_attempts=0)
                _atomic_json(marker,state)
                error=StoragePressure('SQLite worker lock retry limit exhausted; previous model retained')
                error.reason='sqlite_busy_exhausted'
                raise error from exc
            state.update(state='waiting_sqlite',busy_attempts=busy_attempts)
            _atomic_json(marker,state)
            history.training_process_status={**getattr(history,'training_process_status',{}),
                'state':'waiting_sqlite','sqlite_busy_retries':busy_attempts,
                'message':'Waiting for SQLite writer; retrying frozen training job'}
            STORE.event(job['agent_id'],'info','training_sqlite_retry',
                        'Transient SQLite lock; retrying the same training job',
                        dict(attempt=busy_attempts,job_id=job['job_id'],error=str(exc)))
            delay=min(8.,2.**busy_attempts)
            until=time.monotonic()+delay
            while time.monotonic()<until:
                if stop.wait(min(.2,max(0.,until-time.monotonic()))) or (cancel is not None and cancel.is_set()):
                    marker.unlink(missing_ok=True)
                    raise InterruptedError('SQLite worker retry cancelled')
        except StoragePressure as exc:
            if getattr(exc,'reason',None)=='sqlite_busy_exhausted':
                state.update(state='retry_preparation',busy_attempts=0)
                _atomic_json(marker,state)
                raise
            if getattr(exc,'reason',None)!='wal_budget':
                marker.unlink(missing_ok=True)
                raise
            progress = getattr(exc,'durable_copy_progress',None)
            if (isinstance(progress,(tuple,list)) and len(progress)==2
                    and all(type(value) is int and value>=0 for value in progress)
                    and tuple(progress)>best_progress):
                best_progress=tuple(progress)
                attempts=0
            else:
                attempts+=1
            state.update(state='waiting_wal',attempts=attempts,wal_copy_progress=best_progress)
            _atomic_json(marker,state)
            worker=getattr(STORE,'_wal_checkpoint_worker',None)
            if worker is not None:
                worker.request_recovery()
            def on_wait(data):
                history.training_process_status={**getattr(history,'training_process_status',{}),
                    'state':'waiting_wal','storage_retry_attempt':attempts,'storage_retry_limit':wal_stall_limit,
                    'message':'Waiting for WAL maintenance; committed preparation retained',
                    'wal_checkpointed_preparation_rows':best_progress[0],
                    'wal_completed_preparation_queries':best_progress[1],
                    'storage_pressure_reason':'wal_budget',
                    'wal_bytes':data.get('wal_bytes'),
                    'wal_limit_bytes':data.get('wal_max_bytes',STORE.storage_budget.wal_limit)}
            on_wait(STORE.storage_budget.snapshot())
            trace_pressure('wal_budget')
            if attempts>=wal_stall_limit:
                continue
            # No child, source reader or Store lock is alive while waiting.
            if stop.wait(min(8.,2.**attempts)) or (cancel is not None and cancel.is_set()):
                marker.unlink(missing_ok=True)
                raise InterruptedError('Deferred training cancelled')
            try:
                run_storage_write(STORE,lambda:require_storage_available(STORE),stop,cancel,
                                  timeout=90.,on_wait=on_wait)
            except StoragePressure as wait_error:
                if getattr(wait_error,'reason',None)=='wal_budget':
                    wait_error.reason='wal_wait_timeout'
                history.training_process_status={**history.training_process_status,
                    'state':'paused','storage_pressure_reason':getattr(wait_error,'reason',None)}
                trace_pressure(getattr(wait_error, 'reason', None))
                state.update(state='exhausted')
                _atomic_json(marker,state)
                raise
        except InterruptedError:
            marker.unlink(missing_ok=True)
            raise
        except Exception as exc:
            from training_generation import TrainingPreparationNoProgress
            if isinstance(exc,TrainingPreparationNoProgress):
                # Explicit retry may resume the same durable prefix, but a
                # watchdog failure must not create an automatic restart loop.
                state.update(state='retry_preparation')
                _atomic_json(marker,state)
            else:
                marker.unlink(missing_ok=True)
            raise


def preparation_progress_token(preparation):
    # A row-copy watchdog remains strict. Only a distinct finalization
    # operation may advance using actual SQLite VM work instead of row keys.
    if preparation.get('copy_strategy')=='generation_finalization' and preparation.get('operation'):
        return ('finalization',preparation['operation'],preparation.get('operation_vm_steps',0))
    return (preparation.get('query_key'), preparation.get('current_cursor'), preparation.get('copy_strategy'))


def _validate_completed_worker_context(history, store, job, result):
    agent_id = job['agent_id']
    if result.get("job_id") != job["job_id"]:
        raise RuntimeError("isolated training result job id mismatch")

    current_agent = store.get_agent_config(agent_id)
    if agent_config_fingerprint(current_agent) != job["agent_fingerprint"]:
        raise StaleTrainingJob(
            "agent configuration changed while isolated training was running",
            preserve_lifecycle=True,
        )
    current_state, current_registry, _ = _snapshot_parent_context(history, agent_id)

    expected_options = job.get("options_fingerprint")
    if expected_options is None:
        expected_options = training_options_fingerprint(
            job.get("options") or dict(OPTIONS)
        )
    current_options = training_options_fingerprint(dict(OPTIONS))
    if current_options != expected_options:
        raise StaleTrainingJob(
            "training-semantic options changed while isolated training was running",
            preserve_lifecycle=False,
        )

    # Long Pi training jobs routinely overlap harmless HA Entity Registry refreshes.
    # Validate only topology that can affect the model actually produced by this
    # worker, plus device siblings used by controllable-context exclusion.
    model_after = result.get('generation_model') or store.get_model(agent_id) or {}
    schema_item_after = result.get("schema_cache_item") or {}
    neural_artifact = (
        (dict(result.get("neural_training_artifacts") or {})).get(agent_id)
        or {}
    )
    relevant_entities = training_relevant_entities(
        current_agent,
        model=model_after,
        schema_item=schema_item_after,
        neural_artifact=neural_artifact,
    )
    if relevant_entities and "state_map" in job and "entity_registry" in job:
        scope = _expand_topology_scope(
            relevant_entities, job.get("entity_registry"), current_registry
        )
        before_topology = runtime_topology_fingerprint(
            job.get("state_map"), job.get("entity_registry"), scope
        )
        after_topology = runtime_topology_fingerprint(
            current_state, current_registry, scope
        )
        changed_entities = topology_changed_entities(
            job.get("state_map"), job.get("entity_registry"),
            current_state, current_registry, scope,
        )
        history.training_process_status["context_validation"] = {
            "mode": "selected_entities_plus_device_siblings",
            "relevant_entities": len(relevant_entities),
            "scope_entities": len(scope),
            "changed_entities": changed_entities[:32],
            "unrelated_registry_refreshes_tolerated": True,
        }
        if before_topology != after_topology:
            detail = ",".join(changed_entities[:8]) or "unknown"
            raise StaleTrainingJob(
                "training-relevant topology changed while isolated training was "
                f"running: {detail}",
                preserve_lifecycle=False,
            )
    else:
        # Compatibility fallback for hand-built/legacy descriptors that do not carry
        # the snapshot needed for scoped validation.
        current_context = runtime_context_fingerprint(
            current_state, current_registry, dict(OPTIONS)
        )
        if current_context != job["context_fingerprint"]:
            raise StaleTrainingJob(
                "runtime topology/options changed while isolated training was running",
                preserve_lifecycle=False,
            )


def _publish_completed_generation(history, store, job, result):
    agent_id = job['agent_id']
    from history_recovery import publish_generation
    from storage_budget import run_storage_write
    from sqlite_background import background_sqlite
    publish_stop = getattr(history, 'stop_event', threading.Event())
    publish_cancel = getattr(history, 'job_cancel_event', None)
    generation = _checked_generation_path(job, result)

    def publication_cancelled():
        return publish_stop.is_set() or (publish_cancel is not None and publish_cancel.is_set())

    def publish_once():
        # The transaction rolls back on BUSY. Release Store.lock before
        # backoff; do not rerun the already successful training.
        with background_sqlite(store, retryable=False):
            return publish_generation(store,generation,agent_id,
                job['agent_fingerprint'],agent_config_fingerprint,job_id=job['job_id'],
                publication_token=(result.get('history_recovery') or {}).get('publication_token'),
                cancelled=publication_cancelled,
                before_activation=lambda: _validate_completed_worker_context(history, store, job, result))
    run_storage_write(store,publish_once,
        publish_stop, publish_cancel,
        busy_timeout=90.)
    neural_service = getattr(history.engine,'tiny_mlp_shadow',None)
    if neural_service is not None and callable(getattr(neural_service,'invalidate',None)):
        neural_service.invalidate(agent_id)
    history.training_process_status['history_recovery'] = result.get('history_recovery')
    recovery = result.get('history_recovery') or {}
    if recovery.get('gaps'):
        store.event(agent_id,'warning','training_partial_history',
            'Training used synchronized trustworthy intervals; missing record count is unknown', recovery.get('quality'))
    if recovery.get('sqlite_errorcode') is not None:
        store.event(agent_id,'warning','training_corruption_detected',
            'Local archive corruption isolated in the training generation', recovery)
    for gap in list(recovery.get('gaps') or ())[:16]:
        store.event(agent_id,'warning','training_history_range_skipped',
            'Untrusted history excluded from replay', gap)
    store.event(agent_id, 'warning' if recovery.get('gaps') else 'info',
                'training_completed_with_gaps' if recovery.get('gaps') else 'training_history_recovered',
                'Training generation committed atomically', recovery)


def _retained_worker_result(store, job, job_path):
    """Recognize the same completed worker artifact after a parent restart."""
    descriptor = _read_json(job_path, None)
    if not isinstance(descriptor, dict) or descriptor.get("checksum") != descriptor_checksum(descriptor):
        return None
    identity = (
        "job_id", "agent_id", "agent_fingerprint", "app_version", "training_revision", "result_path",
        "context_fingerprint", "options_fingerprint", "state_map", "entity_registry",
        "automation_infos", "train_kwargs", "sequence_chunks", "start_ts", "end_ts",
    )
    if any(descriptor.get(key) != job.get(key) for key in identity):
        return None
    result = _read_json(job["result_path"], None)
    if (not isinstance(result, dict) or result.get("ok") is not True
            or result.get("format") != RESULT_FORMAT or result.get("version") != RESULT_VERSION
            or result.get("job_id") != job["job_id"]):
        return None
    from contextlib import closing
    from archive_reads import archive_read_snapshot, open_archive_reader
    from history_recovery import RecoveryUnavailable, staged_generation_matches

    try:
        generation = _checked_generation_path(descriptor, result)
    except RecoveryUnavailable:
        return None
    token = (result.get("history_recovery") or {}).get("publication_token")
    if not generation.is_file():
        if not staged_generation_matches(
            store, job["agent_id"], job["job_id"], token, result.get("generation_model"),
        ):
            return None
    else:
        with closing(open_archive_reader(generation)) as reader, archive_read_snapshot(reader):
            manifest = json.loads(reader.execute("SELECT payload FROM recovery_manifest").fetchone()[0])
            model = reader.execute(
                "SELECT model_json FROM rl_models WHERE agent_id=?", (job["agent_id"],),
            ).fetchone()
        if (not token or token != manifest.get("publication_token")
                or manifest["status"] != "TRAINED" or manifest.get("agent_id") != job["agent_id"]
                or model is None or json.loads(model[0]) != result.get("generation_model")):
            raise RecoveryUnavailable("Retained worker result does not match the saved generation")
    # The resume marker can predate preparation and carry no storage backend.
    job['generation_storage'] = descriptor.get('generation_storage')
    return result


def _remove_worker_generation(job):
    generation = _generation_path(job)
    if job.get('generation_storage') == 'tmpfs':
        from training_scratch import verify_directory

        try:
            verify_directory(generation.parent)
        except StoragePressure:
            return
    elif generation.parent.parent != Path(job['result_path']).resolve().parent:
        return
    for suffix in ('', '-wal', '-shm', '-journal'):
        try:
            Path(str(generation) + suffix).unlink(missing_ok=True)
        except OSError:
            pass


def _retire_abandoned_replay(job, job_path):
    descriptor = _read_json(job_path, None)
    if (not isinstance(descriptor, dict) or descriptor.get('checksum') != descriptor_checksum(descriptor)
            or descriptor.get('generation_storage') != 'tmpfs'
            or any(descriptor.get(key) != job.get(key) for key in ('job_id', 'agent_id', 'status_path', 'result_path'))):
        return
    generation = _generation_path(descriptor)
    if not generation.is_file():
        return
    status_path = descriptor.get('status_path')
    status = (_read_json(status_path, {}) if status_path else {}) or {}
    pid = status.get('worker_pid')
    if not isinstance(pid, int) or _same_process_alive(pid):
        raise WorkerSQLiteBusy('Waiting for the previous worker to release its replay generation')
    _remove_worker_generation(descriptor)


def _publish_retained_worker_result(history, store, job, result):
    _validate_completed_worker_context(history, store, job, result)
    _publish_completed_generation(history, store, job, result)
    aid = job["agent_id"]
    history.engine.models.pop(aid, None)
    if isinstance(result.get("context_relevance"), dict):
        history.engine.context_relevance[aid] = result["context_relevance"]
    if isinstance(result.get("schema_cache_item"), dict) and result["schema_cache_item"]:
        history.training_schema_cache[aid] = result["schema_cache_item"]
    history.temporal_replay_stats = dict(result.get("temporal_replay") or {})
    history.training_phase_timings = dict(result.get("training_phase_timings") or {})
    history.engine.agent_index_at = 0.0
    history.engine.agent_index_revision = -1
    history.engine.wake_event.set()
    history.training_process_status.update(state="complete", resumed_publication=True)
    _remove_worker_generation(job)
    return int(result.get("return_value") or 0)


def _run_isolated_training_attempt(history,start_ts,end_ts,job,job_path):
    from storage import STORE
    from training_snapshot import protect_training_inputs
    if job.get('training_generation'):
        with protect_training_inputs(STORE, str(job['agent_id'])):
            result = _retained_worker_result(STORE, job, job_path)
            if result is not None:
                return _publish_retained_worker_result(history, STORE, job, result)
            _retire_abandoned_replay(job, job_path)
            return _run_isolated_training_attempt_impl(history,start_ts,end_ts,job,job_path)
    return _run_isolated_training_attempt_impl(history,start_ts,end_ts,job,job_path)


def _run_isolated_training_attempt_impl(history,start_ts,end_ts,job,job_path):
    with volatile_status_path() as live_status_path:
        return _run_isolated_training_attempt_with_status(
            history, start_ts, end_ts, job, job_path, live_status_path)


def _prepare_parent_generation(history, job, store):
    from training_generation import prepare_generation

    stop = getattr(history, "stop_event", None)
    cancel = getattr(history, "job_cancel_event", None)

    def cancelled():
        return (stop is not None and stop.is_set()) or (cancel is not None and cancel.is_set())

    if cancelled():
        raise InterruptedError("Parent source boundary preparation cancelled")
    entities = sorted(training_history_scope(job, store))
    resource_profile = job.get("resource_profile", {})
    preparation_options = {**job["options"], **resource_profile.get("worker_options", {})}
    job['generation_storage'] = 'tmpfs' if sys.platform.startswith('linux') else 'host_test_filesystem'
    generation = _generation_path(job)
    volatile = job['generation_storage'] == 'tmpfs'
    if volatile:
        from training_scratch import verify_directory

        verify_directory(generation.parent, create=True)
    history.training_process_status = {
        "state": "starting", "message": "Preparing source boundary in the parent",
        "training_preparation_active": True,
    }
    def progress(**fields):
        history.training_process_status.update(
            message=fields.get("message"), preparation=fields.get("preparation"),
        )

    result = prepare_generation(
        store.path, generation, entities,
        float(job.get("sequence_start_ts", job["start_ts"])),
        float(job.get("sequence_target_end_ts", job["end_ts"])),
        options=preparation_options, cancelled=cancelled, progress=progress,
        agent_id=str(job["agent_id"]), rebuild=bool(job.get("generation_rebuild")),
        bootstrap_only=True, restart_stale_history=True, source_store=store, volatile=volatile,
    )
    job["generation_entities"] = entities
    job["generation_bootstrap_retries"] = int(result["sqlite_busy_retries"])
    return result


def _run_isolated_training_attempt_with_status(history,start_ts,end_ts,job,job_path,live_status_path):
    from storage import STORE
    sequence_chunks=job.get('sequence_chunks')
    parallel_slots = max(
        1, int(getattr(history, "training_parallel_slot_count", 1) or 1)
    )
    host_memory = _host_memory_mb()
    profile_options = parallel_profile_options(OPTIONS, parallel_slots, host_memory)
    resource_profile = resolve_training_resource_profile(profile_options, host_memory)
    resource_profile["parallel_slots"] = int(parallel_slots)
    resource_profile["parallel_memory_cap_applied"] = bool(parallel_slots > 1)
    job["resource_profile"] = resource_profile
    job["checksum"] = descriptor_checksum(job)
    if job.get("training_generation"):
        _prepare_parent_generation(history, job, STORE)
    # _build_job checksums the semantic descriptor before transport metadata is added.
    # Recompute after adding the non-semantic resource profile so the worker also verifies
    # that its RAM/SQLite limits were not corrupted in transit.
    job["checksum"] = descriptor_checksum(job)
    _prune_job_files()
    _atomic_json(job_path, job)

    agent_id = job["agent_id"]
    agent_before = STORE.get_agent_config(agent_id)
    model_before = STORE.get_model(agent_id)
    try:
        from tiny_mlp_shadow import load_training_record
        neural_before = load_training_record(STORE, agent_id)
    except Exception:
        neural_before = None
    poll_seconds = max(
        0.05, float(OPTIONS.get("training_worker_poll_ms", 200) or 200) / 1000.0
    )
    memory_limit = max(
        128.0, float(resource_profile.get("effective_memory_limit_mb") or 128.0)
    )
    grace = max(
        0.2, float(OPTIONS.get("training_worker_terminate_grace_seconds", 2.0) or 2.0)
    )
    env = dict(os.environ)
    env.update(worker_storage_environment())
    env["ADAPTIVE_AI_DATA"] = str(DATA_DIR)
    env["ADAPTIVE_AI_TRAINING_WORKER"] = "1"
    env.pop("ADAPTIVE_AI_TRAINING_SOURCE_READ_ONLY", None)
    if job.get("training_generation"):
        from replay_columns import parent_environment
        env.update(parent_environment())
        env["ADAPTIVE_AI_TRAINING_SOURCE_READ_ONLY"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    env.pop(STATUS_ENV, None)
    if live_status_path is not None:
        env[STATUS_ENV] = str(live_status_path)
    # Tiny MLP training is vectorized in the child process. These matrices are small;
    # one BLAS thread is faster/more predictable than a thread pool and preserves CPU
    # headroom for the realtime HA parent on Raspberry Pi.
    env["OPENBLAS_NUM_THREADS"] = "1"
    env["OMP_NUM_THREADS"] = "1"
    env["MKL_NUM_THREADS"] = "1"
    env["NUMEXPR_NUM_THREADS"] = "1"

    if job.get('training_generation'):
        STORE.event(agent_id,'info','training_history_recovery_started',
                    'Preparing an isolated consistent history generation',
                    dict(agent_id=agent_id,training_phase='history_recovery',query_start_ts=start_ts,query_end_ts=end_ts))

    Path(job['result_path']).unlink(missing_ok=True)
    process = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "--worker", str(job_path)],
        cwd=str(Path(__file__).resolve().parent),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    log_writer = start_log_drain(process, job['log_path'])

    history.active_training_process = process
    started = time.monotonic()
    peak_rss = 0.0
    last_status_mtime = None
    latest_metrics = {}
    last_cpu_seconds = None
    last_cpu_wall = None
    preparation_token = None
    preparation_active = False
    preparation_advanced = time.monotonic()
    preparation_logged_at = float('-inf')
    preparation_log_stage = None
    cancelled = False
    memory_exceeded = False
    preserve_generation = False
    result = None
    history.training_process_status = {
        "enabled": True,
        "state": "running",
        "contract": (
            "persistent_agent_training_worker_v1"
            if sequence_chunks else "isolated_training_process_v1"
        ),
        "sequence_chunks": len(sequence_chunks or ()),
        "job_id": job["job_id"],
        "pid": process.pid,
        "agent_id": agent_id,
        "started_at": now_ts(),
        "worker_nice": int(OPTIONS.get("training_worker_nice", 10) or 10),
        "memory_limit_mb": memory_limit,
        "parallel_slots": int(parallel_slots),
        "resource_profile": dict(resource_profile),
        "checkpointed_wal_reads": True,
        "context_snapshot": dict(job.get("context_snapshot") or {}),
        "job_descriptor_bytes": int(job_path.stat().st_size) if job_path.exists() else None,
    }

    try:
        while process.poll() is None:
            mtime, worker_status = latest_status(
                job["status_path"], live_status_path, previous=last_status_mtime)
            if worker_status is not None:
                _apply_status(history, worker_status)
                preparation = worker_status.get('preparation') or {}
                token = preparation_progress_token(preparation)
                preparation_active = bool(worker_status.get('training_preparation_active'))
                if not preparation_active or token != preparation_token:
                    preparation_advanced = time.monotonic()
                    preparation_token = token
                if preparation_active and preparation:
                    now = time.monotonic()
                    log_stage = (preparation.get('stage'),preparation.get('operation'))
                    if log_stage!=preparation_log_stage or now-preparation_logged_at>=60.:
                        keys=('stage','operation','operation_vm_steps','operation_elapsed_seconds',
                              'query_key','current_cursor','rows_copied','copy_pages','validation_pages','elapsed_seconds',
                              'cpu_seconds','sqlite_seconds','throttle_seconds','commit_seconds',
                              'generation_scratch_bytes','generation_limit_bytes','wal_peak_bytes',
                              'sqlite_busy_retries','sqlite_errorcode','sqlite_errorname','retry_delay_seconds')
                        diagnostic={k:preparation[k] for k in keys if k in preparation}
                        print('[training] preparation '+str(job['job_id'])+' '+json.dumps(diagnostic,default=str),flush=True)
                        preparation_log_stage=log_stage
                        preparation_logged_at=now
                last_status_mtime = mtime

            if preparation_active and time.monotonic()-preparation_advanced > 600.:
                _terminate(process, grace)
                from training_generation import TrainingPreparationNoProgress
                raise TrainingPreparationNoProgress('Preparation watchdog: no measured progress for 600s; job='+str(job['job_id'])+'; progress='+repr(preparation_token))
            latest_metrics = _proc_metrics(process.pid)
            sample_wall = time.monotonic()
            sample_cpu = latest_metrics.get("cpu_seconds")
            if sample_cpu is not None and last_cpu_seconds is not None and last_cpu_wall is not None:
                wall_delta = max(1e-6, sample_wall - last_cpu_wall)
                cpu_delta = max(0.0, float(sample_cpu) - float(last_cpu_seconds))
                one_core = 100.0 * cpu_delta / wall_delta
                cpu_count = max(1, int(os.cpu_count() or 1))
                latest_metrics["cpu_one_core_percent"] = round(one_core, 2)
                latest_metrics["cpu_total_percent_estimate"] = round(
                    one_core / cpu_count, 2
                )
                latest_metrics["logical_cpu_count"] = cpu_count
            if sample_cpu is not None:
                last_cpu_seconds = float(sample_cpu)
                last_cpu_wall = sample_wall
            rss = latest_metrics.get("rss_mb")
            if rss is not None:
                peak_rss = max(peak_rss, float(rss))
                if float(rss) > memory_limit:
                    memory_exceeded = True
                    _terminate(process, grace)
                    break

            cancel_event = getattr(history, "job_cancel_event", None)
            if history.stop_event.is_set() or (
                cancel_event is not None and cancel_event.is_set()
            ):
                cancelled = True
                _terminate(process, grace)
                break

            history.training_process_status.update({
                "wall_seconds": round(time.monotonic() - started, 3),
                "peak_rss_mb": round(peak_rss, 3),
                **latest_metrics,
            })
            time.sleep(poll_seconds)

        return_code = process.wait(timeout=max(1.0, grace + 1.0))
        _, final_status = latest_status(job["status_path"], live_status_path)
        _apply_status(history, final_status or {})
        result = _read_json(job["result_path"], None)

        if cancelled:
            raise InterruptedError("Isolated training worker cancelled")
        if memory_exceeded:
            worker_status = final_status or {}
            phase = str(worker_status.get("phase") or "unknown")
            progress = worker_status.get("progress")
            message = str(worker_status.get("message") or "").strip()
            failure_context = {
                "phase": phase,
                "progress": progress,
                "message": message or None,
                "bootstrap_stage": worker_status.get("bootstrap_stage"),
                "peak_rss_mb": round(peak_rss, 3),
                "rss_mb": latest_metrics.get("rss_mb"),
                "rss_anon_mb": latest_metrics.get("rss_anon_mb"),
                "rss_file_mb": latest_metrics.get("rss_file_mb"),
                "rss_shmem_mb": latest_metrics.get("rss_shmem_mb"),
                "vm_size_mb": latest_metrics.get("vm_size_mb"),
                "job_descriptor_bytes": history.training_process_status.get(
                    "job_descriptor_bytes"
                ),
                "context_snapshot": history.training_process_status.get(
                    "context_snapshot"
                ),
                "resource_profile": history.training_process_status.get(
                    "resource_profile"
                ),
            }
            history.training_process_status["memory_failure_context"] = failure_context
            progress_text = (
                f" at {float(progress):.0%}" if progress is not None else ""
            )
            detail_text = f" during {phase}{progress_text}"
            if message:
                detail_text += f" · {message}"
            memory_parts = []
            for label, key in (
                ("rss", "rss_mb"),
                ("anon", "rss_anon_mb"),
                ("file", "rss_file_mb"),
            ):
                value = latest_metrics.get(key)
                if value is not None:
                    memory_parts.append(f"{label}={float(value):.0f}MB")
            if memory_parts:
                detail_text += " · " + ", ".join(memory_parts)
            raise MemoryError(
                f"Isolated training worker exceeded {memory_limit:.0f} MB RSS"
                + detail_text
            )
        if return_code != 0 or not isinstance(result, dict) or not result.get("ok"):
            detail = (result or {}).get("error") if isinstance(result, dict) else None
            error_type = (result or {}).get("error_type") if isinstance(result, dict) else None
            history.training_process_status["error_type"] = error_type
            history.training_process_status["failure_reason"] = detail
            if isinstance(result, dict) and isinstance(result.get("history_quality"), dict):
                history.training_process_status["history_quality"] = result["history_quality"]
            if isinstance(result, dict) and result.get("trace"):
                print("[training] Isolated worker failed:\n" + result["trace"], flush=True)
                history.training_process_status["failure_trace"] = result["trace"]
            if (result or {}).get('sqlite_busy') and job.get('training_generation'):
                raise WorkerSQLiteBusy(detail or 'Isolated worker SQLite contention')
            if error_type == "TrainingBootstrapRequired":
                raise WorkerBootstrapRequired(detail or "Training source boundary required")
            if error_type == "StaleTrainingJob":
                raise StaleTrainingJob(
                    detail or "isolated worker rejected stale training job",
                    preserve_lifecycle=True,
                )
            if error_type == "MemoryError":
                raise MemoryError(
                    detail or "isolated worker exceeded its memory budget"
                )
            if error_type == "StoragePressure":
                pressure = StoragePressure(detail or "isolated worker paused by storage protection")
                pressure.reason = result.get("storage_pressure_reason")
                pressure.durable_copy_progress = result.get("durable_copy_progress")
                raise pressure
            if error_type == "RecoveryUnavailable":
                from history_recovery import RecoveryUnavailable
                reason = (detail or "History unavailable").removeprefix("RecoveryUnavailable: ")
                raise RecoveryUnavailable(reason)
            raise RuntimeError(
                detail or f"isolated training worker exited with code {return_code}"
            )
        _validate_completed_worker_context(history, STORE, job, result)
        if result.get('generation_path'):
            _publish_completed_generation(history, STORE, job, result)

        # Child writes are durable, but all parent runtime caches are process-local.
        history.engine.models.pop(agent_id, None)
        relevance = result.get("context_relevance")
        if isinstance(relevance, dict):
            history.engine.context_relevance[agent_id] = relevance
        history.temporal_replay_stats = dict(result.get("temporal_replay") or {})
        history.training_long_memory_status = dict(
            result.get("training_long_memory") or {}
        )
        history.training_replay_cache_status = dict(
            result.get("training_replay_cache") or {}
        )
        history.training_home_context_cache_status = dict(
            result.get("training_home_context_cache") or {}
        )
        history.training_ram_replay_index_status = dict(
            result.get("training_ram_replay_index") or {}
        )
        history.training_transition_edge_index_status = dict(
            result.get("training_transition_edge_index") or {}
        )
        history.training_feature_snapshot_cache_status = dict(
            result.get("training_feature_snapshot_cache") or {}
        )
        history.training_phase_timings = dict(
            result.get("training_phase_timings") or {}
        )
        if result.get("sequence_contract"):
            history.training_process_status["sequence_contract"] = result.get(
                "sequence_contract"
            )
            history.training_process_status["sequence_chunks_completed"] = int(
                result.get("sequence_chunks_completed") or 0
            )
            history.training_process_status["sequence_chunk_reports"] = list(
                result.get("sequence_chunk_reports") or ()
            )
            session_profile = dict(
                result.get("training_session_profile") or {}
            )
            history.training_process_status["session_profile"] = session_profile
            if session_profile:
                history.training_job_timings["training_session_profile"] = (
                    session_profile
                )
                history.training_job_timings["worker_elapsed_seconds"] = float(
                    result.get("elapsed_seconds") or 0.0
                )
        schema_item = result.get("schema_cache_item")
        if isinstance(schema_item, dict) and schema_item:
            history.training_schema_cache[agent_id] = schema_item

        neural_artifacts = dict(result.get("neural_training_artifacts") or {})
        history.neural_training_artifacts = neural_artifacts
        if neural_artifacts and not result.get('generation_path'):
            from tiny_mlp_shadow import publish_training_artifact
            service = getattr(history.engine, "tiny_mlp_shadow", None)
            for neural_agent_id, artifact in neural_artifacts.items():
                try:
                    published = publish_training_artifact(STORE, artifact)
                    if service is not None and callable(getattr(service, "invalidate", None)):
                        service.invalidate(neural_agent_id)
                    STORE.event(
                        neural_agent_id, "info", "tiny_mlp_supervised_tournament",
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
                        neural_agent_id, "warning", "tiny_mlp_supervised_publish_failed",
                        "Ridge training completed but the optional Tiny MLP Shadow artifact was not published",
                        {"error": f"{type(exc).__name__}: {exc}", "physical_authority": False},
                    )
        STORE.touch_agent_index()
        history.engine.agent_index_at = 0.0
        history.engine.agent_index_revision = -1
        history.engine.wake_event.set()

        final_metrics = _proc_metrics(process.pid) if process.poll() is None else latest_metrics
        history.training_process_status = {
            **history.training_process_status,
            "state": "complete",
            "exit_code": int(return_code),
            "wall_seconds": round(time.monotonic() - started, 3),
            "peak_rss_mb": round(peak_rss, 3),
            "cpu_seconds": final_metrics.get("cpu_seconds"),
            "read_bytes": final_metrics.get("read_bytes"),
            "write_bytes": final_metrics.get("write_bytes"),
            "worker_budget": result.get("training_budget"),
        }
        return int(result.get("return_value") or 0)
    except Exception as exc:
        preserve_generation = bool(isinstance(exc, StoragePressure) and isinstance(result, dict)
                                   and result.get("ok") is True and result.get("generation_path"))
        rollback_agent = agent_before
        rollback_model = model_before
        rollback_neural = neural_before
        semantic_stale = bool(
            isinstance(exc, StaleTrainingJob) and not exc.preserve_lifecycle
        )
        if sequence_chunks and not semantic_stale:
            rollback = _read_json(job.get("rollback_path"), {}) or {}
            if isinstance(rollback.get("agent_before"), dict):
                rollback_agent = rollback.get("agent_before")
            if "model_before" in rollback:
                rollback_model = rollback.get("model_before")
            if "neural_before" in rollback:
                rollback_neural = rollback.get("neural_before")
        if not job.get('training_generation'):
            _restore_rejected_chunk(
                STORE, agent_id, rollback_agent, rollback_model,
                preserve_lifecycle=bool(
                    isinstance(exc, StaleTrainingJob) and exc.preserve_lifecycle
                ),
            )
        try:
            from tiny_mlp_shadow import restore_training_record
            if not job.get('training_generation'):
                restore_training_record(STORE, agent_id, rollback_neural)
            service = getattr(history.engine, "tiny_mlp_shadow", None)
            if service is not None and callable(getattr(service, "invalidate", None)):
                service.invalidate(agent_id)
        except Exception:
            pass
        history.engine.models.pop(agent_id, None)
        history.engine.agent_index_at = 0.0
        history.engine.agent_index_revision = -1
        history.training_process_status = {
            **history.training_process_status,
            "state": "cancelled" if cancelled else "paused" if isinstance(exc, StoragePressure) else "failed",
            "exit_code": process.poll(),
            "wall_seconds": round(time.monotonic() - started, 3),
            "peak_rss_mb": round(peak_rss, 3),
            "memory_exceeded": bool(memory_exceeded),
        }
        raise
    finally:
        if process.poll() is None:
            _terminate(process, grace)
        if log_writer is not None and process.poll() is not None:
            log_writer.join(1)
        history.active_training_process = None
        if job.get('training_generation') and process.poll() is not None and not preserve_generation:
            # Only this job's disposable generation is removed, never source DB/WAL.
            _remove_worker_generation(job)


class TrainingWorkerEngine:
    def __init__(self, job, store):
        from context_engine import ContextEngine

        self.lock = threading.RLock()
        self.state_map = dict(job.get("state_map") or {})
        self.entity_registry = dict(job.get("entity_registry") or {})
        self.context_relevance = {
            str(job["agent_id"]): dict(job.get("context_relevance") or {})
        }
        self.models = {}
        self.context = ContextEngine(OPTIONS, store)
        self.context.configure(self.state_map, entities=self.entity_registry)
        self.wake_event = threading.Event()
        self.history_manager = None
        self._hints = {
            str(job["agent_id"]): list(job.get("automation_hints") or ())
        }

    def policy(self, agent):
        from policy import MultiHorizonPolicy
        from storage import STORE

        aid = str(agent["id"])
        cached = self.models.get(aid)
        if cached is not None:
            return cached
        raw_model = STORE.get_model(aid)
        if raw_model is None and self.history_manager is not None:
            raw_model = self.history_manager.training_schema_seed(aid, agent)
        model = MultiHorizonPolicy(
            agent,
            self.state_map,
            self.entity_registry,
            self._hints.get(aid, ()),
            raw_model,
            self.context_relevance.get(aid),
            context_engine=self.context,
        )
        self.models[aid] = model
        return model


def _worker_configure_budget():
    from training_budget import TRAINING_BUDGET

    threading.current_thread().name = "adaptive-ai-index-process"
    TRAINING_BUDGET.configure(
        duty_cycle=float(OPTIONS.get("training_cpu_duty_cycle", 0.65) or 0.65),
        max_slice_seconds=(
            float(OPTIONS.get("training_max_continuous_work_ms", 35) or 35) / 1000.0
        ),
        max_sleep_seconds=float(
            OPTIONS.get("training_throttle_max_sleep_seconds", 0.5) or 0.5
        ),
        thread_prefixes=("adaptive-ai-index-process",),
    )
    return TRAINING_BUDGET


def _worker_boot_status(job, message, *, stage, progress=None, transport=None, **details):
    """Write a tiny heartbeat before HistoryManager exists.

    This deliberately avoids importing or serializing the runtime status graph so a
    bootstrap RSS failure can be localized even if the child dies during imports,
    Store attachment, ContextEngine setup, or HistoryManager construction.
    """
    payload = {
        "phase": "worker_bootstrap",
        "progress": (
            float(progress)
            if progress is not None
            else float((job.get("train_kwargs") or {}).get("progress_lo") or 0.0)
        ),
        "message": str(message),
        "phase_detail": str(stage),
        "worker_pid": os.getpid(),
        "updated_at": now_ts(),
        "bootstrap_stage": str(stage),
        "training_preparation_active": bool(job.get('training_generation') and not job.get('_preparation_complete')),
        "eta_seconds": None,
        "stage_eta_seconds": None,
        "training_overall_eta_seconds": None,
    }
    if job.get('_preparation_complete'):
        payload['progress']=min(.99,.1+.9*float(payload['progress']))
    payload.update(details)
    from training_stages import stage_for
    payload['training_stage']=stage_for(payload['phase'],message,payload.get('phase_detail'),details.get('preparation'))
    now=time.monotonic()
    token=(stage,payload['training_stage'],bool(job.get('_preparation_complete')),
           (details.get('preparation') or {}).get('operation'))
    previous=job.get('_last_boot_status')
    if previous and previous[1]==token and now-previous[0]<1.:
        return
    job['_last_boot_status']=(now,token)
    if transport is None:
        _atomic_json(job["status_path"], payload)
    else:
        preparation = details.get('preparation') or {}
        transport.publish(payload, ('boot', token, preparation.get('stage')))


def _worker_status_writer(history, status_path, *, preparation_fraction=0., transport=None):
    original = history.set_status
    last_write = [0., None]

    def set_status(*args, **kwargs):
        result = original(*args, **kwargs)
        from training_stages import stage_for
        phase = (getattr(history,'phase',None),stage_for(getattr(history,'phase',''),getattr(history,'message',''),getattr(history,'phase_detail','')))
        now = time.monotonic()
        if phase == last_write[1] and now-last_write[0] < 1. and float(getattr(history,'progress',0.) or 0.) < 1.:
            return result
        last_write[:] = [now, phase]
        payload = history.status()
        if preparation_fraction:
            payload['progress']=min(.99,preparation_fraction+(1-preparation_fraction)*float(payload.get('progress') or 0.))
        payload["worker_pid"] = os.getpid()
        payload["updated_at"] = now_ts()
        if transport is None:
            _atomic_json(status_path, payload)
        else:
            transport.publish(payload, ('training', phase, payload.get('phase_detail')),
                              force=float(getattr(history, 'progress', 0.) or 0.) >= 1.)
        return result

    history.set_status = set_status


def worker_main(job_path):
    job = _read_json(job_path, None)
    if not isinstance(job, dict):
        raise RuntimeError("invalid isolated training descriptor")
    if job.get("format") != JOB_FORMAT or int(job.get("version") or 0) != JOB_VERSION:
        raise RuntimeError("unsupported isolated training job contract")
    if descriptor_checksum(job) != job.get("checksum"):
        raise RuntimeError("isolated training descriptor checksum mismatch")
    if job.get("app_version") != APP_VERSION:
        raise RuntimeError("isolated training app version mismatch")
    if job.get("training_revision") != TRAINING_REVISION:
        raise RuntimeError("isolated training revision mismatch")

    transport = StatusWriter(job["status_path"], worker_status_path(),
                             _atomic_json, _canonical)
    if not job.get("training_generation"):
        return _worker_main(job, transport)
    key = "ADAPTIVE_AI_TRAINING_SOURCE_READ_ONLY"
    previous = os.environ.get(key)
    os.environ[key] = "1"
    try:
        return _worker_main(job, transport)
    finally:
        if previous is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = previous


def _worker_main(job, transport):
    def boot_status(message, **details):
        return _worker_boot_status(job, message, transport=transport, **details)

    def write_result(payload):
        transport.flush()
        _atomic_json(job["result_path"], payload)

    boot_status(
        "Training worker descriptor loaded",
        stage="descriptor_validated",
    )

    # Descriptor options are the authoritative semantic job view. The resource profile
    # is scheduling/cache-only and deliberately excluded from runtime_context_fingerprint.
    OPTIONS.clear()
    OPTIONS.update(dict(job.get("options") or {}))
    resource_profile = dict(job.get("resource_profile") or {})
    OPTIONS.update(dict(resource_profile.get("worker_options") or {}))

    nice_value = int(OPTIONS.get("training_worker_nice", 10) or 10)
    nice_applied = False
    try:
        if nice_value > 0:
            os.nice(nice_value)
            nice_applied = True
    except (AttributeError, OSError):
        pass

    boot_status(
        "Importing training modules",
        stage="before_training_imports",
    )
    from storage import STORE
    from training_budget import TRAINING_BUDGET
    from observation_contract import install_training_contract
    # The realtime parent installs Observation Contract v12 through runtime composition,
    # but this worker is a fresh process. Align policy/schema/replay globals before
    # HistoryManager constructs any policy or tracker so the durable model it publishes
    # is restart-compatible with the parent.
    worker_contract = install_training_contract()
    restore_training_contract = worker_contract["restore"]
    from history import HistoryManager
    boot_status(
        (
            "Training modules loaded; observation contract "
            f"policy v{worker_contract['policy_version']}/schema v{worker_contract['schema_version']}"
        ),
        stage="training_imports_complete",
    )

    generation_report = None
    generation_path = None
    shared_archive = None
    shared_payload_guard = None
    if job.get('training_generation'):
        _worker_configure_budget().begin(thread_name='adaptive-ai-index-process')
        from history_recovery import prepare_generation, RecoveryUnavailable
        from training_generation import TrainingBootstrapRequired
        from training_snapshot import SharedTrainingPayloadGuard
        generation_path = str(_generation_path(job))
        volatile = job.get('generation_storage') == 'tmpfs'
        boot_status('Preparing consistent training generation', stage='history_recovery')
        entities = job.get("generation_entities")
        def recovery_progress(**fields):
            boot_status(fields.get('message', 'Recovering history'), stage='history_recovery',
                                progress=fields.get('progress'),phase_detail=fields.get('phase_detail'),
                                work_done=fields.get('work_done',0),work_total=0,
                                work_unit='selected records',preparation=fields.get('preparation'))
        parent = int(job.get('parent_pid') or 0)
        try:
            if not isinstance(entities, list):
                raise TrainingBootstrapRequired('Training worker descriptor has no parent source boundary')
            if sys.platform.startswith('linux') and not volatile:
                raise TrainingBootstrapRequired('Training worker descriptor has no verified tmpfs generation')
            if volatile:
                from training_scratch import verify_directory

                directory = Path(generation_path).parent
                verify_directory(directory)
                os.environ['SQLITE_TMPDIR'] = str(directory)
            generation_report = prepare_generation(
                STORE.path, generation_path, entities,
                float(job.get('sequence_start_ts', job['start_ts'])),
                float(job.get('sequence_target_end_ts', job['end_ts'])), options=OPTIONS,
                agent_id=str(job['agent_id']),
                rebuild=bool(job.get('generation_rebuild')),
                require_bootstrap=True,
                prefer_shared_history=True,
                volatile=volatile,
                cancelled=lambda: bool(parent and not _same_process_alive(parent, job.get('parent_start_token'))),
                progress=recovery_progress,
                http_gaps=json.loads(STORE.meta_get('training_history_gaps_v1', '[]'))
                    + json.loads(STORE.meta_get('discovery_recorder_gaps_v1', '[]')),
            )
            generation_report["boundary_owner"] = "parent"
            generation_report['generation_storage'] = job.get('generation_storage', 'legacy_filesystem')
            generation_report["parent_sqlite_busy_retries"] = int(job.get("generation_bootstrap_retries", 0))
        except Exception as exc:
            write_result(dict(format=RESULT_FORMAT, version=RESULT_VERSION,
                job_id=job['job_id'], ok=False, error=f'{type(exc).__name__}: {exc}',
                error_type=type(exc).__name__, storage_pressure_reason=getattr(exc,'reason',None),
                durable_copy_progress=getattr(exc,'durable_copy_progress',None),
                trace=traceback.format_exc(limit=12), **worker_sqlite_error(exc)))
            return 2
        if generation_report.get("archive_status") == "HISTORY_OK" and not generation_report["gaps"]:
            shared_archive = (STORE.path, generation_report["snapshot_lifecycle"]["boundary"], frozenset(entities))
        # Replay writes and recovery stay in the isolated generation.
        if generation_report.get("history_payload_mode") == "shared_verified":
            ranges = generation_report.get("shared_resume_experiences")
            source = (STORE.path, str(job['agent_id']), ranges) if ranges is not None else None
            shared_payload_guard = SharedTrainingPayloadGuard(source)
        elif generation_report.get('history_payload_mode') in ('shared_recorder_segments', 'shared_salvaged_segments'):
            source = (STORE.path, generation_report['snapshot_lifecycle']['boundary'],
                      tuple(entities), generation_report['training_window']['target_provenance_entities'],
                      generation_report['shared_segment_entities'])
            shared_payload_guard = SharedTrainingPayloadGuard(
                segment_source=source,
                damaged_archive=generation_report['history_payload_mode'] == 'shared_salvaged_segments',
            )
        STORE.path = generation_path
        STORE.recovery_generation = True
        generation_limit=int(generation_report['generation_limit_bytes'])
        STORE.storage_budget = STORE.storage_budget.generation_budget(generation_path, generation_limit, volatile=volatile)
        STORE._meta_cache.clear()
        STORE._load_meta_cache()
        if job.get('generation_rebuild'):
            STORE.clear_learning(str(job['agent_id']))
        job['_preparation_complete']=True
    STORE.checkpointed_archive_reads = True
    engine = TrainingWorkerEngine(job, STORE)
    engine.shared_training_archive = shared_archive
    # Use the exact parent automation snapshot, including enabled controllers and
    # numeric thresholds. Cached HA discovery can be older than this job.
    from ha import AUTOMATION_KNOWLEDGE
    if "automation_infos" in job:
        agent = STORE.get_agent_config(str(job["agent_id"]))
        with AUTOMATION_KNOWLEDGE.lock:
            AUTOMATION_KNOWLEDGE.by_target[agent["target_entity"]] = list(job["automation_infos"])
    from fast_local_primary import install as install_fast_local_primary
    install_fast_local_primary(STORE, engine)
    boot_status(
        "Compact worker context initialized",
        stage="engine_initialized",
    )
    history = HistoryManager(engine, worker_mode=True)
    boot_status(
        "Worker history manager initialized without global archive scan",
        stage="history_manager_initialized",
    )
    engine.history_manager = history
    aid = str(job["agent_id"])

    parent_pid = int(job.get("parent_pid") or 0)
    parent_start_token = job.get("parent_start_token")

    def parent_watchdog():
        while not history.stop_event.wait(0.50):
            if not _same_process_alive(parent_pid, parent_start_token):
                history.stop_event.set()
                return

    if parent_pid > 0:
        threading.Thread(
            target=parent_watchdog,
            name="adaptive-ai-training-parent-watchdog",
            daemon=True,
        ).start()
    history.agent_jobs.add(aid)
    if isinstance(job.get("schema_cache_item"), dict) and job["schema_cache_item"]:
        history.training_schema_cache[aid] = dict(job["schema_cache_item"])
        seed = job["schema_cache_item"].get("model")
        if isinstance(seed, dict) and not seed.get("heads"):
            history._remember_training_schema(STORE.get_agent_config(aid), seed)
    if generation_report is not None:
        _worker_status_writer(history, job["status_path"],preparation_fraction=.1, transport=transport)
    else:
        _worker_status_writer(history, job["status_path"], transport=transport)

    expected_agent = str(job["agent_fingerprint"])

    def publication_guard(agent_id, _model):
        if shared_payload_guard is not None:
            shared_payload_guard.require_clean()
        if str(agent_id) != aid:
            raise StaleTrainingJob("worker attempted to publish unexpected agent")
        if parent_pid > 0 and not _same_process_alive(
            parent_pid, parent_start_token
        ):
            raise StaleTrainingJob(
                "realtime parent process disappeared before model publication",
                preserve_lifecycle=False,
            )
        current = STORE.get_agent_config(agent_id)
        if agent_config_fingerprint(current) != expected_agent:
            raise StaleTrainingJob(
                "agent configuration changed before model publication"
            )

    STORE.training_publish_guard = publication_guard
    budget = _worker_configure_budget()
    budget.begin(thread_name="adaptive-ai-index-process")
    started = time.monotonic()
    result = {
        "format": RESULT_FORMAT,
        "version": RESULT_VERSION,
        "job_id": job["job_id"],
        "ok": False,
        "worker_pid": os.getpid(),
        "nice_applied": nice_applied,
    }
    try:
        STORE.training_shared_payload_guard = shared_payload_guard
        kwargs = dict(job.get("train_kwargs") or {})
        boot_status(
            "Worker ready; entering historical training",
            stage="before_train_from_archive",
            progress=kwargs.get("progress_lo"),
        )
        chunks = list(job.get("sequence_chunks") or ())
        if not chunks:
            chunks = [{
                "index": 0,
                "start_ts": float(job["start_ts"]),
                "end_ts": float(job["end_ts"]),
                "train_kwargs": kwargs,
                "checkpoint_cursor_ts": float(job["end_ts"]),
                "checkpoint_meta": {},
            }]
        if generation_report and generation_report['gaps']:
            from history_recovery import safe_segments, trusted_segment_start, RecoveryUnavailable
            lo = float(job.get('sequence_start_ts', job['start_ts']))
            hi = float(job.get('sequence_target_end_ts', job['end_ts']))
            segments = safe_segments(generation_report, lo, hi)
            synchronized_segments = []
            shared_entities = generation_report.get('shared_segment_entities')
            if shared_entities is None:
                with STORE.conn() as conn:
                    entities = [row[0] for row in conn.execute('SELECT DISTINCT entity_id FROM recovery_rows')]
            else:
                entities = shared_entities
            for left, right in segments:
                if shared_entities is not None:
                    STORE.set_replay_segment(left, right)
                with STORE.conn() as conn:
                    first = trusted_segment_start(conn, entities, left, right, cancelled=history.stop_event.is_set)
                if first is not None and first < right:
                    synchronized_segments.append((left, right, first))
            segments = synchronized_segments
            generation_report["segment_projection"] = "worker_connection_local"
            if not segments:
                raise RecoveryUnavailable('History quality insufficient: no trustworthy replay interval')
            base = dict(chunks[-1]['train_kwargs'])
            chunks = []
            for index, (left, right, first) in enumerate(segments):
                segment_kwargs = dict(base, continuation_from_ts=None, include_long_memory=False,
                    qualify=index == len(segments)-1, finalize_neural=index == len(segments)-1,
                    progress_lo=index/len(segments), progress_hi=(index+1)/len(segments))
                chunks.append(dict(start_ts=left, end_ts=right, train_kwargs=segment_kwargs,
                    checkpoint_cursor_ts=right, recovery_segment=True, synchronized_start=first))
        sequence_mode = bool(job.get("sequence_chunks"))
        total_value = 0
        chunk_reports = []
        from tiny_mlp_shadow import load_training_record, publish_training_artifact

        def write_rollback_snapshot(next_chunk_index):
            if job.get('training_generation'):
                return
            path = job.get("rollback_path")
            if not path:
                return
            _atomic_json(path, {
                "chunk_index": int(next_chunk_index),
                "agent_before": STORE.get_agent_config(aid),
                "model_before": STORE.get_model(aid),
                "neural_before": load_training_record(STORE, aid),
                "captured_at": now_ts(),
            })

        if sequence_mode:
            write_rollback_snapshot(0)
        for chunk_position, chunk in enumerate(chunks):
            if history.stop_event.is_set():
                raise InterruptedError("Persistent training worker cancelled")
            chunk_kwargs = dict(chunk.get("train_kwargs") or {})
            if chunk.get('recovery_segment'):
                history.close_persistent_training_resources()
                STORE.set_replay_segment(chunk['start_ts'], chunk['end_ts'])
                synchronized = chunk['synchronized_start']
                chunk['start_ts'] = synchronized
            history.set_status(
                phase='training',
                progress=chunk_kwargs.get("progress_lo"),
                message=(
                    f"Persistent training worker: chunk {chunk_position + 1}/"
                    f"{len(chunks)}"
                ),
                phase_detail=(
                    "Persistent worker keeps Python, NumPy and bounded replay caches "
                    "resident while preserving logical chunk boundaries"
                ),
            )
            chunk_started = time.monotonic()
            value = history.train_from_archive(
                float(chunk["start_ts"]),
                float(chunk["end_ts"]),
                agent_ids={aid},
                **chunk_kwargs,
            )
            if shared_payload_guard is not None:
                shared_payload_guard.require_clean()
            total_value += int(value or 0)

            # The old process-per-chunk path publishes the supervised neural artifact
            # before the next child starts. Do the same here so the next logical chunk
            # sees exactly the same persisted TinyMLP parent.
            for neural_agent_id, artifact in dict(
                history.neural_training_artifacts or {}
            ).items():
                publish_training_artifact(STORE, artifact)

            checkpoint_cursor = float(
                chunk.get("checkpoint_cursor_ts", chunk["end_ts"])
            )
            if sequence_mode:
                STORE.set_training_progress(
                    aid,
                    float(job.get("sequence_start_ts", chunks[0]["start_ts"])),
                    checkpoint_cursor,
                    float(job.get("sequence_target_end_ts", chunks[-1]["end_ts"])),
                )
                checkpoint_meta = dict(chunk.get("checkpoint_meta") or {})
                STORE.event(
                    aid,
                    "info",
                    "agent_index_checkpoint",
                    str(checkpoint_meta.pop(
                        "message",
                        f"Historical indexing checkpoint {chunk_position + 1}/{len(chunks)}",
                    )),
                    checkpoint_meta,
                )
                # Immediately advance the rollback point. A kill/cancel between chunks
                # therefore preserves every completed checkpoint.
                write_rollback_snapshot(chunk_position + 1)

            chunk_reports.append({
                "index": int(chunk_position),
                "elapsed_seconds": round(time.monotonic() - chunk_started, 4),
                "return_value": int(value or 0),
                "temporal_replay": dict(history.temporal_replay_stats or {}),
                "training_replay_cache": dict(
                    history.training_replay_cache_status or {}
                ),
                "training_home_context_cache": dict(
                    history.training_home_context_cache_status or {}
                ),
                "training_ram_replay_index": dict(
                    getattr(history, "training_ram_replay_index_status", {}) or {}
                ),
                "training_transition_edge_index": dict(
                    getattr(history, "training_transition_edge_index_status", {}) or {}
                ),
                "training_feature_snapshot_cache": dict(
                    getattr(history, "training_feature_snapshot_cache_status", {}) or {}
                ),
                "training_phase_timings": dict(
                    getattr(history, "training_phase_timings", {}) or {}
                ),
            })
            if history.stop_event.is_set():
                raise InterruptedError("Persistent training worker cancelled")
            if chunk_position + 1 < len(chunks):
                pause_ms = max(
                    0.0,
                    float(OPTIONS.get("agent_training_pause_ms", 0) or 0),
                )
                if pause_ms and history.stop_event.wait(pause_ms / 1000.0):
                    raise InterruptedError("Persistent training worker cancelled")

        training_session_profile = aggregate_training_sequence_profile(
            chunk_reports
        )
        if generation_report is not None:
            from history_recovery import RecoveryUnavailable

            if ('shared_resume_experiences' in generation_report
                    or 'shared_segment_entities' in generation_report):
                from contextlib import closing
                from archive_reads import archive_read_snapshot, open_archive_reader
                from training_snapshot import validate

                with closing(open_archive_reader(generation_report['source'])) as source, archive_read_snapshot(source):
                    validate(source, generation_report['snapshot_lifecycle']['boundary'])
            model = STORE.get_model(aid)
            with STORE.conn() as conn:
                experiences = conn.execute('SELECT COUNT(*) FROM active_historical_experiences WHERE agent_id=?', (aid,)).fetchone()[0]
            trained_agent = STORE.get_agent_config(aid)
            result["history_quality"] = dict(
                saved_model=bool(model), persisted_experiences=experiences,
                replay_experiences=int(total_value or 0), rebuild=bool(job.get("generation_rebuild")),
                benchmark_samples=int(trained_agent.get("benchmark_samples") or 0),
            )
            if not model or experiences < 1 or (int(total_value or 0) < 1 and job.get('generation_rebuild')):
                raise RecoveryUnavailable('History quality insufficient: no newly trained model with real experiences')
            if bool(chunks[-1]['train_kwargs'].get('qualify')) and int(trained_agent.get('benchmark_samples') or 0) < int(OPTIONS.get('candidate_benchmark_min_samples', 12)):
                raise RecoveryUnavailable('History quality insufficient: too few held-out benchmark samples')
            if bool(chunks[-1]['train_kwargs'].get('qualify')) and trained_agent.get('mode') != 'shadow':
                raise RecoveryUnavailable('Training did not finish qualification and Shadow transition')
            if bool(chunks[-1]['train_kwargs'].get('qualify')):
                STORE.set_training_progress(aid, float(job.get('sequence_start_ts', job['start_ts'])),
                    float(job.get('sequence_target_end_ts', job['end_ts'])), float(job.get('sequence_target_end_ts', job['end_ts'])))
            generation_report['quality'] = dict(experiences=experiences, benchmark_samples=trained_agent.get('benchmark_samples'),
                segments=len(chunks), status='SUFFICIENT', skipped_records=None)
            generation_report['status'] = 'TRAINED'
            generation_report['rebuild'] = bool(job.get('generation_rebuild'))
            generation_report['publication_token'] = uuid.uuid4().hex
            result.pop("history_quality")
            with STORE.conn() as conn:
                conn.execute('UPDATE recovery_manifest SET payload=?', (json.dumps(generation_report),))
            result.update(generation_path=generation_path, generation_model=model, history_recovery=generation_report)
        result.update({
            "ok": True,
            "return_value": int(total_value),
            "sequence_contract": (
                "persistent_agent_training_worker_v1" if sequence_mode else None
            ),
            "sequence_chunks_completed": len(chunk_reports),
            "sequence_chunk_reports": chunk_reports,
            "training_session_profile": training_session_profile,
            "context_relevance": dict(engine.context_relevance.get(aid) or {}),
            "temporal_replay": dict(history.temporal_replay_stats or {}),
            "training_long_memory": dict(
                getattr(history, "training_long_memory_status", {}) or {}
            ),
            "training_replay_cache": dict(history.training_replay_cache_status or {}),
            "training_home_context_cache": dict(
                history.training_home_context_cache_status or {}
            ),
            "training_ram_replay_index": dict(
                getattr(history, "training_ram_replay_index_status", {}) or {}
            ),
            "training_transition_edge_index": dict(
                getattr(history, "training_transition_edge_index_status", {}) or {}
            ),
            "training_feature_snapshot_cache": dict(
                getattr(history, "training_feature_snapshot_cache_status", {}) or {}
            ),
            "training_phase_timings": dict(
                getattr(history, "training_phase_timings", {}) or {}
            ),
            "schema_cache_item": dict(
                history.training_schema_cache.get(aid) or {}
            ),
            "neural_training_artifacts": dict(
                history.neural_training_artifacts or {}
            ),
            "training_budget": TRAINING_BUDGET.snapshot(),
            "resource_profile": dict(job.get("resource_profile") or {}),
            "elapsed_seconds": round(time.monotonic() - started, 3),
        })
        if shared_payload_guard is not None:
            shared_payload_guard.require_clean()
        write_result(result)
        return 0
    except Exception as exc:
        if shared_payload_guard is not None:
            try:
                shared_payload_guard.require_clean()
            except RecoveryUnavailable as unavailable:
                exc = unavailable
        result.update({
            "error": f"{type(exc).__name__}: {exc}",
            "error_type": type(exc).__name__,
            **worker_sqlite_error(exc),
            "storage_pressure_reason": getattr(exc, 'reason', None) if isinstance(exc, StoragePressure) else None,
            "trace": traceback.format_exc(limit=12),
            "training_budget": TRAINING_BUDGET.snapshot(),
            "elapsed_seconds": round(time.monotonic() - started, 3),
        })
        write_result(result)
        return 2
    finally:
        STORE.training_shared_payload_guard = None
        try:
            history.close_persistent_training_resources()
        except Exception:
            pass
        try:
            restore_training_contract()
        except Exception:
            pass
        budget.end()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker")
    args = parser.parse_args()
    if not args.worker:
        parser.error("--worker is required")
    # Direct CLI/test invocation must use the same existing-database bootstrap contract
    # as subprocesses created by run_isolated_training_chunk().
    os.environ["ADAPTIVE_AI_TRAINING_WORKER"] = "1"
    try:
        code=worker_main(args.worker)
    except Exception as exc:
        # Bootstrap imports / Store attachment can fail before worker_main's
        # own result handler exists. Preserve native SQLite classification.
        job=_read_json(args.worker,{}) or {}
        if not job.get('result_path') or not job.get('job_id'):
            raise
        _atomic_json(job['result_path'],dict(format=RESULT_FORMAT,version=RESULT_VERSION,
            job_id=job['job_id'],ok=False,error=f'{type(exc).__name__}: {exc}',
            error_type=type(exc).__name__,storage_pressure_reason=getattr(exc,'reason',None),
            trace=traceback.format_exc(limit=12),**worker_sqlite_error(exc)))
        code=2
    raise SystemExit(code)


if __name__ == "__main__":
    main()
