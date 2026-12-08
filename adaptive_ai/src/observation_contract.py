"""Observation/feature contract v12 for live, replay and Teach.

Installed once during runtime composition before workers start.  The repository's runtime
is deliberately layered; this module replaces one global feature contract (schema +
extractor + historical view) rather than adding per-agent wrappers.  Executor ownership is
untouched.
"""
from __future__ import annotations
from sqlite_background import background_sqlite, DeferredBatchError, admit_background_write, run_connection_worker
from storage_budget import StoragePressure, StorageRetry, require_storage_available, storage_recording_paused

from bisect import bisect_right
from collections import deque
from contextlib import closing, suppress, nullcontext
import hashlib
import heapq
import json
import math
import sqlite3
import time
import threading

import context as context_module
from functools import lru_cache
from itertools import islice
import history as history_module
import policy as policy_module
from archive_reads import archive_read_snapshot, bounded_archive_rows, open_archive_reader
import replay as replay_module
import teaching as teaching_module
from context import (
    parse_fast_series_lags, is_fast_reactive_agent, target_options_for_state,
    is_electrical_measurement_entity,
)
from home_state import FEATURE_NAMES as LEGACY_HOME_FEATURE_NAMES
from provenance import stable_event_id
from settings import OPTIONS, clamp, iso_now, now_ts, parse_ts
from shared_observation_features import entity_observation_cache, MAX_ENTRIES
from training_budget import TRAINING_BUDGET
from state_event_pipeline import install_state_event_wrapper, state_event_timing
from process_agent_pipeline import install_process_agent_wrapper

SCHEMA_VERSION = 12
POLICY_VERSION = 11
CONTRACT_VERSION = 1
# Feature semantics are versioned per persisted schema. Contract 1 is the exact v12
# representation already stored in released models. Contract 2 removed fast-light
# photometric leakage. Fresh/rebuilt contract 3 extends that to relays, canonicalizes
# radar units and enables supervised binary desired-state learning. Old columns retain
# their meaning until an explicit rebuild creates a new, empty-head generation.
# Contract 4 applies the same causal photometry to LD2410's raw 0..255 light
# channel. It is not calibrated lux; contracts 1..3 retain their old raw columns.
LEGACY_FEATURE_CONTRACT_VERSION = 1
PHOTOMETRIC_FEATURE_CONTRACT_VERSION = 2
FEATURE_CONTRACT_VERSION = 4
HOME_FEATURE_NAMES = tuple(LEGACY_HOME_FEATURE_NAMES) + ("known",)
HOME_TAIL = len(HOME_FEATURE_NAMES)

ENTITY_FEATURES = (
    "value",
    "valid",
    "communication_age",
    "event_age",
    "quality",
    "trend_1",
    "trend_2",
    "trend_3",
    "time_since_edge",
    "category_bit_0",
    "category_bit_1",
    "category_bit_2",
)
ENTITY_WIDTH = len(ENTITY_FEATURES)

INVALID_STATES = {"", "none", "null", "unknown", "unavailable"}
SEMANTIC_VALUES = {
    "off": -1.0, "closed": -1.0, "not_home": -1.0, "away": -1.0,
    "clear": -1.0, "unoccupied": -1.0, "false": -1.0,
    "idle": -0.5, "standby": -0.5, "paused": -0.5,
    "on": 1.0, "open": 1.0, "home": 1.0, "playing": 1.0,
    "detected": 1.0, "occupied": 1.0, "active": 1.0, "true": 1.0,
    "heat": 0.8, "heating": 0.8, "cool": -0.8, "cooling": -0.8,
    "dry": 0.4, "fan_only": 0.2, "auto": 0.1,
}

FAST_RETENTION_HOURS = 24.0
FAST_MAX_EVENTS_PER_ENTITY = 2048
WINDOW_RETENTION_DAYS = 7.0
WINDOW_MAX_PER_AGENT = 512
GLOBAL_EVENT_LIMIT = 50000
WINDOW_BEFORE_SECONDS = 12.0
WINDOW_AFTER_SECONDS = 6.0


from sqlite_bulk_rows import insert_bounded_rows as _insert_journal_rows


def _maximum_protection_segments(intervals):
    """Disjoint exact maxima over SQLite REAL timestamps; None needs legacy SQL.

    REAL timestamps are binary64 values. [start, end] therefore equals
    [start, nextafter(end, +inf)) for every finite stored timestamp. Using
    exclusive upper bounds makes every event match at most one segment in
    UPDATE FROM, including touching endpoints with different expiry values.
    This transforms protection ranges only; no observation clock is changed.
    """
    events = {}
    for ident, (start, end, expiry) in enumerate(intervals):
        if not all(math.isfinite(value) for value in (start, end, expiry)):
            return None
        if start > end:
            continue
        events.setdefault(start, []).append((True, ident, expiry))
        events.setdefault(math.nextafter(end, math.inf), []).append((False, ident, expiry))
    active, heap, segments = set(), [], []
    previous = None
    for stamp, changes in sorted(events.items()):
        if previous is not None and heap and previous < stamp:
            expiry = -heap[0][0]
            if segments and segments[-1][1] == previous and segments[-1][2] == expiry:
                segments[-1] = (segments[-1][0], stamp, expiry)
            else:
                segments.append((previous, stamp, expiry))
        for begin, ident, expiry in changes:
            if begin:
                active.add(ident)
                heapq.heappush(heap, (-expiry, ident))
            else:
                active.discard(ident)
        while heap and heap[0][1] not in active:
            heapq.heappop(heap)
        previous = stamp
    return segments


def _attrs(state):
    return (state or {}).get("attributes") or {}


def _meta(state, key, default=None):
    if not state:
        return default
    if key in state:
        return state.get(key)
    # v12.0 briefly wrote live transport metadata as top-level ``_hm_*`` fields while
    # replay restored the same fields under attributes. Read both during rolling upgrade,
    # but all new live samples are written to attributes below so one canonical shape is
    # used by live, replay and Teach.
    legacy = "_hm_" + str(key)
    if legacy in state:
        return state.get(legacy)
    return _attrs(state).get("__hm_" + key, default)


def _state_ts(state, field, fallback=None):
    attrs = _attrs(state)
    value = attrs.get("__hm_" + str(field))
    if value is None:
        value = (state or {}).get(field)
    parsed = parse_ts(value)
    return float(parsed) if parsed is not None else fallback


def _normalized_unit(state):
    unit = str(_attrs(state).get("unit_of_measurement") or "").strip().lower()
    return unit.replace(" ", "").replace("μ", "µ")


def _numeric_raw(state):
    if not state:
        return None
    text = str(state.get("state") if state.get("state") is not None else "").strip()
    if text.lower() in INVALID_STATES:
        return None
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _canonical_numeric(state, value, radar_units=False):
    """Return canonical physical value and scale."""
    attrs = _attrs(state)
    unit = _normalized_unit(state)
    dc = str(attrs.get("device_class") or "").lower()
    eid = str((state or {}).get("entity_id") or "").lower()
    token = " ".join((unit, dc, eid))
    value = float(value)

    if radar_units:
        from radar_context import radar_role
        role = radar_role(eid, state)
        if role == "distance" and unit in ("m", "cm", "mm"):
            return value / {"m": 1.0, "cm": 100.0, "mm": 1000.0}[unit], 6.0, "m"
        if role in ("energy", "gate_energy"):
            return value, 100.0, "%"

    if dc == "temperature" or "temperature" in token or unit in ("°c", "c", "°f", "f", "k"):
        if unit in ("°f", "f"):
            value = (value - 32.0) * (5.0 / 9.0)
        elif unit == "k":
            value = value - 273.15
        return value, 35.0, "°c"
    if dc == "pressure" or unit in ("pa", "kpa", "hpa", "mbar"):
        if unit == "pa":
            value /= 100.0
        elif unit == "kpa":
            value *= 10.0
        return value, 1000.0, "hpa"
    if unit in ("%", "percent") or any(x in token for x in ("humidity", "battery", "position", "brightness")):
        return value, 100.0, "%"
    if "co2" in token or unit == "ppm":
        return value, 2000.0, "ppm"
    if "illuminance" in token or unit in ("lx", "lux"):
        return value, 1000.0, "lx"
    if unit in ("w", "kw"):
        return (value * 1000.0 if unit == "kw" else value), 5000.0, "w"
    return value, 10.0, unit or "raw"


def _category_bits(text):
    """Non-ordinal equality-oriented bits for open categorical states."""
    digest = hashlib.blake2b(str(text).encode("utf-8"), digest_size=1).digest()[0]
    return tuple(1.0 if digest & (1 << i) else -1.0 for i in range(3))


def observation_value(state, radar_units=False):
    # Values are pure functions of transport text and unit/role metadata. They
    # recur in current/lag/edge reads across agents. Times, validity admission,
    # photometric baselines and source quality are deliberately outside this cache.
    if state is None:
        return _uncached_observation_value(state, radar_units)
    text = str(state.get('state') if state.get('state') is not None else '').strip().lower()
    # Binary presence and unavailable samples already have a cheaper direct path
    # than building a unit-aware cache key. Keep that path exactly as before.
    if text in INVALID_STATES:
        return {"valid": 0.0, "value": 0.0, "category": (0.0, 0.0, 0.0),
                "kind": "missing", "canonical_unit": None}
    if text in SEMANTIC_VALUES:
        return {"valid": 1.0, "value": float(SEMANTIC_VALUES[text]),
                "category": (0.0, 0.0, 0.0), "kind": "semantic", "canonical_unit": None}
    attrs = _attrs(state)
    fields = (state.get('state'), state.get('entity_id'), attrs.get('unit_of_measurement'),
              attrs.get('device_class'), attrs.get('friendly_name'))
    # Bound both entry count and key bytes; preserve unusual legacy input types
    # through the original function instead of stringifying their semantics.
    if all(v is None or isinstance(v, str) and len(v) <= 256 for v in fields):
        return dict(_cached_observation_value(*fields, bool(radar_units)))
    return _uncached_observation_value(state, radar_units)


@lru_cache(maxsize=8192)
def _cached_observation_value(text, entity_id, unit, device_class, name, radar_units):
    state = dict(state=text, entity_id=entity_id,
                 attributes=dict(unit_of_measurement=unit, device_class=device_class, friendly_name=name))
    # Cache immutable items; callers may annotate their returned dictionary.
    return tuple(_uncached_observation_value(state, radar_units).items())


def _uncached_observation_value(state, radar_units=False):
    """Canonical observation: value/category are separate from validity."""
    if state is None:
        return {"valid": 0.0, "value": 0.0, "category": (0.0, 0.0, 0.0),
                "kind": "missing", "canonical_unit": None}
    text = str(state.get("state") if state.get("state") is not None else "").strip().lower()
    if text in INVALID_STATES:
        return {"valid": 0.0, "value": 0.0, "category": (0.0, 0.0, 0.0),
                "kind": "missing", "canonical_unit": None}
    if text in SEMANTIC_VALUES:
        return {"valid": 1.0, "value": float(SEMANTIC_VALUES[text]),
                "category": (0.0, 0.0, 0.0), "kind": "semantic", "canonical_unit": None}
    raw = _numeric_raw(state)
    if raw is not None:
        canonical, scale, unit = _canonical_numeric(state, raw, radar_units=radar_units)
        return {"valid": 1.0, "value": math.tanh(canonical / max(scale, 1e-9)),
                "physical_value": canonical, "category": (0.0, 0.0, 0.0),
                "kind": "numeric", "canonical_unit": unit}
    return {"valid": 1.0, "value": 0.0, "category": _category_bits(text),
            "kind": "category", "canonical_unit": "category"}


def _age_feature(age, horizon=3600.0):
    if age is None or not math.isfinite(float(age)):
        return 1.0
    age = max(0.0, float(age))
    return clamp(math.log1p(age) / math.log1p(max(1.0, float(horizon))), 0.0, 1.0)


def _sample_received(state):
    value = _meta(state, "received_time")
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError):
        return None


def _sample_event_time(state, fallback=None):
    value = _meta(state, "event_time")
    try:
        if value is not None:
            value = float(value)
            if math.isfinite(value):
                return value
    except (TypeError, ValueError):
        pass
    return _state_ts(state, "last_updated", fallback=fallback)


def _samples(temporal, entity_id):
    shared = getattr(temporal, "samples_for", None)
    if callable(shared):
        return shared(entity_id)
    dq = getattr(temporal, "samples", {}).get(entity_id)
    return list(dq or ())


def _eligible_sample(state, event_ts, query_ts, knowledge_ts):
    if event_ts is None or event_ts > float(query_ts) + 1e-9:
        return False
    received = _sample_received(state)
    return received is None or received <= float(knowledge_ts) + 1e-9


def _sample_before(temporal, entity_id, query_ts, knowledge_ts):
    cached = getattr(temporal, "causal_asof", None)
    if callable(cached):
        hit, result = cached(entity_id, query_ts, knowledge_ts)
        if hit:
            return result
    result = (None, None)
    for ts, st in reversed(_samples(temporal, entity_id)):
        if _eligible_sample(st, float(ts), query_ts, knowledge_ts):
            result = (float(ts), st)
            break
    publish = getattr(temporal, "cache_causal_asof", None)
    if callable(publish):
        publish(entity_id, query_ts, knowledge_ts, result)
    return result


def _latest_communication(temporal, entity_id, at_ts, current=None):
    shared = getattr(temporal, "latest_communication", None)
    if callable(shared):
        return shared(entity_id, at_ts, current, _compute_latest_communication)
    return _compute_latest_communication(temporal, entity_id, at_ts, current)


def _compute_latest_communication(temporal, entity_id, at_ts, current=None):
    latest = None
    for ts, st in _samples(temporal, entity_id):
        if float(ts) > float(at_ts) + 1e-9:
            continue
        received = _sample_received(st)
        if received is not None and received <= float(at_ts) + 1e-9:
            latest = max(latest or received, received)
    received = _sample_received(current)
    if received is not None and received <= float(at_ts) + 1e-9:
        latest = max(latest or received, received)
    return latest


def _same_observation_values(a, b):
    if not a["valid"] or not b["valid"]:
        return None
    if a["kind"] != b["kind"]:
        return False
    if a["kind"] == "category":
        return a["category"] == b["category"]
    return abs(float(a["value"]) - float(b["value"])) <= 1e-9


def _same_observation(left, right):
    return _same_observation_values(observation_value(left), observation_value(right))


def _last_edge_time(temporal, entity_id, at_ts, current):
    shared = getattr(temporal, 'observation_edge', None)
    if callable(shared):
        return shared(entity_id, at_ts, current, _compute_last_edge_time)
    return _compute_last_edge_time(temporal, entity_id, at_ts, current)


