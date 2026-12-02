"""Direct-parent observed history for the multi-generation Correct UI.

The chart is evidence-only: it renders decisions that were actually observed from the
selected generation and, for Candidate generations, its direct parent. It never replays
the current policy into historical state.
"""
from bisect import bisect_right
import json
import math
import time
from urllib.parse import parse_qs, unquote, urlsplit

from agent_candidate_lineage import _row as lineage_row
from context import archived_state, target_value
from teach_observed_history import DESIRED_STALE_SECONDS, _desired_at, _recorded_rows, _timestamps
from training_budget import TRAINING_BUDGET
from telemetry import RUNTIME_DEBUG, TELEMETRY
from teaching_rl import fingerprint as rl_fingerprint


CHART_CONTRACT = "observed_direct_parent_vs_child_no_policy_replay"


def _resolve_history_generation(manager, ref):
    """Resolve observed reads without mutating lineage or loading policy weights.

    The mutation resolver synchronizes Live model metadata under Store.lock.
    Historical evidence needs only identity and configuration, including when
    the original model is unavailable. Save/undo/training retain their guards.
    """
    ref = str(ref)
    generation = lineage_row(manager.store, generation_id=ref) or lineage_row(manager.store, agent_id=ref)
    aid = generation.get('agent_id') if generation else (ref[5:] if ref.startswith('root:') else ref)
    agent = manager.store.get_agent_config(str(aid)) if aid else None
    if not agent:
        raise ValueError('Generation configuration is no longer retained')
    if generation is None:
        # A first history read must not create a root row or hash the full model.
        generation = dict(generation_id='root:'+str(aid), root_agent_id=str(aid),
                          agent_id=str(aid), generation_type='live', generation_number=0,
                          parent_generation_id=None)
    else:
        generation = dict(generation)
    if generation.get('generation_type') == 'live':
        counter = getattr(manager, '_generation', None)
        if callable(counter):
            generation['generation_number'] = int(counter(str(aid)))
    return generation, agent


def _generation_label(generation):
    number = int(generation.get("generation_number") or 0)
    if generation.get("generation_type") == "live":
        return f"Live G{number} Desired"
    return f"Candidate G{number} Desired"


def _values(rows, field):
    out = []
    for row in rows or []:
        value = row.get(field)
        if value is None:
            continue
        try:
            out.append({"ts": float(row["ts"]), "value": float(value)})
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _pairs(rows, field):
    """Compact wire representation of one observed chart series."""
    out = []
    for row in rows or []:
        value = row.get(field)
        if value is None:
            continue
        try:
            out.append([float(row["ts"]), float(value)])
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _series(label, rows, field, compact=False):
    if compact:
        return {"label": str(label), "pairs": _pairs(rows, field)}
    return {"label": str(label), "points": _values(rows, field)}


def _active_labels(manager, agent):
    return [
        row for row in manager.engine.rl_teaching.labels(agent["id"])
        if str(row.get("fingerprint")) == str(rl_fingerprint(agent)) and row.get("undone_ts") is None
    ]


def _pending_current_rows(engine, entity_id, end):
    """Read the same observed archive queue without forcing its SQLite writer."""
    queue = getattr(engine, "pending_archive", None)
    if queue is None:
        return []
    lock = getattr(engine, "lock", None)
    if lock is None:
        pending = (list(getattr(engine, 'archive_inflight', ())) + list(queue))[-4096:]
    else:
        with lock:
            pending = (list(getattr(engine, 'archive_inflight', ())) + list(queue))[-4096:]
    rows = []
    for row in pending:
        if len(row) >= 6 and str(row[0]) == entity_id and float(row[1]) <= float(end):
            rows.append({"entity_id": entity_id, "ts": float(row[1]), "state": row[2],
                         "attributes_json": json.dumps(row[3] or {}),
                         "context_user_id": row[4], "source": row[5]})
    return rows


