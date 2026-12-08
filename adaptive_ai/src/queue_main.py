"""Runtime wrapper that adds prioritized training admission without bloating main.py.

`main.py` remains the core HTTP/runtime implementation.  This module installs the
training queue hooks before calling it, so a busy low-memory training slot becomes
"queued" instead of an HTTP 409.
"""
import traceback
import threading
from urllib.parse import parse_qs, urlsplit

import main as core
from training_queue import TrainingQueue
from training_request_semantics import train_request_decision
from runtime_http import FALLTHROUGH, install_dispatch


TRAINING_QUEUE = None
_ADMISSION_LOCK = threading.Lock()


def training_timing_report(profile):
    """Export numeric counters only; traces, identifiers and timestamps stay local."""
    def numbers(source, keys):
        return {key: source[key] for key in keys if type(source.get(key)) in (int, float)}

    process = profile.get('training_process') or {}
    preparation = process.get('preparation') or {}
    result = {
        'contract': 'training_timing_report_v1',
        'overall': numbers(profile, ('progress',)),
        'recorder': numbers(profile.get('training_job_timings') or {}, (
            'history_window_hours', 'recorder_refresh_seconds', 'recorder_coverage_hits',
            'recorder_coverage_misses')),
        'preparation': numbers(preparation, (
            'elapsed_seconds', 'cpu_seconds', 'sqlite_seconds', 'sqlite_wait_seconds',
            'lock_wait_seconds', 'throttle_seconds', 'commit_seconds', 'wal_peak_bytes',
            'generation_scratch_bytes', 'payload_rows_fetched', 'unique_rows_copied',
            'committed_batches', 'pending_batches', 'copy_commits', 'copy_commit_payload_bytes',
            'history_copy_rows_per_second', 'history_validation_rows_per_second', 'validation_pages',
            'history_entities_done', 'history_entities_total', 'sqlite_busy_retries')),
        'worker': numbers(process, (
            'wall_seconds', 'cpu_seconds', 'peak_rss_mb', 'rss_mb', 'read_bytes',
            'write_bytes', 'sqlite_busy_retries', 'storage_retry_attempt', 'memory_limit_mb',
            'wal_bytes', 'wal_limit_bytes', 'wal_checkpointed_preparation_rows', 'wal_completed_preparation_queries')),
        'phases': numbers(profile.get('training_phase_timings') or {}, (
            'replay_seconds', 'replay_driver_rows_processed', 'rewarded_dwells',
            'feature_snapshot_build_seconds', 'tiny_mlp_finalization_seconds',
            'heldout_fold_seconds', 'qualification_seconds', 'benchmark_persist_seconds',
            'policy_serialize_persist_seconds', 'finalization_seconds')),
    }
    if type(profile.get('completed')) is bool:
        result['overall']['completed'] = profile['completed']
    if result['worker'].get('peak_rss_mb') == 0.:
        result['worker'].pop('peak_rss_mb')
    recovery = process.get('history_recovery') or {}
    if recovery:
        result['preparation'].update(numbers(recovery, (
            'preparation_wall_seconds', 'preparation_index_seconds', 'preparation_checkpoint_commit_seconds',
            'copy_commits', 'copy_commit_payload_bytes',
            'preparation_cpu_seconds', 'skipped_records', 'sqlite_busy_retries', 'sqlite_busy_wait_seconds')))
        validated = recovery.get('shared_validation_tables', {}).values()
        result['preparation']['shared_verified_rows'] = sum(
            table.get('source_rows_scanned', 0) for table in validated)
        result['preparation']['payload_rows_fetched_total'] = sum(
            table.get('payload_rows_fetched', table.get('source_rows_scanned', 0))
            for table in (*recovery.get('copy_tables', {}).values(), *validated))
    return result


_original_initialize_runtime = core.initialize_runtime
_original_shutdown_runtime = core.shutdown_runtime
_original_status_payload = core.Handler.status_payload


