"""Make explicit/manual device feedback available throughout the agent lifecycle.

Qualified explicit HA-user changes are handled by Engine.process_agent plus the stage-06
physical-feedback wrapper.  This bridge covers waiting/paused/needs-retrain agents only
when HA supplies explicit user identity.  A physical state transition without ``user_id``
is provenance-ambiguous and must not silently become a user demonstration.

Stage 06 records the immediate user fact and broad context, then queues Candidate learning
when a compatible model exists.  It never updates Live policy weights in place.
"""
import math
from types import SimpleNamespace
import time

from manual_feedback_unified import observe_linked_context
from state_event_pipeline import install_state_event_wrapper, state_evidence_available
from telemetry import RUNTIME_DEBUG, TELEMETRY


def _trainable_now(agent):
    # Avoid changing feedback/training state while the historical worker owns the agent.
    return str(agent.get("training_state") or "waiting") != "training"


def _manual_origin(state):
    ctx = (state or {}).get("context") or {}
    if ctx.get("parent_id"):
        return None, None
    if ctx.get("user_id"):
        return "explicit_user", str(ctx.get("user_id"))
    # No user id is not evidence of manual intent. It may be a device, integration,
    # automation, restored state or command echo whose context mapping is unavailable.
    return None, None


def _record_without_policy(engine, agent, timestamp, before, after, source):
    """Persist a pre-model user fact without inventing a reusable context signature."""
    journal = getattr(engine, "manual_feedback_journal", None)
    if journal is None:
        return None
    row = journal.record(
        agent_id=agent["id"], selected_ts=timestamp, source=source,
        rejected_action=before, correct_action=after, error_kind="state",
        scope="similar_context", fingerprint=None,
        context_signature={
            "meta:signature_contract": 2.0,
            "meta:context_complete": 0.0,
            "meta:home_known": 0.0,
        },
        deadband=float(agent.get("deadband") or .01),
    )
    return journal.set_status(
        row["feedback_id"], "applied",
        immediate_effect={"physical_change": True, "runtime_override": False,
                          "manual_hold": True, "observed_external_user_action": True},
        learning_effect={"context_complete": False, "label_recorded": False,
                         "candidate_queued": False, "live_model_updated": False},
    )