def _current_rows(manager, agent, start, end, recorded=()):
    """Observed physical target-state curve projected across the selected chart range.

    Recorder stores state changes, not a sample for every second. A seed row can therefore
    be older than the visible range even though its value is still the real Current at
    `start`. Project that seed onto the left edge and extend the last known value to the
    right edge so a stable OFF/ON interval remains visible instead of disappearing.
    """
    entity_id = str(agent["target_entity"])
    start = float(start); end = float(end)
    pending_before = _pending_current_rows(manager.engine, entity_id, end)
    with manager.store.conn() as c:
        seed = c.execute(
            "SELECT * FROM entity_history WHERE entity_id=? AND ts<=? "
            "ORDER BY ts DESC,id DESC LIMIT 1",
            (entity_id, start),
        ).fetchone()
        rows = [
            dict(row) for row in c.execute(
                "SELECT * FROM entity_history WHERE entity_id=? AND ts>? AND ts<=? "
                "ORDER BY ts,id",
                (entity_id, start, end),
            ).fetchall()
        ] if start < end else []

    # Snapshot both sides of the SQL read, as for Desired: archive batching must
    # not make Current arrive seconds later or lose a row during a concurrent flush.
    merged = {float(row["ts"]): dict(row) for row in rows}
    if seed:
        merged[float(seed["ts"])] = dict(seed)
    for row in pending_before + _pending_current_rows(manager.engine, entity_id, end):
        merged[float(row["ts"])] = row
    before = [ts for ts in merged if ts <= start]
    seed = merged[max(before)] if before else None
    rows = [merged[ts] for ts in sorted(merged) if start < ts <= end]

    # decision_history.current is the physical value read by Engine, including in
    # Shadow. Raw archive acquisition can lag or pause independently. Merge that
    # already-observed stream; never use Desired or replay a policy as Current.
    values = {}
    for row in recorded:
        try:
            ts, value = float(row['ts']), float(row['current'])
        except (KeyError, TypeError, ValueError):
            continue
        if ts <= end and math.isfinite(ts) and math.isfinite(value):
            values[ts] = value
    # Exact HA event rows win a tie with a decision snapshot.
    for row in ([seed] if seed else []) + rows:
        value = target_value(archived_state(row), agent["target_property"])
        if value is not None and math.isfinite(value):
            values[float(row['ts'])] = value
    before = [ts for ts in values if ts <= start]
    last_value = values[max(before)] if before else None
    out = ([dict(ts=start, current=last_value, projected=True)]
           if last_value is not None else [])
    for ts in sorted(ts for ts in values if start < ts <= end):
        last_value = values[ts]
        out.append(dict(ts=ts, current=last_value))
    if last_value is not None and end >= start:
        if not out or abs(float(out[-1]["ts"]) - end) > 1e-6:
            out.append({"ts": end, "current": last_value, "projected": True})
    return out


def _current_at(rows, timestamp, times=None):
    if not rows:
        return None
    times = _timestamps(rows) if times is None else times
    idx = bisect_right(times, float(timestamp)) - 1
    return None if idx < 0 else rows[idx].get("current")


def _live_observed_points(decisions, currents, start, end, *, stats=None):
    """Merge observed Desired and Current streams in one forward pass.

    The pre-0.14.76 implementation rebuilt every stream's full timestamp list for every
    output point.  With D Desired rows, C Current rows and P chart points that created
    O(P*(D+C)) Python work.  Both input streams are already ordered, so advance one cursor
    per stream while walking the single sorted chart timeline instead.
    """
    start = float(start)
    end = float(end)
    times = {start, end}
    times.update(float(row["ts"]) for row in decisions)
    times.update(float(row["ts"]) for row in currents)
    for row in decisions:
        cutoff = float(row["ts"]) + float(DESIRED_STALE_SECONDS) + 1e-4
        if start <= cutoff <= end:
            times.add(cutoff)
    timeline = sorted(times)

    desired_times = _timestamps(decisions)
    current_times = _timestamps(currents)
    desired_index = -1
    current_index = -1
    desired_advances = 0
    current_advances = 0
    points = []
    gaps = []
    gap_start = None

    for ts in timeline:
        while desired_index + 1 < len(desired_times) and desired_times[desired_index + 1] <= ts:
            desired_index += 1
            desired_advances += 1
        desired = None
        if desired_index >= 0:
            row = decisions[desired_index]
            if ts - float(row["ts"]) <= DESIRED_STALE_SECONDS:
                value = row.get("desired")
                desired = None if value is None else float(value)

        while current_index + 1 < len(current_times) and current_times[current_index + 1] <= ts:
            current_index += 1
            current_advances += 1
        current = None if current_index < 0 else currents[current_index].get("current")

        points.append({"ts": ts, "current": current, "desired": desired})
        if desired is None and gap_start is None:
            gap_start = ts
        elif desired is not None and gap_start is not None:
            gaps.append({"start": gap_start, "end": ts})
            gap_start = None

    if gap_start is not None:
        gaps.append({"start": gap_start, "end": end})

    if stats is not None:
        stats.update({
            "decision_rows": len(decisions),
            "current_rows": len(currents),
            "timeline_points": len(timeline),
            "decision_advances": desired_advances,
            "current_advances": current_advances,
            "lookup_work": len(timeline) + desired_advances + current_advances,
        })
    return points, gaps