def _compute_last_edge_time(temporal, entity_id, at_ts, current):
    """Last valid value edge; missing/unavailable samples never create an edge."""
    rows = _samples(temporal, entity_id)
    if not rows:
        changed = _state_ts(current, "last_changed")
        return changed if changed is not None and changed <= at_ts else None
    cutoff = float(at_ts) + 1e-9
    last_valid_ts = None
    last_valid_obs = None
    first_valid_ts = None
    valid_count = 0
    edge = None
    for raw_ts, st in rows:
        ts = float(raw_ts)
        if ts > cutoff:
            # Historical/replay adapters normally expose ordered samples, but the old
            # implementation filtered the whole iterable. Keep that exact behavior rather
            # than depending on ordering as an optimization precondition.
            continue
        obs = observation_value(st)
        if not obs["valid"]:
            continue
        valid_count += 1
        if first_valid_ts is None:
            first_valid_ts = ts
        if last_valid_obs is not None:
            same = _same_observation_values(last_valid_obs, obs)
            if same is False:
                edge = ts
        last_valid_ts = ts
        last_valid_obs = obs
    if edge is not None:
        return edge
    if valid_count >= 2:
        return first_valid_ts
    changed = _state_ts(current, "last_changed")
    if changed is not None and changed <= at_ts:
        return changed
    return last_valid_ts


def _source_quality(state, obs, fast_profile):
    if not obs["valid"]:
        return 0.0, "invalid"
    source = str(_meta(state, "feature_source", "") or "")
    received = _sample_received(state)
    if source in ("ha_state_changed", "ha_poll_confirmation", "feature_event"):
        return 1.0, "confirmed"
    if source.startswith("ha_history_full"):
        return 0.85, "recorder_full"
    if received is not None:
        return 0.95, "received"
    if obs["kind"] in ("semantic", "category"):
        return 0.75, "stateful_sparse"
    if fast_profile and obs["kind"] == "numeric":
        return 0.35, "sparse_numeric"
    return 0.60, "sparse"


