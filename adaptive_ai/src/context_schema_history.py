"""Persistent audit trail for Sensor Tournament schema changes.

Every automatic feature-schema mutation gets an immutable history row containing the
before/after schema and the evidence that justified the change.  The row status may later
move through the small lifecycle required by rollback/probation work:

    promoted -> accepted
    promoted -> rolled_back

This module is bookkeeping only.  It never changes policy schema, emits ActionIntent,
calls Executor, or invokes Home Assistant services.
"""
from persistence_coordinator import persist_schema
import json
import math
from tournament_observation_clock import time
import copy
import threading
from contextlib import contextmanager

from context import action_values
from context_tournament_metrics import metric_row


VALID_SCHEMA_HISTORY_STATUSES = {"promoted", "accepted", "rolled_back"}


def _finite_or_none(value):
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _json_schema(value):
    return json.dumps([str(x) for x in (value or [])], separators=(",", ":"))


def _decode_schema(raw):
    try:
        value = json.loads(raw or "[]")
    except Exception:
        return []
    return [str(x) for x in value] if isinstance(value, list) else []


def _row_dict(row):
    if not row:
        return None
    return {
        "id": int(row["id"]),
        "agent_id": str(row["agent_id"]),
        "created_ts": float(row["created_ts"]),
        "old_schema": _decode_schema(row["old_schema_json"]),
        "new_schema": _decode_schema(row["new_schema_json"]),
        "reason": str(row["reason"]),
        "baseline_score": None if row["baseline_score"] is None else float(row["baseline_score"]),
        "challenger_score": None if row["challenger_score"] is None else float(row["challenger_score"]),
        "evaluation_samples": int(row["evaluation_samples"] or 0),
        "promoted_entity": row["promoted_entity"],
        "removed_entity": row["removed_entity"],
        "status": str(row["status"]),
    }