def _live_observed_history(manager, generation, agent, start, end):
    """Build Correct history from two narrow indexed streams, with zero policy replay."""
    decisions = _recorded_rows(
        manager.store, manager.engine, agent["id"], float(start), float(end)
    )
    currents = _current_rows(manager, agent, start, end, recorded=decisions)
    points, gaps = _live_observed_points(decisions, currents, start, end)

    return {
        "points": points,
        "gaps": gaps,
        "desired_source": "observed_runtime_decision_history",
        "desired_semantics": "Live Desired actually observed from this generation",
        "stale_after_seconds": DESIRED_STALE_SECONDS,
        "policy_replay_used": False,
    }


def _observed_generation_at(manager, generation, timestamp, recorded=None):
    if callable(getattr(manager, "generation_decision_at", None)):
        row = manager.generation_decision_at(generation["generation_id"], float(timestamp))
        if row:
            return dict(row)
    if generation.get("generation_type") == "live":
        if recorded is None:
            recorded = _recorded_rows(
                manager.store, manager.engine, generation["agent_id"],
                float(timestamp), float(timestamp),
            )
        desired = _desired_at(recorded, float(timestamp))
        if desired is not None:
            return {"ts": float(timestamp), "desired": desired, "confidence": None}
    return None


def _base_payload(generation, agent, start, end):
    return {
        "root_agent_id": generation["root_agent_id"],
        "generation_id": generation["generation_id"],
        "generation_number": int(generation["generation_number"]),
        "generation_type": generation["generation_type"],
        "start": float(start), "end": float(end),
        "agent": {
            "id": agent["id"], "name": agent.get("name"),
            "target_entity": agent["target_entity"], "target_property": agent["target_property"],
            "min_value": agent["min_value"], "max_value": agent["max_value"],
            "deadband": agent.get("deadband"),
        },
        "chart_contract": CHART_CONTRACT,
        "policy_replay_used": False,
        "direct_parent_only": True,
        "current_source": "observed_physical_archive_and_runtime_current",
    }