def initialize_runtime():
    global TRAINING_QUEUE

    # Bind/reuse the explicit dispatcher before base runtime initialization. At this
    # point the compatibility Handler chain is already fully composed by the entrypoint,
    # so FALLTHROUGH delegates to the same captured handlers that queue_main wrapped
    # historically.
    registry = getattr(core, "EXPLICIT_HTTP_ROUTES", None)
    if registry is None:
        registry = install_dispatch(core)
    register_mutation_routes(registry)

    _original_initialize_runtime()
    if not core.runtime_available() or core.HISTORY is None:
        return
    TRAINING_QUEUE = TrainingQueue(core.HISTORY, core.STORE, core.ENGINE)
    core.TRAINING_QUEUE = TRAINING_QUEUE
    TRAINING_QUEUE.start()

    # Runtime HTTP dispatch is created inside the base initialize path before the queue
    # becomes authoritative. Register queue-owned GET routes only after TRAINING_QUEUE
    # exists, preserving the historical early-start fallback behavior.
    registry = getattr(core, "EXPLICIT_HTTP_ROUTES", None) or registry
    register_read_routes(registry)

    # The composition snapshot is created before TrainingQueue becomes authoritative.
    # Refresh only its transport descriptor after late queue-route registration.
    contract = getattr(core, "RUNTIME_COMPOSITION_CONTRACT", None)
    if isinstance(contract, dict):
        contract["transport"] = registry.descriptor()
        contract["queue_read_routes"] = {
            "owner": "ExplicitRouteRegistry",
            "registered_after_training_queue_start": True,
            "standalone_dispatch_fallback": True,
            "routes": [
                "queue.static",
                "queue.teach_rl.history",
                "queue.teach_rl.point",
                "queue.teach_rl.status",
                "queue.agents",
            ],
        }
        contract["queue_mutation_routes"] = {
            "owner": "ExplicitRouteRegistry",
            "registered_before_base_runtime_initialize": True,
            "conditional_delegate": "runtime_http.FALLTHROUGH",
            "routes": [
                "queue.training.request",
                "queue.training.request_status",
                "queue.teach_rl.add",
                "queue.teach_rl.undo",
                "queue.teach_rl.train",
                "queue.training.train",
                "queue.training.resume",
                "queue.training.patch_guard",
                "queue.training.learning_rebuild",
                "queue.training.delete_guard",
            ],
        }

    core.STORE.event(None, "info", "training_queue_ready",
                     "Priority training queue ready; heavy jobs will run one at a time", None)


def status_payload(self):
    payload = _original_status_payload(self)
    metrics = getattr(core.ENGINE, "inference_hot_path_metrics", None) if core.ENGINE is not None else None
    payload["inference_hot_path"] = metrics.snapshot() if metrics is not None else None
    candidate_manager = getattr(core.ENGINE, "agent_candidates", None) if core.ENGINE is not None else None
    candidate_diag = getattr(candidate_manager, "candidate_shadow_async_diagnostics", None)
    payload["candidate_shadow_async"] = candidate_diag() if callable(candidate_diag) else None
    payload["training_queue"] = (TRAINING_QUEUE.snapshot() if TRAINING_QUEUE else
                                 {"active": None, "queued": [], "queued_count": 0})
    return payload


def _agent_payloads(self):
    agents = core.STORE.list_agents()
    for agent in agents:
        runtime = core.ENGINE.runtime_for(agent)
        internal = core.ENGINE.runtime.get(agent["id"]) or {}
        runtime["event_to_service_ms"] = internal.get("event_to_service_ms")
        runtime["intent_to_service_ms"] = internal.get("intent_to_service_ms")
        runtime["service_to_ack_ms"] = internal.get("service_to_ack_ms")
        runtime["event_to_ack_ms"] = internal.get("event_to_ack_ms")
        with core.ENGINE.lock:
            target_state = core.ENGINE.state_map.get(agent["target_entity"])
        agent["control_qualification"] = core.assess_control_qualification(agent)
        agent["control_review"] = core.review_status(core.STORE, agent, target_state)
        agent["control_lease"] = core.ENGINE.executor.handoff.journal.get(agent["target_entity"])
        agent["training_queue"] = TRAINING_QUEUE.status_for(agent["id"]) if TRAINING_QUEUE else None
        agent["runtime"] = runtime
    return agents


def _rl_teaching():
    service = getattr(core.ENGINE, "rl_teaching", None) if core.ENGINE is not None else None
    if service is None:
        raise RuntimeError("Teach RL service is not ready")
    return service


