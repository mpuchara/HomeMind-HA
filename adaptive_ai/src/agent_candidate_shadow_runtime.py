"""Observed Shadow runtime and paired future evidence for Candidate generations.

Candidate generations are policy-only observers. Whenever a Root Live agent is processed,
all retained post-training generations on its active lineage infer from the same current
state-map snapshot and the same inference timestamp. No Candidate path constructs an
ActionIntent, calls Executor, or invokes a Home Assistant service.

Historical Desired is an observed fact, not a replay: rows in
``candidate_generation_decisions`` are written from predictions that actually ran at that
time. Missing runtime coverage remains a gap. Parent-vs-child comparison consumes one
shared prediction event and one shared future outcome, so paired wins/losses cannot be
assembled from mismatched contexts.
"""
import json
import math
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from urllib.parse import parse_qs, unquote, urlsplit

from context import target_value
from candidate_shadow_deferred import DeferredCandidateShadowQueue
from deferred_evidence import DeferredEvidence, EvidenceBufferFull
from storage_budget import StoragePressure, storage_status
from fast_runtime import is_fast_target
from settings import parse_ts
from inference_hot_path_metrics import observe_elapsed
from telemetry import TELEMETRY
from state_event_pipeline import install_state_event_wrapper, state_evidence_epoch
from shared_inference_context import shared_inference_temporal
from shared_observation_features import shared_entity_observations


DECISION_STALE_SECONDS = 95.0
DECISION_HEARTBEAT_SECONDS = 30.0
DECISION_HEARTBEAT_MAX_DEFER_SECONDS = 60.0
SHADOW_STATES = {"comparing", "ready", "offline_blocked", "insufficient_evidence", "parent"}
COMPARISON_STATES = {"comparing", "ready"}


def _json(raw, default=None):
    try:
        return json.loads(raw or "{}")
    except Exception:
        return {} if default is None else default