class FeatureSchemaV12:
    VERSION = SCHEMA_VERSION

    def __init__(self, dims, entities, feature_contract_version=FEATURE_CONTRACT_VERSION):
        self.dims = int(dims)
        self.feature_contract_version = int(feature_contract_version)
        if self.feature_contract_version not in (
            LEGACY_FEATURE_CONTRACT_VERSION, PHOTOMETRIC_FEATURE_CONTRACT_VERSION, 3, FEATURE_CONTRACT_VERSION
        ):
            raise ValueError("unsupported feature contract version")
        max_entities = max(1, (self.dims - 5 - HOME_TAIL) // ENTITY_WIDTH)
        self.entities = list(entities)[:max_entities]

    def export(self):
        return {"version": self.VERSION, "dims": self.dims, "entities": list(self.entities),
                "entity_features": list(ENTITY_FEATURES), "home_features": list(HOME_FEATURE_NAMES),
                "feature_contract_version": self.feature_contract_version}

    @classmethod
    def from_export(cls, raw, dims):
        if (not raw or int(raw.get("version", 0)) != cls.VERSION
                or int(raw.get("dims", -1)) != int(dims)):
            return None
        if list(raw.get("entity_features") or []) != list(ENTITY_FEATURES):
            return None
        if list(raw.get("home_features") or []) != list(HOME_FEATURE_NAMES):
            return None
        # Released v12 schemas predate this field. They stay contract 1 forever unless a
        # new model generation is explicitly rebuilt; saving/loading them never changes
        # the meaning of their existing weight columns.
        feature_contract = int(raw.get(
            "feature_contract_version", LEGACY_FEATURE_CONTRACT_VERSION
        ))
        if feature_contract not in (
            LEGACY_FEATURE_CONTRACT_VERSION, PHOTOMETRIC_FEATURE_CONTRACT_VERSION, 3, FEATURE_CONTRACT_VERSION
        ):
            return None
        return cls(dims, raw.get("entities") or [], feature_contract_version=feature_contract)

    def labels(self):
        labels = {0: ["bias"], 1: ["time:hour_sin"], 2: ["time:hour_cos"],
                  3: ["time:dow_sin"], 4: ["time:dow_cos"]}
        idx = 5
        limit = self.dims - HOME_TAIL
        for eid in self.entities:
            for suffix in ENTITY_FEATURES:
                if idx >= limit:
                    break
                labels[idx] = [f"{eid}:{suffix}"]
                idx += 1
        return labels


def _resolve_current_state(entity_id, state_map, temporal, at_ts):
    ts, from_history = _sample_before(temporal, entity_id, at_ts, at_ts)
    if from_history is not None:
        return ts, from_history
    state = (state_map or {}).get(entity_id)
    if state is None:
        return None, None
    event_ts = _sample_event_time(state, fallback=at_ts)
    received = _sample_received(state)
    if event_ts is not None and event_ts <= at_ts + 1e-9 and (received is None or received <= at_ts + 1e-9):
        return event_ts, state
    return None, None


def _lag_state(entity_id, current, temporal, query_ts, at_ts):
    ts, st = _sample_before(temporal, entity_id, query_ts, at_ts)
    if st is not None:
        return ts, st
    changed = _state_ts(current, "last_changed")
    if changed is not None and changed <= query_ts:
        return changed, current
    return None, None


def _is_illuminance_state(state, raw_light=False):
    attrs = _attrs(state)
    unit = _normalized_unit(state)
    dc = str(attrs.get("device_class") or "").strip().lower()
    eid = str((state or {}).get("entity_id") or "").lower()
    from lighting_conditions import illumination_sensor
    return unit in ("lx", "lux") or dc == "illuminance" or "illuminance" in eid or "lux" in eid or (raw_light and illumination_sensor(eid, state))


def _target_state_at(agent, state_map, temporal, query_ts, knowledge_ts):
    if not agent:
        return None
    target = str(agent.get("target_entity") or "")
    if not target:
        return None
    _, target_state = _sample_before(temporal, target, query_ts, knowledge_ts)
    if target_state is None and abs(float(query_ts) - float(knowledge_ts)) <= 1e-9:
        target_state = (state_map or {}).get(target)
        if target_state is not None and not _eligible_sample(
                target_state, _sample_event_time(target_state, fallback=query_ts), query_ts, knowledge_ts):
            target_state = None
    return target_state


def _target_power_at(agent, state_map, temporal, query_ts, knowledge_ts):
    target_state = _target_state_at(agent, state_map, temporal, query_ts, knowledge_ts)
    try:
        value = context_module.target_value(target_state, "power")
    except Exception:
        return None
    if value is None or not math.isfinite(float(value)):
        return None
    return 1.0 if float(value) >= .5 else 0.0


def _current_on_run_start(agent, temporal, query_ts, knowledge_ts):
    """First ON sample of the current causal ON run, or None when it cannot be proven."""
    target = str((agent or {}).get("target_entity") or "")
    rows = []
    for ts, state in _samples(temporal, target):
        ts = float(ts)
        if not _eligible_sample(state, ts, query_ts, knowledge_ts):
            continue
        try:
            value = context_module.target_value(state, "power")
        except Exception:
            value = None
        if value is None:
            continue
        rows.append((ts, 1.0 if float(value) >= .5 else 0.0))
    if not rows or rows[-1][1] < .5:
        return None
    start = rows[-1][0]
    saw_off = False
    for ts, value in reversed(rows[:-1]):
        if value < .5:
            saw_off = True
            break
        start = ts
    # If history starts with the lamp already ON there is no causal pre-action baseline.
    return start if saw_off else None


def _last_valid_illuminance_before(entity_id, temporal, query_ts, knowledge_ts, raw_light=False):
    for ts, state in reversed(_samples(temporal, entity_id)):
        ts = float(ts)
        if not _eligible_sample(state, ts, query_ts, knowledge_ts):
            continue
        obs = observation_value(state)
        if (obs.get("valid") and (_is_illuminance_state(state, raw_light) and (raw_light or obs.get("canonical_unit") == "lx"))
                and obs.get("physical_value") is not None):
            return ts, state
    return None, None


def _darkness_observation(state, raw_light=False):
    obs = observation_value(state)
    if not (obs.get("valid") and _is_illuminance_state(state, raw_light) and (raw_light or obs.get("canonical_unit") == "lx")
            and obs.get("physical_value") is not None):
        return {"valid": 0.0, "value": 0.0, "physical_value": None,
                "category": (0.0, 0.0, 0.0), "kind": "missing",
                "canonical_unit": "lx"}
    ambient_lux = max(0.0, float(obs["physical_value"]))
    # Log-scale physical illuminance without embedding a policy/benchmark darkness
    # threshold. The important contract change is causal: emitted lamp light is removed.
    # Log compression simply gives indoor low-light ranges useful numeric resolution.
    scale = 1000.0 if obs.get("canonical_unit") == "lx" else 255.0
    normalized = clamp(math.log1p(ambient_lux) / math.log1p(scale), 0.0, 1.0)
    return {**obs, "value": normalized,
            "physical_value": ambient_lux, "photometric_mode": "ambient_pre_action_v2"}


def _feature_observation(schema, entity_id, state, agent, state_map, temporal,
                         query_ts, knowledge_ts):
    """Return one feature observation under the persisted model's semantic contract."""
    feature_contract = int(getattr(
        schema, "feature_contract_version", LEGACY_FEATURE_CONTRACT_VERSION
    ))
    legacy = observation_value(state, radar_units=feature_contract >= 3)
    fast_light = bool(
        agent and is_fast_reactive_agent(agent)
        and (feature_contract >= 3 or str(agent.get("target_entity") or "").split(".", 1)[0] == "light")
        and str(agent.get("target_property") or "") == "power"
    )
    raw_light = feature_contract >= 4
    if feature_contract < PHOTOMETRIC_FEATURE_CONTRACT_VERSION or not fast_light or not _is_illuminance_state(state, raw_light):
        return legacy, None

    target_state = _target_state_at(agent, state_map, temporal, query_ts, knowledge_ts)
    target_power = context_module.target_value(target_state, 'power')
    if target_power is None:
        return _darkness_observation(None, raw_light), {
            "mode": "ambient_pre_action_v2", "source": "target_power_unknown"
        }
    if target_power < .5:
        return _darkness_observation(state, raw_light), {
            "mode": "ambient_pre_action_v2", "source": "current_light_off"
        }

    owner = getattr(temporal, 'photometric_baselines', None)
    retained = owner() if callable(owner) else None
    changed = _state_ts(target_state, 'last_changed')
    key = (str(agent.get('target_entity') or ''), str(entity_id), raw_light)
    cached = retained.get(key, changed, query_ts, knowledge_ts) if retained is not None else None
    if cached is not None:
        observation, on_start = cached
        return observation, {
            'mode': 'ambient_pre_action_v2', 'source': 'pre_action_baseline',
            'on_start': on_start,
        }

    on_start = _current_on_run_start(agent, temporal, query_ts, knowledge_ts)
    if on_start is None:
        return _darkness_observation(None, raw_light), {
            "mode": "ambient_pre_action_v2", "source": "unresolved_light_on"
        }
    baseline_ts, baseline = _last_valid_illuminance_before(
        entity_id, temporal, float(on_start) - 1e-6, knowledge_ts, raw_light
    )
    if baseline is None:
        return _darkness_observation(None, raw_light), {
            "mode": "ambient_pre_action_v2", "source": "pre_action_baseline_missing",
            "on_start": float(on_start),
        }
    observation = _darkness_observation(baseline, raw_light)
    if retained is not None:
        retained.put(key, changed, float(on_start), baseline_ts, knowledge_ts, observation)
    return observation, {
        "mode": "ambient_pre_action_v2", "source": "pre_action_baseline",
        "on_start": float(on_start),
    }


def _entity_observation(schema, eid, state_map, temporal, at_ts, agent, excluded,
                        fast_profile, feature_contract, lags):
    """Schema-position-independent values with independently owned metadata."""
    usable, reconstructable, reasons = 0, True, []
    current_ts, current = (None, None) if eid in excluded else _resolve_current_state(eid, state_map, temporal, at_ts)
    obs, photometric = _feature_observation(
        schema, eid, current, agent, state_map, temporal, at_ts, at_ts
    )
    if obs["valid"]:
        usable = 1
    received = _latest_communication(temporal, eid, at_ts, current=current)
    event_ts = _sample_event_time(current, fallback=current_ts) if current is not None else None
    event_age = None if event_ts is None else max(0.0, at_ts - event_ts)
    communication_age = None if received is None else max(0.0, at_ts - received)
    # Lux edges produced by the controlled lamp are downstream effects, not causal
    # context. Contract 2 therefore neutralizes this one timing slot; contract 1
    # retains the exact historical representation for persisted old models.
    edge_ts = (None if photometric is not None else
               (_last_edge_time(temporal, eid, at_ts, current) if current is not None else None))
    edge_age = None if edge_ts is None else max(0.0, at_ts - edge_ts)
    quality, reporting_mode = _source_quality(current, obs, fast_profile)
    lag_values = []
    lag_coverage = []
    for lag in lags:
        query_ts = at_ts - lag
        _, previous = _lag_state(eid, current, temporal, query_ts, at_ts)
        pobs, _ = _feature_observation(
            schema, eid, previous, agent, state_map, temporal, query_ts, at_ts
        )
        covered = bool(previous is not None and pobs["valid"])
        lag_coverage.append(covered)
        if obs["valid"] and pobs["valid"] and obs["kind"] != "category" and pobs["kind"] != "category":
            lag_values.append(float(obs["value"]) - float(pobs["value"]))
        else:
            lag_values.append(0.0)
    exact_received = received is not None
    numeric_fast_gap = bool(fast_profile and obs["kind"] == "numeric"
                            and (not exact_received or not all(lag_coverage)))
    if obs["valid"] and numeric_fast_gap:
        reconstructable = False
        reasons.append(f"{eid}:high_resolution_numeric_history_unavailable")
        quality = min(quality, 0.35)
    if not obs["valid"]:
        reconstructable = False
        reasons.append(f"{eid}:value_unavailable")
    if received is None:
        reasons.append(f"{eid}:communication_time_unknown")
    fast_light_v2 = bool(
        feature_contract >= PHOTOMETRIC_FEATURE_CONTRACT_VERSION and fast_profile and agent
        and (feature_contract >= 3 or str(agent.get("target_entity") or "").split(".", 1)[0] == "light")
        and str(agent.get("target_property") or "") == "power"
    )
    if fast_light_v2:
        # Contract 1 encoded nominal transport metadata as repeated positive
        # predictors for every entity. In a diagonal per-action model those nearly
        # constant columns accumulate a class-frequency bias (normally toward OFF).
        # Contract 2 centers nominal health at zero; only actual degradation/missing
        # evidence occupies these slots. Unknown transport timestamps are neutral,
        # not equivalent to "maximally stale".
        valid_feature = 0.0 if obs["valid"] else -1.0
        communication_feature = (
            0.0 if received is None else _age_feature(communication_age)
        )
        event_feature = (0.0 if not obs["valid"] or
                         (feature_contract >= 3 and event_ts is None) else _age_feature(event_age))
        if not obs["valid"]:
            quality_feature = -1.0
        elif received is None and reporting_mode in ("stateful_sparse", "sparse_numeric"):
            quality_feature = 0.0
        else:
            quality_feature = float(quality) - 1.0
        edge_feature = 0.0 if edge_ts is None else _age_feature(edge_age)
    else:
        valid_feature = float(obs["valid"])
        communication_feature = _age_feature(communication_age)
        event_feature = _age_feature(event_age)
        quality_feature = float(quality)
        edge_feature = _age_feature(edge_age)

    values = (float(obs["value"]), valid_feature, communication_feature,
              event_feature, quality_feature, float(lag_values[0]),
              float(lag_values[1]), float(lag_values[2]), edge_feature,
              float(obs["category"][0]), float(obs["category"][1]), float(obs["category"][2]))
    metadata = {"kind": obs["kind"], "canonical_unit": obs.get("canonical_unit"),
                        "valid": bool(obs["valid"]), "event_time": event_ts,
                        "received_time": received, "communication_age_seconds": communication_age,
                        "event_age_seconds": event_age, "time_since_edge_seconds": edge_age,
                        "quality": quality, "reporting_mode": reporting_mode,
                        "lag_seconds": list(lags), "lag_coverage": lag_coverage,
                        "photometric": photometric}
    return values, metadata, usable, reconstructable, tuple(reasons)


def build_observation_features(schema, state_map, temporal, at_ts=None, agent=None, excluded_entities=None):
    from datetime import datetime
    at_ts = float(at_ts if at_ts is not None else now_ts())
    dt = datetime.fromtimestamp(at_ts).astimezone()
    hour = dt.hour + dt.minute / 60.0 + dt.second / 3600.0 + dt.microsecond / 3_600_000_000.0
    dow = dt.weekday()
    fast_profile = bool(agent and is_fast_reactive_agent(agent))
    feature_contract = int(getattr(
        schema, "feature_contract_version", LEGACY_FEATURE_CONTRACT_VERSION
    ))
    clock_weight = clamp(float(OPTIONS.get("fast_clock_context_weight", 0.15)), 0.0, 1.0) if fast_profile else 1.0
    vec = {0: 1.0, 1: clock_weight * math.sin(2 * math.pi * hour / 24),
           2: clock_weight * math.cos(2 * math.pi * hour / 24),
           3: clock_weight * math.sin(2 * math.pi * dow / 7),
           4: clock_weight * math.cos(2 * math.pi * dow / 7)}
    labels = schema.labels()
    excluded = set(excluded_entities or ())
    usable = 0
    reconstructable = True
    reasons = []
    entity_meta = {}
    idx = 5
    limit = schema.dims - HOME_TAIL
    if fast_profile:
        lags = tuple(float(x) for x in parse_fast_series_lags())
    else:
        short = float(OPTIONS.get("temporal_short_seconds", 60))
        long = float(OPTIONS.get("temporal_long_seconds", 300))
        lags = (short, long, max(long * 2.0, short))

    cache = entity_observation_cache(agent, state_map, temporal, at_ts)
    semantic_key = (type(schema), feature_contract, fast_profile, lags,
                    str((agent or {}).get('target_entity') or ''),
                    str((agent or {}).get('target_property') or ''))
    for eid in schema.entities:
        if idx >= limit:
            break
        key = (eid, semantic_key, eid in excluded)
        descriptor = cache.get(key) if cache is not None else None
        if descriptor is None:
            descriptor = _entity_observation(
                schema, eid, state_map, temporal, at_ts, agent, excluded,
                fast_profile, feature_contract, lags,
            )
            if cache is not None and len(cache) < MAX_ENTRIES:
                cache[key] = descriptor
        values, metadata, entity_usable, entity_complete, entity_reasons = descriptor
        usable += entity_usable
        reconstructable = reconstructable and entity_complete
        reasons.extend(entity_reasons)
        # Callers may annotate metadata. Never expose the cached nested objects.
        entity_meta[eid] = (metadata if cache is None else
                           {**metadata, 'lag_seconds': list(metadata['lag_seconds']),
                            'lag_coverage': list(metadata['lag_coverage']),
                            'photometric': (dict(metadata['photometric'])
                                            if metadata['photometric'] is not None else None)})
        for value in values:
            if idx >= limit:
                break
            if abs(value) > 1e-12:
                vec[idx] = value
            idx += 1
    return vec, labels, {"feature_contract_version": feature_contract,
                         "schema_version": SCHEMA_VERSION,
                         "usable_entities": usable, "selected_entities": len(schema.entities),
                         "dimensions": schema.dims,
                         "excluded_controllable_inputs": len(set(schema.entities) & excluded),
                         "reconstruction_complete": bool(reconstructable),
                         "reconstruction_reasons": sorted(set(reasons)),
                         "entity_observations": entity_meta,
                         "time_axis": "event_time_with_received_time_cutoff"}


def policy_features(self, state_map, temporal, at_ts=None):
    excluded = self.context_engine.excluded if self.context_engine else self.excluded_context_entities
    vector, labels, meta = build_observation_features(self.schema, state_map, temporal, at_ts,
                                                       self.agent, excluded_entities=excluded)
    provider = getattr(temporal, "home_context", None) or self.context_engine
    if provider:
        query_ts = at_ts if at_ts is not None else now_ts()
        forecast = provider.forecast(self.agent["target_entity"], query_ts)
        for offset, name in enumerate(HOME_FEATURE_NAMES):
            index = self.dims - HOME_TAIL + offset
            value = (1.0 if forecast.get("known") else 0.0) if name == "known" else float(forecast.get(name, 0.0) or 0.0)
            vector[index] = value
            labels[index] = ["home:" + name]
        meta["home_forecast"] = forecast
        meta["home_known"] = bool(forecast.get("known"))
    return vector, labels, meta


def teaching_signature(policy, states, temporal, timestamp):
    """Build a Teach signature from the same versioned v12 observation contract.

    The feature vector itself is shared with live/replay through policy.features.
    Persist explicit schema/policy metadata as part of the Teaching signature so labels
    from an older feature contract are never silently compared as if they belonged to the
    current representation.
    """
    if not list(policy.schema.entities):
        return None
    from decision_observation import signature_features
    features, labels, meta = signature_features(policy, states, temporal, timestamp)
    if not meta.get("reconstruction_complete", False):
        return None
    result = {" / ".join(labels[i]): float(features.get(i, 0.0))
              for i in sorted(labels) if i > 0 and i < policy.dims}
    result["meta:home_known"] = 1.0 if meta.get("home_known") else 0.0
    result["meta:feature_schema_version"] = float(
        getattr(policy.schema, "VERSION", SCHEMA_VERSION) or 0
    )
    result["meta:policy_version"] = float(
        getattr(policy, "VERSION", POLICY_VERSION) or 0
    )
    result["meta:signature_contract"] = 3.0
    if policy.agent.get("target_property") == "option_index":
        options = (states.get(policy.agent["target_entity"], {}).get("attributes") or {}).get("options")
        if not options:
            return None
        result["target_options:" + json.dumps(options)] = 1.0
    return result


def register_live_sample(temporal, entity_id, state, event_time, received_time, source):
    dq = getattr(temporal, "samples", {}).get(entity_id)
    if not dq:
        return False
    event_time = float(event_time)
    received_time = float(received_time)
    ts, sample = dq[-1]
    if abs(float(ts) - event_time) > 1e-6:
        return False
    attrs = sample.get("attributes")
    if not isinstance(attrs, dict):
        attrs = {}
        sample["attributes"] = attrs
    previous_received = attrs.get("__hm_received_time", sample.get("_hm_received_time"))
    try:
        previous_received = float(previous_received)
    except (TypeError, ValueError):
        previous_received = 0.0
    attrs["__hm_event_time"] = event_time
    attrs["__hm_received_time"] = max(previous_received, received_time)
    attrs["__hm_feature_source"] = str(source)
    attrs["__hm_quality"] = 1.0
    return True


class FeatureJournal:
    def __init__(self, store, clock=now_ts, *, retention_hours=FAST_RETENTION_HOURS,
                 max_events_per_entity=FAST_MAX_EVENTS_PER_ENTITY,
                 window_retention_days=WINDOW_RETENTION_DAYS,
                 max_windows_per_agent=WINDOW_MAX_PER_AGENT,
                 global_event_limit=GLOBAL_EVENT_LIMIT):
        self.store = store
        self.clock = clock
        self.retention_hours = float(retention_hours)
        self.max_events_per_entity = int(max_events_per_entity)
        self.window_retention_days = float(window_retention_days)
        self.max_windows_per_agent = int(max_windows_per_agent)
        self.global_event_limit = int(global_event_limit)
        self._writes = 0
        self._write_count_lock = threading.Lock()
        self._prune_pending = False
        self._prune_entity = None
        self._migrate()

    def _migrate(self):
        with self.store.lock, self.store.conn() as c:
            c.executescript("""
                CREATE TABLE IF NOT EXISTS feature_observation_events (
                    event_key TEXT PRIMARY KEY, contract_version INTEGER NOT NULL,
                    entity_id TEXT NOT NULL, event_time REAL NOT NULL, received_time REAL NOT NULL,
                    state TEXT, attributes_json TEXT NOT NULL DEFAULT '{}', last_changed TEXT,
                    last_updated TEXT, source TEXT NOT NULL, quality REAL NOT NULL,
                    protected_until REAL NOT NULL DEFAULT 0);
                CREATE INDEX IF NOT EXISTS idx_feature_obs_entity_time
                    ON feature_observation_events(entity_id,event_time,received_time);
                CREATE INDEX IF NOT EXISTS idx_feature_obs_received
                    ON feature_observation_events(received_time);
                CREATE INDEX IF NOT EXISTS idx_feature_obs_prune_cover
                    ON feature_observation_events(received_time,protected_until,event_key);
                CREATE INDEX IF NOT EXISTS idx_feature_obs_entity_received_time
                    ON feature_observation_events(entity_id,received_time,event_time);
                CREATE TABLE IF NOT EXISTS feature_windows (
                    window_id TEXT PRIMARY KEY, contract_version INTEGER NOT NULL,
                    agent_id TEXT NOT NULL, anchor_time REAL NOT NULL, start_time REAL NOT NULL,
                    end_time REAL NOT NULL, kind TEXT NOT NULL, created_time REAL NOT NULL,
                    protected_until REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS idx_feature_windows_agent
                    ON feature_windows(agent_id,anchor_time);
                CREATE INDEX IF NOT EXISTS idx_feature_windows_expiry
                    ON feature_windows(protected_until);
                CREATE TABLE IF NOT EXISTS feature_window_entities (
                    window_id TEXT NOT NULL, entity_id TEXT NOT NULL,
                    PRIMARY KEY(window_id,entity_id));
                CREATE INDEX IF NOT EXISTS idx_feature_window_entity
                    ON feature_window_entities(entity_id,window_id);
            """)
            # Existing collection proofs must expire on pruning even after the
            # option is disabled on a later boot. One startup schema lookup only.
            if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='universal_collection_meta'").fetchone():
                from universal_retention import ensure_schema
                ensure_schema(c)
                self.store._universal_training_retention_changed=lambda conn: conn.execute(
                    'UPDATE universal_collection_meta SET retention_epoch=retention_epoch+1 WHERE id=1')

    @staticmethod
    def _compact_attributes(state):
        allowed = {"unit_of_measurement", "device_class", "friendly_name", "state_class", "options"}
        return {k: v for k, v in dict(_attrs(state)).items() if k in allowed}

    def _protection(self, c, entity_id, event_time):
        row = c.execute("""SELECT MAX(w.protected_until) FROM feature_windows w
            JOIN feature_window_entities e ON e.window_id=w.window_id
            WHERE e.entity_id=? AND w.start_time<=? AND w.end_time>=?""",
            (str(entity_id), float(event_time), float(event_time))).fetchone()
        return float(row[0] or 0.0) if row else 0.0

    def _prepare_record(self, entity_id, state, *, event_time, received_time,
                        source, event_key=None, quality=1.0):
        if not entity_id or state is None:
            return None
        event_time, received_time = float(event_time), float(received_time)
        context = (state or {}).get("context") or {}
        if event_key is None:
            if source == "ha_state_changed":
                event_key = stable_event_id(
                    entity_id, event_time, context.get("id"), context.get("parent_id"), state
                )
            else:
                raw = (
                    f"{entity_id}|{event_time:.9f}|{received_time:.9f}|"
                    f"{source}|{state.get('state')}"
                )
                event_key = "obs:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
        return {
            "event_key": str(event_key),
            "entity_id": str(entity_id),
            "event_time": event_time,
            "received_time": received_time,
            "state": None if state.get("state") is None else str(state.get("state")),
            "attributes_json": json.dumps(
                self._compact_attributes(state), separators=(",", ":"), ensure_ascii=False
            ),
            "last_changed": state.get("last_changed"),
            "last_updated": state.get("last_updated"),
            "source": str(source),
            "quality": clamp(float(quality), 0.0, 1.0),
        }

    def record_batch(self, records, *, wait_for_store=True):
        """Persist multiple high-resolution observations in one writer transaction."""
        prepared = []
        for raw in records or ():
            if raw is None:
                continue
            if "attributes_json" in raw and "event_key" in raw:
                prepared.append(dict(raw))
                continue
            item = self._prepare_record(
                raw.get("entity_id"), raw.get("state"),
                event_time=raw.get("event_time"),
                received_time=raw.get("received_time"),
                source=raw.get("source") or "ha_state_changed",
                event_key=raw.get("event_key"),
                quality=raw.get("quality", 1.0),
            )
            if item is not None:
                prepared.append(item)
        if not prepared:
            return []

        # The optional collector uses SQLite's native writer snapshot directly
        # with busy_timeout=0. Protection lookup + insert remain in the SAME
        # BEGIN IMMEDIATE transaction: another window writer cannot interleave.
        # The default path retains its existing Store serialization.
        admission=self.store.lock if wait_for_store else nullcontext()
        with admission, self.store.conn() as c, c.storage_batch():
            # Read protection and insert observations in one writer snapshot.
            # Preserve the connection's normal WAL/checkpoint admission before
            # explicitly reserving the writer, including direct record() calls.
            if not c.in_transaction:
                admission = getattr(c, 'storage_write_admission', None)
                if admission is not None:
                    admission()
                c.execute('BEGIN IMMEDIATE')
            # Empty native links imply exactly zero protection for every sample.
            # Read only AFTER BEGIN IMMEDIATE; no native write intervenes before
            # insertion. Never cache this result across batches/transactions.
            if c.execute('SELECT 1 FROM feature_window_entities LIMIT 1').fetchone() is None:
                protection = dict.fromkeys(range(len(prepared)), 0.)
            else:
                protection = {}
                for start in range(0, len(prepared), 256):
                    chunk = prepared[start:start+256]
                    values = ','.join('(?,?,?)' for _ in chunk)
                    params = [value for offset,row in enumerate(chunk) for value in
                              (start+offset, str(row['entity_id']), float(row['event_time']))]
                    # Most fresh samples share the newest protecting window. When
                    # the maximum expiry also covers an entity's complete sample
                    # range, it is the exact answer for every sample in that range.
                    # Partial/disjoint coverage retains the exact per-sample query.
                    # Return one SQLite row for the whole bounded group. Iterating
                    # one native result row per sample repeatedly yields the GIL
                    # while Store is held; busy inference can turn a short query
                    # into seconds of writer lock residency. CASE/MAX preserves
                    # the native REAL values without a text/JSON round trip.
                    columns = ','.join(f'MAX(CASE WHEN seq={start+offset} THEN expiry END)'
                                       for offset in range(len(chunk)))
                    query = f'''SELECT * FROM (
                        WITH samples(seq,entity,stamp) AS (VALUES {values}),
                        ranges AS (SELECT entity,MIN(stamp) lo,MAX(stamp) hi FROM samples GROUP BY entity),
                        coverage AS (
                            SELECT r.entity,COALESCE(MAX(w.protected_until),0) maximum,
                                COALESCE(MAX(CASE WHEN w.start_time<=r.lo AND w.end_time>=r.hi
                                    THEN w.protected_until END),0) common
                            FROM ranges r LEFT JOIN feature_window_entities e ON e.entity_id=r.entity
                            LEFT JOIN feature_windows w ON w.window_id=e.window_id
                                AND w.start_time<=r.hi AND w.end_time>=r.lo
                            GROUP BY r.entity
                        )
                        , protection AS (SELECT s.seq,CASE WHEN c.maximum=c.common THEN c.common ELSE (
                            SELECT MAX(w.protected_until) FROM feature_window_entities e
                            JOIN feature_windows w ON w.window_id=e.window_id
                            WHERE e.entity_id=s.entity AND w.start_time<=s.stamp AND w.end_time>=s.stamp
                        ) END AS expiry FROM samples s JOIN coverage c ON c.entity=s.entity)
                        SELECT {columns} FROM protection)'''
                    read = getattr(c, 'storage_readonly_one', None)
                    row = read(query, params) if callable(read) else c.execute(query, params).fetchone()
                    protection.update((start+offset, float(value or 0.)) for offset,value in enumerate(row))
            _insert_journal_rows(c,
                    """INSERT INTO feature_observation_events
                       (event_key,contract_version,entity_id,event_time,received_time,state,
                        attributes_json,last_changed,last_updated,source,quality,protected_until)""",
                    ((
                        row["event_key"], CONTRACT_VERSION, row["entity_id"],
                        row["event_time"], row["received_time"], row["state"],
                        row["attributes_json"], row.get("last_changed"), row.get("last_updated"),
                        row["source"], row["quality"], protection[index],
                    ) for index,row in enumerate(prepared)), 12,
                    ''' ON CONFLICT(event_key) DO UPDATE SET
                         received_time=MIN(feature_observation_events.received_time,excluded.received_time),
                         protected_until=MAX(feature_observation_events.protected_until,excluded.protected_until),
                         quality=MAX(feature_observation_events.quality,excluded.quality)
                       WHERE excluded.received_time<feature_observation_events.received_time
                          OR excluded.protected_until>feature_observation_events.protected_until
                          OR excluded.quality>feature_observation_events.quality''')
            with self._write_count_lock:
                previous_writes = self._writes
                self._writes += len(prepared)
                if self._writes // 128 > previous_writes // 128:
                    self._prune_pending = True
                    self._prune_entity = prepared[-1]['entity_id']

        self.flush_pending_prune(wait_for_store=wait_for_store)
        return [row["event_key"] for row in prepared]

    def flush_pending_prune(self, *, wait_for_store=True):
        """Keep native pruning pending when optional collection cannot admit it.

        No alternate cutoff/ledger is introduced. A normal writer/idle collector
        or explicit drain retries the SAME pruning operation; storage budgets
        continue to bound disk usage while foreground owns Store.
        """
        with self._write_count_lock:
            if not self._prune_pending:return False
            marker,entity=self._writes,self._prune_entity
        if not self.store.lock.acquire(blocking=wait_for_store):return False
        try:
            self.prune(entity_id=entity)
            with self._write_count_lock:
                if self._writes==marker:self._prune_pending=False
            return True
        finally:
            self.store.lock.release()

    def record(self, entity_id, state, *, event_time, received_time, source,
               event_key=None, quality=1.0):
        prepared = self._prepare_record(
            entity_id, state, event_time=event_time, received_time=received_time,
            source=source, event_key=event_key, quality=quality,
        )
        if prepared is None:
            return None
        keys = self.record_batch([prepared])
        return keys[0] if keys else None

    def open_windows_batch(self, rows):
        """Persist evidence-window requests in one bounded writer transaction."""
        prepared = []
        for raw in rows or ():
            entities = sorted(set(str(e) for e in (raw.get("entities") or ()) if e))
            if not entities:
                continue
            anchor = float(raw.get("anchor_time"))
            created = float(self.clock())
            before = float(raw.get("before", WINDOW_BEFORE_SECONDS))
            after = float(raw.get("after", WINDOW_AFTER_SECONDS))
            prepared.append({
                "window_id": str(raw.get("window_id")),
                "agent_id": str(raw.get("agent_id")),
                "entities": entities,
                "anchor": anchor,
                "start": anchor - before,
                "end": anchor + after,
                "kind": str(raw.get("kind") or "decision"),
                "created": created,
                "protected_until": created + self.window_retention_days * 86400.0,
            })
        if not prepared:
            return 0
        with self.store.lock, self.store.conn() as c, c.storage_batch():
            protections = {}
            window_values = []
            for row in prepared:
                window_values.append(
                    (row["window_id"], CONTRACT_VERSION, row["agent_id"], row["anchor"],
                     row["start"], row["end"], row["kind"], row["created"],
                     row["protected_until"]))
                interval = (row['start'], row['end'], row['protected_until'])
                for eid in row['entities']:
                    protections.setdefault(eid, []).append(interval)
            _insert_journal_rows(c, '''INSERT OR IGNORE INTO feature_windows
                (window_id,contract_version,agent_id,anchor_time,start_time,end_time,kind,created_time,protected_until)''',
                window_values, 9)
            _insert_journal_rows(c, 'INSERT OR IGNORE INTO feature_window_entities(window_id,entity_id)',
                ((row['window_id'], eid) for row in prepared for eid in row['entities']), 2)
            # Apply the same pointwise maximum once per entity-set and bounded
            # interval group. Repeated decisions commonly protect overlapping
            # windows; updating every matching event once per window multiplies
            # SQLite work while holding Store. Use prepared intervals even when
            # INSERT OR IGNORE retained an older window with the same ID.
            # Agents on different devices can watch the same sensors. Group by
            # each entity's complete interval set, rather than each agent's
            # entity set, so shared evidence is protected once at the pointwise
            # maximum. Independent windows/owner links remain separate.
            grouped_protections = {}
            for eid, intervals in protections.items():
                grouped_protections.setdefault(tuple(intervals), []).append(eid)
            for intervals, entities in grouped_protections.items():
                segments = (_maximum_protection_segments(intervals)
                            if sqlite3.sqlite_version_info >= (3, 33, 0) else None)
                ranges = intervals if segments is None else segments
                # At most 900 bind parameters, also on older SQLite builds.
                entity_chunk_size = 128
                for entity_start in range(0, len(entities), entity_chunk_size):
                    entity_chunk = entities[entity_start:entity_start+entity_chunk_size]
                    for interval_start in range(0, len(ranges), 256):
                        chunk = ranges[interval_start:interval_start+256]
                        values = ','.join('(?,?,?)' for _ in chunk)
                        marks = ','.join('?' for _ in entity_chunk)
                        params = [part for interval in chunk for part in interval]
                        params.extend(entity_chunk)
                        if segments is not None:
                            c.execute(f'''WITH protection(start,end,expiry) AS (VALUES {values})
                                UPDATE feature_observation_events AS event
                                SET protected_until=MAX(event.protected_until,p.expiry)
                                FROM protection AS p
                                WHERE event.entity_id IN ({marks})
                                  AND event.event_time>=p.start AND event.event_time<p.end
                                  AND event.protected_until<p.expiry''', params)
                            continue
                        params.extend((min(v[0] for v in chunk), max(v[1] for v in chunk)))
                        c.execute(f'''WITH protection(start,end,expiry) AS (VALUES {values})
                            UPDATE feature_observation_events AS event
                            SET protected_until=MAX(protected_until,
                                (SELECT MAX(expiry) FROM protection
                                 WHERE start<=event.event_time AND end>=event.event_time))
                            WHERE entity_id IN ({marks}) AND event_time>=? AND event_time<=?
                              AND EXISTS(SELECT 1 FROM protection
                                  WHERE start<=event.event_time AND end>=event.event_time
                                    AND expiry>event.protected_until)''', params)
            self._prune_window_owners(c, sorted(set(row['agent_id'] for row in prepared)))
        return len(prepared)

    def _prune_window_owners(self, connection, owners):
        if getattr(self, '_window_prune_json', True):
            try:
                for start in range(0,len(owners),64):
                    group = owners[start:start+64]
                    # IDs are strings: native JSON preserves them exactly.
                    # Each scalar returns at most 256 stale IDs, never an
                    # unbounded legacy backlog or per-row GIL handoffs.
                    query = 'SELECT '+','.join('''(SELECT json_group_array(window_id) FROM
                        (SELECT window_id FROM feature_windows WHERE agent_id=?
                         ORDER BY anchor_time DESC LIMIT 256 OFFSET ?))''' for _ in group)
                    parameters = [value for owner in group for value in (owner,self.max_windows_per_agent)]
                    while True:
                        read = getattr(connection, 'storage_readonly_one', None)
                        row = read(query,parameters) if callable(read) else connection.execute(query,parameters).fetchone()
                        ids = [value for raw in row for value in json.loads(raw or '[]')]
                        if not ids:
                            break
                        for offset in range(0,len(ids),512):
                            selected = ids[offset:offset+512]
                            marks = ','.join('?' for _ in selected)
                            connection.execute(f'DELETE FROM feature_window_entities WHERE window_id IN ({marks})',selected)
                            connection.execute(f'DELETE FROM feature_windows WHERE window_id IN ({marks})',selected)
                return
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                if 'no such function: json_group_array' in message:
                    self._window_prune_json = False
                elif 'json cannot hold blob values' not in message:
                    raise
        for agent_id in owners:
            stale = connection.execute(
                """SELECT window_id FROM feature_windows WHERE agent_id=?
                   ORDER BY anchor_time DESC LIMIT -1 OFFSET ?""",
                (agent_id, self.max_windows_per_agent),
            ).fetchall()
            if stale:
                ids = [r[0] for r in stale]
                marks = ",".join("?" for _ in ids)
                connection.execute(f"DELETE FROM feature_window_entities WHERE window_id IN ({marks})", ids)
                connection.execute(f"DELETE FROM feature_windows WHERE window_id IN ({marks})", ids)

    def open_window(self, window_id, agent_id, entities, anchor_time, kind,
                    before=WINDOW_BEFORE_SECONDS, after=WINDOW_AFTER_SECONDS):
        row = {
            "window_id": str(window_id), "agent_id": str(agent_id),
            "entities": list(entities or ()), "anchor_time": float(anchor_time),
            "kind": str(kind), "before": float(before), "after": float(after),
        }
        return str(window_id) if self.open_windows_batch([row]) else None

    @staticmethod
    def normalized_row(row):
        attrs = json.loads(row.get("attributes_json") or "{}")
        attrs.update({"__hm_received_time": float(row["received_time"]),
                      "__hm_event_time": float(row["event_time"]),
                      "__hm_feature_source": str(row.get("source") or "feature_event"),
                      "__hm_quality": float(row.get("quality") or 0.0),
                      "__hm_last_changed": row.get("last_changed"),
                      "__hm_last_updated": row.get("last_updated")})
        return {"id": "feature:" + str(row["event_key"]), "entity_id": row["entity_id"],
                "ts": float(row["event_time"]), "state": row.get("state"),
                "attributes_json": json.dumps(attrs, separators=(",", ":"), ensure_ascii=False),
                "context_user_id": None, "source": "feature_observation_v12",
                "_feature_received_time": float(row["received_time"])}

    def prune(self, entity_id=None):
        from training_snapshot import feature_retention_filter, retention_protected
        now = float(self.clock())
        cutoff = now - self.retention_hours * 3600.0
        with self.store.lock, self.store.conn() as c:
            c.execute("DELETE FROM feature_window_entities WHERE window_id IN "
                      "(SELECT window_id FROM feature_windows WHERE protected_until<?)", (now,))
            c.execute("DELETE FROM feature_windows WHERE protected_until<?", (now,))
            observations_before=c.total_changes
            # Share the supervisor's protection with the archive retention path.
            # The hard global cap below still applies during training.
            if not retention_protected(self.store, 'feature_observation_events'):
                while True:
                    deleted=c.execute('''DELETE FROM feature_observation_events WHERE event_key IN
                        (SELECT event_key FROM feature_observation_events
                         WHERE received_time<? AND protected_until<? LIMIT 512)''',(cutoff,now)).rowcount
                    if deleted<512:break
                if entity_id:
                    while True:
                        extra = c.execute("""SELECT event_key FROM feature_observation_events
                            WHERE entity_id=? AND protected_until<? ORDER BY received_time DESC LIMIT 512 OFFSET ?""",
                            (str(entity_id), now, self.max_events_per_entity)).fetchall()
                        if not extra:break
                        c.executemany("DELETE FROM feature_observation_events WHERE event_key=?", [(r[0],) for r in extra])
            tracked=c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='universal_retention_meta'").fetchone()
            if tracked:
                row=c.execute('SELECT live_count FROM universal_retention_meta WHERE id=1').fetchone()
                if row is None:raise ValueError('retention count metadata missing')
                total=int(row[0])
            else:
                total = int(c.execute("SELECT COUNT(*) FROM feature_observation_events").fetchone()[0] or 0)
            guard, owners = ('', ())
            if total > self.global_event_limit:
                guard, owners = feature_retention_filter(c, self.store)
            while total > self.global_event_limit:
                excess = min(512, total-self.global_event_limit)
                # Within each pass, prefer rows outside live evidence windows.
                # rowid preserves insertion-order ties of the previous table scan.
                doomed = []
                for comparison in ('<=', '>'):
                    remaining = excess - len(doomed)
                    if not remaining:
                        break
                    doomed.extend(c.execute(f"""SELECT event_key FROM feature_observation_events
                        INDEXED BY idx_feature_obs_prune_cover WHERE protected_until{comparison}?{guard}
                        ORDER BY received_time ASC,rowid ASC LIMIT ?""", (now, *owners, remaining)))
                c.executemany("DELETE FROM feature_observation_events WHERE event_key=?", [(r[0],) for r in doomed])
                total -= len(doomed)
                if guard and len(doomed) < excess:
                    # No other rows remain to evict; enforce the cap and let
                    # the durable mutation guard invalidate the affected job.
                    guard, owners = '', ()
                elif not doomed:
                    break
            retention_changed=getattr(self.store,'_universal_training_retention_changed',None)
            if retention_changed is not None and c.total_changes>observations_before:
                retention_changed(c)
        return True

    def stats(self):
        with self.store.conn() as c:
            events = int(c.execute("SELECT COUNT(*) FROM feature_observation_events").fetchone()[0] or 0)
            windows = int(c.execute("SELECT COUNT(*) FROM feature_windows").fetchone()[0] or 0)
        return {"contract_version": CONTRACT_VERSION, "events": events, "windows": windows,
                "retention_hours": self.retention_hours,
                "max_events_per_entity": self.max_events_per_entity,
                "window_retention_days": self.window_retention_days,
                "max_windows_per_agent": self.max_windows_per_agent,
                "global_event_limit": self.global_event_limit}



class _TransitionEdgeCursor:
    """Causal visibility cursor with binary-searched transition edges."""

    def __init__(self, records, row_cap=512):
        self.records = list(records or ())
        self.row_cap = max(2, int(row_cap))
        self.position = 0
        self.cutoff = None
        self.selected = {}
        self.active_rows = []
        self.times = []
        self.positive_edges = []
        self.positive_times = []
        self.negative_edges = []
        self.negative_times = []
        self.rows_applied = 0
        self.rewinds = 0
        self.recomputes = 0

    @staticmethod
    def _merge_key(record):
        return (round(float(record[1]), 9), str(record[4]))

    @staticmethod
    def _priority(record):
        return (float(record[2]), str(record[3]))

    @staticmethod
    def _row_order(record):
        return (float(record[1]), float(record[2]), str(record[3]))

    def _reset(self):
        self.position = 0
        self.selected = {}
        self.active_rows = []
        self.times = []
        self.positive_edges = []
        self.positive_times = []
        self.negative_edges = []
        self.negative_times = []
        self.cutoff = None

    def advance(self, cutoff):
        cutoff = float(cutoff)
        if self.cutoff is not None and cutoff < float(self.cutoff) - 1e-9:
            self.rewinds += 1
            self._reset()

        changed = False
        while self.position < len(self.records):
            record = self.records[self.position]
            if float(record[0]) > cutoff + 1e-9:
                break
            key = self._merge_key(record)
            previous = self.selected.get(key)
            if previous is None or self._priority(record) > self._priority(previous):
                self.selected[key] = record
                changed = True
            self.position += 1
            self.rows_applied += 1

        if changed or self.cutoff is None:
            self._recompute()
        self.cutoff = cutoff

    def _recompute(self):
        rows = sorted(self.selected.values(), key=self._row_order)
        self.active_rows = rows[-self.row_cap:]
        self.times = [float(record[1]) for record in self.active_rows]
        positive = []
        negative = []
        previous = None
        for row_index, record in enumerate(self.active_rows):
            current_valid = bool(record[5])
            current_kind = str(record[6])
            current_value = float(record[7])
            if previous is not None:
                previous_valid = bool(previous[5])
                previous_kind = str(previous[6])
                previous_value = float(previous[7])
                if (
                    current_valid and previous_valid
                    and current_kind != "category"
                    and previous_kind != "category"
                ):
                    if current_value > .25 and previous_value <= .25:
                        positive.append((float(record[1]), row_index))
                    elif current_value < -.25 and previous_value >= -.25:
                        negative.append((float(record[1]), row_index))
            if current_valid:
                previous = record

        self.positive_edges = positive
        self.positive_times = [item[0] for item in positive]
        self.negative_edges = negative
        self.negative_times = [item[0] for item in negative]
        self.recomputes += 1

    def _suppressed_first_valid_row(self, lo):
        """Preserve the historical invalid-row boundary rule exactly."""
        if not self.active_rows:
            return None
        boundary = bisect_right(self.times, float(lo)) - 1
        if boundary < 0 or bool(self.active_rows[boundary][5]):
            return None
        start = bisect_right(self.times, float(lo))
        for row_index in range(start, len(self.active_rows)):
            if bool(self.active_rows[row_index][5]):
                return row_index
        return None

    def latest(self, lo, hi, positive):
        self.advance(hi)
        edges = self.positive_edges if positive else self.negative_edges
        times = self.positive_times if positive else self.negative_times
        if not edges:
            return None
        suppressed = self._suppressed_first_valid_row(lo)
        index = bisect_right(times, float(hi)) - 1
        while index >= 0 and float(edges[index][0]) > float(lo):
            if suppressed is None or int(edges[index][1]) != int(suppressed):
                return float(edges[index][0])
            index -= 1
        return None

    def first(self, lo, hi, positive):
        self.advance(hi)
        edges = self.positive_edges if positive else self.negative_edges
        times = self.positive_times if positive else self.negative_times
        if not edges:
            return None
        suppressed = self._suppressed_first_valid_row(lo)
        index = bisect_right(times, float(lo))
        while index < len(edges) and float(edges[index][0]) <= float(hi) + 1e-9:
            if suppressed is None or int(edges[index][1]) != int(suppressed):
                return float(edges[index][0])
            index += 1
        return None


class ObservationTransitionEdgeIndex:
    """Immutable preindexed source rows for fast-anchor/dwell transition queries."""

    CONTRACT = "observation_transition_edge_index_v1"
    ROW_CAP = 512
    DEFAULT_MAX_ROWS_PER_ENTITY = 65536

    def __init__(self, cover_start, cover_end, requested_entities):
        self.cover_start = float(cover_start)
        self.cover_end = float(cover_end)
        self.requested_entities = tuple(sorted(set(str(x) for x in requested_entities or () if x)))
        self.records = {}
        self.fallback_entities = []
        self.sql_queries = 0
        self.rows_loaded = 0
        self.shared_feature_entities = 0
        self.source_rows = 0
        self.estimated_bytes = 0
        self.build_seconds = 0.0

    @staticmethod
    def _row_visible_at(row):
        event_ts = float(row.get("ts") or 0.0)
        received = row.get("_feature_received_time")
        if received is None:
            received = row.get("received_ts")
        if received is None:
            received = event_ts
        return max(event_ts, float(received))

    @staticmethod
    def _record(row):
        event_ts = float(row.get("ts") or 0.0)
        feature_received = row.get("_feature_received_time")
        received_rank = float(feature_received or 0.0)
        observation = observation_value(context_module.archived_state(row))
        return (
            ObservationTransitionEdgeIndex._row_visible_at(row),
            event_ts,
            received_rank,
            str(row.get("id") or ""),
            str(row.get("state")),
            bool(observation.get("valid")),
            str(observation.get("kind") or "missing"),
            float(observation.get("value") or 0.0),
        )

    @staticmethod
    def _record_sort(record):
        return (
            float(record[0]),
            float(record[1]),
            float(record[2]),
            str(record[3]),
        )

    @staticmethod
    def _dedupe_rows(rows):
        unique = {}
        for row in rows or ():
            unique[str(row.get("id"))] = row
        return list(unique.values())

    @classmethod
    def _base_rows(
        cls, connection, entity_id, start, end, ram_replay_index, maximum,
        *, shared_reader=None, boundary=None,
    ):
        if (
            ram_replay_index is not None
            and ram_replay_index.covers(start, end)
            and callable(getattr(ram_replay_index, "entity_rows", None))
        ):
            rows = ram_replay_index.entity_rows(
                entity_id, max_rows=max(1, int(maximum))
            )
            if rows is not None:
                return list(rows), 0

        if shared_reader is not None:
            from sqlite_background import is_sqlite_corruption
            from storage import ARCHIVE_REPLAY_PAGE_BYTES
            from training_snapshot import shared_history_before, shared_history_delta_page, shared_history_page

            try:
                floor = boundary["history_window"]["start_ts"]
                if start < floor:
                    with shared_history_page(shared_reader, boundary, entity_id, floor, floor,
                                             causal_seed=True, limit=1) as cursor:
                        seed = cursor.fetchone()
                    seed = dict(seed) if seed is not None else None
                    rows = [seed] if seed is not None and cls._row_visible_at(seed) <= start else []
                else:
                    rows = shared_history_before(shared_reader, boundary, entity_id, start, cls.ROW_CAP)
                queries = 1
                after = None
                while start < end and len(rows) <= maximum:
                    limit = min(512, maximum + 1 - len(rows))
                    with shared_history_delta_page(shared_reader, boundary, entity_id, start, end,
                                                   after=after, limit=limit) as cursor:
                        page = bounded_archive_rows(cursor, ARCHIVE_REPLAY_PAGE_BYTES)
                    queries += 1
                    if not page:
                        break
                    rows.extend(page)
                    after = (page[-1]["ts"], page[-1]["id"])
                    TRAINING_BUDGET.checkpoint("transition_edge_shared_history_page")
                return rows, queries
            except sqlite3.DatabaseError as exc:
                if not is_sqlite_corruption(exc):
                    raise

        result = []
        queries = 0
        seed_sql = (
            "SELECT * FROM ("
            "SELECT id,entity_id,ts,received_ts,state,attributes_json,context_user_id,source "
            "FROM entity_history WHERE entity_id=? AND ts<=? "
            "AND COALESCE(received_ts,ts)<=? "
            "ORDER BY ts DESC,id DESC LIMIT ?)"
        )
        result.extend(dict(row) for row in connection.execute(
            seed_sql, (entity_id, float(start), float(start), cls.ROW_CAP)
        ).fetchall())
        queries += 1
        event_sql = (
            "SELECT id,entity_id,ts,received_ts,state,attributes_json,context_user_id,source "
            "FROM entity_history WHERE entity_id=? AND ts>? AND ts<=? "
            "AND COALESCE(received_ts,ts)<=? ORDER BY ts,id LIMIT ?"
        )
        result.extend(dict(row) for row in connection.execute(
            event_sql,
            (
                entity_id, float(start), float(end), float(end),
                max(1, int(maximum)) + 1,
            ),
        ).fetchall())
        queries += 1
        if len(result) > max(1, int(maximum)):
            return result, queries
        late_sql = (
            "SELECT id,entity_id,ts,received_ts,state,attributes_json,context_user_id,source "
            "FROM entity_history WHERE entity_id=? AND received_ts>? AND received_ts<=? "
            "AND ts<=? ORDER BY ts,id LIMIT ?"
        )
        result.extend(dict(row) for row in connection.execute(
            late_sql,
            (
                entity_id, float(start), float(end), float(start),
                max(1, int(maximum)) + 1,
            ),
        ).fetchall())
        queries += 1
        return cls._dedupe_rows(result), queries

    @classmethod
    def _feature_rows(cls, connection, entity_id, start, end, maximum):
        result = []
        queries = 0
        try:
            seed_sql = (
                "SELECT * FROM ("
                "SELECT event_key,entity_id,event_time,received_time,state,attributes_json,"
                "last_changed,last_updated,source,quality "
                "FROM feature_observation_events "
                "WHERE entity_id=? AND event_time<=? AND received_time<=? "
                "ORDER BY event_time DESC,received_time DESC,event_key DESC LIMIT ?)"
            )
            raw = connection.execute(
                seed_sql, (entity_id, float(start), float(start), cls.ROW_CAP)
            ).fetchall()
            result.extend(FeatureJournal.normalized_row(dict(row)) for row in raw)
            queries += 1

            event_sql = (
                "SELECT event_key,entity_id,event_time,received_time,state,attributes_json,"
                "last_changed,last_updated,source,quality "
                "FROM feature_observation_events "
                "WHERE entity_id=? AND event_time>? AND event_time<=? "
                "AND received_time<=? ORDER BY event_time,received_time,event_key LIMIT ?"
            )
            raw = connection.execute(
                event_sql,
                (
                    entity_id, float(start), float(end), float(end),
                    max(1, int(maximum)) + 1,
                ),
            ).fetchall()
            result.extend(FeatureJournal.normalized_row(dict(row)) for row in raw)
            queries += 1
            if len(result) > max(1, int(maximum)):
                return result, queries

            late_sql = (
                "SELECT event_key,entity_id,event_time,received_time,state,attributes_json,"
                "last_changed,last_updated,source,quality "
                "FROM feature_observation_events "
                "WHERE entity_id=? AND received_time>? AND received_time<=? "
                "AND event_time<=? ORDER BY event_time,received_time,event_key LIMIT ?"
            )
            raw = connection.execute(
                late_sql,
                (
                    entity_id, float(start), float(end), float(start),
                    max(1, int(maximum)) + 1,
                ),
            ).fetchall()
            result.extend(FeatureJournal.normalized_row(dict(row)) for row in raw)
            queries += 1
        except sqlite3.OperationalError:
            return [], queries
        return cls._dedupe_rows(result), queries

    @classmethod
    def _shared_feature_rows(cls, connection, boundary, entity_id, start, end, maximum):
        from storage import ARCHIVE_REPLAY_PAGE_BYTES
        from training_snapshot import shared_feature_index_page

        rows = []
        queries = 0
        for seed, stop in ((True, cls.ROW_CAP), (False, maximum + 1)):
            after = None
            while len(rows) < stop:
                limit = min(512, stop - len(rows))
                with shared_feature_index_page(connection, boundary, entity_id, start, end,
                                               seed=seed, after=after, limit=limit) as cursor:
                    page = bounded_archive_rows(cursor, ARCHIVE_REPLAY_PAGE_BYTES)
                queries += 1
                if not page:
                    break
                tail = page[-1]
                after = (tail["event_time"], tail["received_time"], tail["event_key"])
                rows.extend(FeatureJournal.normalized_row(row) for row in page)
                TRAINING_BUDGET.checkpoint("transition_edge_shared_feature_page")
        return rows, queries

    @classmethod
    def build(cls, store, entity_ids, cover_start, cover_end, *,
              ram_replay_index=None, connection=None, max_rows_per_entity=None,
              shared_archive=None):
        index = cls(cover_start, cover_end, entity_ids)
        started = time.perf_counter()
        maximum = max(
            cls.ROW_CAP,
            int(
                max_rows_per_entity
                or OPTIONS.get(
                    "training_worker_effective_transition_edge_max_rows_per_entity",
                    OPTIONS.get("training_transition_edge_max_rows_per_entity", cls.DEFAULT_MAX_ROWS_PER_ENTITY),
                )
                or cls.DEFAULT_MAX_ROWS_PER_ENTITY
            ),
        )
        index.max_rows_per_entity = maximum
        owns_connection = connection is None
        conn = connection
        if conn is None:
            reader = getattr(store, "open_archive_reader", None)
            conn = reader() if reader is not None else open_archive_reader(store.path)
        from sqlite_background import is_sqlite_corruption
        shared_reader = boundary = None
        archive_scope = ()
        try:
            if shared_archive:
                path, boundary, archive_scope = shared_archive
                if index.cover_end <= boundary["end_ts"]:
                    try:
                        shared_reader = open_archive_reader(path)
                    except sqlite3.DatabaseError as exc:
                        if not is_sqlite_corruption(exc):
                            raise
            for entity_id in index.requested_entities:
                source = shared_reader if entity_id in archive_scope else None
                shared_base = source if (boundary or {}).get("history_window") else None
                base_rows, base_queries = cls._base_rows(
                    conn, entity_id, index.cover_start, index.cover_end,
                    ram_replay_index, maximum,
                    shared_reader=shared_base, boundary=boundary,
                )
                if len(base_rows) > maximum:
                    index.sql_queries += int(base_queries)
                    index.rows_loaded += len(base_rows)
                    index.fallback_entities.append(entity_id)
                    continue
                feature = None
                if source is not None and boundary.get("feature_window"):
                    try:
                        feature = cls._shared_feature_rows(
                            source, boundary, entity_id, index.cover_start, index.cover_end, maximum
                        )
                    except sqlite3.DatabaseError as exc:
                        if not is_sqlite_corruption(exc):
                            raise
                    else:
                        index.shared_feature_entities += 1
                if feature is None:
                    feature = cls._feature_rows(conn, entity_id, index.cover_start, index.cover_end, maximum)
                feature_rows, feature_queries = feature
                index.sql_queries += int(base_queries + feature_queries)
                index.rows_loaded += len(base_rows) + len(feature_rows)
                source = cls._dedupe_rows([*base_rows, *feature_rows])
                records = [cls._record(row) for row in source]
                records = [
                    record for record in records
                    if float(record[0]) <= index.cover_end + 1e-9
                    and float(record[1]) <= index.cover_end + 1e-9
                ]
                if len(records) > maximum:
                    index.fallback_entities.append(entity_id)
                    continue
                records.sort(key=cls._record_sort)
                index.records[entity_id] = tuple(records)
                index.source_rows += len(records)
                index.estimated_bytes += int(len(records) * 160)
                TRAINING_BUDGET.checkpoint("transition_edge_index_entity")
        finally:
            if shared_reader is not None:
                shared_reader.close()
            if owns_connection:
                conn.close()
        index.build_seconds = round(time.perf_counter() - started, 6)
        return index

    def covers(self, lo, hi):
        return (
            float(lo) >= self.cover_start - 1e-9
            and float(hi) <= self.cover_end + 1e-9
        )

    def for_chunk(self, store, lo, hi, *, connection=None, shared_archive=None):
        """Index dense overflow sources for this chunk, retaining sparse tuples.

        A full 14-day dense source can exceed the per-entity cap even though a
        replay chunk fits easily. Avoid making every transition query fall back
        to SQLite for the remainder of the training pass. The same row cap and
        causal source readers still apply; an overflowing chunk keeps its fallback.
        """
        if not self.fallback_entities or not self.covers(lo, hi):
            return self
        local = type(self).build(store, self.fallback_entities, lo, hi,
                                 connection=connection,
                                 shared_archive=shared_archive,
                                 max_rows_per_entity=self.max_rows_per_entity)
        local.requested_entities = self.requested_entities
        local.records = {**self.records, **local.records}
        local.source_rows = sum(map(len, local.records.values()))
        local.estimated_bytes = local.source_rows * 160
        local.chunk_overlay = True
        local.full_window_fallback_entities = len(self.fallback_entities)
        return local

    def new_cursor(self, entity_id):
        records = self.records.get(str(entity_id))
        if records is None:
            return None
        return _TransitionEdgeCursor(records, row_cap=self.ROW_CAP)

    def status(self):
        return {
            "contract": self.CONTRACT,
            "shared_feature_entities": self.shared_feature_entities,
            "cover_start": self.cover_start,
            "cover_end": self.cover_end,
            "requested_entities": len(self.requested_entities),
            "indexed_entities": len(self.records),
            "fallback_entities": len(self.fallback_entities),
            "source_rows": int(self.source_rows),
            "rows_loaded": int(self.rows_loaded),
            "sql_queries": int(self.sql_queries),
            "estimated_bytes": int(self.estimated_bytes),
            "build_seconds": float(self.build_seconds),
            "chunk_overlay": bool(getattr(self, "chunk_overlay", False)),
            "full_window_fallback_entities": int(getattr(self, "full_window_fallback_entities", 0)),
        }


class ObservationSQLiteTemporalTracker(replay_module.SQLiteTemporalTracker):
    """Incremental replay view merging long-term archive with the bounded fast journal.

    A fast observation becomes visible only when both its event_time and received_time are
    <= the replay query time. Forward advancement therefore consumes rows that became
    newly eligible by either time axis; late packets are merged back into the bounded
    per-entity history without rewinding the whole tracker.

    The fast journal is additive. A process-isolated training fixture or an upgraded
    database may temporarily expose only the long-term archive; in that case replay keeps
    exact archive semantics instead of failing on a missing optional journal table.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._shared_feature_unreadable = set()
        self._metrics["shared_feature_lookups"] = 0
        try:
            row = self.conn.execute(
                "SELECT type FROM sqlite_master "
                "WHERE type IN ('table','view') AND name='feature_observation_events' LIMIT 1"
            ).fetchone()
            self._feature_journal_available = bool(row)
            self._feature_journal_view = bool(row and row[0]=='view')
        except sqlite3.Error:
            self._feature_journal_available = False

    def _fetch_rows(self, sql, params):
        if getattr(self, '_feature_journal_view', False):
            sql = sql.replace('feature_observation_events INDEXED BY idx_feature_obs_entity_received_time',
                              'feature_observation_events')
        return super()._fetch_rows(sql, params)

    @staticmethod
    def _row_order(row):
        # v12 merged archive/fast-journal rows by event time, received time and string id.
        # Keep that stable even though the base archive-only tracker uses numeric DB ids.
        return (
            float(row.get("ts") or 0.0),
            float(row.get("_feature_received_time") or 0.0),
            str(row.get("id") or ""),
        )

    def _shared_feature_rows(self, entity_ids, hi, count, *, lo=None):
        from training_snapshot import FEATURE_EVENTS, archive_entity_snapshot

        def read(connection, boundary, entity):
            floor = boundary["feature_window"]["start_ts"]
            upper = boundary["tables"][FEATURE_EVENTS]["upper"]
            columns = ("event_key,entity_id,event_time,received_time,state,attributes_json,"
                       "last_changed,last_updated,source,quality")
            base = (f"SELECT {columns} FROM feature_observation_events "
                    "WHERE entity_id=? AND rowid<=? AND event_time>=? ")
            order = " ORDER BY event_time DESC,received_time DESC,event_key DESC LIMIT ?"
            causal = "AND event_time<=? AND received_time<=?"
            common = (entity, upper, floor)
            sql = base + causal + order
            params = (*common, hi, hi, count)
            if lo is not None:
                # Bound each disjoint branch before merging, just as on private replay.
                forward = base + causal + " AND event_time>?" + order
                late = base + causal + " AND received_time>?" + order
                sql = f"SELECT * FROM ({forward}) UNION ALL SELECT * FROM ({late})"
                params = (*common, hi, hi, lo, count, *common, lo, hi, lo, count)
            with archive_entity_snapshot(connection, boundary, FEATURE_EVENTS, entity):
                with closing(connection.execute(sql, params)) as cursor:
                    rows = [FeatureJournal.normalized_row(dict(row)) for row in cursor]
            return rows if lo is None else sorted(rows, key=self._row_order)[-count:]

        return self._read_shared_history(
            entity_ids, hi if lo is None else lo, hi, read,
            window_name="feature_window", unreadable=self._shared_feature_unreadable,
            metric="shared_feature_lookups",
        )

    def _feature_bulk_before(self, entity_ids, ts, count):
        if not getattr(self, "_feature_journal_available", False):
            return []
        count = max(1, int(count))
        result, entity_ids = self._shared_feature_rows(entity_ids, float(ts), count)
        for ids in self._chunks(entity_ids):
            parts, params = [], []
            for eid in ids:
                parts.append(
                    "SELECT * FROM ("
                    "SELECT event_key,entity_id,event_time,received_time,state,attributes_json,"
                    "last_changed,last_updated,source,quality "
                    "FROM feature_observation_events "
                    "WHERE entity_id=? AND event_time<=? AND received_time<=? "
                    "ORDER BY event_time DESC,received_time DESC,event_key DESC LIMIT ?)"
                )
                params.extend([eid, float(ts), float(ts), count])
            if not parts:
                continue
            # Each branch is already bounded newest-first. The caller performs the one
            # authoritative causal merge/sort in Python, so an outer SQLite temp sort is
            # pure overhead and can create long CPU bursts on a Raspberry Pi.
            sql = " UNION ALL ".join(parts)
            raw = self._fetch_rows(sql, params)
            TRAINING_BUDGET.checkpoint("temporal_feature_before_query")
            result.extend(FeatureJournal.normalized_row(row) for row in raw)
        result.sort(key=self._row_order)
        return result

    def _feature_interval_rows(self, entity_ids, lo, hi, *, per_entity_limit=None):
        """Rows that became causally visible since the previous replay timestamp.

        Split the two causal eligibility paths so SQLite can use a lower-bound range
        index instead of scanning old history behind an OR predicate:

        * event_time in (lo, hi] with received_time <= hi;
        * late receipt in (lo, hi] for an event_time <= lo.

        The branches are disjoint. Each keeps at most HISTORY_SAMPLES newest rows and
        Python restores the exact previous per-entity top-64 ordering after the UNION.
        """
        if not getattr(self, "_feature_journal_available", False):
            return []
        lo, hi = float(lo), float(hi)
        if hi <= lo:
            return []
        limit = self.HISTORY_SAMPLES if per_entity_limit is None else per_entity_limit
        result, entity_ids = self._shared_feature_rows(entity_ids, hi, limit, lo=lo)
        for ids in self._chunks(entity_ids):
            parts, params = [], []
            for eid in ids:
                # Newly occurring event-time rows. idx_feature_obs_entity_time can seek
                # directly into (lo, hi] instead of walking the entity's old prefix.
                parts.append(
                    "SELECT * FROM ("
                    "SELECT event_key,entity_id,event_time,received_time,state,attributes_json,"
                    "last_changed,last_updated,source,quality "
                    "FROM feature_observation_events "
                    "WHERE entity_id=? AND event_time>? AND event_time<=? "
                    "AND received_time<=? "
                    "ORDER BY event_time DESC,received_time DESC,event_key DESC LIMIT ?)"
                )
                params.extend([eid, lo, hi, hi, limit])

                # Late packets whose event_time was already behind the previous cursor.
                # The extra entity+received_time index makes an empty increment O(range)
                # rather than O(total retained history for that entity).
                parts.append(
                    "SELECT * FROM ("
                    "SELECT event_key,entity_id,event_time,received_time,state,attributes_json,"
                    "last_changed,last_updated,source,quality "
                    "FROM feature_observation_events INDEXED BY idx_feature_obs_entity_received_time "
                    "WHERE entity_id=? AND received_time>? AND received_time<=? "
                    "AND event_time<=? "
                    "ORDER BY event_time DESC,received_time DESC,event_key DESC LIMIT ?)"
                )
                params.extend([eid, lo, hi, lo, limit])
            if not parts:
                continue
            sql = " UNION ALL ".join(parts)
            raw = [
                FeatureJournal.normalized_row(row)
                for row in self._fetch_rows(sql, params)
            ]
            TRAINING_BUDGET.checkpoint("temporal_feature_forward_query")

            # The previous single-OR query applied ORDER BY ... LIMIT 64 independently
            # per entity. Two bounded disjoint branches may yield up to 128 rows, so trim
            # after merging to preserve that exact contract.
            grouped = {}
            for row in raw:
                grouped.setdefault(row["entity_id"], []).append(row)
            for eid in sorted(grouped):
                rows = sorted(grouped[eid], key=self._row_order)
                result.extend(rows[-limit:])
        result.sort(key=self._row_order)
        return result

    def _compact_rows(self, rows, count):
        # Preserve the v12 merge contract: same event-time/state prefers the fast sample
        # with the latest received-time metadata. Different states at the same timestamp
        # remain ordered, and TemporalHistory will expose the final causal row.
        merged = {}
        for row in rows:
            key = (round(float(row["ts"]), 9), str(row.get("state")))
            previous = merged.get(key)
            if previous is None:
                merged[key] = row
                continue
            previous_received = float(previous.get("_feature_received_time") or 0.0)
            current_received = float(row.get("_feature_received_time") or 0.0)
            if current_received > previous_received:
                merged[key] = row
            elif current_received == previous_received and str(row.get("id")) > str(previous.get("id")):
                merged[key] = row
        ordered = sorted(merged.values(), key=self._row_order)
        return ordered[-max(1, int(count)):]

    def _bulk_before(self, entity_ids, ts, count=replay_module.SQLiteTemporalTracker.HISTORY_SAMPLES):
        with archive_read_snapshot(self.conn):
            base = super()._bulk_before(entity_ids, ts, count)
            fast = self._feature_bulk_before(entity_ids, ts, count)
        grouped = {}
        for row in [*base, *fast]:
            grouped.setdefault(row["entity_id"], []).append(row)
        result = []
        for eid in sorted(grouped):
            result.extend(self._compact_rows(grouped[eid], count))
        result.sort(key=self._row_order)
        return result

    def _interval_rows(self, entity_ids, lo, hi):
        with archive_read_snapshot(self.conn):
            base = super()._interval_rows(entity_ids, lo, hi)
            fast = self._feature_interval_rows(entity_ids, lo, hi)
        # Do not truncate here. _set_entity_rows merges this delta with the previous
        # bounded cache and then applies the exact 64-sample cap.
        grouped = {}
        for row in [*base, *fast]:
            grouped.setdefault(row["entity_id"], []).append(row)
        result = []
        for eid in sorted(grouped):
            rows = grouped[eid]
            result.extend(self._compact_rows(rows, max(1, len(rows))))
        result.sort(key=self._row_order)
        return result

    def _home_seed_interval_rows(self, entity_ids, lo, hi):
        with archive_read_snapshot(self.conn):
            base = super()._home_seed_interval_rows(entity_ids, lo, hi)
            fast = self._feature_interval_rows(entity_ids, lo, hi, per_entity_limit=1)
        grouped = {}
        for row in [*base, *fast]:
            grouped.setdefault(row["entity_id"], []).append(row)
        out = []
        for eid in sorted(grouped):
            rows = grouped[eid]
            out.extend(self._compact_rows(rows, 1))
        out.sort(key=self._row_order)
        return out

    @classmethod
    def build_transition_edge_index(
        cls, store, entity_ids, cover_start, cover_end, *,
        ram_replay_index=None, connection=None, max_rows_per_entity=None, shared_archive=None,
    ):
        return ObservationTransitionEdgeIndex.build(
            store, entity_ids, cover_start, cover_end,
            ram_replay_index=ram_replay_index,
            connection=connection,
            max_rows_per_entity=max_rows_per_entity,
            shared_archive=shared_archive,
        )

    def _transition_edge_cursor(self, eid, lo, hi):
        self._metrics["transition_edge_index_lookups"] += 1
        edge_index = getattr(self, "transition_edge_index", None)
        if edge_index is None or not edge_index.covers(lo, hi):
            self._metrics["transition_edge_index_fallbacks"] += 1
            return None
        cursors = getattr(self, "_transition_edge_cursors", None)
        if cursors is None:
            cursors = {}
            self._transition_edge_cursors = cursors
        cursor = cursors.get(str(eid))
        if cursor is None:
            cursor = edge_index.new_cursor(eid)
            if cursor is None:
                self._metrics["transition_edge_index_fallbacks"] += 1
                return None
            cursors[str(eid)] = cursor
        self._metrics["transition_edge_index_hits"] += 1
        return cursor

    def _indexed_transition(self, eid, lo, hi, positive, *, first):
        cursor = self._transition_edge_cursor(eid, lo, hi)
        if cursor is None:
            return None, False
        before_rows = int(cursor.rows_applied)
        before_rewinds = int(cursor.rewinds)
        value = (
            cursor.first(lo, hi, positive)
            if first else cursor.latest(lo, hi, positive)
        )
        self._metrics["transition_edge_rows_applied"] += (
            int(cursor.rows_applied) - before_rows
        )
        self._metrics["transition_edge_cursor_rewinds"] += (
            int(cursor.rewinds) - before_rewinds
        )
        self._metrics["transition_edge_scan_rows_avoided_estimate"] += len(
            cursor.active_rows
        )
        return value, True

    def directional_transition_before(self, eid, at_ts, positive, window):
        lo = float(at_ts) - float(window)
        value, indexed = self._indexed_transition(
            eid, lo, float(at_ts), bool(positive), first=False
        )
        if indexed:
            return value
        return super().directional_transition_before(
            eid, at_ts, positive, window
        )

    def first_directional_transition_after(self, eid, start, end, positive):
        value, indexed = self._indexed_transition(
            eid, float(start), float(end), bool(positive), first=True
        )
        if indexed:
            return value
        return super().first_directional_transition_after(
            eid, start, end, positive
        )

    def _edges(self, eid, lo, hi):
        # Keep the established v12 edge semantics while routing the as-of reconstruction
        # through the new bulk path. The 512-row cap is unchanged.
        rows = self._before(eid, hi, 512)
        previous = None
        for row in rows:
            if float(row["ts"]) <= float(lo):
                previous = row
                continue
            if float(row["ts"]) > float(hi):
                break
            cur_state = context_module.archived_state(row)
            cur = observation_value(cur_state)
            if previous is not None:
                prev = observation_value(context_module.archived_state(previous))
                if cur["valid"] and prev["valid"] and cur["kind"] != "category" and prev["kind"] != "category":
                    if cur["value"] > .25 and prev["value"] <= .25:
                        yield float(row["ts"]), True
                    elif cur["value"] < -.25 and prev["value"] >= -.25:
                        yield float(row["ts"]), False
            if cur["valid"]:
                previous = row
            TRAINING_BUDGET.checkpoint("temporal_edge_scan")

def _watched_fast_entities(engine, store):
    """Resolve high-resolution watched entities from the already-built agent index."""
    with engine.lock:
        agents = list((getattr(engine, "agent_configs", {}) or {}).values())
        models = dict(getattr(engine, "models", {}) or {})
    if not agents:
        # Startup fallback before the first routing-index build. This is not the steady
        # event path; once agent_configs exists, no second all-agent config scan is done.
        agents = store.list_agent_configs()
    entities = set()
    for agent in agents:
        if not agent.get("enabled") or not is_fast_reactive_agent(agent):
            continue
        from additional_signal import entities as additional_entities
        entities.update(additional_entities(agent))
        policy = models.get(agent["id"])
        if policy is not None:
            entities.update(policy.schema.entities)
        else:
            raw = store.get_model(agent["id"]) or {}
            entities.update((raw.get("schema") or {}).get("entities") or [])
    return entities


def _patch_teaching_point_context():
    def point_context(self, engine, agent, timestamp, policy=None):
        policy = policy or self.clone(engine, agent)
        watched = set(policy.schema.entities) | {agent["target_entity"]}
        max_lag = max([0.0, *[float(x) for x in parse_fast_series_lags()],
                       float(OPTIONS.get("temporal_short_seconds", 60)),
                       float(OPTIONS.get("temporal_long_seconds", 300))])
        tracker = ObservationSQLiteTemporalTracker(
            self.store, watched, engine.context,
            float(timestamp) - max(30.0, max_lag * 2.0), float(timestamp))
        try:
            tracker.advance(float(timestamp))
            states = dict(tracker.state_map)
            temporal = tracker.history
        finally:
            tracker.close()
        return states, temporal, policy
    teaching_module.Teaching.point_context = point_context


def _repair_current_contract_state(store, agent):
    """Repair only the 0.14.21 startup false-positive without reviving stale config.

    The old storage bootstrap invalidated every model that wasn't exactly v10/schema11
    before this observation contract was installed. A genuine config change uses
    Store.set_training_state(), which clears benchmark_score/samples; therefore a
    current-contract model with preserved recorded-behaviour benchmark evidence can be
    distinguished from a real needs_retrain state without guessing.
    """
    if str(agent.get("training_state") or "") != "needs_retrain":
        return None
    if agent.get("benchmark_score") is None or int(agent.get("benchmark_samples") or 0) <= 0:
        return None
    if str(agent.get("benchmark_source") or "") != "recorded-behaviour":
        return None

    detail = dict(agent.get("benchmark_detail") or {})
    score = float(agent.get("benchmark_score") or 0.0)
    samples = int(agent.get("benchmark_samples") or 0)
    threshold = float(detail.get("threshold", OPTIONS.get("candidate_benchmark_threshold", 0.78)))
    minimum = int(detail.get("minimum_samples", OPTIONS.get("candidate_benchmark_min_samples", 12)))
    class_coverage = bool(detail.get("class_coverage", False))
    state = "qualified" if samples >= minimum and class_coverage and score > threshold else "paused"

    with store.lock, store.conn() as c:
        c.execute(
            """UPDATE agents SET training_state=?, mode='shadow',
               training_cursor_ts=COALESCE(training_window_end_ts,training_cursor_ts),
               training_progress=CASE WHEN training_window_end_ts IS NOT NULL THEN 1.0 ELSE training_progress END,
               training_updated_at=? WHERE id=?""",
            (state, iso_now(), agent["id"]),
        )
    store.event(
        agent["id"], "info", "current_model_state_repaired",
        "Restored completed current-contract model after legacy startup invalidation",
        {
            "policy_version": POLICY_VERSION,
            "schema_version": SCHEMA_VERSION,
            "training_state": state,
            "mode": "shadow",
            "benchmark_score": score,
            "benchmark_samples": samples,
        },
    )
    return state


def _migrate_models(core):
    store, engine = core.STORE, core.ENGINE
    marker = f"observation_feature_schema:{SCHEMA_VERSION}:policy:{POLICY_VERSION}"
    changed = []
    repaired = []
    for agent in store.list_agent_configs():
        raw = store.get_model(agent["id"]) or {}
        if not raw:
            continue
        schema = raw.get("schema") or {}
        current = int(raw.get("version") or 0) == POLICY_VERSION and int(schema.get("version") or 0) == SCHEMA_VERSION
        if current:
            state = _repair_current_contract_state(store, agent)
            if state is not None:
                repaired.append({"agent_id": agent["id"], "training_state": state})
            continue
        with store.lock, store.conn() as c:
            c.execute("""UPDATE agents SET training_state='needs_retrain',mode='paused',
                       training_progress=0,training_updated_at=? WHERE id=?""",
                      (iso_now(), agent["id"]))
        changed.append(agent["id"])
    if changed or repaired:
        store.touch_agent_index()
    if engine is not None:
        engine.models.clear()
        if repaired:
            engine.wake_event.set()
    store.meta_set("observation_feature_contract", marker)
    if changed:
        store.event(None, "warning", "observation_schema_migration",
                    f"Feature schema v{SCHEMA_VERSION} requires explicit retraining for {len(changed)} agent(s); old model rows preserved",
                    {"agents": changed, "schema_version": SCHEMA_VERSION,
                     "policy_version": POLICY_VERSION,
                     "migration": "versioned_no_vector_reinterpretation"})
    if repaired:
        store.event(None, "info", "observation_schema_repair",
                    f"Restored {len(repaired)} current-contract agent(s) incorrectly invalidated by legacy startup migration",
                    {"agents": repaired, "schema_version": SCHEMA_VERSION,
                     "policy_version": POLICY_VERSION})
    return changed


def install_training_contract():
    """Install the exact live observation/policy contract inside an isolated trainer.

    Historical workers are separate Python processes, so runtime monkey-patches installed
    in the realtime parent do not cross the process boundary. Without this bootstrap a
    worker imports the repository defaults (policy v10/schema v11), can finish training
    successfully, and publishes a model that the parent correctly quarantines as
    NEEDS_RETRAIN on the next restart.

    Return a restore callback as part of the metadata. Production workers exit after the
    job, but direct worker invocations in tests/tools may share a Python interpreter; the
    callback prevents the temporary training contract from leaking into unrelated legacy
    component tests.
    """
    missing = object()
    originals = {
        "policy_schema": getattr(policy_module, "ExplicitFeatureSchema", missing),
        "context_schema": getattr(context_module, "ExplicitFeatureSchema", missing),
        "policy_build_features": getattr(policy_module, "build_explicit_features", missing),
        "teaching_build_features": getattr(teaching_module, "build_explicit_features", missing),
        "policy_feature_names": getattr(policy_module, "FEATURE_NAMES", missing),
        "policy_version": getattr(policy_module.MultiHorizonPolicy, "VERSION", missing),
        "policy_features": getattr(policy_module.MultiHorizonPolicy, "features", missing),
        "teaching_signature": getattr(teaching_module, "signature", missing),
        "replay_tracker": getattr(replay_module, "SQLiteTemporalTracker", missing),
        "history_tracker": getattr(history_module, "SQLiteTemporalTracker", missing),
        "teaching_point_context": getattr(teaching_module.Teaching, "point_context", missing),
    }

    def restore_attr(owner, name, value):
        if value is missing:
            if hasattr(owner, name):
                delattr(owner, name)
        else:
            setattr(owner, name, value)

    def restore():
        restore_attr(policy_module, "ExplicitFeatureSchema", originals["policy_schema"])
        restore_attr(context_module, "ExplicitFeatureSchema", originals["context_schema"])
        restore_attr(policy_module, "build_explicit_features", originals["policy_build_features"])
        restore_attr(teaching_module, "build_explicit_features", originals["teaching_build_features"])
        restore_attr(policy_module, "FEATURE_NAMES", originals["policy_feature_names"])
        restore_attr(policy_module.MultiHorizonPolicy, "VERSION", originals["policy_version"])
        restore_attr(policy_module.MultiHorizonPolicy, "features", originals["policy_features"])
        restore_attr(teaching_module, "signature", originals["teaching_signature"])
        restore_attr(replay_module, "SQLiteTemporalTracker", originals["replay_tracker"])
        restore_attr(history_module, "SQLiteTemporalTracker", originals["history_tracker"])
        restore_attr(teaching_module.Teaching, "point_context", originals["teaching_point_context"])

    policy_module.ExplicitFeatureSchema = FeatureSchemaV12
    context_module.ExplicitFeatureSchema = FeatureSchemaV12
    policy_module.build_explicit_features = build_observation_features
    teaching_module.build_explicit_features = build_observation_features
    policy_module.FEATURE_NAMES = HOME_FEATURE_NAMES
    policy_module.MultiHorizonPolicy.VERSION = POLICY_VERSION
    policy_module.MultiHorizonPolicy.features = policy_features
    teaching_module.signature = teaching_signature
    replay_module.SQLiteTemporalTracker = ObservationSQLiteTemporalTracker
    history_module.SQLiteTemporalTracker = ObservationSQLiteTemporalTracker
    _patch_teaching_point_context()
    return {
        "policy_version": POLICY_VERSION,
        "schema_version": SCHEMA_VERSION,
        "feature_contract_version": FEATURE_CONTRACT_VERSION,
        "restore": restore,
    }


def install(core):
    engine, store = core.ENGINE, core.STORE
    if engine is None or store is None or getattr(engine, "_observation_contract_installed", False):
        return engine
    # Keep the shipped parent-runtime composition explicit and unchanged. The isolated
    # training process calls install_training_contract() separately because it starts in
    # a fresh interpreter and cannot inherit these bindings.
    policy_module.ExplicitFeatureSchema = FeatureSchemaV12
    context_module.ExplicitFeatureSchema = FeatureSchemaV12
    policy_module.build_explicit_features = build_observation_features
    teaching_module.build_explicit_features = build_observation_features
    policy_module.FEATURE_NAMES = HOME_FEATURE_NAMES
    policy_module.MultiHorizonPolicy.VERSION = POLICY_VERSION
    policy_module.MultiHorizonPolicy.features = policy_features
    teaching_module.signature = teaching_signature
    replay_module.SQLiteTemporalTracker = ObservationSQLiteTemporalTracker
    history_module.SQLiteTemporalTracker = ObservationSQLiteTemporalTracker
    _patch_teaching_point_context()

    journal = FeatureJournal(store)
    engine.feature_journal = journal
    engine._observation_contract_installed = True
    engine._observation_watch_cache = (None, set())

    # Feature observations and evidence-window maintenance are audit/replay data, not
    # part of event->intent. Persist both through one bounded background writer.
    journal_lock = threading.RLock()
    journal_event = threading.Event()
    storage_retry = StorageRetry()
    observation_rows = deque()
    window_rows = deque()
    observation_limit = 8192
    window_limit = 4096
    observation_stats = {
        "queued": 0, "flushed": 0, "flushes": 0, "max_queue": 0,
        "overflow_sync": 0, "errors": 0,
    }
    window_stats = {
        "queued": 0, "flushed": 0, "flushes": 0, "max_queue": 0,
        "overflow_sync": 0, "overflow_gaps": 0, "errors": 0,
    }

    def queue_observation(entity_id, state, *, event_time, received_time, source,
                          event_key=None, quality=1.0):
        if storage_recording_paused(store):
            with journal_lock:
                observation_stats['storage_skipped'] = observation_stats.get('storage_skipped', 0) + 1
            return None
        prepared = journal._prepare_record(
            entity_id, state, event_time=event_time, received_time=received_time,
            source=source, event_key=event_key, quality=quality,
        )
        if prepared is None:
            return None
        overflow = False
        with journal_lock:
            if len(observation_rows) >= observation_limit:
                overflow = True
                observation_stats["overflow_sync"] += 1
            else:
                observation_rows.append(prepared)
                observation_stats["queued"] += 1
                observation_stats["max_queue"] = max(
                    observation_stats["max_queue"], len(observation_rows)
                )
                if len(observation_rows) >= 128:
                    journal_event.set()
        if overflow:
            # Preserve evidence rather than silently dropping it. This deliberately
            # reintroduces backpressure only after >8k queued records. If SQLite is
            # temporarily unavailable, put the row back in RAM rather than propagating a
            # persistence failure into HA event ingestion.
            try:
                keys = journal.record_batch([prepared])
                return keys[0] if keys else None
            except Exception:
                with journal_lock:
                    observation_rows.append(prepared)
                    observation_stats["queued"] += 1
                    observation_stats["errors"] += 1
                    observation_stats["max_queue"] = max(
                        observation_stats["max_queue"], len(observation_rows)
                    )
                journal_event.set()
                return prepared["event_key"]
        return prepared["event_key"]

    def queue_window(window_id, agent_id, entities, anchor_time, kind):
        if storage_recording_paused(store):
            with journal_lock:
                window_stats['storage_skipped'] = window_stats.get('storage_skipped', 0) + 1
            return str(window_id)
        row = {
            "window_id": str(window_id), "agent_id": str(agent_id),
            "entities": tuple(entities or ()), "anchor_time": float(anchor_time),
            "kind": str(kind),
        }
        overflow = False
        with journal_lock:
            if len(window_rows) >= window_limit:
                overflow = 'decision_gap' if row['kind'] == 'decision' else 'required'
                # This is optional retention metadata, ahead of Executor. A
                # saturated diagnostic queue must never synchronously acquire
                # Store here and postpone an otherwise valid physical action.
                # Retain every already-admitted window and all raw sensor rows;
                # expose rejection of this new window as an explicit gap.
                if overflow == 'decision_gap':
                    window_stats['overflow_gaps'] += 1
                    window_stats['last_gap_anchor_time'] = row['anchor_time']
                    window_stats['last_gap_reason'] = 'window_queue_capacity'
                else:
                    # Manual corrections retain their original durable fallback.
                    window_stats['overflow_sync'] += 1
            else:
                window_rows.append(row)
                window_stats["queued"] += 1
                window_stats["max_queue"] = max(window_stats["max_queue"], len(window_rows))
                if len(window_rows) >= 64:
                    journal_event.set()
        if overflow == 'decision_gap':
            journal_event.set()
            from telemetry import TELEMETRY
            TELEMETRY.inc('feature_window_admission_gaps')
            return None
        if overflow == 'required':
            try:
                journal.open_windows_batch([row])
            except Exception:
                with journal_lock:
                    window_rows.append(row)
                    window_stats['queued'] += 1
                    window_stats['errors'] += 1
                    window_stats['max_queue'] = max(window_stats['max_queue'],len(window_rows))
                journal_event.set()
        return row["window_id"]

    def persist_observations(batch, *, expanded_poll=False):
        if not batch:
            return 0
        try:
            journal.record_batch(batch)
        except Exception:
            with journal_lock:
                for row in reversed(batch):
                    observation_rows.appendleft(row)
                observation_stats["errors"] += 1
            journal_event.set()
            raise
        with journal_lock:
            observation_stats["flushed"] += len(batch)
            observation_stats["flushes"] += 1
            observation_stats["max_batch_rows"] = max(
                observation_stats.get("max_batch_rows", 0), len(batch))
            if expanded_poll:
                observation_stats["expanded_poll_batches"] = observation_stats.get("expanded_poll_batches", 0) + 1
                observation_stats["expanded_poll_rows"] = observation_stats.get("expanded_poll_rows", 0) + len(batch)
        return len(batch)

    def flush_observations(limit=512, *, expand_poll=False):
        # Only combine two ordinary 64-row turns when doing so preserves their
        # prune boundary. Never collapse receipts, change FIFO order, or wait
        # for additional samples. The Store lock serializes the decision with
        # normal journal writes; the optional non-Store collector opts out.
        if expand_poll and len(observation_rows) >= 128:
            from universal_history_collector import foreground_idle
        else:
            expand_poll = False
        if expand_poll and store.lock.acquire(blocking=False):
            try:
                batch = []
                with journal_lock:
                    if (len(observation_rows) >= 128 and not window_rows
                            and not getattr(store, '_training_input_readers', None)
                            and not getattr(getattr(engine, 'history_manager', None), 'agent_jobs', None)
                            and getattr(engine, 'universal_training_collector', None) is None
                            and not OPTIONS.get('universal_training_collector_enabled', False)
                            and not engine.stop_event.is_set()):
                        if foreground_idle(engine):
                            with journal._write_count_lock:
                                safe_boundary = not journal._prune_pending and journal._writes % 128 < 64
                            if safe_boundary:
                                head = list(islice(observation_rows, 128))
                                received = head[0]['received_time']
                                if all(row['source'] == 'ha_poll_confirmation'
                                       and row['received_time'] == received for row in head):
                                    # A large state/attribute payload stays on the
                                    # original smaller turn. Keep widened work bounded.
                                    size = sum(sum(len(v.encode('utf-8')) if isinstance(v, str)
                                                   else 16 for v in row.values()) for row in head)
                                    if size <= 128 * 1024:
                                        batch = [observation_rows.popleft() for _ in head]
                if batch:
                    return persist_observations(batch, expanded_poll=True)
            finally:
                store.lock.release()
        with journal_lock:
            batch = [observation_rows.popleft()
                     for _ in range(min(len(observation_rows), max(1, int(limit))))]
        return persist_observations(batch)

    def flush_windows(limit=128):
        batch = []
        with journal_lock:
            links = 0
            while window_rows and len(batch) < max(1, int(limit)):
                incoming = len(window_rows[0]['entities'])
                if batch and links + incoming > 4096:
                    break
                batch.append(window_rows.popleft())
                links += incoming
        if not batch:
            return 0
        try:
            written = journal.open_windows_batch(batch)
        except Exception:
            with journal_lock:
                for row in reversed(batch):
                    window_rows.appendleft(row)
                window_stats["errors"] += 1
            journal_event.set()
            raise
        with journal_lock:
            window_stats["flushed"] += len(batch)
            window_stats["flushes"] += 1
            window_stats['max_batch_rows'] = max(window_stats.get('max_batch_rows',0),len(batch))
            window_stats['max_batch_entity_links'] = max(window_stats.get('max_batch_entity_links',0),links)
        return written

    def journal_snapshot():
        with journal_lock:
            return {
                'storage_retry': storage_retry.snapshot(),
                "observations": {**observation_stats, "pending": len(observation_rows)},
                "windows": {**window_stats, "pending": len(window_rows)},
            }

    def flush_feature_journal(*, max_batches=None):
        """Drain both replay-evidence queues; one failed class never skips the other."""
        admit_background_write(store)
        require_storage_available(store)
        totals = {"observations": 0, "windows": 0}
        batches = 0
        while True:
            errors = []
            pressure = None
            progressed = False
            try:
                count = int(flush_observations(64 if max_batches is not None else 512,
                                               expand_poll=max_batches is not None) or 0)
                totals["observations"] += count
                progressed = progressed or bool(count)
            except StoragePressure as exc:
                pressure = exc
            except Exception as exc:
                errors.append(("observations", exc))
            try:
                # Larger coalesced backlogs amortize writer admission and
                # protection updates. The entity-link bound in flush_windows
                # still caps a turn for wide policy schemas. Explicit drains
                # retain their existing row limit and complete all batches.
                with journal_lock:
                    window_batch = 512 if max_batches is not None and len(window_rows)>512 else 128
                count = int(flush_windows(window_batch) or 0)
                totals["windows"] += count
                progressed = progressed or bool(count)
            except StoragePressure as exc:
                pressure = exc
            except Exception as exc:
                errors.append(("windows", exc))
            if errors:
                raise DeferredBatchError(errors)
            if pressure is not None:
                raise pressure
            if not progressed:
                return totals
            batches += 1
            if max_batches is not None and batches >= max(1, int(max_batches)):
                with journal_lock:
                    if observation_rows or window_rows:
                        journal_event.set()
                return totals

    def journal_writer():
        run_connection_worker(store, engine.stop_event, journal_writer_session, storage_retry,
            lambda exc: store.event(None, 'warning', 'feature_journal_batch_flush_failed',
                                    f'Feature writer connection failed: {type(exc).__name__}: {exc}', None))

    def journal_writer_session():
        while not engine.stop_event.is_set():
            if engine.stop_event.wait(storage_retry.delay()):
                break
            # Replay/audit evidence can tolerate short RAM residency. Sparse sensors
            # would otherwise cause one tiny WAL transaction per event, so coalesce for
            # up to 2 seconds; large queues still wake the writer immediately.
            journal_event.wait(2.0)
            journal_event.clear()
            try:
                with background_sqlite(store):
                    # Yield Store between bounded turns. The public shutdown/
                    # durability barrier still drains all retained rows.
                    flush_feature_journal(max_batches=1)
                storage_retry.recovered()
            except StoragePressure as exc:
                storage_retry.defer(exc)
            except Exception as exc:
                if storage_retry.defer(exc):
                    try:
                        store.event(
                            None, "warning", "feature_journal_batch_flush_failed",
                            f"Deferred feature-journal flush failed: {type(exc).__name__}: {exc}",
                            None,
                        )
                    except Exception:
                        pass
        try:
            flush_feature_journal()
        except Exception:
            pass

    engine.feature_window_deferred_snapshot = journal_snapshot
    engine.feature_observation_deferred_snapshot = journal_snapshot
    engine.flush_feature_journal = flush_feature_journal
    writer_thread = threading.Thread(
        target=journal_writer,
        name="adaptive-ai-feature-journal-writer",
        daemon=True,
    )
    engine.feature_journal_writer_thread = writer_thread
    engine.feature_journal_writer_event = journal_event
    writer_thread.start()

    def watched():
        marker, values = engine._observation_watch_cache
        with engine.lock:
            current_marker = float(getattr(engine, "agent_index_at", 0.0) or 0.0)
        if marker != current_marker:
            values = _watched_fast_entities(engine, store)
            engine._observation_watch_cache = (current_marker, values)
        return values

    def on_state_changed(next_handler, data):
        entity_id = (data or {}).get("entity_id")
        state = (data or {}).get("new_state")
        timing = state_event_timing(data or {}, now_ts())
        received = timing.received_time
        event_time = timing.event_time
        # Engine.on_state_changed owns the live temporal acceptance rule, including its
        # monotonic last_updated guard. Persist high-resolution evidence only when that
        # exact event made it into the live temporal buffer; otherwise replay would learn
        # from a stale/out-of-order sample that live inference never observed.
        result = next_handler(data)
        if result is False:
            return result
        accepted = False
        if entity_id and state is not None:
            accepted = register_live_sample(engine.temporal_history, entity_id, state, event_time,
                                            received, "ha_state_changed")
        if accepted and entity_id in watched():
            queue_observation(
                entity_id, state, event_time=event_time, received_time=received,
                source="ha_state_changed",
            )
        return result

    def build_state_changed(next_handler):
        return lambda data: on_state_changed(next_handler, data)

    install_state_event_wrapper(engine, "observation", build_state_changed)

    original_refresh_states = engine.refresh_states

    def refresh_states():
        states = original_refresh_states()
        received = now_ts()
        selected = watched()
        for entity_id in selected:
            state = (states or {}).get(entity_id)
            if not state:
                continue
            event_time = parse_ts(state.get("last_updated") or state.get("last_changed")) or received
            queue_observation(
                entity_id, state, event_time=event_time, received_time=received,
                source="ha_poll_confirmation",
                event_key=("poll:" + hashlib.sha256(
                    f"{entity_id}|{event_time:.9f}|{received:.3f}".encode("utf-8")
                ).hexdigest()[:32]),
            )
            register_live_sample(engine.temporal_history, entity_id, state, event_time, received,
                                 "ha_poll_confirmation")
        return states
    engine.refresh_states = refresh_states

    original_submit = engine.executor.submit
    def submit(intent, features=None, action_index=None, agent_snapshot=None):
        agent = dict(agent_snapshot or {})
        if not agent:
            with engine.lock:
                agent = dict(getattr(engine, "agent_configs", {}).get(intent.agent_id) or {})
        policy = engine.models.get(intent.agent_id)
        if agent and policy and is_fast_reactive_agent(agent):
            queue_window("decision:" + str(intent.intent_id), intent.agent_id,
                         policy.schema.entities, intent.created_at, "decision")
        return original_submit(intent, features, action_index, agent_snapshot=agent_snapshot)
    engine.executor.submit = submit

    original_process_agent = engine.process_agent
    def process_agent(agent, state_map, changed_entities=None):
        correction = None
        if agent.get("target_entity") in set(changed_entities or ()) and is_fast_reactive_agent(agent):
            latest = getattr(engine, "_provenance_latest_events", {}).get(agent["target_entity"])
            origin = str(latest[2] if latest and len(latest) > 2 else "unknown")
            if latest and origin in {"user", "user_intent"}:
                correction = (latest[1], float(latest[0]))
        result = original_process_agent(agent, state_map, changed_entities)
        if correction:
            policy = engine.models.get(agent["id"])
            if policy is not None:
                queue_window(
                    "correction:" + str(correction[0]) + ":" + str(agent["id"]),
                    agent["id"], policy.schema.entities, correction[1], "correction",
                )
        return result
    install_process_agent_wrapper(
        engine, "observation", lambda _next: process_agent
    )

    migrated = _migrate_models(core)
    store.event(None, "info", "observation_feature_contract_ready",
                "Observation feature schema v12 enabled for live, replay and Teach",
                {"contract_version": CONTRACT_VERSION, "schema_version": SCHEMA_VERSION,
                 "policy_version": POLICY_VERSION, "entity_features": list(ENTITY_FEATURES),
                 "home_features": list(HOME_FEATURE_NAMES), "buffer": journal.stats(),
                 "migrated_agents": len(migrated),
                 "install_order": "after_provenance_before_workers"})
    return engine