def build_correct_history(manager, ref, start, end, legacy_history, compact=False):
    TRAINING_BUDGET.request_interactive_window(1.0, reason="correct_history")
    total_started = time.perf_counter()
    token = RUNTIME_DEBUG.begin(
        "correct_history",
        ref=str(ref),
        requested_range_seconds=max(0.0, float(end) - float(start)),
    ) if RUNTIME_DEBUG.enabled else None
    outcome = "ok"
    error_text = None

    def stage(name, started, **fields):
        if RUNTIME_DEBUG.enabled:
            RUNTIME_DEBUG.instant(
                "correct_history_stage",
                ref=str(ref),
                stage=str(name),
                duration_ms=round(max(0.0, time.perf_counter() - float(started)) * 1000.0, 3),
                **fields,
            )

    try:
        stage_started = time.perf_counter()
        generation, agent = _resolve_history_generation(manager, ref)
        stage(
            "resolve_generation",
            stage_started,
            generation_type=str(generation.get("generation_type") or ""),
            generation_number=int(generation.get("generation_number") or 0),
        )
        start, end = float(start), float(end)
        if end <= start or end - start > 31 * 86400:
            raise ValueError("Choose a history range from 1 second to 31 days")
        payload = _base_payload(generation, agent, start, end)
        inventory = getattr(manager, 'workflow_correct_inventory', None)
        if callable(inventory):
            payload.update(inventory(generation, agent))

        stage_started = time.perf_counter()
        labels = _active_labels(manager, agent)
        stage("labels", stage_started, label_count=len(labels))

        if generation.get("generation_type") == "live":
            stage_started = time.perf_counter()
            observed = _live_observed_history(manager, generation, agent, start, end)
            points = list(observed.get("points") or [])
            stage(
                "live_observed_history",
                stage_started,
                point_count=len(points),
                gap_count=len(observed.get("gaps") or []),
            )
            payload.update({
                "chart_mode": "live",
                "parent_generation_id": None,
                "series_order": ["current", "live_desired", "correct"],
                "series": {
                    "current": _series("Current", points, "current", compact=compact),
                    "live_desired": _series("Live Desired", points, "desired", compact=compact),
                },
                "labels": labels,
                "gaps": list(observed.get("gaps") or []),
                "stale_after_seconds": observed.get("stale_after_seconds"),
                "desired_source": observed.get("desired_source"),
                "desired_semantics": observed.get("desired_semantics"),
            })
            if compact:
                payload["compact"] = True
                payload["series_encoding"] = "pairs_v1"
            else:
                payload["points"] = points
            return payload

        stage_started = time.perf_counter()
        parent_id = generation.get("parent_generation_id")
        parent = lineage_row(manager.store, generation_id=parent_id) if parent_id else None
        stage("resolve_parent", stage_started, found=bool(parent))
        if not parent:
            raise ValueError("Candidate direct parent generation not found")

        stage_started = time.perf_counter()
        child_history = manager.generation_history(generation["generation_id"], start, end)
        child_points = list(child_history.get("points") or [])
        stage(
            "child_generation_history",
            stage_started,
            point_count=len(child_points),
            gap_count=len(child_history.get("gaps") or []),
        )

        stage_started = time.perf_counter()
        parent_history = manager.generation_history(parent["generation_id"], start, end)
        parent_points = list(parent_history.get("points") or [])
        stage(
            "parent_generation_history",
            stage_started,
            point_count=len(parent_points),
            gap_count=len(parent_history.get("gaps") or []),
        )

        # Current is physical target history, not Candidate observation history. Candidate
        # inference may legitimately have gaps; the real device state must remain visible
        # across those gaps so Correct can still anchor the user's correction in time.
        stage_started = time.perf_counter()
        current_points = _current_rows(manager, agent, start, end,
                                       recorded=parent_points + child_points)
        stage("current_history", stage_started, point_count=len(current_points))

        payload.update({
            "chart_mode": "candidate_vs_parent",
            "parent_generation_id": parent["generation_id"],
            "parent_generation_number": int(parent["generation_number"]),
            "parent_generation_type": parent["generation_type"],
            "series_order": ["current", "parent_desired", "candidate_desired", "correct"],
            "series": {
                "current": _series("Current", current_points, "current", compact=compact),
                "parent_desired": _series(_generation_label(parent), parent_points, "desired", compact=compact),
                "candidate_desired": _series(_generation_label(generation), child_points, "desired", compact=compact),
            },
            "labels": labels,
            "gaps": list(child_history.get("gaps") or []),
            "parent_gaps": list(parent_history.get("gaps") or []),
            "desired_source": "observed_candidate_generation_shadow_runtime",
            "parent_desired_source": parent_history.get("desired_source") or "observed_generation_runtime",
            "desired_semantics": "Candidate Desired actually observed from the selected generation",
            "parent_desired_semantics": "Parent Desired actually observed from the direct parent generation",
        })
        if compact:
            payload["compact"] = True
            payload["series_encoding"] = "pairs_v1"
        else:
            payload["points"] = child_points
        return payload
    except Exception as exc:
        outcome = "error"
        error_text = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        total_ms = max(0.0, time.perf_counter() - total_started) * 1000.0
        TELEMETRY.observe("correct_history", total_ms)
        if token:
            fields = {"total_ms": round(total_ms, 3)}
            if error_text:
                fields["error"] = error_text[:500]
            RUNTIME_DEBUG.end(token, status=outcome, **fields)