def register_read_routes(registry):
    """Move queue-owned GET/static endpoints out of the Handler wrapper chain."""

    def queue_js(http, _params):
        return http.static("queue.js", "application/javascript; charset=utf-8")

    def teach_rl(http, params, action):
        agent_id = params["agent_id"]
        agent = core.STORE.get_agent_config(agent_id)
        if not agent:
            return http.send_json(404, {"error": "agent not found"})
        try:
            service = _rl_teaching()
            query = parse_qs(urlsplit(http.path).query)
            if action == "status":
                result = service.status(agent_id)
                result["training_queue"] = (
                    TRAINING_QUEUE.status_for(agent_id) if TRAINING_QUEUE else None
                )
                if core.HISTORY is not None:
                    result["history"] = core.HISTORY.status()
                return http.send_json(200, result)
            if action == "point":
                return http.send_json(
                    200, service.point(agent, (query.get("ts") or [None])[0])
                )
            return http.send_json(
                200,
                service.history(
                    agent,
                    (query.get("start") or [None])[0],
                    (query.get("end") or [None])[0],
                ),
            )
        except (ValueError, TypeError) as exc:
            return http.send_json(400, {"error": str(exc)})
        except Exception as exc:
            traceback.print_exc()
            return http.send_json(500, {"error": str(exc)})

    def agents(http, _params):
        try:
            return http.send_json(200, _agent_payloads(http))
        except Exception as exc:
            traceback.print_exc()
            return http.send_json(500, {"error": str(exc)})

    registry.register(
        "GET",
        "queue.static",
        r"^/queue\.js$",
        queue_js,
        require_trusted=True,
        require_runtime=False,
        priority=180,
    )
    for action in ("history", "point", "status"):
        registry.register(
            "GET",
            f"queue.teach_rl.{action}",
            rf"^/api/agents/(?P<agent_id>[^/]+)/teach-rl-{action}$",
            lambda http, params, action=action: teach_rl(http, params, action),
            require_trusted=True,
            require_runtime=True,
            priority=180,
        )
    registry.register(
        "GET",
        "queue.agents",
        r"^/api/agents$",
        agents,
        require_trusted=True,
        require_runtime=True,
        priority=180,
    )
    return registry

def _agent_config(agent_id):
    getter = getattr(core.STORE, "get_agent_config", None)
    return getter(agent_id) if callable(getter) else core.STORE.get_agent(agent_id)


def _queue_agent(self, agent_id, *, rebuild, reason, resumed=False,
                 rebuild_reason=None, learning_path=None):
    if TRAINING_QUEUE is None:
        return self.send_json(409, {"error": "Training queue is not ready"})
    agent = _agent_config(agent_id)
    if not agent or core.HISTORY is None:
        return self.send_json(404, {"error": "agent/history engine not found"})
    try:
        queued = TRAINING_QUEUE.enqueue(
            agent_id, rebuild=rebuild, reason=reason,
            rebuild_reason=rebuild_reason,
        )
    except ValueError as exc:
        return self.send_json(404, {"error": str(exc)})
    except Exception as exc:
        return self.send_json(502, {"error": f"Could not queue training safely: {exc}"})
    state = queued.get("state") or "queued"
    position = int(queued.get("position") or 0)
    message = ("Training is running now" if state == "active" else
               f"Training queued at position {position}; it will start automatically")
    return self.send_json(202, {
        "ok": True,
        "state": state,
        "queue_position": position,
        "ahead": int(queued.get("ahead") or 0),
        "rebuild": bool(queued.get("rebuild")),
        "rebuild_reason": queued.get("rebuild_reason"),
        "learning_path": learning_path or (
            "rebuild" if queued.get("rebuild") else "incremental_replay"
        ),
        "resumed": bool(resumed),
        "message": message,
    })


def _teach_queue_busy(agent_id):
    queued = TRAINING_QUEUE.status_for(agent_id) if TRAINING_QUEUE else None
    return queued if queued and queued.get("state") in ("queued", "active") else None