def ensure_shadow_tables(store):
    with store.lock, store.conn() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS candidate_generation_decisions (
                root_agent_id TEXT NOT NULL,
                generation_id TEXT NOT NULL,
                event_id TEXT NOT NULL,
                ts REAL NOT NULL,
                current REAL,
                desired REAL,
                confidence REAL,
                model_revision TEXT,
                schema_revision TEXT,
                PRIMARY KEY(generation_id,ts)
            );
            CREATE INDEX IF NOT EXISTS idx_candidate_generation_decisions_root_ts
                ON candidate_generation_decisions(root_agent_id,ts);
            CREATE INDEX IF NOT EXISTS idx_candidate_generation_decisions_event
                ON candidate_generation_decisions(event_id,generation_id);

            CREATE TABLE IF NOT EXISTS candidate_generation_pairs (
                root_agent_id TEXT NOT NULL,
                parent_generation_id TEXT NOT NULL,
                child_generation_id TEXT NOT NULL,
                prediction_event_id TEXT NOT NULL,
                prediction_ts REAL NOT NULL,
                outcome_ts REAL NOT NULL,
                outcome REAL NOT NULL,
                parent_prediction REAL NOT NULL,
                child_prediction REAL NOT NULL,
                parent_confidence REAL,
                child_confidence REAL,
                parent_correct INTEGER NOT NULL,
                child_correct INTEGER NOT NULL,
                paired_result TEXT NOT NULL,
                evidence_kind TEXT NOT NULL DEFAULT 'legacy_unclassified',
                calibration_eligible INTEGER NOT NULL DEFAULT 0,
                dependency_cluster TEXT,
                calibration_outcome REAL,
                calibration_parent_correct INTEGER,
                calibration_child_correct INTEGER,
                calibration_source_id TEXT,
                parent_lead_seconds REAL,
                child_lead_seconds REAL,
                lead_gain_seconds REAL,
                PRIMARY KEY(parent_generation_id,child_generation_id,outcome_ts)
            );
            CREATE INDEX IF NOT EXISTS idx_candidate_generation_pairs_root_outcome
                ON candidate_generation_pairs(root_agent_id,outcome_ts);

            CREATE TABLE IF NOT EXISTS candidate_generation_comparisons (
                parent_generation_id TEXT NOT NULL,
                child_generation_id TEXT NOT NULL,
                root_agent_id TEXT NOT NULL,
                summary_json TEXT NOT NULL DEFAULT '{}',
                updated_ts REAL NOT NULL,
                PRIMARY KEY(parent_generation_id,child_generation_id)
            );
            """
        )
        columns = {row["name"] for row in c.execute("PRAGMA table_info(candidate_generation_pairs)").fetchall()}
        for name, sql_type in (("objective_outcome", "REAL"), ("objective_source", "TEXT")):
            if name not in columns:
                c.execute(f"ALTER TABLE candidate_generation_pairs ADD COLUMN {name} {sql_type}")
        if "evidence_kind" not in columns:
            c.execute("ALTER TABLE candidate_generation_pairs ADD COLUMN evidence_kind TEXT NOT NULL DEFAULT 'legacy_unclassified'")
        if "calibration_eligible" not in columns:
            c.execute("ALTER TABLE candidate_generation_pairs ADD COLUMN calibration_eligible INTEGER NOT NULL DEFAULT 0")
        if "dependency_cluster" not in columns:
            c.execute("ALTER TABLE candidate_generation_pairs ADD COLUMN dependency_cluster TEXT")
        if "calibration_outcome" not in columns:
            c.execute("ALTER TABLE candidate_generation_pairs ADD COLUMN calibration_outcome REAL")
        if "calibration_parent_correct" not in columns:
            c.execute("ALTER TABLE candidate_generation_pairs ADD COLUMN calibration_parent_correct INTEGER")
        if "calibration_child_correct" not in columns:
            c.execute("ALTER TABLE candidate_generation_pairs ADD COLUMN calibration_child_correct INTEGER")
        if "calibration_source_id" not in columns:
            c.execute("ALTER TABLE candidate_generation_pairs ADD COLUMN calibration_source_id TEXT")


def _transition_evidence(target_state, target_entity, outcome_ts):
    """Classify whether a target transition is an independent preference label.

    Own HomeMind commands are excluded before this helper is called. A direct HA user
    action is an explicit future preference observation. Anonymous/external transitions
    remain useful paired behaviour evidence, but they may be an automation and therefore
    cannot calibrate comfort/preference claims.
    """
    context = dict((target_state or {}).get("context") or {})
    user_id = context.get("user_id") if not context.get("parent_id") else None
    if user_id:
        return {
            "evidence_kind": "manual_user_target_change",
            "calibration_eligible": 1,
            "dependency_cluster": (
                f"manual:{user_id}:{target_entity}:"
                f"{int(float(outcome_ts) // 30.0)}"
            ),
        }
    return {
        "evidence_kind": "external_target_transition",
        "calibration_eligible": 0,
        "dependency_cluster": None,
    }


def _generation(store, *, generation_id=None, agent_id=None):
    with store.conn() as c:
        if generation_id is not None:
            row = c.execute(
                "SELECT * FROM agent_candidate_generations WHERE generation_id=?",
                (str(generation_id),),
            ).fetchone()
        elif agent_id is not None:
            row = c.execute(
                "SELECT * FROM agent_candidate_generations WHERE agent_id=?",
                (str(agent_id),),
            ).fetchone()
        else:
            return None
    return dict(row) if row else None


def _root_generation(store, root_agent_id):
    with store.conn() as c:
        row = c.execute(
            """SELECT * FROM agent_candidate_generations
               WHERE root_agent_id=? AND generation_type='live'
               ORDER BY generation_number DESC,created_ts DESC LIMIT 1""",
            (str(root_agent_id),),
        ).fetchone()
    return dict(row) if row else None


def _shadow_generations(store, root_agent_id):
    with store.conn() as c:
        rows = c.execute(
            """SELECT * FROM agent_candidate_generations
               WHERE root_agent_id=? AND generation_type='candidate'
                 AND model_retained=1 AND agent_id IS NOT NULL
                 AND lifecycle_state IN ('comparing','ready','offline_blocked','insufficient_evidence','parent')
               ORDER BY generation_number,created_ts""",
            (str(root_agent_id),),
        ).fetchall()
    return [dict(r) for r in rows]


def _schema_revision(policy, generation):
    selection = dict(getattr(policy, "selection_meta", None) or {})
    if selection.get("schema_revision") is not None:
        return str(selection.get("schema_revision"))
    schema = getattr(policy, "schema", None)
    version = getattr(schema, "version", None)
    if version is not None:
        return str(version)
    return generation.get("schema_revision")


def _model_revision(policy, generation):
    value = getattr(policy, "model_revision", None)
    return str(value) if value is not None else generation.get("model_revision")


def _candidate_temporal(manager):
    provider = getattr(manager, "candidate_shadow_temporal", None)
    if callable(provider):
        temporal = provider()
        if temporal is not None:
            return temporal
    return manager.engine.temporal_history


def _predict_candidate(manager, generation, state_map, event_ts, *, temporal=None):
    agent_id = generation.get("agent_id")
    if not agent_id:
        return None
    try:
        if temporal is None:
            temporal = _candidate_temporal(manager)
        backend_predictor = getattr(manager, "candidate_backend_predictor", None)
        if callable(backend_predictor):
            selected = backend_predictor(generation, state_map, event_ts)
            if selected is not None:
                from additional_signal import shadow_prediction
                return shadow_prediction(manager, generation, state_map, event_ts, selected, temporal)

        policy = manager.engine.models.get(str(agent_id))
        if policy is None:
            agent = manager.store.get_agent_config(str(agent_id))
            if not agent or manager.store.get_model(str(agent_id)) is None:
                return None
            policy = manager.engine.policy(agent)
        stage_started_ns = time.perf_counter_ns()
        features, _, _ = policy.features(state_map, temporal, at_ts=event_ts)
        observe_elapsed(manager.engine, "candidate_feature_construction", stage_started_ns)
        stage_started_ns = time.perf_counter_ns()
        result = policy.predict(features)
        observe_elapsed(manager.engine, "candidate_ridge_predict", stage_started_ns)
        chosen = result[0]
        confidence = result[1] if len(result) > 1 else None
        desired = float(chosen["value"])
        confidence = None if confidence is None else float(confidence)
        if not math.isfinite(desired) or (confidence is not None and not math.isfinite(confidence)):
            return None
        from additional_signal import shadow_prediction
        return shadow_prediction(manager, generation, state_map, event_ts, {
            "generation_id": generation["generation_id"],
            "agent_id": str(agent_id),
            "desired": desired,
            "confidence": confidence,
            "model_revision": _model_revision(policy, generation),
            "schema_revision": _schema_revision(policy, generation),
        }, temporal, getattr(policy, "agent", None))
    except Exception as exc:
        manager.store.event(
            generation["root_agent_id"], "warning", "candidate_shadow_inference_gap",
            "Candidate Shadow inference failed; history keeps a gap instead of replaying a prediction",
            {"generation_id": generation["generation_id"], "error": f"{type(exc).__name__}: {exc}"},
        )
        return None


def _root_observation(manager, root_agent, generation, captured=None):
    if captured is not None:
        try:
            desired = float(captured.get("desired"))
            confidence = captured.get("confidence")
            confidence = None if confidence is None else float(confidence)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(desired) or (
            confidence is not None and not math.isfinite(confidence)
        ):
            return None
        return {
            "generation_id": generation["generation_id"],
            "agent_id": str(root_agent["id"]),
            "desired": desired,
            "confidence": confidence,
            "model_revision": captured.get("model_revision"),
            "schema_revision": captured.get("schema_revision"),
        }

    rt = manager.engine.runtime.get(str(root_agent["id"])) or {}
    desired = rt.get("last_prediction")
    if desired is None:
        return None
    try:
        desired = float(desired)
        confidence = rt.get("last_confidence")
        confidence = None if confidence is None else float(confidence)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(desired) or (confidence is not None and not math.isfinite(confidence)):
        return None
    policy = manager.engine.models.get(str(root_agent["id"]))
    if policy is not None:
        model_revision = _model_revision(policy, generation)
        schema_revision = _schema_revision(policy, generation)
    else:
        model = manager.store.get_model(str(root_agent["id"])) or {}
        model_revision = model.get("model_revision") or generation.get("model_revision")
        schema_revision = generation.get("schema_revision")
    return {
        "generation_id": generation["generation_id"],
        "agent_id": str(root_agent["id"]),
        "desired": desired,
        "confidence": confidence,
        "model_revision": model_revision,
        "schema_revision": schema_revision,
    }


def _same_value(agent, left, right):
    if left is None or right is None:
        return False
    if str(agent.get("target_property") or "") == "power":
        return (1.0 if float(left) >= .5 else 0.0) == (1.0 if float(right) >= .5 else 0.0)
    tolerance = max(
        float(agent.get("deadband") or 0.0),
        (float(agent.get("max_value") or 0.0) - float(agent.get("min_value") or 0.0)) * .03,
        .01,
    )
    return abs(float(left) - float(right)) <= tolerance


def _active_comparison_edge(manager, root_id):
    with manager.store.conn() as c:
        row = c.execute(
            """SELECT e.*, child.generation_id AS child_generation_id,
                      child.parent_generation_id AS parent_generation_id,
                      parent.agent_id AS comparison_parent_agent_id
               FROM agent_candidates e
               JOIN agent_candidate_generations child ON child.agent_id=e.candidate_id
               JOIN agent_candidate_generations parent ON parent.generation_id=child.parent_generation_id
               WHERE child.root_agent_id=? AND e.state IN ('comparing','ready')
                 AND child.lifecycle_state NOT IN ('discarded','pruned','promoted')
               ORDER BY child.generation_number DESC,child.created_ts DESC LIMIT 1""",
            (str(root_id),),
        ).fetchone()
    if not row:
        return None
    edge = dict(row)
    gate = _json(edge.get("offline_gate_json"), {})
    if gate and not gate.get("passed"):
        return None
    return edge


def _outcome_ts(target_state):
    try:
        parsed = parse_ts((target_state or {}).get("last_updated") or (target_state or {}).get("last_changed"))
        if parsed:
            return float(parsed)
    except Exception:
        pass
    return time.time()


def _blank_summary():
    return {
        "samples": 0,
        "live_correct": 0,
        "candidate_correct": 0,
        "parent_correct": 0,
        "child_correct": 0,
        "candidate_wins": 0,
        "live_wins": 0,
        "child_wins": 0,
        "parent_wins": 0,
        "both_correct": 0,
        "both_wrong": 0,
        "per_action": {},
        "on_events": 0,
        "off_events": 0,
        "live_on_lead_sum": 0.0,
        "candidate_on_lead_sum": 0.0,
        "live_off_lead_sum": 0.0,
        "candidate_off_lead_sum": 0.0,
        "live_false_early": 0,
        "candidate_false_early": 0,
        "updated_ts": None,
    }


def _comparison_row(store, parent_generation_id, child_generation_id, connection=None):
    with nullcontext(connection) if connection is not None else store.conn() as c:
        row = c.execute(
            """SELECT * FROM candidate_generation_comparisons
               WHERE parent_generation_id=? AND child_generation_id=?""",
            (str(parent_generation_id), str(child_generation_id)),
        ).fetchone()
    return dict(row) if row else None


def _merge_false_early_summary(manager, edge, summary, token=None):
    existing = _comparison_row(manager.store, edge['parent_generation_id'], edge['child_generation_id'])
    previous = _json((existing or {}).get('summary_json'), {})
    summary = dict(summary)
    for key in ('live_false_early', 'candidate_false_early'):
        summary[key] = max(int(summary.get(key) or 0), int(previous.get(key) or 0))
    cursor = ({key:token[key] for key in ('session','sequence')}
              if token else previous.get('_false_early_cursor'))
    if cursor:
        summary['_false_early_cursor'] = cursor
    else:
        summary.pop('_false_early_cursor', None)
    return summary


def _persist_summary(manager, edge, summary, *, false_early_token=None, false_early_root=None, counter_connection=None):
    with getattr(manager, 'candidate_summary_write_lock', manager.store.lock):
        if false_early_root is None:
            summary = _merge_false_early_summary(manager, edge, summary, false_early_token)
        else:
            summary = {**summary, '_false_early_cursor':{key:false_early_token[key] for key in ('session','sequence')}}
        return _persist_summary_unlocked(manager, edge, summary, derive=false_early_token is None,
                                         observed_root=false_early_root,
                                         expected_epochs=(false_early_token or {}).get('epochs'),
                                         counter_connection=counter_connection)


def _counter_epoch_valid(connection, expected):
    if not connection.in_transaction:
        admission = getattr(connection, 'storage_write_admission', None)
        if callable(admission):
            admission()
        connection.execute('BEGIN IMMEDIATE')
    items = list((expected or {}).items())
    for start in range(0,len(items),256):
        group = items[start:start+256]
        query = 'SELECT '+','.join('(SELECT created_ts FROM agent_candidate_generations WHERE generation_id=?)' for _ in group)
        actual = connection.execute(query, [gid for gid,_ in group]).fetchone()
        if any(value is None or value != epoch for value,(_,epoch) in zip(actual,group)):
            return False
    return True


@contextmanager
def _summary_connection(manager, derive, counter_connection):
    if counter_connection is not None:
        if derive or not counter_connection.in_transaction:
            raise ValueError('Counter connection requires a reserved counter-only transaction')
        yield counter_connection
    else:
        with manager.store.lock, manager.store.conn() as connection, (nullcontext() if derive else connection.storage_batch()):
            yield connection


def _persist_summary_unlocked(manager, edge, summary, *, derive=True, observed_root=None, expected_epochs=None, counter_connection=None):
    summary["updated_ts"] = time.time()
    parent_gid = edge["parent_generation_id"]
    child_gid = edge["child_generation_id"]
    root_id = str(observed_root) if observed_root is not None else str(_generation(manager.store, generation_id=child_gid)["root_agent_id"])
    raw = json.dumps(summary, separators=(",", ":"))
    row = (manager._candidate_row(edge["parent_agent_id"]) or edge) if derive else edge
    derived = manager._comparison_summary({**row, "comparison_json": raw}) if derive else None
    # Counter persistence cannot grant readiness. Actual status/Promote still
    # derive every existing quality gate freshly from the committed counters.
    state = "ready" if derived and derived.get("promotable") else "comparing"
    with _summary_connection(manager, derive, counter_connection) as c:
        if not derive and not _counter_epoch_valid(c, expected_epochs):
            return False
        c.execute(
            """INSERT INTO candidate_generation_comparisons
               (parent_generation_id,child_generation_id,root_agent_id,summary_json,updated_ts)
               VALUES(?,?,?,?,?)
               ON CONFLICT(parent_generation_id,child_generation_id) DO UPDATE SET
                 summary_json=excluded.summary_json,updated_ts=excluded.updated_ts""",
            (parent_gid, child_gid, root_id, raw, time.time()),
        )
        active = '' if derive else " AND state IN ('comparing','ready','offline_blocked','insufficient_evidence')"
        state_value = '?' if derive else "CASE WHEN state IN ('offline_blocked','insufficient_evidence') THEN state ELSE ? END"
        c.execute(
            f"""UPDATE agent_candidates SET comparison_json=?,state={state_value},updated_ts=?
               WHERE parent_agent_id=? AND candidate_id=?"""+active,
            (raw, state, time.time(), edge["parent_agent_id"], edge["candidate_id"]),
        )
        active = '' if derive else " AND lifecycle_state IN ('comparing','ready','offline_blocked','insufficient_evidence')"
        state_value = '?' if derive else "CASE WHEN lifecycle_state IN ('offline_blocked','insufficient_evidence') THEN lifecycle_state ELSE ? END"
        c.execute(
            f"""UPDATE agent_candidate_generations SET comparison_json=?,lifecycle_state={state_value},updated_ts=?
               WHERE generation_id=?"""+active,
            (raw, state, time.time(), child_gid),
        )
    return derived if derive else True


def _rebuild_summary(manager, edge):
    parent_gid = edge["parent_generation_id"]
    child_gid = edge["child_generation_id"]
    with manager.store.conn() as c:
        rows = [dict(r) for r in c.execute(
            """SELECT * FROM candidate_generation_pairs
               WHERE parent_generation_id=? AND child_generation_id=? ORDER BY outcome_ts""",
            (parent_gid, child_gid),
        ).fetchall()]
    existing = _comparison_row(manager.store, parent_gid, child_gid)
    old = _json((existing or {}).get("summary_json"), _blank_summary())
    summary = _blank_summary()
    summary["live_false_early"] = int(old.get("live_false_early") or 0)
    summary["candidate_false_early"] = int(old.get("candidate_false_early") or 0)
    for pair in rows:
        p_ok = bool(pair["parent_correct"])
        c_ok = bool(pair["child_correct"])
        outcome = float(pair["outcome"])
        summary["samples"] += 1
        summary["live_correct"] += int(p_ok)
        summary["candidate_correct"] += int(c_ok)
        summary["parent_correct"] += int(p_ok)
        summary["child_correct"] += int(c_ok)
        if c_ok and not p_ok:
            summary["candidate_wins"] += 1
            summary["child_wins"] += 1
        elif p_ok and not c_ok:
            summary["live_wins"] += 1
            summary["parent_wins"] += 1
        elif p_ok and c_ok:
            summary["both_correct"] += 1
        else:
            summary["both_wrong"] += 1
        key = str(float(outcome))
        slot = summary["per_action"].setdefault(key, {"samples": 0, "live_correct": 0, "candidate_correct": 0})
        slot["samples"] += 1
        slot["live_correct"] += int(p_ok)
        slot["candidate_correct"] += int(c_ok)
        if pair.get("parent_lead_seconds") is not None or pair.get("child_lead_seconds") is not None:
            if outcome >= .5:
                summary["on_events"] += 1
                summary["live_on_lead_sum"] += float(pair.get("parent_lead_seconds") or 0.0)
                summary["candidate_on_lead_sum"] += float(pair.get("child_lead_seconds") or 0.0)
            else:
                summary["off_events"] += 1
                summary["live_off_lead_sum"] += float(pair.get("parent_lead_seconds") or 0.0)
                summary["candidate_off_lead_sum"] += float(pair.get("child_lead_seconds") or 0.0)
    return _persist_summary(manager, edge, summary)


def _apply_pair_to_summary(manager, edge, pair, *, connection=None, epochs=None, root_id=None):
    """Update comparison summary from one newly inserted paired outcome in O(1).

    _rebuild_summary remains available for migration/recovery, but live outcome handling
    must never rescan the complete pair table as evidence grows.
    """
    existing = _comparison_row(
        manager.store, edge["parent_generation_id"], edge["child_generation_id"], connection
    )
    summary = {
        **_blank_summary(),
        **_json((existing or {}).get("summary_json"), _blank_summary()),
    }
    p_ok = bool(pair["parent_correct"])
    c_ok = bool(pair["child_correct"])
    outcome = float(pair["outcome"])
    summary["samples"] = int(summary.get("samples") or 0) + 1
    summary["live_correct"] = int(summary.get("live_correct") or 0) + int(p_ok)
    summary["candidate_correct"] = int(summary.get("candidate_correct") or 0) + int(c_ok)
    summary["parent_correct"] = int(summary.get("parent_correct") or 0) + int(p_ok)
    summary["child_correct"] = int(summary.get("child_correct") or 0) + int(c_ok)
    if c_ok and not p_ok:
        summary["candidate_wins"] = int(summary.get("candidate_wins") or 0) + 1
        summary["child_wins"] = int(summary.get("child_wins") or 0) + 1
    elif p_ok and not c_ok:
        summary["live_wins"] = int(summary.get("live_wins") or 0) + 1
        summary["parent_wins"] = int(summary.get("parent_wins") or 0) + 1
    elif p_ok and c_ok:
        summary["both_correct"] = int(summary.get("both_correct") or 0) + 1
    else:
        summary["both_wrong"] = int(summary.get("both_wrong") or 0) + 1

    key = str(float(outcome))
    per_action = dict(summary.get("per_action") or {})
    slot = {
        "samples": 0, "live_correct": 0, "candidate_correct": 0,
        **dict(per_action.get(key) or {}),
    }
    slot["samples"] = int(slot.get("samples") or 0) + 1
    slot["live_correct"] = int(slot.get("live_correct") or 0) + int(p_ok)
    slot["candidate_correct"] = int(slot.get("candidate_correct") or 0) + int(c_ok)
    per_action[key] = slot
    summary["per_action"] = per_action

    parent_lead = pair.get("parent_lead_seconds")
    child_lead = pair.get("child_lead_seconds")
    if parent_lead is not None or child_lead is not None:
        if outcome >= .5:
            summary["on_events"] = int(summary.get("on_events") or 0) + 1
            summary["live_on_lead_sum"] = float(summary.get("live_on_lead_sum") or 0.0) + float(parent_lead or 0.0)
            summary["candidate_on_lead_sum"] = float(summary.get("candidate_on_lead_sum") or 0.0) + float(child_lead or 0.0)
        else:
            summary["off_events"] = int(summary.get("off_events") or 0) + 1
            summary["live_off_lead_sum"] = float(summary.get("live_off_lead_sum") or 0.0) + float(parent_lead or 0.0)
            summary["candidate_off_lead_sum"] = float(summary.get("candidate_off_lead_sum") or 0.0) + float(child_lead or 0.0)
    if connection is not None:
        return _persist_summary_unlocked(manager, edge, summary, derive=False,
            observed_root=root_id, expected_epochs=epochs, counter_connection=connection)
    return _persist_summary(manager, edge, summary)


def install(manager):
    if getattr(manager, "_candidate_shadow_runtime_installed", False):
        return manager
    ensure_shadow_tables(manager.store)

    original_status = manager.status
    original_list_status = manager.list_status
    original_lineage_status = getattr(manager, "lineage_status", None)
    original_maintenance = manager._maintenance
    manager.candidate_summary_write_lock = threading.RLock()
    false_early_session = str(uuid.uuid4())
    false_early_sequence = [0]
    summary_invalidations = [0]
    legacy_http = not bool(getattr(manager.core, "_final_explicit_http_only", False))
    handler = manager.core.Handler if legacy_http else None
    original_get = handler.do_GET if legacy_http else None

    shadow_runtime = {}
    deferred_shadow = DeferredCandidateShadowQueue(manager, limit=32)
    active_candidate_parents = set()
    candidate_dependency_roots = {}
    passive_pending = {}
    passive_lock = threading.Lock()
    latest_generation_runtime = {}
    active_edge_cache = {}

    def _refresh_active_candidate_parents():
        # The realtime observer is rooted at the Live agent, not at the direct parent
        # surrogate. Gen 2+ rows in agent_candidates use a Candidate as parent_agent_id;
        # routing by that ID silently loses events because _shadow_generations expects the
        # lineage root_agent_id. Resolve every active lineage back to its Live root.
        try:
            with manager.store.conn() as db:
                has_lineage = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_candidate_generations'"
                ).fetchone()
                if has_lineage:
                    rows = db.execute(
                        """SELECT DISTINCT root_agent_id
                           FROM agent_candidate_generations
                           WHERE generation_type='candidate'
                             AND agent_id IS NOT NULL
                             AND lifecycle_state NOT IN ('discarded','pruned','promoted')"""
                    ).fetchall()
                else:
                    rows = db.execute(
                        "SELECT DISTINCT parent_agent_id FROM agent_candidates"
                    ).fetchall()
            values = {str(row[0]) for row in rows if row and row[0]}
        except Exception:
            values = set(active_candidate_parents)
        active_candidate_parents.clear()
        active_candidate_parents.update(values)
        return len(active_candidate_parents)

    def _schema_entities(agent_id):
        # Active policies already live in Engine.models. Only lifecycle/cache rebuilds
        # fall back to SQLite for a model that has not been materialized yet.
        policy = manager.engine.models.get(str(agent_id))
        if policy is not None:
            schema = getattr(policy, "schema", None)
            return {str(eid) for eid in (getattr(schema, "entities", ()) or ()) if eid}
        try:
            raw = manager.store.get_model(str(agent_id)) or {}
        except Exception:
            return set()
        schema = dict(raw.get("schema") or {}) if isinstance(raw, dict) else {}
        return {str(eid) for eid in (schema.get("entities") or ()) if eid}

    def _root_config(root_id):
        root_id = str(root_id)
        # Engine.all_agent_configs is revision-invalidated RAM state. Candidate passive
        # observation must not open SQLite on every HA event merely to recover the root.
        engine_lock = getattr(manager.engine, "lock", None)
        if engine_lock is not None:
            with engine_lock:
                row = dict(getattr(manager.engine, "all_agent_configs", {}).get(root_id) or {})
        else:
            row = dict(getattr(manager.engine, "all_agent_configs", {}).get(root_id) or {})
        if row:
            return row
        return manager.store.get_agent_config(root_id)

    def _rebuild_candidate_dependency_index():
        mapping = {}
        for root_id in tuple(active_candidate_parents):
            root = _root_config(root_id)
            if not root:
                continue
            deps = {str(root.get("target_entity") or "")}
            deps.update(
                str(eid) for eid in (root.get("input_entities") or ())
                if isinstance(eid, str) and eid and eid != "*"
            )
            deps.update(_schema_entities(root_id))
            try:
                area = manager.engine.context.area_for(root.get("target_entity"))
                if area:
                    deps.update(
                        str(eid)
                        for eid in getattr(manager.engine.context.home, "area_sources", {}).get(area, ())
                    )
            except Exception:
                pass
            for generation in _shadow_generations(manager.store, root_id):
                candidate_id = generation.get("agent_id")
                if not candidate_id:
                    continue
                candidate = manager.store.get_agent_config(str(candidate_id)) or {}
                deps.update(
                    str(eid) for eid in (candidate.get("input_entities") or ())
                    if isinstance(eid, str) and eid and eid != "*"
                )
                deps.update(_schema_entities(candidate_id))
            deps.discard("")
            for entity_id in deps:
                mapping.setdefault(entity_id, set()).add(str(root_id))
        with passive_lock:
            candidate_dependency_roots.clear()
            candidate_dependency_roots.update(mapping)
        return sum(len(v) for v in mapping.values())

    def candidate_hot_active(agent_id):
        return str(agent_id) in active_candidate_parents

    _refresh_active_candidate_parents()
    _rebuild_candidate_dependency_index()

    def _root_runtime(root_id):
        return shadow_runtime.setdefault(str(root_id), {
            "previous_current": None,
            "bundle": None,
            "last_persist": 0.0,
            "last_queued": 0.0,
            "queued_decisions": {},
            "generation_state": {},
            "generation_cache_at": 0.0,
            "shadow_generations": None,
            "root_generation": None,
        })

    def invalidate_generation_cache(*_args, **_kwargs):
        # Candidate lineage mutations are rare. Invalidate all root caches immediately
        # instead of polling SQLite from every realtime inference.
        with manager.lock:
            manager.store._provenance_generation_revision = int(
                getattr(manager.store, "_provenance_generation_revision", 0)
            ) + 1
        _refresh_active_candidate_parents()
        _rebuild_candidate_dependency_index()
        try:
            from agent_candidates import refresh_candidate_ids_cache
            refresh_candidate_ids_cache(manager.store)
        except Exception:
            pass
        with manager.lock:
            active_edge_cache.clear()
            latest_generation_runtime.clear()
        for runtime in shadow_runtime.values():
            runtime["generation_cache_at"] = 0.0
            runtime["shadow_generations"] = None
            runtime["root_generation"] = None

    def _cached_generations(root_id):
        root_rt = _root_runtime(root_id)
        # Candidate lineage mutations are already wrapped below and invalidate this cache
        # synchronously. Do not poll the generation tables every 30 s for every ordinary
        # live agent merely to rediscover the common empty-Candidate state.
        if root_rt.get("shadow_generations") is not None:
            return root_rt.get("root_generation"), root_rt.get("shadow_generations") or []
        generations = _shadow_generations(manager.store, root_id)
        root_generation = _root_generation(manager.store, root_id) if generations else None
        root_rt["generation_cache_at"] = time.monotonic()
        root_rt["shadow_generations"] = generations
        root_rt["root_generation"] = root_generation
        return root_generation, generations

    def _decorate_result(root_rt, result, event_ts, current):
        state = root_rt["generation_state"].setdefault(result["generation_id"], {})
        previous_desired = state.get("desired")
        previous_current = state.get("current")
        if previous_desired is None or not _same_value({"target_property": "power", "deadband": .01,
                                                        "min_value": 0, "max_value": 1},
                                                       previous_desired, result["desired"]):
            state["desired_since_ts"] = event_ts
        result["desired_since_ts"] = float(state.get("desired_since_ts") or event_ts)
        state.update({"desired": result["desired"], "confidence": result.get("confidence"), "current": current,
                      "event_ts": event_ts, "previous_current": previous_current})
        return result

    def _bundle(
        root_agent, state_map, *, include_parent=True, event_id=None, event_ts=None,
        parent_observation=None, defer_summary=False,
    ):
        generation_revision = int(getattr(manager.store,'_provenance_generation_revision',0) or 0)
        current_job = getattr(manager,'candidate_shadow_current_job',None)
        current_job = current_job() if callable(current_job) else None
        expected_revision = (current_job or {}).get('generation_revision')
        if expected_revision is not None and int(expected_revision) != generation_revision:
            _evidence_gap(root_agent['id'],reason='generation_changed_during_observation')
            return None
        root_gen, shadow_generations = _cached_generations(root_agent["id"])
        # No Candidate means no A/B observation work at all. Live runtime telemetry is
        # already stored by Engine; candidate_generation_decisions exist only to compare
        # an actual alternative policy against its parent.
        if not root_gen or not shadow_generations:
            return None
        current = target_value((state_map or {}).get(root_agent["target_entity"]), root_agent["target_property"])
        try:
            current = float(current)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(current):
            return None
        event_ts = time.time() if event_ts is None else float(event_ts)
        event_id = str(uuid.uuid4()) if event_id is None else str(event_id)
        root_rt = _root_runtime(root_agent["id"])
        results = {}
        if include_parent:
            observed_root = _root_observation(
                manager, root_agent, root_gen, captured=parent_observation
            )
            if observed_root is not None:
                results[root_gen["generation_id"]] = _decorate_result(root_rt, observed_root, event_ts, current)
        temporal = shared_inference_temporal(_candidate_temporal(manager), event_ts)
        with shared_entity_observations(root_agent, state_map, temporal, event_ts):
            for generation in shadow_generations:
                observed = _predict_candidate(manager, generation, state_map, event_ts, temporal=temporal)
                if observed is not None:
                    results[generation["generation_id"]] = _decorate_result(root_rt, observed, event_ts, current)
        bundle = {
            "root_agent_id": str(root_agent["id"]), "event_id": event_id, "ts": event_ts,
            "current": current, "results": results,
        }
        # Current Candidate decision tiles are operational state, not historical queries.
        # Publish every inference to RAM even when the durable 30 s history heartbeat
        # decides that no SQLite row needs to be written.
        with manager.lock:
            if int(getattr(manager.store,'_provenance_generation_revision',0) or 0) != generation_revision:
                _evidence_gap(root_agent['id'],reason='generation_changed_during_observation')
                return None
            if defer_summary:
                try:
                    previous = root_rt.get('bundle')
                    # Binary equality is independent of a parent deadband or
                    # config. An outward-only change cannot be false early.
                    potential = str(root_agent.get('target_property')) != 'power' or any(
                        old and not _same_value(root_agent, old.get('desired'), current)
                        and _same_value(root_agent, result.get('desired'), current)
                        for gid,result in results.items()
                        for old in [((previous or {}).get('results') or {}).get(gid)])
                    if potential:
                        _increment_false_early(root_agent['id'], previous, bundle,
                            epochs={g['generation_id']:g.get('created_ts') for g in [root_gen,*shadow_generations]})
                except EvidenceBufferFull:
                    _evidence_gap(root_agent['id'], persistence=True, reason='evidence_buffer_full')
                    return None
            for gid, result in results.items():
                latest_generation_runtime[str(gid)] = {
                    "root_agent_id": str(root_agent["id"]),
                    "generation_id": str(gid),
                    "event_id": str(event_id),
                    "ts": float(event_ts),
                    "current": float(current),
                    "desired": float(result["desired"]),
                    "confidence": result.get("confidence"),
                    "model_revision": result.get("model_revision"),
                    "schema_revision": result.get("schema_revision"),
                }
        observed_shadow = any(str(generation.get('generation_id') or '') in results for generation in shadow_generations)
        if observed_shadow and current_job:
            # This boundary is publication to the visible tile RAM state, before
            # evidence persistence and false-early bookkeeping. Coalescing uses
            # the selected payload's own enqueue clock, never a newer event.
            queued = current_job.get('queued_perf')
            if type(queued) in (int, float) and 0 < queued <= time.perf_counter():
                TELEMETRY.observe('candidate_enqueue_to_decision', (time.perf_counter()-queued)*1000)
            for field, metric in (('event_receipts','candidate_deferred_event_to_decision'),
                                  ('websocket_receipts','ws_receive_to_candidate_decision')):
                completed = time.perf_counter()
                starts = [stamp for stamp in current_job.get(field, ())
                          if type(stamp) in (int,float) and math.isfinite(stamp) and 0 < stamp <= completed]
                if starts:
                    TELEMETRY.observe(metric, (completed-min(starts))*1000)
        bundle['_epochs'] = {g['generation_id']: g.get('created_ts') for g in [root_gen, *shadow_generations]}
        return bundle

    def _write_bundle(bundle):
        return _write_bundles([bundle])

    def _write_bundles(bundles):
        from sqlite_bulk_rows import insert_bounded_rows
        decisions = [bundle for bundle in bundles if bundle.get('kind') != 'false_early']
        for start in range(0, len(decisions), 32):
            with manager.store.lock, manager.store.conn() as c, c.storage_batch():
                insert_bounded_rows(c, """INSERT OR REPLACE INTO candidate_generation_decisions
                    (root_agent_id,generation_id,event_id,ts,current,desired,confidence,model_revision,schema_revision)""",
                    ((bundle["root_agent_id"], gid, bundle["event_id"], float(bundle["ts"]),
                      float(bundle["current"]), float(result["desired"]), result.get("confidence"),
                      result.get("model_revision"), result.get("schema_revision"))
                     for bundle in decisions[start:start+32] for gid,result in bundle["results"].items()), 9)
            for bundle in decisions[start:start+32]:
                decision_writes.acknowledge(bundle['event_id'], bundle)
        with manager.lock:
            for bundle in decisions:
                root_rt = _root_runtime(bundle["root_agent_id"])
                root_rt["last_persist"] = max(float(root_rt.get('last_persist') or 0), float(bundle["ts"]))
        groups = {}
        for bundle in bundles:
            if bundle.get('kind') == 'false_early':
                groups.setdefault(bundle['root_agent_id'], []).append(
                    (bundle['previous'], bundle['current_bundle'], bundle['token']))
        roots = list(groups)
        for start in range(0, len(roots), 4):
            selected = roots[start:start+4]
            with manager.candidate_summary_write_lock:
                # Fresh reads and all Python derivation precede Store/transaction.
                # Only these four counter updates share the reserved writer turn.
                prepared = [(root_id, _prepare_false_early_batch(root_id, groups[root_id]))
                            for root_id in selected]
                if any(value is not None for _, value in prepared):
                    with manager.store.lock, manager.store.conn() as c, c.storage_batch():
                        _counter_epoch_valid(c, {})  # Reserve before any counter mutation.
                        for root_id, value in prepared:
                            _persist_false_early_batch(root_id, groups[root_id], value, counter_connection=c)
            # A failing group retains every payload, including earlier SQL in
            # this transaction. Acknowledge only after the whole group committed.
            selected = set(selected)
            for bundle in bundles:
                if bundle.get('kind') == 'false_early' and bundle['root_agent_id'] in selected:
                    decision_writes.acknowledge('false-early:'+bundle['root_agent_id']+':'+bundle['event_id'], bundle)
            time.sleep(0)  # Yield to synchronous future-outcome updates between groups.

    decision_writes = DeferredEvidence(manager.store, _write_bundle, batch_writer=_write_bundles)

    def request_persistence():
        request = getattr(manager, 'request_candidate_shadow_persistence', None)
        if callable(request):
            request()
        else:
            decision_writes.flush()
    admission = dict(skipped=0, persistence_gaps=0, paused=False, reason=None,
                     last_gap_ts=None, last_root_agent_id=None, recoveries=0)

    def _evidence_gap(root_id, *, persistence=False, reason=None):
        # Do not extend a paired lead time/false-early comparison across a gap.
        # Already queued immutable observations remain available for exact retry.
        rt = _root_runtime(root_id)
        rt['bundle'] = None
        rt['generation_state'] = {}
        rt['last_candidate_attempt_monotonic'] = time.monotonic()
        with manager.lock:
            admission['persistence_gaps' if persistence else 'skipped'] += 1
            admission.update(paused=True, reason=reason or storage_status(manager.store).get('reason')
                             or 'evidence_buffer_full', last_gap_ts=time.time(),
                             last_root_agent_id=str(root_id))
        # The RAM diagnostic carries the aggregate; never enqueue an error event
        # for every rejected observation into the same saturated storage path.
        return dict(observation_gap=True, reason=admission['reason'])

    def _admit_observation(root_id, job=None):
        epoch = state_evidence_epoch(manager.engine)
        if epoch is None or (job is not None and job.get("state_evidence_epoch", epoch) != epoch):
            return _evidence_gap(root_id, reason="ha_state_evidence_gap")
        runtime = _root_runtime(root_id)
        previous_epoch = runtime.get("state_evidence_epoch")
        if previous_epoch is not None and previous_epoch != epoch:
            # There may have been no Candidate attempt while disconnected. Drop
            # the previous pair's continuity before accepting fresh evidence.
            runtime["bundle"] = None
            runtime["generation_state"] = {}
        runtime["state_evidence_epoch"] = epoch
        if decision_writes.full():
            # Worker-owned, bounded and subject to the existing retry cooldown.
            request_persistence()
            if decision_writes.full():
                return _evidence_gap(root_id)
        with manager.lock:
            if admission['paused']:
                admission['recoveries'] += 1
            admission.update(paused=False, reason=None)
        return None

    def persistence_snapshot():
        result = decision_writes.snapshot()
        writer = getattr(manager, 'candidate_shadow_persistence_writer', None)
        if writer is not None:
            result['writer'] = writer.snapshot()
        with manager.lock:
            result['admission'] = dict(admission)
            result['comparison_evidence_invalidations'] = summary_invalidations[0]
        result['transitions'] = transition_writes.snapshot()
        result['storage'] = storage_status(manager.store)
        return result

    def _persist_bundle(bundle, force=False):
        if not bundle:
            return False
        root_rt = _root_runtime(bundle["root_agent_id"])
        now = float(bundle["ts"])
        should = bool(force or now - float(root_rt.get("last_queued") or 0.0) >= DECISION_HEARTBEAT_SECONDS)
        previous = root_rt.get("queued_decisions") or {}
        if not should:
            for gid, result in bundle["results"].items():
                old = previous.get(gid)
                if old is None or old.get("desired") != result.get("desired") or old.get("current") != bundle.get("current"):
                    should = True
                    break
                old_conf, new_conf = old.get("confidence"), result.get("confidence")
                if ((old_conf is None) != (new_conf is None)
                        or (old_conf is not None and new_conf is not None and abs(float(old_conf) - float(new_conf)) >= .02)):
                    should = True
                    break
                if old.get("model_revision") != result.get("model_revision") or old.get("schema_revision") != result.get("schema_revision"):
                    should = True
                    break
        if not should:
            return False
        # Freeze only the persisted fields. The retry must never re-run Candidate
        # inference against newer state or retain mutable policy result metadata.
        decision_writes.submit(bundle["event_id"], {
            "root_agent_id": bundle["root_agent_id"], "event_id": bundle["event_id"],
            "ts": now, "current": bundle["current"],
            "results": {gid: {name: result.get(name) for name in
                ("desired", "confidence", "model_revision", "schema_revision")}
                for gid, result in bundle["results"].items()},
        })
        root_rt["last_queued"] = now
        root_rt["queued_decisions"] = {
            gid: {"current": bundle["current"], "desired": result.get("desired"), "confidence": result.get("confidence"),
                  "model_revision": result.get("model_revision"), "schema_revision": result.get("schema_revision")}
            for gid, result in bundle["results"].items()
        }
        request_persistence()
        return True

    def _increment_false_early(root_id, previous_bundle, current_bundle, *, token=None, epochs=None):
        if not previous_bundle or not current_bundle or previous_bundle.get("current") != current_bundle.get("current"):
            return
        previous_results = previous_bundle.get('results') or {}
        if not any(previous_results.get(gid) and
                   previous_results[gid].get('desired') != result.get('desired')
                   for gid, result in (current_bundle.get('results') or {}).items()):
            # With no changed observed prediction, neither side can have
            # returned from a false-early excursion. No lifecycle/permission
            # state is cached: a possible transition still reads fresh SQL.
            return
        if token is None and callable(getattr(manager, 'request_candidate_shadow_persistence', None)):
            def freeze(bundle):
                return dict(current=bundle['current'], results={gid:dict(
                    desired=result['desired'], additional_signal=dict(applied=bool(
                        (result.get('additional_signal') or {}).get('applied'))))
                    for gid,result in bundle['results'].items()})
            with manager.lock:
                false_early_sequence[0] += 1
                decision_writes.submit('false-early:'+str(root_id)+':'+current_bundle['event_id'], dict(
                    kind='false_early', root_agent_id=str(root_id), event_id=current_bundle['event_id'],
                    ts=current_bundle['ts'], results={}, previous=freeze(previous_bundle),
                    current_bundle=freeze(current_bundle), token=dict(epochs=epochs or {}, session=false_early_session,
                                                                    sequence=false_early_sequence[0])))
            request_persistence()
            return
        with manager.candidate_summary_write_lock:
            return _apply_false_early(root_id, previous_bundle, current_bundle, token)

    def _apply_false_early(root_id, previous_bundle, current_bundle, token):
        return _apply_false_early_batch(root_id, [(previous_bundle, current_bundle, token)])

    def _apply_false_early_batch(root_id, observations):
        return _persist_false_early_batch(root_id, observations, _prepare_false_early_batch(root_id, observations))

    def _prepare_false_early_batch(root_id, observations):
        edge = _active_comparison_edge(manager, root_id)
        if not edge:
            summary_invalidations[0] += sum(bool(row[2]) for row in observations)
            return
        parent_gid, child_gid = edge["parent_generation_id"], edge["child_generation_id"]
        agent = manager.store.get_agent_config(edge["parent_agent_id"]) or manager.store.get_agent_config(root_id)
        existing = _comparison_row(manager.store, parent_gid, child_gid)
        summary = {**_blank_summary(), **_json((existing or {}).get("summary_json"), _blank_summary())}
        cursor = summary.get('_false_early_cursor') or {}
        epochs, last_token, changed = {}, None, False
        generation_ids = list(dict.fromkeys(gid for _,_,token in observations
                              for gid in ((token or {}).get('epochs') or {})))
        for start in range(0, len(generation_ids), 256):
            selected = generation_ids[start:start+256]
            query = 'SELECT '+','.join('(SELECT created_ts FROM agent_candidate_generations WHERE generation_id=?)' for _ in selected)
            with manager.store.conn() as c:
                values = c.execute(query, selected).fetchone()
            epochs.update(zip(selected, values))
        for previous_bundle, current_bundle, token in observations:
            valid = True
            for gid, created in ((token or {}).get('epochs') or {}).items():
                if epochs.get(gid) is None or epochs[gid] != created:
                    valid = False
            prev_parent = previous_bundle['results'].get(parent_gid)
            prev_child = previous_bundle['results'].get(child_gid)
            now_parent = current_bundle['results'].get(parent_gid)
            now_child = current_bundle['results'].get(child_gid)
            if not valid or not all((prev_parent,prev_child,now_parent,now_child)):
                summary_invalidations[0] += int(bool(token))
                continue
            if token and cursor.get('session') == token['session'] and int(cursor.get('sequence') or 0) >= token['sequence']:
                continue
            current = current_bundle['current']
            parent_false = (not _same_value(agent, prev_parent['desired'], current)
                            and _same_value(agent, now_parent['desired'], current))
            child_false = (not _same_value(agent, prev_child['desired'], current)
                           and _same_value(agent, now_child['desired'], current))
            if (prev_child.get('additional_signal') or {}).get('applied'):
                child_false = False
            if not parent_false and not child_false:
                continue
            summary['live_false_early'] = int(summary.get('live_false_early') or 0) + int(parent_false)
            summary['candidate_false_early'] = int(summary.get('candidate_false_early') or 0) + int(child_false)
            changed, last_token = True, token
            if token:
                cursor = token
        if not changed:
            return None
        return edge, summary, last_token

    def _persist_false_early_batch(root_id, observations, prepared, *, counter_connection=None):
        if prepared is None:
            return
        edge, summary, last_token = prepared
        if last_token:
            persisted = _persist_summary(manager, edge, summary, false_early_token=last_token,
                                         false_early_root=root_id, counter_connection=counter_connection)
            if persisted is False:
                summary_invalidations[0] += len(observations)
        else:
            _persist_summary(manager, edge, summary)

    def after_live_process(agent, state_map):
        # This extension is authoritative for Candidate Shadow runtime; the older Candidate
        # wrapper is intentionally not called, avoiding duplicate policy inference and
        # duplicate A/B samples. Deferred execution supplies the exact parent observation
        # captured before a newer Live inference can overwrite Engine.runtime.
        root_rt = _root_runtime(agent["id"])
        current_job = getattr(manager, "candidate_shadow_current_job", None)
        current_job = current_job() if callable(current_job) else None
        gap = _admit_observation(agent['id'], current_job)
        if gap:
            return gap
        previous_bundle = root_rt.get("bundle")
        deferred_summary = callable(getattr(manager, 'request_candidate_shadow_persistence', None))
        bundle = _bundle(
            agent, state_map,
            event_ts=(current_job or {}).get("context_ts"),
            parent_observation=(current_job or {}).get("parent_observation"),
            defer_summary=deferred_summary,
        )
        if not bundle:
            return None
        _cached_active_edge(agent["id"])  # Candidate worker owns cold lineage reads.
        root_rt["bundle"] = bundle
        root_rt["previous_current"] = bundle["current"]
        try:
            observed_revision = int(getattr(manager.engine._inference_tls, "state_revision"))
        except Exception:
            observed_revision = int(getattr(manager.engine, "state_revision", 0) or 0)
        root_rt["last_candidate_observed_revision"] = observed_revision
        root_rt["last_candidate_observed_monotonic"] = time.monotonic()
        try:
            _persist_bundle(bundle, force=False)
            if not deferred_summary:
                _increment_false_early(agent["id"], previous_bundle, bundle)
        except (EvidenceBufferFull, StoragePressure) as exc:
            return _evidence_gap(agent['id'], persistence=True, reason=getattr(exc, 'reason', None))
        return bundle

    def _cached_active_edge(root_id):
        root_id = str(root_id)
        with manager.lock:
            if root_id in active_edge_cache:
                value = active_edge_cache[root_id]
                return dict(value) if value else None
        value = _active_comparison_edge(manager, root_id)
        with manager.lock:
            active_edge_cache[root_id] = dict(value) if value else None
        return dict(value) if value else None

    def persist_transition(payload):
        edge = payload['edge']
        with manager.candidate_summary_write_lock, manager.store.lock, manager.store.conn() as c:
            if payload.get('deferred') and not _counter_epoch_valid(c, payload.get('epochs')):
                summary_invalidations[0] += 1
                return False
            before = c.total_changes
            c.execute(
                """INSERT OR IGNORE INTO candidate_generation_pairs
                   (root_agent_id,parent_generation_id,child_generation_id,prediction_event_id,prediction_ts,
                    outcome_ts,outcome,parent_prediction,child_prediction,parent_confidence,child_confidence,
                    parent_correct,child_correct,paired_result,evidence_kind,calibration_eligible,dependency_cluster,
                    calibration_outcome,calibration_parent_correct,calibration_child_correct,calibration_source_id,
                    parent_lead_seconds,child_lead_seconds,lead_gain_seconds,objective_outcome,objective_source)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                payload['values'],
            )
            inserted = c.total_changes > before
            if payload.get('deferred'):
                if inserted:
                    _apply_pair_to_summary(manager, edge, payload['summary'], connection=c,
                        epochs=payload.get('epochs'), root_id=payload['values'][0])
        if not payload.get('deferred') and inserted:
            _apply_pair_to_summary(manager, edge, payload['summary'])
        if payload.get('deferred'):
            callback = getattr(manager, 'candidate_pair_persisted', None)
            if callable(callback):
                callback(payload['values'])
        return inserted

    transition_writes = DeferredEvidence(manager.store, persist_transition)

    def _before_live_process(agent, state_map):
        root_rt = _root_runtime(agent["id"])
        previous_current = root_rt.get("previous_current")
        if previous_current is None:
            return None
        target_state = (state_map or {}).get(agent["target_entity"])
        current = target_value(target_state, agent["target_property"])
        try:
            current = float(current)
        except (TypeError, ValueError):
            return None
        threshold = max(.01, float(agent.get("deadband") or 0.0) * .05)
        if abs(float(previous_current) - current) <= threshold:
            return None
        try:
            if manager.engine.own_command_echo(agent, target_state, current):
                return None
        except Exception:
            pass
        if callable(getattr(manager, 'request_candidate_shadow_persistence', None)):
            # Warmed by the Candidate worker; a lifecycle cache miss cannot perform
            # SQLite reads before a Live decision. Missing evidence remains a gap.
            with manager.lock:
                edge = active_edge_cache.get(str(agent['id']))
            if edge is None:
                return None
        else:
            edge = _cached_active_edge(agent["id"])
        bundle = root_rt.get("bundle")
        if not edge or not bundle:
            return None
        parent = bundle["results"].get(edge["parent_generation_id"])
        child = bundle["results"].get(edge["child_generation_id"])
        if not parent or not child:
            # One side did not actually run for this context. Missing evidence stays a gap.
            return None
        _persist_bundle(bundle, force=True)
        outcome_ts = _outcome_ts(target_state)
        outcome = 1.0 if str(agent.get("target_property")) == "power" and current >= .5 else 0.0 if str(agent.get("target_property")) == "power" else current
        p_ok = _same_value(agent, parent["desired"], outcome)
        c_ok = _same_value(agent, child["desired"], outcome)
        evidence = _transition_evidence(target_state, agent.get("target_entity"), outcome_ts)
        # Preserve the observed outcome/correctness and calibration columns. The
        # explicit daylight objective is a separately named comparison criterion.
        from additional_signal import goal_transition
        signal = child.get("additional_signal") or {}
        objective, objective_source = None, None
        if (signal.get("purpose") == "avoid_bright_on" and signal.get("need") in (True, False)
                and not ((target_state.get("context") or {}).get("user_id") or target_state.get("context_user_id"))
                and outcome_ts <= float(signal.get("valid_until") or 0)
                and float(previous_current) < .5 and outcome >= .5):
            objective, objective_source = goal_transition(signal, outcome,
                manual=bool((target_state.get("context") or {}).get("user_id")
                            or target_state.get("context_user_id")))
            if objective_source == "observed_action" and signal.get("need") is True:
                objective_source = "dark_observed_action"
        if c_ok and not p_ok:
            paired_result = "child_win"
        elif p_ok and not c_ok:
            paired_result = "parent_win"
        elif p_ok and c_ok:
            paired_result = "both_correct"
        else:
            paired_result = "both_wrong"
        parent_lead = child_lead = lead_gain = None
        if is_fast_target(agent):
            if p_ok:
                parent_lead = min(30.0, max(0.0, outcome_ts - float(parent.get("desired_since_ts") or bundle["ts"])))
            if c_ok:
                child_lead = min(30.0, max(0.0, outcome_ts - float(child.get("desired_since_ts") or bundle["ts"])))
            if parent_lead is not None and child_lead is not None:
                lead_gain = child_lead - parent_lead
        values = (
            str(agent["id"]), edge["parent_generation_id"], edge["child_generation_id"],
            bundle["event_id"], float(bundle["ts"]), float(outcome_ts), float(outcome),
            float(parent["desired"]), float(child["desired"]), parent.get("confidence"), child.get("confidence"),
            int(p_ok), int(c_ok), paired_result, evidence["evidence_kind"],
            int(evidence["calibration_eligible"]), evidence["dependency_cluster"],
            float(outcome) if evidence["calibration_eligible"] else None,
            int(p_ok) if evidence["calibration_eligible"] else None,
            int(c_ok) if evidence["calibration_eligible"] else None,
            (bundle["event_id"] if evidence["calibration_eligible"] else None),
            parent_lead, child_lead, lead_gain, objective, objective_source,
        )
        payload = dict(edge=edge, values=values, summary={
            "parent_correct": int(p_ok), "child_correct": int(c_ok),
            "outcome": float(outcome), "parent_lead_seconds": parent_lead,
            "child_lead_seconds": child_lead,
        })
        if callable(getattr(manager, 'request_candidate_shadow_persistence', None)):
            payload.update(deferred=True, epochs=bundle.get('_epochs') or {})
            key = 'transition:' + ':'.join(map(str, (edge['parent_generation_id'],
                edge['child_generation_id'], bundle['event_id'], outcome_ts)))
            transition_writes.submit(key, payload)
            manager.request_candidate_shadow_persistence()
            # A receipt is not committed evidence; EpisodeEvaluator runs on the writer.
            return None
        return persist_transition(payload)

    def before_live_process(agent, state_map):
        try:
            return _before_live_process(agent, state_map)
        except (EvidenceBufferFull, StoragePressure) as exc:
            _evidence_gap(agent['id'], persistence=True, reason=getattr(exc, 'reason', None))
            return None

    def _pending_generation(generation_id, start, end):
        return {bundle['event_id']: float(bundle['ts'])
                for bundle in decision_writes.retained_payloads()
                if generation_id in bundle['results'] and start <= float(bundle['ts']) <= end}

    def generation_history(ref, start, end):
        generation = _generation(manager.store, generation_id=ref) or _generation(manager.store, agent_id=ref)
        if not generation:
            raise ValueError("Candidate generation not found")
        start, end = float(start), float(end)
        if end < start:
            start, end = end, start
        pending = _pending_generation(generation['generation_id'], start, end)
        with manager.store.conn() as c:
            rows = [dict(r) for r in c.execute(
                """SELECT root_agent_id,generation_id,event_id,ts,current,desired,confidence,model_revision,schema_revision
                   FROM candidate_generation_decisions WHERE generation_id=? AND ts>=? AND ts<=? ORDER BY ts""",
                (generation["generation_id"], start, end),
            ).fetchall()]
        pending.update(_pending_generation(generation['generation_id'], start, end))
        gaps = []
        cursor = start
        for row in rows:
            ts = float(row["ts"])
            if ts - cursor > DECISION_STALE_SECONDS:
                gaps.append({"start": cursor, "end": ts, "reason": "generation_not_observed"})
            cursor = max(cursor, ts)
        if end - cursor > DECISION_STALE_SECONDS:
            gaps.append({"start": cursor, "end": end, "reason": "generation_not_observed"})
        if not rows and end > start:
            gaps = [{"start": start, "end": end, "reason": "generation_not_observed"}]
        if pending:
            gaps.append({'start': min(pending.values()), 'end': end,
                         'reason': 'evidence_persistence_pending'})
        return {
            "root_agent_id": generation["root_agent_id"],
            "generation_id": generation["generation_id"],
            "start": start, "end": end, "points": rows, "gaps": gaps,
            "desired_source": "observed_candidate_generation_shadow_runtime",
            "desired_semantics": "prediction actually observed from this exact generation at that timestamp",
            "policy_replay_used": False,
            "stale_after_seconds": DECISION_STALE_SECONDS,
            "pending_evidence_count": len(pending),
            "evidence_persistence_pending": bool(pending),
        }

    def generation_decision_read(ref, timestamp):
        generation = _generation(manager.store, generation_id=ref) or _generation(manager.store, agent_id=ref)
        if not generation:
            return {'decision': None, 'pending': False}
        timestamp = float(timestamp)
        pending = _pending_generation(generation['generation_id'], float('-inf'), timestamp)
        with manager.store.conn() as c:
            row = c.execute(
                """SELECT * FROM candidate_generation_decisions
                   WHERE generation_id=? AND ts<=? ORDER BY ts DESC LIMIT 1""",
                (generation["generation_id"], timestamp),
            ).fetchone()
        pending.update(_pending_generation(generation['generation_id'], float('-inf'), timestamp))
        # A newer accepted observation must not be replaced by the previous
        # durable Desired in Correct. Return a gap until the writer commits it.
        # Reads on both sides also cover a commit concurrent with this SELECT.
        if pending and (not row or max(pending.values()) >= float(row['ts'])):
            return {'decision': None, 'pending': True}
        if not row or timestamp - float(row["ts"]) > DECISION_STALE_SECONDS:
            return {'decision': None, 'pending': False}
        return {'decision': dict(row), 'pending': False}

    def generation_decision_at(ref, timestamp):
        return generation_decision_read(ref, timestamp)['decision']

    def generation_comparison(ref):
        child = _generation(manager.store, generation_id=ref) or _generation(manager.store, agent_id=ref)
        if not child or not child.get("parent_generation_id"):
            return None
        row = _comparison_row(manager.store, child["parent_generation_id"], child["generation_id"])
        summary = _json((row or {}).get("summary_json"), _blank_summary())
        with manager.store.conn() as c:
            pairs = int(c.execute(
                """SELECT COUNT(*) FROM candidate_generation_pairs
                   WHERE parent_generation_id=? AND child_generation_id=?""",
                (child["parent_generation_id"], child["generation_id"]),
            ).fetchone()[0])
        return {
            "root_agent_id": child["root_agent_id"], "parent_generation_id": child["parent_generation_id"],
            "child_generation_id": child["generation_id"], "pairs": pairs, "summary": summary,
            "contract": "same_prediction_event_same_future_outcome",
        }

    def align_candidate_shadow_event_timestamp(root_id, event_id, old_ts, new_ts):
        root_id = str(root_id)
        event_id = str(event_id)
        old_ts = float(old_ts)
        new_ts = float(new_ts)
        changed = 0
        with manager.lock:
            for row in latest_generation_runtime.values():
                if (
                    str(row.get("root_agent_id") or "") == root_id
                    and str(row.get("event_id") or "") == event_id
                    and abs(float(row.get("ts") or 0.0) - old_ts) <= 1e-6
                ):
                    row["ts"] = new_ts
                    changed += 1
            root_rt = shadow_runtime.get(root_id)
            if root_rt is not None:
                for state in (root_rt.get("generation_state") or {}).values():
                    try:
                        if abs(float(state.get("desired_since_ts")) - old_ts) <= 1e-6:
                            state["desired_since_ts"] = new_ts
                    except (TypeError, ValueError):
                        pass
                try:
                    if abs(float(root_rt.get("last_persist") or 0.0) - old_ts) <= 1e-6:
                        root_rt["last_persist"] = new_ts
                except (TypeError, ValueError):
                    pass
        return changed

    def _latest_shadow(generation_id):
        """Return the last actually observed decision, even when it is no longer fresh.

        Candidate card tiles are a last-known-state display. Freshness is reported
        separately and must never erase the last real decision from the UI.
        """
        gid = str(generation_id)
        with manager.lock:
            hot = dict(latest_generation_runtime.get(gid) or {})
        if hot:
            return hot
        # Restart compatibility: one cold read restores the last observed decision to RAM.
        # Normal 1 s polling remains RAM-only after this warm-up.
        with manager.store.conn() as c:
            row = c.execute(
                """SELECT * FROM candidate_generation_decisions
                   WHERE generation_id=? ORDER BY ts DESC LIMIT 1""",
                (gid,),
            ).fetchone()
        if not row:
            return None
        row = dict(row)
        with manager.lock:
            latest_generation_runtime[gid] = dict(row)
        return row

    def candidate_live_runtime_snapshots():
        """Return Candidate decision tiles from RAM on the normal polling path."""
        now = time.time()
        engine_lock = getattr(manager.engine, "lock", None)
        if engine_lock is not None:
            with engine_lock:
                state_map = dict(getattr(manager.engine, "state_map", {}) or {})
                roots_hot = {
                    str(k): dict(v) for k, v in getattr(manager.engine, "all_agent_configs", {}).items()
                }
        else:
            state_map = dict(getattr(manager.engine, "state_map", {}) or {})
            roots_hot = {
                str(k): dict(v) for k, v in getattr(manager.engine, "all_agent_configs", {}).items()
            }
        snapshots = []
        for root_id in tuple(active_candidate_parents):
            root = roots_hot.get(str(root_id)) or _root_config(root_id)
            if not root:
                continue
            current = target_value(state_map.get(root.get("target_entity")), root.get("target_property"))
            try:
                current = None if current is None else float(current)
                if current is not None and not math.isfinite(current):
                    current = None
            except (TypeError, ValueError):
                current = None
            root_gen, generations = _cached_generations(root_id)
            root_gid = str((root_gen or {}).get("generation_id") or "")
            parent_hot = _latest_shadow(root_gid) if root_gid else None
            parent_hot = dict(parent_hot or {})
            parent_fresh = bool(
                parent_hot
                and now - float(parent_hot.get("ts") or 0.0) <= DECISION_STALE_SECONDS
            )
            for generation in generations:
                gid = str(generation.get("generation_id") or "")
                child = dict(_latest_shadow(gid) or {})
                fresh = bool(child and now - float(child.get("ts") or 0.0) <= DECISION_STALE_SECONDS)
                paired = bool(
                    parent_hot
                    and child
                    and parent_hot.get("event_id") == child.get("event_id")
                )
                snapshots.append({
                    "generation_id": gid,
                    "candidate_id": generation.get("agent_id"),
                    "root_agent_id": str(root_id),
                    "target_property": root.get("target_property"),
                    "shadow_current": current,
                    # Cards intentionally show the last actually observed decisions.
                    # Freshness is metadata only; it never blanks a real last decision.
                    "parent_desired": parent_hot.get("desired") if parent_hot else None,
                    "parent_confidence": parent_hot.get("confidence") if parent_hot else None,
                    "parent_shadow_timestamp": float(parent_hot.get("ts")) if parent_hot else None,
                    "parent_decision_fresh": parent_fresh,
                    "parent_decision_paired": paired,
                    "candidate_desired": child.get("desired") if child else None,
                    "candidate_confidence": child.get("confidence") if child else None,
                    "candidate_decision_fresh": fresh,
                    "shadow_timestamp": float(child.get("ts")) if child else None,
                    "live_snapshot_ts": now,
                    "read_source": "ram_candidate_runtime",
                })
        return snapshots

    def _decorate_status(result):
        if not result:
            return result
        gid = result.get("generation_id")
        latest = _latest_shadow(gid) if gid else None
        latest_fresh = bool(
            latest
            and time.time() - float(latest.get("ts") or 0.0) <= DECISION_STALE_SECONDS
        )
        result["shadow_active"] = latest_fresh
        result["shadow_timestamp"] = latest.get("ts") if latest else None
        result["shadow_current"] = latest.get("current") if latest else None
        result["candidate_desired"] = latest.get("desired") if latest else None
        result["candidate_confidence"] = latest.get("confidence") if latest else None
        result["candidate_decision_fresh"] = latest_fresh
        result["shadow_model_revision"] = latest.get("model_revision") if latest else None
        result["shadow_schema_revision"] = latest.get("schema_revision") if latest else None
        if gid:
            comp = generation_comparison(gid)
            if comp:
                result["paired_comparison"] = comp
        return result

    def status(parent_id):
        return _decorate_status(original_status(parent_id))

    def list_status():
        return [_decorate_status(dict(item)) for item in (original_list_status() or []) if item]

    def lineage_status(ref):
        result = original_lineage_status(ref) if original_lineage_status is not None else None
        return _decorate_status(result)

    def _queue_passive_root(
        root_id, revision, *, delay_seconds=0.35, wake=True, force_observe=False,
        event_received_perf=None,
    ):
        root_id = str(root_id)
        with passive_lock:
            previous = passive_pending.get(root_id) or {}
            trigger_perf = previous.get("event_received_perf")
            if event_received_perf is not None:
                try:
                    trigger_perf = float(event_received_perf)
                except (TypeError, ValueError):
                    trigger_perf = previous.get("event_received_perf")
            passive_pending[root_id] = {
                "revision": max(int(previous.get("revision") or 0), int(revision or 0)),
                "due": min(
                    float(previous.get("due") or (time.monotonic() + delay_seconds)),
                    time.monotonic() + max(0.0, float(delay_seconds)),
                ),
                # A heartbeat must be allowed to observe the same state revision again.
                # Revision dedupe is correct for duplicate state_changed requests, but it
                # must not suppress the periodic freshness observation itself.
                "force_observe": bool(previous.get("force_observe")) or bool(force_observe),
                "event_received_perf": trigger_perf,
            }
        if wake:
            manager.wake_event.set()

    def _observe_passive_root(
        root_id, revision, *, force_observe=False, event_received_perf=None
    ):
        root_id = str(root_id)
        inference_started = time.perf_counter()
        if root_id not in active_candidate_parents:
            return False
        root_rt = _root_runtime(root_id)
        if (
            not force_observe
            and int(root_rt.get("last_candidate_observed_revision") or 0) >= int(revision or 0)
        ):
            return False
        root_rt["last_candidate_attempt_monotonic"] = time.monotonic()
        if _admit_observation(root_id):
            return False
        root = _root_config(root_id)
        if not root:
            return False
        with manager.engine.lock:
            state_map = dict(manager.engine.state_map)
            current_revision = int(getattr(manager.engine, "state_revision", 0) or 0)
        event_id = f"candidate-passive:{uuid.uuid4()}"
        bundle = _bundle(
            root, state_map, include_parent=False,
            event_id=event_id, event_ts=time.time(),
        )
        if not bundle or not bundle.get("results"):
            return False
        completed_perf = time.perf_counter()
        TELEMETRY.observe(
            "candidate_inference",
            max(0.0, (completed_perf - inference_started) * 1000.0),
        )
        if event_received_perf is not None:
            try:
                event_received_perf = float(event_received_perf)
            except (TypeError, ValueError):
                event_received_perf = None
        if event_received_perf is not None and event_received_perf <= completed_perf:
            TELEMETRY.observe(
                "candidate_event_to_decision",
                max(0.0, (completed_perf - event_received_perf) * 1000.0),
            )
        try:
            _persist_bundle(bundle, force=True)
        except (EvidenceBufferFull, StoragePressure) as exc:
            _evidence_gap(root_id, persistence=True, reason=getattr(exc, 'reason', None))
            return False
        root_rt["last_candidate_observed_revision"] = max(int(revision or 0), current_revision)
        root_rt["last_candidate_observed_monotonic"] = time.monotonic()
        root_rt["last_passive_bundle"] = bundle
        # This is hot observability, not an audit event. Persisting one SQLite event per
        # 30 s heartbeat would create thousands of rows/day with multiple Candidates.
        # Keep bounded counters in RAM; errors still use the existing durable event path.
        root_rt["passive_observations"] = int(root_rt.get("passive_observations") or 0) + 1
        root_rt["last_passive_event_id"] = event_id
        root_rt["last_passive_generation_count"] = len(bundle.get("results") or {})
        return True

    def candidate_shadow_wait_seconds(maximum):
        # An event wake can arrive before the 350 ms coalescing/500 ms realtime
        # quiet period ends. Wake again at that deadline, not the idle 3 s poll.
        # This only reads bounded RAM queues; heartbeat and storage admission
        # remain in the normal worker drain.
        now = time.monotonic()
        with passive_lock:
            due = min((float(row.get("due") or now) for row in passive_pending.values()),
                      default=None)
        if due is None:
            return maximum
        last_event = float(getattr(manager.engine, "last_event_monotonic", 0.0) or 0.0)
        quiet_until = last_event + 0.50 if last_event else now
        return min(float(maximum), max(0.001, max(due, quiet_until) - now))

    def drain_candidate_shadow_events(*, force=False, max_roots=2):
        now = time.monotonic()
        # Candidate heartbeat is low-priority evidence work, so a fresh realtime event may
        # defer it briefly. It must not be starved indefinitely by a busy Home Assistant,
        # though: once any active Candidate would exceed the bounded freshness budget,
        # allow one worker-side heartbeat even while unrelated realtime traffic continues.
        last_event = float(getattr(manager.engine, "last_event_monotonic", 0.0) or 0.0)
        freshness_due = False
        for root_id in tuple(active_candidate_parents):
            rt = _root_runtime(root_id)
            last_activity = max(
                float(rt.get("last_candidate_observed_monotonic") or 0.0),
                float(rt.get("last_candidate_attempt_monotonic") or 0.0),
            )
            if last_activity <= 0.0 or now - last_activity >= DECISION_HEARTBEAT_MAX_DEFER_SECONDS:
                freshness_due = True
                break
        if (
            not force
            and not freshness_due
            and last_event
            and now - last_event < 0.50
        ):
            return 0
        # A 30 s heartbeat keeps persistent Candidate Shadow fresh even while Parent is
        # paused or no relevant HA entity changes. Normal Parent inference updates the
        # same monotonic timestamp and therefore suppresses this fallback.
        current_revision = int(getattr(manager.engine, "state_revision", 0) or 0)
        for root_id in tuple(active_candidate_parents):
            rt = _root_runtime(root_id)
            last_activity = max(
                float(rt.get("last_candidate_observed_monotonic") or 0.0),
                float(rt.get("last_candidate_attempt_monotonic") or 0.0),
            )
            if now - last_activity >= DECISION_HEARTBEAT_SECONDS:
                # We are already on the Candidate worker. Do not self-signal the wake
                # event or an untrained/temporarily unavailable Candidate could spin.
                _queue_passive_root(
                    root_id, current_revision, delay_seconds=0.0, wake=False,
                    force_observe=True,
                )

        ready = []
        with passive_lock:
            for root_id, pending in list(passive_pending.items()):
                if force or float(pending.get("due") or 0.0) <= now:
                    ready.append((
                        root_id,
                        int(pending.get("revision") or 0),
                        bool(pending.get("force_observe")),
                        pending.get("event_received_perf"),
                    ))
                    passive_pending.pop(root_id, None)
                    if len(ready) >= max(1, int(max_roots)):
                        break
        completed = 0
        for root_id, revision, force_observe, event_received_perf in ready:
            completed += int(_observe_passive_root(
                root_id, revision, force_observe=force_observe,
                event_received_perf=event_received_perf,
            ))
        return completed

    def candidate_state_changed(next_handler, data):
        result = next_handler(data)
        if result is False:
            return result
        entity_id = str((data or {}).get("entity_id") or "")
        if not entity_id:
            return result
        with manager.engine.lock:
            revision = int(getattr(manager.engine, "state_revision", 0) or 0)
            event_received_perf = getattr(manager.engine, "last_event_received", None)
        with passive_lock:
            roots = tuple(candidate_dependency_roots.get(entity_id, ()))
        for root_id in roots:
            _queue_passive_root(
                root_id, revision, event_received_perf=event_received_perf
            )
        return result

    def build_state_changed(next_handler):
        return lambda data: candidate_state_changed(next_handler, data)

    def maintenance():
        request_persistence()
        deferred_shadow.drain(max_roots=4)
        # Runtime evidence is never synthesized from history. Passive observations use
        # only the live websocket-backed state map and run on the Candidate worker, never
        # on the websocket callback or HTTP thread.
        drain_candidate_shadow_events()
        return original_maintenance()

    def do_get(http):
        parts = urlsplit(http.path)
        path = parts.path
        tokens = path.strip("/").split("/")
        if len(tokens) == 4 and tokens[0] == "api" and tokens[1] == "candidate-generations" and tokens[3] in ("history", "comparison"):
            if not http.require_trusted_client() or not http.require_runtime():
                return
            ref = unquote(tokens[2])
            try:
                if tokens[3] == "comparison":
                    result = generation_comparison(ref)
                    if result is None:
                        return http.send_json(404, {"error": "Candidate generation comparison not found"})
                    return http.send_json(200, result)
                query = parse_qs(parts.query)
                now = time.time()
                start = float((query.get("start") or [now - 3600.0])[0])
                end = float((query.get("end") or [now])[0])
                return http.send_json(200, generation_history(ref, start, end))
            except (TypeError, ValueError) as exc:
                return http.send_json(404, {"error": str(exc)})
        return original_get(http)

    # Keep generation discovery event-invalidated. This avoids both stale Candidate
    # visibility and a generation-table query on every live inference.
    # Conservative Correct/Teach can finish synchronously inside _start_build:
    # queued -> building -> comparing/offline_blocked without ever passing through
    # _finish_build_if_ready. Candidate-live polling may have cached an empty generation
    # list while that build was running, so _start_build must invalidate the same runtime
    # caches as asynchronous build completion or the new Candidate will never observe HA
    # events until restart.
    for method_name in (
        "enqueue", "spawn_child", "discard", "promote",
        "_create_candidate", "_delete_candidate", "_start_build", "_finish_build_if_ready",
    ):
        original = getattr(manager, method_name, None)
        if not callable(original):
            continue
        def wrapped(*args, __original=original, **kwargs):
            result = __original(*args, **kwargs)
            invalidate_generation_cache()
            return result
        setattr(manager, method_name, wrapped)
    manager.invalidate_candidate_shadow_cache = invalidate_generation_cache
    manager.candidate_hot_active = candidate_hot_active
    manager.candidate_hot_active_count = lambda: len(active_candidate_parents)

    manager.before_live_process = before_live_process
    manager.after_live_process = after_live_process
    manager.defer_candidate_shadow = deferred_shadow.enqueue
    manager.drain_deferred_candidate_shadow = deferred_shadow.drain
    manager.candidate_shadow_temporal = deferred_shadow.current_temporal
    manager.candidate_shadow_home_provider = deferred_shadow.current_home_provider
    manager.candidate_shadow_current_job = deferred_shadow.current_job
    manager.candidate_shadow_async_diagnostics = deferred_shadow.diagnostics
    manager.candidate_shadow_async = deferred_shadow
    def flush_candidate_evidence(*, force=False, limit=4):
        count = decision_writes.flush(force=force, limit=limit)
        return count + transition_writes.flush(force=force, limit=limit)

    manager.flush_candidate_shadow_decisions = flush_candidate_evidence
    manager.candidate_shadow_decision_writes = decision_writes
    manager.candidate_shadow_transition_writes = transition_writes
    manager.candidate_summary_pending = lambda root_id=None: decision_writes.has_pending_prefix(
        'false-early:'+(str(root_id)+':' if root_id is not None else '')) or bool(
            transition_writes.snapshot()['pending'])
    manager.candidate_shadow_persistence_snapshot = persistence_snapshot
    manager.drain_candidate_shadow_events = drain_candidate_shadow_events
    manager.candidate_shadow_wait_seconds = candidate_shadow_wait_seconds
    manager.candidate_live_runtime_snapshots = candidate_live_runtime_snapshots
    manager.candidate_latest_runtime = lambda generation_id: _latest_shadow(generation_id)
    manager.align_candidate_shadow_event_timestamp = align_candidate_shadow_event_timestamp
    manager.candidate_dependency_roots = candidate_dependency_roots
    manager.rebuild_candidate_dependency_index = _rebuild_candidate_dependency_index
    if callable(getattr(manager.engine, "on_state_changed", None)):
        install_state_event_wrapper(
            manager.engine, "candidate_shadow", build_state_changed
        )
    manager.generation_history = generation_history
    manager.generation_decision_at = generation_decision_at
    manager.generation_decision_read = generation_decision_read
    manager.generation_comparison = generation_comparison
    manager.status = status
    manager.list_status = list_status
    if original_lineage_status is not None:
        manager.lineage_status = lineage_status
    manager._maintenance = maintenance
    if legacy_http:
        handler.do_GET = do_get
    manager._candidate_shadow_runtime_installed = True
    manager.candidate_shadow_contract = "observed_generation_predictions_deferred_off_live_path_no_executor_plus_passive_event_fallback"
    manager.candidate_event_contract = "state_changed_root_lineage_index_to_candidate_worker_with_parent_path_dedup"
    manager.candidate_hot_read_contract = "current_generation_snapshots_and_active_ab_edge_are_ram_first"
    manager.candidate_decision_history_contract = "observed_only_no_policy_replay_gaps_preserved"
    manager.candidate_pair_contract = "same_prediction_event_same_future_outcome"
    return manager