def install_schema_history(service):
    """Create the audit table, persistence API, and automatic promotion audit hook."""
    if getattr(service, "_schema_history_installed", False):
        return service

    def create_schema(c):
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS context_schema_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                agent_id TEXT NOT NULL,
                created_ts REAL NOT NULL,
                old_schema_json TEXT NOT NULL,
                new_schema_json TEXT NOT NULL,
                reason TEXT NOT NULL,
                baseline_score REAL,
                challenger_score REAL,
                evaluation_samples INTEGER NOT NULL DEFAULT 0,
                promoted_entity TEXT,
                removed_entity TEXT,
                status TEXT NOT NULL CHECK(status IN ('promoted','accepted','rolled_back'))
            );
            CREATE INDEX IF NOT EXISTS idx_context_schema_history_agent_ts
                ON context_schema_history(agent_id, created_ts DESC, id DESC);
            """
        )

    persist_schema(service.store, 'context_schema_history', create_schema)

    history_tls = threading.local()
    history_lock = threading.RLock()
    history_revision = 0
    history_reads = {"reads": 0, "hits": 0}

    def invalidate_history():
        nonlocal history_revision
        with history_lock:
            history_revision += 1

    @contextmanager
    def schema_history_frame():
        previous = getattr(history_tls, 'frame', None)
        if previous is None:
            history_tls.frame = {}
        try:
            yield
        finally:
            history_tls.frame = previous

    def schema_history_observation(agent_id, phase):
        # Probation and requalification share a before-read and an independently
        # fresh after-read. No row crosses observations or before/after phases.
        frame = getattr(history_tls, 'frame', None)
        if frame is None or phase not in ('before', 'after'):
            return schema_history(agent_id, limit=1)
        key = (str(agent_id), phase)
        with history_lock:
            revision = history_revision
            cached = frame.get(key)
            if cached is not None and cached[0] == revision:
                history_reads['hits'] += 1
                return copy.deepcopy(cached[1])
        rows = schema_history(agent_id, limit=1)
        with history_lock:
            history_reads['reads'] += 1
            if revision == history_revision and len(frame) < 8:
                frame[key] = (revision, copy.deepcopy(rows))
        return rows

    def history_cache_snapshot():
        with history_lock:
            return {**history_reads, "scope": "one_observation_before_after", "persistent_entries": 0}

    def record_schema_history(*, agent_id, old_schema, new_schema, reason,
                              baseline_score=None, challenger_score=None,
                              evaluation_samples=0, promoted_entity=None,
                              removed_entity=None, status="promoted", created_ts=None):
        status = str(status)
        if status not in VALID_SCHEMA_HISTORY_STATUSES:
            raise ValueError(f"invalid schema history status: {status}")
        created = float(time.time() if created_ts is None else created_ts)
        baseline = _finite_or_none(baseline_score)
        challenger = _finite_or_none(challenger_score)
        samples = max(0, int(evaluation_samples or 0))
        with service.store.lock, service.store.conn() as c:
            cur = c.execute(
                """INSERT INTO context_schema_history
                   (agent_id,created_ts,old_schema_json,new_schema_json,reason,
                    baseline_score,challenger_score,evaluation_samples,promoted_entity,
                    removed_entity,status)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    str(agent_id), created, _json_schema(old_schema), _json_schema(new_schema),
                    str(reason), baseline, challenger, samples,
                    None if promoted_entity is None else str(promoted_entity),
                    None if removed_entity is None else str(removed_entity), status,
                ),
            )
            created_id = int(cur.lastrowid)
        invalidate_history()
        return created_id

    def set_schema_history_status(history_id, status):
        status = str(status)
        if status not in VALID_SCHEMA_HISTORY_STATUSES:
            raise ValueError(f"invalid schema history status: {status}")
        with service.store.lock, service.store.conn() as c:
            cur = c.execute(
                "UPDATE context_schema_history SET status=? WHERE id=?",
                (status, int(history_id)),
            )
            changed = int(cur.rowcount or 0) > 0
        if changed:
            invalidate_history()
        return changed

    def schema_history(agent_id, limit=50):
        limit = max(1, min(500, int(limit or 50)))
        with service.store.conn() as c:
            rows = c.execute(
                """SELECT * FROM context_schema_history
                   WHERE agent_id=? ORDER BY created_ts DESC,id DESC LIMIT ?""",
                (str(agent_id), limit),
            ).fetchall()
        return [_row_dict(row) for row in rows]

    def schema_history_by_id(history_id):
        with service.store.conn() as c:
            row = c.execute(
                "SELECT * FROM context_schema_history WHERE id=?", (int(history_id),)
            ).fetchone()
        return _row_dict(row)

    # Install the data API before wrapping runtime so future rollback/probation code can
    # update the same row without depending on this observer implementation.
    service.record_schema_history = record_schema_history
    service.set_schema_history_status = set_schema_history_status
    service.schema_history = schema_history
    service.schema_history_by_id = schema_history_by_id
    service.schema_history_frame = schema_history_frame
    service.schema_history_observation = schema_history_observation
    service.schema_history_cache_snapshot = history_cache_snapshot

    original_observe = service.observe_shadow

    def observe_with_schema_history(agent, state_map=None, changed_entities=None):
        aid = str(agent["id"])
        before = service.state(aid)
        old_schema = list(before.get("active_features") or [])
        before_promotion = (
            service.promotion_status(agent)
            if hasattr(service, "promotion_status") else {}
        )
        before_promotion_ts = before_promotion.get("last_promotion_ts")

        result = original_observe(agent, state_map, changed_entities)

        after = service.state(aid)
        new_schema = list(after.get("active_features") or [])
        if new_schema == old_schema or not hasattr(service, "promotion_status"):
            return result

        promotion_state = service.promotion_status(agent) or {}
        promoted = promotion_state.get("promoted_entity")
        removed = promotion_state.get("replaced_entity")
        promoted_ts = promotion_state.get("last_promotion_ts")
        # Do not attribute an unrelated/manual schema edit to an old Tournament win.
        if promoted_ts is None or promoted_ts == before_promotion_ts or promoted not in set(new_schema):
            return result

        details = dict(promotion_state.get("details") or {})
        actions = [float(x) for x in action_values(agent)]
        metrics = {}
        if actions and promoted:
            try:
                model = service._load_shadow_model(aid, promoted, len(actions))
                metrics = metric_row(model, actions)
            except Exception:
                metrics = {}
        baseline = metrics.get("baseline_score")
        challenger = metrics.get("challenger_score")
        samples = metrics.get("samples")
        if baseline is None:
            baseline = details.get("baseline_score")
        if challenger is None:
            challenger = details.get("challenger_score")
        if samples is None:
            samples = details.get("samples")

        history_id = record_schema_history(
            agent_id=aid,
            created_ts=promoted_ts,
            old_schema=old_schema,
            new_schema=new_schema,
            reason="sensor_tournament_promotion",
            baseline_score=baseline,
            challenger_score=challenger,
            evaluation_samples=samples,
            promoted_entity=promoted,
            removed_entity=removed,
            status="promoted",
        )
        try:
            service.store.event(
                aid, "info", "context_schema_history_recorded",
                f"Recorded schema promotion history row {history_id}",
                {"history_id": history_id, "promoted": promoted, "removed": removed},
            )
        except Exception:
            pass
        return result

    service.observe_shadow = observe_with_schema_history
    service._schema_history_installed = True
    return service