def register_mutation_routes(registry):
    """Move queue-owned POST/PATCH/DELETE behavior into the explicit route registry."""

    def admission_service():
        from training_admission import TrainingAdmission
        with _ADMISSION_LOCK:
            service = getattr(TRAINING_QUEUE, 'training_admission', None)
            if service is None:
                service = TrainingAdmission(TRAINING_QUEUE, registry, lambda:
                    core.runtime_available() and core.startup_snapshot().get('ready'))
                TRAINING_QUEUE.training_admission = service
            return service

    def training_request(http, params):
        if TRAINING_QUEUE is None:
            return http.send_json(503, {'error': 'Training queue is not ready'})
        try:
            if int(getattr(http, 'headers', {}).get('Content-Length', 0)) > 4096:
                return http.send_json(413, {'error': 'Training request is too large'})
            body = http.read_json()
            if not isinstance(body, dict):
                raise ValueError('Training request must be an object')
            result = admission_service().submit(body.get('request_id'), params['agent_id'], body.get('action'))
            # This acknowledges only a RAM receipt. The GET status reports when the
            # original queue route has completed its durable admission.
            return http.send_json(202, result)
        except ValueError as exc:
            from training_admission import AdmissionConflict
            return http.send_json(409 if isinstance(exc, AdmissionConflict) else 400, {'error': str(exc)})
        except RuntimeError as exc:
            return http.send_json(503, {'error': str(exc)})

    def training_request_status(http, params):
        if TRAINING_QUEUE is None:
            return http.send_json(503, {'error': 'Training queue is not ready'})
        service = admission_service()
        result = service.get(params['request_id'])
        return http.send_json(200 if result else 404, result or {
            'error': 'Training request is no longer tracked; runtime may have restarted',
            'boot_id': service.boot_id})

    def training_diagnostics(http, params):
        manager = core.HISTORY
        agent_id = params['agent_id']
        session = manager.training_session_for(agent_id)
        if session is None:
            with manager.lock:
                profile = manager.recent_training_profiles.get(agent_id)
        else:
            with session.lock:
                profile = {
                    'progress': session.progress, 'training_job_timings': session.training_job_timings,
                    'training_phase_timings': session.training_phase_timings,
                    'training_process': session.training_process_status,
                }
        if profile is None:
            return http.send_json(404, {'error': 'No training timing report is available'})
        return http.send_json(200, training_timing_report(profile))

    registry.register('POST', 'queue.training.request',
                      r'^/api/agents/(?P<agent_id>[^/]+)/training-requests$', training_request,
                      require_trusted=True, require_runtime=True, priority=180)
    registry.register('GET', 'queue.training.request_status',
                      r'^/api/training-requests/(?P<request_id>[A-Za-z0-9_-]{8,80})$', training_request_status,
                      require_trusted=True, require_runtime=False, priority=180)
    registry.register('GET', 'queue.training.diagnostics',
                      r'^/api/agents/(?P<agent_id>[^/]+)/training-diagnostics$', training_diagnostics,
                      require_trusted=True, require_runtime=True, priority=180)

    def teach_rl(http, params, action):
        agent_id = params["agent_id"]
        agent = core.STORE.get_agent_config(agent_id)
        if not agent:
            return http.send_json(404, {"error": "agent not found"})
        try:
            service = _rl_teaching()
            busy = _teach_queue_busy(agent_id)
            if action == "train":
                if busy:
                    status = service.status(agent_id)
                    status["training_queue"] = busy
                    return http.send_json(202, status)
                report = service.prepare_retrain(agent)
                if TRAINING_QUEUE is None:
                    raise RuntimeError("Training queue is not ready")
                queued = TRAINING_QUEUE.enqueue(
                    agent_id,
                    rebuild=True,
                    reason="teach_rl",
                    rebuild_reason="feature_mask_change",
                )
                return http.send_json(
                    202, {"ok": True, "report": report, "training_queue": queued}
                )
            if busy:
                return http.send_json(
                    409,
                    {
                        "error": "Poczekaj na zakończenie Teach RL przed zmianą punktów",
                        "training_queue": busy,
                    },
                )
            if action == "undo":
                return http.send_json(200, service.undo(agent))
            payload = http.read_json()
            payload = payload if isinstance(payload, dict) else {}
            if payload.get("sample_ts") is None or payload.get("desired_value") is None:
                return http.send_json(
                    400, {"error": "sample_ts and desired_value are required"}
                )
            return http.send_json(
                200,
                service.add_label(
                    agent, payload["desired_value"], payload["sample_ts"]
                ),
            )
        except ValueError as exc:
            return http.send_json(400, {"error": str(exc)})
        except Exception as exc:
            traceback.print_exc()
            return http.send_json(
                502, {"error": f"Teach RL failed: {type(exc).__name__}: {exc}"}
            )

    def train(http, params):
        if TRAINING_QUEUE is None:
            return FALLTHROUGH
        if not http.require_trusted_client() or not http.require_runtime():
            return None
        agent_id = params["agent_id"]
        agent = _agent_config(agent_id)
        if not agent:
            return http.send_json(404, {"error": "agent/history engine not found"})
        decision = train_request_decision(
            agent, core.STORE.get_model(agent_id) is not None
        )
        return _queue_agent(
            http,
            agent_id,
            rebuild=bool(decision["rebuild"]),
            reason="training",
            resumed=bool(decision["resumed"]),
            rebuild_reason=decision.get("rebuild_reason"),
            learning_path=decision.get("learning_path"),
        )

    def resume(http, params):
        if TRAINING_QUEUE is None:
            return FALLTHROUGH
        if not http.require_trusted_client() or not http.require_runtime():
            return None
        agent_id = params["agent_id"]
        agent = _agent_config(agent_id)
        if not agent:
            return http.send_json(404, {"error": "agent/history engine not found"})
        existing = TRAINING_QUEUE.status_for(agent_id)
        if existing:
            return _queue_agent(
                http,
                agent_id,
                rebuild=bool(existing.get("rebuild")),
                reason="resume_training",
                resumed=True,
                rebuild_reason=existing.get("rebuild_reason"),
                learning_path=(
                    "rebuild" if existing.get("rebuild")
                    else "incremental_replay"
                ),
            )
        if agent.get("training_state") not in ("paused", "waiting", "training"):
            return http.send_json(
                409, {"error": "Resume is available only for paused/waiting training"}
            )
        return _queue_agent(
            http, agent_id, rebuild=False, reason="resume_training", resumed=True
        )

    def patch_guard(http, params):
        if TRAINING_QUEUE is None:
            return FALLTHROUGH
        queued = TRAINING_QUEUE.status_for(params["agent_id"])
        if queued:
            return http.send_json(
                409,
                {
                    "error": "Wait for queued/active training before editing this agent",
                    "training_queue": queued,
                },
            )
        return FALLTHROUGH

    def rebuild_learning(http, params):
        if TRAINING_QUEUE is None:
            return FALLTHROUGH
        if not http.require_trusted_client() or not http.require_runtime():
            return None
        return _queue_agent(
            http,
            params["agent_id"],
            rebuild=True,
            reason="full_rebuild",
            resumed=False,
            rebuild_reason="explicit_manual_rebuild",
            learning_path="rebuild",
        )

    def delete_guard(http, params):
        if TRAINING_QUEUE is None:
            return FALLTHROUGH
        if not http.require_trusted_client() or not http.require_runtime():
            return None
        agent_id = params["agent_id"]
        queued = TRAINING_QUEUE.status_for(agent_id)
        if queued and queued.get("state") == "active":
            return http.send_json(
                409, {"error": "Wait for active training before deleting this agent"}
            )
        TRAINING_QUEUE.cancel(agent_id)
        return FALLTHROUGH

    # These routes historically lived in the compatibility Handler chain, below native
    # explicit routes. Keep them at a deliberately low priority so any already-migrated
    # endpoint remains authoritative before queue compatibility logic is considered.
    compatibility_priority = -10000

    for action, suffix in (
        ("add", "teach-rl"),
        ("undo", "undo-teach-rl"),
        ("train", "teach-rl-train"),
    ):
        registry.register(
            "POST",
            f"queue.teach_rl.{action}",
            rf"^/api/agents/(?P<agent_id>[^/]+)/{suffix}$",
            lambda http, params, action=action: teach_rl(http, params, action),
            require_trusted=True,
            require_runtime=True,
            priority=compatibility_priority,
        )

    registry.register(
        "POST",
        "queue.training.train",
        r"^/api/agents/(?P<agent_id>[^/]+)/train$",
        train,
        require_trusted=False,
        require_runtime=False,
        priority=compatibility_priority,
    )
    registry.register(
        "POST",
        "queue.training.resume",
        r"^/api/agents/(?P<agent_id>[^/]+)/resume$",
        resume,
        require_trusted=False,
        require_runtime=False,
        priority=compatibility_priority,
    )
    registry.register(
        "PATCH",
        "queue.training.patch_guard",
        r"^/api/agents/(?P<agent_id>[^/]+)(?:/.*)?$",
        patch_guard,
        require_trusted=False,
        require_runtime=False,
        priority=compatibility_priority,
    )
    registry.register(
        "DELETE",
        "queue.training.learning_rebuild",
        r"^/api/agents/(?P<agent_id>[^/]+)/learning$",
        rebuild_learning,
        require_trusted=False,
        require_runtime=False,
        priority=compatibility_priority + 1,
    )
    registry.register(
        "DELETE",
        "queue.training.delete_guard",
        r"^/api/agents/(?P<agent_id>[^/]+)(?:/.*)?$",
        delete_guard,
        require_trusted=False,
        require_runtime=False,
        priority=compatibility_priority,
    )
    return registry

def shutdown_runtime():
    if TRAINING_QUEUE is not None:
        TRAINING_QUEUE.stop()
    _original_shutdown_runtime()


core.initialize_runtime = initialize_runtime
core.shutdown_runtime = shutdown_runtime
core.Handler.status_payload = status_payload


if __name__ == "__main__":
    core.main()