def install_runtime(core):
    """Attach the explicit-user state bridge after adapters and before HA workers start."""
    if not core.runtime_available():
        return
    import manual_feedback as feedback
    from context import target_value
    from control import timing_for
    from manual_context_learning import _candidate_snapshot
    from teaching import fingerprint as agent_fingerprint

    engine = core.ENGINE
    if getattr(engine, "_manual_lifecycle_events_installed", False):
        return

    def persist(agent, state_map, timestamp, before, after, origin, user_id, predicted,
                has_model, context, broad_context, receipt, model_revision=None):
        prepared_context = None
        if context is not None:
            policy_version, schema_version, fingerprint, signature = context
            policy = SimpleNamespace(VERSION=policy_version, schema=SimpleNamespace(VERSION=schema_version))
            prepared_context = (policy, fingerprint, signature)
        feedback_row = None
        if has_model:
            try:
                feedback_row = feedback._record_feedback(
                    engine, agent, state_map, timestamp,
                    source=origin, rejected_action=predicted,
                    correct_action=after, error_kind="state", scope="similar_context",
                    prepared_context=prepared_context,
                )
            except ValueError:
                feedback_row = None
        if feedback_row is None:
            feedback_row = _record_without_policy(
                engine, agent, timestamp, before, after, origin
            )

        journal = getattr(engine, "manual_feedback_journal", None)
        if feedback_row is not None and journal is not None:
            feedback_row = journal.set_status(
                feedback_row["feedback_id"], "applied",
                immediate_effect={"physical_change": True, "runtime_override": False,
                                  "manual_hold": True, "observed_external_user_action": True},
                learning_effect={"live_model_updated": False},
            )

        context_learning = observe_linked_context(
            core, agent, state_map, after, rejected=predicted,
            source=origin, user_id=user_id,
            feedback_id=(feedback_row or {}).get("feedback_id"),
            prepared_snapshot=broad_context, observed_at=timestamp,
        )
        learning = None
        may_learn = has_model and feedback_row is not None
        if may_learn and receipt:
            current = core.STORE.get_agent_config(agent["id"])
            current_model = core.STORE.get_model(agent["id"])
            may_learn = (
                current is not None and current["enabled"] and _trainable_now(current)
                and agent_fingerprint(current) == agent_fingerprint(agent)
                and current_model is not None and current_model.get("model_revision") == model_revision
            )
        if may_learn:
            learning = feedback._queue_candidate_label(
                engine, agent, state_map, timestamp, desired=after, rejected=predicted,
                source=origin, feedback_row=feedback_row,
                error_kind="state", scope="similar_context", prepared_context=prepared_context,
            )
            if learning and learning.get("feedback"):
                feedback_row = learning["feedback"]

        rt = engine.runtime.setdefault(agent["id"], {})
        engine.set_manual_hold(agent, rt, timestamp)
        rt["last_change_origin"] = "manual_user"
        rt["last_manual_correction_source"] = origin
        core.STORE.event(
            agent["id"], "info", "manual_lifecycle_demo",
            f"Manual preference {before} → {after} recorded ({origin})",
            {
                "before": before, "after": after, "user_id": user_id, "origin": origin,
                "feedback_id": (feedback_row or {}).get("feedback_id"),
                "context_learning": context_learning,
                "candidate_learning": bool(learning),
                "live_model_updated": False,
                "training_state": agent.get("training_state"),
                **receipt,
            },
        )

    def on_state_changed(next_handler, data):
        entity_id = data.get("entity_id") if isinstance(data, dict) else None
        new_state = data.get("new_state") if isinstance(data, dict) else None
        with engine.lock:
            old_state = engine.state_map.get(entity_id) if entity_id else None
        result = next_handler(data)
        if result is False:
            return result
        if not entity_id or not new_state:
            return result
        origin, user_id = _manual_origin(new_state)
        if not origin:
            return result
        started = time.perf_counter()
        trace = RUNTIME_DEBUG.begin("manual_lifecycle_lookup", target_entity=entity_id) if RUNTIME_DEBUG.enabled else None
        try:
            agents = core.STORE.list_agent_configs_for_target(entity_id)
        except BaseException as exc:
            RUNTIME_DEBUG.end(trace, status="error", error_type=type(exc).__name__)
            raise
        else:
            RUNTIME_DEBUG.end(trace, agent_count=len(agents))
        finally:
            TELEMETRY.observe("manual_lifecycle_lookup", (time.perf_counter() - started) * 1000.0)
        for agent in agents:
            if not agent.get("enabled") or agent.get("target_entity") != entity_id or not _trainable_now(agent):
                continue
            # Qualified agents are handled exactly once by process_agent, where pending
            # decisions/provenance are available. This bridge only fills other lifecycle states.
            if agent.get("training_state") == "qualified":
                continue
            before = target_value(old_state, agent["target_property"]) if old_state else None
            after = target_value(new_state, agent["target_property"])
            if before is None or after is None:
                continue
            try:
                before, after = float(before), float(after)
            except (TypeError, ValueError):
                continue
            if not (math.isfinite(before) and math.isfinite(after)) or feedback._same(agent, before, after):
                continue
            if engine.own_command_echo(agent, new_state, after):
                # Includes corrections initiated from the app and ordinary HomeMind
                # Control commands. Both were already attributed elsewhere.
                continue

            with engine.lock:
                state_map = dict(engine.state_map)
            rt = engine.runtime.setdefault(agent["id"], {})
            predicted = rt.get("last_prediction")
            timestamp = data.get("_hm_state_accepted_ts") or time.time()
            submit = data.get("_hm_submit_manual_feedback")
            evidence_available = submit is None or state_evidence_available(engine)
            model = core.STORE.get_model(agent["id"]) if evidence_available else None
            has_model = model is not None
            if submit is None:
                persist(agent, state_map, timestamp, before, after, origin, user_id, predicted,
                        has_model, None, None, {})
                continue
            with engine.lock:
                registry = dict(engine.entity_registry)
            receipt = {
                "state_revision": data.get("_hm_state_revision"),
                "event_id": data.get("_hm_provenance_event_id"),
                "received_time": data["_hm_ws_received_ts"],
                "context_evidence_available": evidence_available,
            }
            broad_context = (_candidate_snapshot(agent, state_map, registry, now=timestamp)
                             if evidence_available else {})
            context = None
            if has_model:
                try:
                    policy, fingerprint, signature = feedback._context_signature(engine, agent, state_map, timestamp)
                except ValueError:
                    has_model = False
                else:
                    context = (policy.VERSION, policy.schema.VERSION, fingerprint, signature)
            with engine.lock:
                if timestamp > rt.get("manual_hold_released_at", 0):
                    rt["manual_override_until"] = max(
                        rt.get("manual_override_until", 0), timestamp + timing_for(agent).manual_hold,
                    )
            submit({
                "agent": agent, "state_map": {entity_id: new_state}, "timestamp": timestamp,
                "before": before, "after": after, "origin": origin, "user_id": user_id,
                "predicted": predicted, "has_model": has_model, "context": context,
                "model_revision": model.get("model_revision") if has_model else None,
                "broad_context": broad_context, "receipt": receipt,
            })
        return result

    def build_state_changed(next_handler):
        return lambda data: on_state_changed(next_handler, data)

    install_state_event_wrapper(
        engine, "manual_feedback_lifecycle", build_state_changed
    )
    engine.persist_manual_state_feedback = persist
    engine._manual_lifecycle_events_installed = True
    core.STORE.event(
        None, "info", "manual_lifecycle_ready",
        "Explicit-user feedback is active across the lifecycle; learning is Candidate-only",
        {"live_model_updated": False, "unknown_user_changes": "not_feedback"},
    )


def install(core):
    """Compatibility hook for runtimes that initialize through a wrapper."""
    if getattr(core, "_manual_feedback_lifecycle_installed", False):
        return
    base_initialize = core.initialize_runtime

    def initialize_runtime():
        base_initialize()
        install_runtime(core)

    core.initialize_runtime = initialize_runtime
    core._manual_feedback_lifecycle_installed = True