def build_correct_point(manager, ref, timestamp, legacy_point):
    TRAINING_BUDGET.request_interactive_window(1.0, reason="correct_point")
    generation, agent = _resolve_history_generation(manager, ref)
    timestamp = float(timestamp)
    if not math.isfinite(timestamp):
        raise ValueError("Invalid Correct point timestamp")
    parent = observed_parent = None
    live = generation.get("generation_type") == "live"
    recorded = (
        _recorded_rows(manager.store, manager.engine, agent["id"], timestamp, timestamp)
        if live else None
    )
    observed = _observed_generation_at(manager, generation, timestamp, recorded=recorded)
    if not live:
        parent_id = generation.get('parent_generation_id')
        parent = lineage_row(manager.store, generation_id=parent_id) if parent_id else None
        if not parent:
            raise ValueError('Candidate direct parent generation not found')
        observed_parent = _observed_generation_at(manager, parent, timestamp)
        recorded = [row for row in (observed_parent, observed) if row is not None]
    current_rows = _current_rows(manager, agent, timestamp, timestamp, recorded=recorded)
    current = _current_at(current_rows, timestamp)
    desired = None if observed is None else observed.get("desired")
    confidence = None if observed is None else observed.get("confidence")

    point = {
        "ts": timestamp,
        "current": current,
        "current_source": "observed_physical_archive_and_runtime_current",
        "desired": desired,
        "confidence": confidence,
        "context_complete": bool(current is not None and desired is not None),
        "gap": desired is None,
        "desired_source": "observed_generation_runtime",
        "chart_contract": CHART_CONTRACT,
        "policy_replay_used_for_desired": False,
        "generation_id": generation["generation_id"],
        "generation_number": int(generation["generation_number"]),
        "generation_type": generation["generation_type"],
    }

    if generation.get("generation_type") == "live":
        point["live_desired"] = desired
        point["live_desired_label"] = "Live Desired"
        point["parent_generation_id"] = None
        return point

    point["parent_generation_id"] = parent["generation_id"]
    point["parent_generation_number"] = int(parent["generation_number"])
    point["parent_generation_type"] = parent["generation_type"]
    point["parent_desired"] = (
        None if observed_parent is None else observed_parent.get("desired")
    )
    point["parent_confidence"] = (
        None if observed_parent is None else observed_parent.get("confidence")
    )
    point["parent_desired_label"] = _generation_label(parent)
    point["candidate_desired"] = desired
    point["candidate_desired_label"] = _generation_label(generation)
    point["parent_policy_replay_used"] = False
    return point


def install(manager, *, legacy_get=True):
    if getattr(manager, "_correct_generation_history_installed", False):
        return manager
    if not callable(getattr(manager, "workflow_correct_history", None)):
        raise RuntimeError("Generation workflow must be installed before Correct history")

    original_history = manager.workflow_correct_history
    original_point = manager.workflow_correct_point
    handler = manager.core.Handler
    original_get = handler.do_GET if legacy_get else None

    def correct_history(ref, start, end, compact=False):
        return build_correct_history(manager, ref, start, end, original_history, compact=bool(compact))

    def correct_point(ref, timestamp):
        return build_correct_point(manager, ref, timestamp, original_point)

    def do_get(http):
        parsed = urlsplit(http.path)
        tokens = parsed.path.strip("/").split("/")
        if len(tokens) == 4 and tokens[:2] == ["api", "agent-workflow"] and tokens[3] in ("correct-history", "correct-point"):
            if not http.require_trusted_client() or not http.require_runtime():
                return
            ref = unquote(tokens[2])
            try:
                query = parse_qs(parsed.query)
                if tokens[3] == "correct-history":
                    now = time.time()
                    start = float((query.get("start") or [now - 600])[0])
                    end = float((query.get("end") or [now])[0])
                    compact_raw = str((query.get("compact") or ["0"])[0]).strip().lower()
                    compact = compact_raw in {"1", "true", "yes", "on"}
                    return http.send_json(200, correct_history(ref, start, end, compact=compact))
                ts = float((query.get("ts") or [time.time()])[0])
                return http.send_json(200, correct_point(ref, ts))
            except (TypeError, ValueError) as exc:
                return http.send_json(404, {"error": str(exc)})
        return original_get(http)

    manager.workflow_correct_history = correct_history
    manager.workflow_correct_point = correct_point
    if legacy_get:
        handler.do_GET = do_get
    manager._correct_generation_history_installed = True
    manager.correct_history_contract = CHART_CONTRACT
    manager.correct_history_http_contract = (
        "workflow_explicit_registry_final_composition_legacy_get_optional"
    )
    return manager
