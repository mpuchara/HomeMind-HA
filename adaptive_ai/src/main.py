from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
import json
import math
import os
import re
import threading
import time
import traceback
from urllib.parse import parse_qs

from settings import (APP_VERSION, OPTIONS, STATIC_DIR, SUPPORTED_TARGETS, clamp, now_ts)
from training_request_semantics import train_request_decision
from runtime_threading import configure_runtime_threads
from startup_components import StartupComponents

# UI scripts must be available before background runtime composition registers feature routes.
# Exact names only: never expose arbitrary files or paths from the application directory.
UI_SCRIPT_ASSETS = frozenset({
    "ui_bootstrap.js", "home.js", "polling_guard.js", "app.js", "debug_export_ui.js",
    "runtime_debug_ui.js", "settings.js", "latency_sparkline.js", "p0.js", "automation_baseline_ui.js", "queue.js",
    "experiments.js", "manual_feedback.js", "teach_observed_ui.js", "candidate_ui.js",
    "candidate_preference_ui.js", "agent_workflow_ui.js", "explore_ui.js",
    "promotion_lifecycle_ui.js", "confidence_contract_ui.js", "simple_agent_names.js",
    "runtime_activity_ui.js",
})

# Runtime-heavy modules are imported only after the Ingress HTTP server is listening.
ENGINE = None
HISTORY = None
EVENT_STREAM = None
HTTP_SERVER = None
STORE = None
AUTOMATION_KNOWLEDGE = None
target_options_for_state = None
default_action_interval = None
assess_control_qualification = None
review_status = None
set_review_approval = None

STARTUP_LOCK = threading.RLock()
STARTUP_COMPONENTS = StartupComponents()
STARTUP = {
    "state": "http_starting",
    "step": 0,
    "steps": 7,
    "message": "Starting Adaptive AI web interface",
    "ready": False,
    "error": None,
    "started_at": time.time(),
    "state_started_monotonic": time.monotonic(),
    "timings": {},
}


def set_startup(state, step, message, *, ready=False, error=None):
    now_mono = time.monotonic()
    with STARTUP_LOCK:
        previous = str(STARTUP.get("state") or "")
        previous_started = float(STARTUP.get("state_started_monotonic") or now_mono)
        if previous and previous != str(state):
            timings = dict(STARTUP.get("timings") or {})
            timings[previous] = round(
                float(timings.get(previous) or 0.0)
                + max(0.0, now_mono - previous_started),
                4,
            )
            STARTUP["timings"] = timings
            STARTUP["state_started_monotonic"] = now_mono
        STARTUP.update(
            state=str(state), step=int(step), message=str(message),
            ready=bool(ready), error=None if error is None else str(error),
        )


def startup_snapshot():
    with STARTUP_LOCK:
        data = dict(STARTUP)
        data["timings"] = dict(STARTUP.get("timings") or {})
    data["elapsed_seconds"] = max(0.0, time.time() - float(data.get("started_at") or time.time()))
    data["current_state_seconds"] = max(
        0.0,
        time.monotonic() - float(data.get("state_started_monotonic") or time.monotonic()),
    )
    data.pop("state_started_monotonic", None)
    data['components'] = STARTUP_COMPONENTS.snapshot()
    return data


def runtime_available():
    return ENGINE is not None and STORE is not None and AUTOMATION_KNOWLEDGE is not None


def migrate_legacy_fast_intervals():
    """Migrate the old manual-agent UI default of 60 s for genuinely fast targets."""
    if STORE is None or default_action_interval is None:
        return 0
    migrated = []
    for agent in STORE.list_agent_configs():
        if agent.get("auto_created"):
            continue
        try:
            configured = float(agent.get("action_interval") or 0.0)
        except (TypeError, ValueError):
            continue
        if abs(configured - 60.0) > 1e-9:
            continue
        desired = float(default_action_interval(agent.get("target_entity"), agent.get("target_property")))
        if desired > 2.0:
            continue
        STORE.update_agent(agent["id"], {"action_interval": desired})
        migrated.append({"agent_id": agent["id"], "from": configured, "to": desired})
    if migrated:
        STORE.event(None, "info", "fast_action_interval_migration",
                    f"Migrated {len(migrated)} manual fast agent(s) from the old 60 s action interval",
                    {"agents": migrated})
    return len(migrated)


def prepare_runtime_extensions():
    """Entrypoint hook: STORE exists, but policy/engine imports have not run yet."""


def prepare_engine_extensions():
    """Entrypoint hook: install observers before any worker consumes HA events."""


def initialize_runtime():
    """Load the control runtime in the background after HTTP is already available."""
    global ENGINE, HISTORY, EVENT_STREAM, STORE, AUTOMATION_KNOWLEDGE
    global target_options_for_state, default_action_interval
    global assess_control_qualification, review_status, set_review_approval
    try:
        set_startup("loading_runtime", 1, "Loading local database and runtime modules")
        from storage import STORE as runtime_store
        STORE = runtime_store
        STORE.start_wal_keeper()
        STORE.start_persistence()
        STORE.start_runtime_cache()
        STORE.start_wal_checkpoint()
        prepare_runtime_extensions()
        from ha import AUTOMATION_KNOWLEDGE as automation_knowledge
        from context import target_options_for_state as target_options
        from context import default_action_interval as default_interval
        from engine import Engine, HAEventStream
        from history import HistoryManager
        from home_bootstrap import HomeBootstrap
        from qualification import assess_control_qualification as assess_qualification
        from control import review_status as get_review_status, set_review_approval as set_approval

        STORE = runtime_store
        AUTOMATION_KNOWLEDGE = automation_knowledge
        target_options_for_state = target_options
        default_action_interval = default_interval
        assess_control_qualification = assess_qualification
        review_status = get_review_status
        set_review_approval = set_approval

        set_startup("building_runtime", 2, "Preparing device policies and local state")
        ENGINE = Engine()
        migrated = migrate_legacy_fast_intervals()
        if migrated:
            print(f"[startup] Fast-agent interval migration: {migrated}", flush=True)

        set_startup('installing_extensions', 2, 'Installing runtime services and safety contracts')
        prepare_engine_extensions()
        STORE.start_storage_retention()

        set_startup("starting_engine", 3, "Connecting to Home Assistant and reading current states")
        ENGINE.start()

        set_startup("starting_realtime", 4, "Starting realtime Home Assistant event stream")
        EVENT_STREAM = HAEventStream(ENGINE)
        EVENT_STREAM.start()

        set_startup("starting_history", 5, "Preparing history and training manager")
        HISTORY = HistoryManager(ENGINE)
        ENGINE.history_manager = HISTORY
        ENGINE.home_bootstrap = HomeBootstrap(ENGINE.context, HISTORY, STORE)
        HISTORY.start()

        set_startup("reconciling_control", 6, "Checking persistent Control ownership")
        try:
            leases = ENGINE.executor.handoff.journal.all()
            if leases:
                try:
                    ENGINE.refresh_states()
                except Exception:
                    pass
                result = ENGINE.executor.reconcile_control()
                STORE.event(None, "info" if not result.get("failed") else "warning",
                            "control_startup_reconcile", "Persistent Control ownership reconciled", result)
        except Exception as exc:
            STORE.event(None, "error", "control_startup_reconcile_failed", str(exc), None)

        set_startup("ready", 7, "Adaptive AI runtime is ready", ready=True)
        # Open the background inference gate only after all runtime extensions, realtime
        # state handling, history manager and ownership reconciliation are composed.
        # This prevents the initial all-agent prediction burst from starving Ingress.
        inference_gate = getattr(ENGINE, "inference_enabled", None)
        if inference_gate is not None:
            # Give Ingress/static/status requests a deterministic head start before the
            # first all-agent proactive inference pass. Realtime state is already being
            # ingested and dirty transitions are retained by Engine during this grace.
            ENGINE.startup_inference_not_before = time.monotonic() + 3.0
            inference_gate.set()
            ENGINE.wake_event.set()
        print("Adaptive AI runtime initialized", flush=True)
        # Full archive totals are diagnostics, independent of readiness/inference.
        from archive_overview import start as start_archive_overview
        try:
            start_archive_overview(HISTORY, STORE)
        except Exception as exc:
            print(f'[startup] Optional archive overview unavailable: {type(exc).__name__}', flush=True)
    except Exception as exc:
        traceback.print_exc()
        set_startup("error", STARTUP.get("step", 0), f"Startup failed: {type(exc).__name__}: {exc}", error=exc)


def entity_summary(state):
    entity_id = state["entity_id"]
    domain = entity_id.split(".", 1)[0]
    attrs = state.get("attributes") or {}
    options = target_options_for_state(state) if target_options_for_state is not None else []
    return {
        "entity_id": entity_id, "domain": domain, "name": attrs.get("friendly_name") or entity_id,
        "state": state.get("state"), "unit": attrs.get("unit_of_measurement"),
        "target_options": options,
    }


def validate_agent(p):
    if not isinstance(p, dict):
        return "expected an object"
    for key in ("name", "target_entity", "target_property", "min_value", "max_value"):
        if key not in p:
            return f"missing field: {key}"
    if not isinstance(p["target_entity"], str) or not re.fullmatch(r"[a-z_]+\.[a-z0-9_]+", p["target_entity"]):
        return "invalid target entity ID"
    domain = p["target_entity"].split(".", 1)[0]
    allowed = {x["property"] for x in SUPPORTED_TARGETS.get(domain, [])}
    if p["target_property"] not in allowed:
        return f"unsupported target property for {domain}"
    if p.get("additional_signal") is not None:
        try:
            from additional_signal import normalize
            normalize(p["additional_signal"])
            if domain not in ("light", "switch", "input_boolean") or p["target_property"] != "power":
                return "Additional illumination context supports light/relay power agents"
        except (ValueError, TypeError):
            return "Invalid additional illumination settings"
    try:
        inputs = p.get("input_entities", ["*"])
        if not isinstance(inputs, list) or not inputs or any(not isinstance(x, str) or (x != "*" and not re.fullmatch(r"[a-z_]+\.[a-z0-9_]+", x)) for x in inputs):
            return "input_entities must be a non-empty list of entity IDs or *"
        for key in ("min_value", "max_value", "deadband", "action_interval", "exploration_step", "exploration_interval", "confidence_threshold", "ack_timeout", "settling_seconds", "manual_hold_seconds"):
            if key in p and not math.isfinite(float(p[key])):
                return f"{key} must be finite"
        for key in ("deadband", "action_interval", "exploration_interval"):
            if key in p and float(p[key]) <= 0:
                return f"{key} must be positive"
        for key in ("ack_timeout", "settling_seconds", "manual_hold_seconds"):
            if key in p and not 0 <= float(p[key]) <= 86400:
                return f"{key} must be between 0 (automatic) and 86400 seconds"
        if not 0 <= float(p.get("confidence_threshold", .75)) <= 1:
            return "confidence_threshold must be between 0 and 1"
        if p.get("mode", "shadow") not in ("shadow", "control", "paused"):
            return "invalid mode"
        if float(p["min_value"]) >= float(p["max_value"]):
            return "minimum must be smaller than maximum"
        if float(p.get("exploration_step", 0)) <= 0:
            return "exploration_step must be positive"
    except Exception:
        return "invalid numeric limits"
    return None


class Handler(BaseHTTPRequestHandler):
    server_version = "AdaptiveAI/0.10"

    def log_message(self, fmt, *args):
        print(f"[http] {self.address_string()} {fmt % args}", flush=True)

    def send_bytes(self, code, body, content_type="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, code, obj):
        self.send_bytes(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def read_json(self):
        n = int(self.headers.get("Content-Length", "0") or 0)
        return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}

    def static(self, name, content_type):
        path = STATIC_DIR / name
        if not path.exists():
            return self.send_json(404, {"error": "not_found"})
        return self.send_bytes(200, path.read_bytes(), content_type)

    def trusted_client(self):
        # Unit/dev runs without Supervisor are intentionally local-friendly. Under
        # Supervisor, Ingress must arrive from the Supervisor proxy (plus loopback).
        if not os.environ.get("SUPERVISOR_TOKEN"):
            return True
        if not hasattr(self, "client_address") or not self.client_address:
            return True
        peer = str(self.client_address[0])
        configured = os.environ.get("ADAPTIVE_AI_TRUSTED_PROXY_IPS", "172.30.32.2,127.0.0.1,::1")
        allowed = {x.strip() for x in configured.split(",") if x.strip()}
        return peer in allowed

    def require_trusted_client(self):
        if self.trusted_client():
            return True
        self.send_json(403, {"error": "forbidden", "message": "Direct add-on HTTP access is not allowed"})
        return False

    def require_runtime(self):
        startup = startup_snapshot()
        # ENGINE exists before prepare_engine_extensions() completes. Internal installers
        # deliberately use runtime_available() during that construction window, but HTTP
        # clients must not see the half-built runtime: there is no engine loop/inference
        # yet, so Shadow cards would misleadingly show Desired=— for minutes on a slow Pi.
        if runtime_available() and startup.get("ready"):
            return True
        self.send_json(503, {"error": "runtime_starting", "startup": startup})
        return False

    def status_payload(self):
        startup = startup_snapshot()
        if ENGINE is None:
            return {
                "version": APP_VERSION,
                "ha_connected": False,
                "ha_error": None,
                "engine_error": startup.get("error"),
                "state_count": 0,
                "agent_count": 0,
                "average_confidence": 0.0,
                "historical_experience_count": 0,
                "realtime": {"connected": False, "error": None, "registry_entries": 0, "last_event": None},
                "history": {"phase": "starting", "progress": 0.0, "message": startup.get("message"), "archive": {"n": 0, "days": 0, "entities": 0}},
                "home_intelligence": {}, "home_bootstrap": {}, "telemetry": {}, "heavy_job": None,
                "options": OPTIONS, "startup": startup,
            }
        status = ENGINE.status()
        status["startup"] = startup
        return status

    def do_GET(self):
        if not self.require_trusted_client():
            return
        path, _, query = self.path.partition("?")
        try:
            if path in ("/", ""):
                return self.static("index.html", "text/html; charset=utf-8")
            if path == "/style.css":
                return self.static("style.css", "text/css; charset=utf-8")
            if path.startswith("/") and path[1:] in UI_SCRIPT_ASSETS:
                return self.static(path[1:], "application/javascript; charset=utf-8")
            if path == "/api/status":
                return self.send_json(200, self.status_payload())
            if path == "/health":
                startup = startup_snapshot()
                return self.send_json(200, {"ok": startup.get("error") is None, "ready": bool(startup.get("ready")), "version": APP_VERSION, "startup": startup})
            if not self.require_runtime():
                return
            if path == '/api/live':
                # No model serialization, history counts, recommendations or status.
                # Keep lightweight timing metadata in the response so stale Current can be
                # distinguished from browser/Ingress delay without changing live semantics.
                live_started = time.perf_counter()
                config_started = time.perf_counter()
                agents = STORE.list_agent_configs()
                config_lookup_ms = max(0.0, time.perf_counter() - config_started) * 1000.0
                with ENGINE.lock:
                    from context import target_value
                    snapshot_revision = int(getattr(ENGINE, "state_revision", 0) or 0)
                    last_event_monotonic = float(getattr(ENGINE, "last_event_monotonic", 0.0) or 0.0)
                    values = [{"id": a['id'], "current_value": target_value(ENGINE.state_map.get(a['target_entity']), a['target_property']),
                        "last_prediction": (ENGINE.runtime.get(a['id']) or {}).get('last_prediction'),
                        "teaching_id": (ENGINE.runtime.get(a['id']) or {}).get('teaching_id')}
                        for a in agents]
                completed = time.perf_counter()
                snapshot_age_ms = (
                    max(0.0, completed - last_event_monotonic) * 1000.0
                    if last_event_monotonic else None
                )
                payload = {
                    "ts": time.time(),
                    "agents": values,
                    "snapshot_revision": snapshot_revision,
                    "snapshot_age_ms": snapshot_age_ms,
                    "config_lookup_ms": config_lookup_ms,
                    "build_ms": max(0.0, completed - live_started) * 1000.0,
                }
                try:
                    from telemetry import RUNTIME_DEBUG
                    if RUNTIME_DEBUG.enabled:
                        RUNTIME_DEBUG.instant(
                            "api_live",
                            agent_count=len(agents),
                            snapshot_revision=snapshot_revision,
                            snapshot_age_ms=None if snapshot_age_ms is None else round(snapshot_age_ms, 3),
                            config_lookup_ms=round(config_lookup_ms, 3),
                            build_ms=round(payload["build_ms"], 3),
                        )
                except Exception:
                    pass
                if parse_qs(query).get('bootstrap') == ['1']:
                    payload['configs'] = agents
                return self.send_json(200, payload)
            if path.startswith('/api/agents/') and path.endswith(('/teaching-history', '/teaching-point')):
                agent = STORE.get_agent_config(path.split('/')[3])
                if not agent:
                    return self.send_json(404, {'error': 'agent not found'})
                params = parse_qs(query)
                try:
                    if path.endswith('/teaching-point'):
                        result = ENGINE.teaching.point(ENGINE, agent, params.get('ts', [None])[0])
                    else:
                        result = ENGINE.teaching.history(ENGINE, agent, params.get('start', [None])[0], params.get('end', [None])[0])
                    return self.send_json(200, result)
                except (ValueError, TypeError) as exc:
                    return self.send_json(400, {'error': str(exc)})
            if path.startswith('/api/agents/') and path.endswith('/export'):
                agent = STORE.get_agent(path.split('/')[3])
                if not agent or agent.get('training_state') != 'qualified':
                    return self.send_json(409, {'error': 'Train a compatible model first'})
                return self.send_json(200, ENGINE.policy(agent).inference_export())
            if path.startswith('/api/agents/') and path.endswith('/experiments'):
                agent = STORE.get_agent_config(path.split('/')[3])
                if not agent:
                    return self.send_json(404, {'error': 'agent not found'})
                return self.send_json(200, ENGINE.experiments.status(agent['id']))
            if path == "/api/entities":
                with ENGINE.lock:
                    states = list(ENGINE.state_map.values())
                return self.send_json(200, sorted([entity_summary(s) for s in states], key=lambda x: (x["domain"], x["name"].lower())))
            if path == "/api/agents":
                agents = STORE.list_agents()
                for a in agents:
                    runtime = ENGINE.runtime_for(a)
                    internal = ENGINE.runtime.get(a["id"]) or {}
                    runtime["event_to_service_ms"] = internal.get("event_to_service_ms")
                    runtime["intent_to_service_ms"] = internal.get("intent_to_service_ms")
                    runtime["service_to_ack_ms"] = internal.get("service_to_ack_ms")
                    runtime["event_to_ack_ms"] = internal.get("event_to_ack_ms")
                    with ENGINE.lock:
                        target_state = ENGINE.state_map.get(a["target_entity"])
                    a["control_qualification"] = assess_control_qualification(a)
                    a["control_review"] = review_status(STORE, a, target_state)
                    a["control_lease"] = ENGINE.executor.handoff.journal.get(a["target_entity"])
                    a["runtime"] = runtime
                return self.send_json(200, agents)
            if path.startswith("/api/agents/") and path.endswith("/feedback"):
                agent_id = path.split("/")[3]
                return self.send_json(200, STORE.list_feedback(agent_id, 100))
            if path == "/api/events":
                limit = 100
                if "limit=" in query:
                    try:
                        limit = int(clamp(int(query.split("limit=", 1)[1].split("&", 1)[0]), 1, 500))
                    except Exception:
                        pass
                return self.send_json(200, STORE.list_events(limit))
            return self.send_json(404, {"error": "not_found"})
        except Exception as exc:
            traceback.print_exc()
            return self.send_json(500, {"error": str(exc)})

    def _release_before_heavy_job(self, agent, reason):
        if agent and agent.get("mode") == "control":
            ENGINE.executor.release_control(agent, reason=reason)

    def do_POST(self):
        if not self.require_trusted_client():
            return
        path, _, _ = self.path.partition("?")
        try:
            if not self.require_runtime():
                return
            if path.startswith('/api/agents/') and path.endswith('/experiments'):
                agent = STORE.get_agent_config(path.split('/')[3])
                if not agent:
                    return self.send_json(404, {'error': 'agent not found'})
                payload = self.read_json()
                with ENGINE.executor.target_lock(agent['target_entity']):
                    agent = STORE.get_agent_config(agent['id'])
                    if not agent:
                        return self.send_json(404, {'error': 'agent not found'})
                    try:
                        result = ENGINE.experiments.configure(agent, payload)
                    except ValueError as exc:
                        return self.send_json(400, {'error': str(exc)})
                ENGINE.wake_event.set()
                return self.send_json(200, result)
            if path in ('/api/home/bootstrap', '/api/home/cancel'):
                if not ENGINE.home_bootstrap:
                    return self.send_json(409, {'error': 'History engine is not ready'})
                if path.endswith('/cancel'):
                    ENGINE.home_bootstrap.cancel()
                    return self.send_json(202, {'ok': True})
                payload = self.read_json()
                if not ENGINE.home_bootstrap.start(import_recorder=payload.get('import_recorder', True)):
                    return self.send_json(409, {'error': 'One heavy training/bootstrap job at a time'})
                return self.send_json(202, {'ok': True})
            if path == "/api/discovery/rescan":
                with ENGINE.lock:
                    current_ready = bool(ENGINE.state_map)
                if not current_ready or HISTORY is None:
                    return self.send_json(409, {"error": "Home Assistant state/history engine not ready"})
                request = getattr(HISTORY, "request_discovery_rescan", None)
                if not callable(request):
                    return self.send_json(409, {"error": "Background discovery service is not ready"})
                if not request(threshold_override=1, reason="manual"):
                    # Rescan is an idempotent "ensure discovery is running" operation.
                    # Repeated UI clicks must not surface a technical conflict while the
                    # first Recorder scan is making progress.
                    return self.send_json(202, {
                        "ok": True,
                        "state": "running",
                        "already_running": True,
                        "message": "Recorder/discovery is already running",
                        "history": HISTORY.status(),
                    })
                return self.send_json(202, {
                    "ok": True,
                    "state": "running",
                    "message": "Recorder/discovery started in the background",
                    "manual_training": True,
                    "training_mode": "explicit_after_discovery",
                    "history": HISTORY.status(),
                })
            if path.startswith("/api/agents/") and path.endswith("/train"):
                agent_id = path.split("/")[3]
                agent = STORE.get_agent(agent_id)
                if not agent or HISTORY is None:
                    return self.send_json(404, {"error": "agent/history engine not found"})
                if agent.get("training_state") == "training":
                    return self.send_json(409, {"error": "this agent is already training"})
                try:
                    self._release_before_heavy_job(agent, "training")
                except Exception as exc:
                    return self.send_json(502, {"error": f"Could not release Control before training: {exc}"})
                decision = train_request_decision(
                    agent, STORE.get_model(agent_id) is not None
                )
                rebuild = bool(decision["rebuild"])
                resumed = bool(decision["resumed"])
                started = (
                    HISTORY.request_agent_rebuild(
                        agent_id,
                        rebuild_reason=decision.get("rebuild_reason"),
                    )
                    if rebuild else HISTORY.request_agent_resume(agent_id)
                )
                if not started:
                    return self.send_json(409, {"error": "another training job is already active; low-memory mode allows one at a time"})
                return self.send_json(202, {
                    "ok": True, "state": "training", "resumed": resumed,
                    "rebuild": rebuild,
                    "rebuild_reason": decision.get("rebuild_reason"),
                    "learning_path": decision.get("learning_path"),
                    "message": "Per-agent training started in low-memory mode",
                })
            if path.startswith("/api/agents/") and path.endswith("/resume"):
                agent_id = path.split("/")[3]
                agent = STORE.get_agent(agent_id)
                if not agent or HISTORY is None:
                    return self.send_json(404, {"error": "agent/history engine not found"})
                if agent.get("training_state") != "paused":
                    return self.send_json(409, {"error": "Resume is available only for PAUSED agents"})
                try:
                    self._release_before_heavy_job(agent, "resume_training")
                except Exception as exc:
                    return self.send_json(502, {"error": f"Could not release Control before training: {exc}"})
                started = HISTORY.request_agent_resume(agent_id)
                if not started:
                    return self.send_json(409, {"error": "training job is already active"})
                return self.send_json(202, {"ok": True, "state": "training", "message": "Resume scheduled from saved cursor"})
            if path.startswith("/api/agents/") and path.endswith("/verify-control"):
                agent_id = path.split("/")[3]
                agent = STORE.get_agent(agent_id)
                if not agent:
                    return self.send_json(404, {"error": "agent not found"})
                try:
                    return self.send_json(200, ENGINE.executor.verify(agent))
                except ValueError as exc:
                    return self.send_json(409, {'error': str(exc)})
            if path == "/api/agents":
                payload = self.read_json()
                error = validate_agent(payload)
                if error:
                    return self.send_json(400, {"error": error})
                requested_control = payload.get("mode") == "control"
                agent = STORE.create_agent({**payload, "mode": "paused"} if requested_control else payload)
                if requested_control:
                    return self.send_json(409, {"error": "New candidates must pass the historical behaviour benchmark before Control can be enabled", "agent_id": agent["id"], "mode": "paused"})
                ENGINE.models.pop(agent["id"], None)
                return self.send_json(201, agent)
            return self.send_json(404, {"error": "not_found"})
        except Exception as exc:
            traceback.print_exc()
            return self.send_json(500, {"error": str(exc)})

    def do_PATCH(self):
        if not self.require_trusted_client():
            return
        path, _, _ = self.path.partition("?")
        try:
            if not self.require_runtime():
                return
            if path.startswith("/api/agents/"):
                agent_id = path.split("/")[3]
                payload = self.read_json()
                review_request = payload.pop("control_reviewed", None)
                if "mode" in payload and payload["mode"] not in ("shadow", "control", "paused"):
                    return self.send_json(400, {"error": "invalid mode"})
                existing = STORE.get_agent(agent_id)
                if not existing:
                    return self.send_json(404, {"error": "agent not found"})
                error = validate_agent({**existing, **payload})
                if error:
                    return self.send_json(400, {"error": error})
                if ENGINE.history_manager and agent_id in ENGINE.history_manager.agent_jobs:
                    return self.send_json(409, {'error': 'Wait for this training job before editing the agent'})
                with ENGINE.executor.target_lock(existing['target_entity']):
                    existing = STORE.get_agent(agent_id)
                    if review_request is not None:
                        with ENGINE.lock:
                            target_state = ENGINE.state_map.get(existing["target_entity"])
                        if not target_state:
                            return self.send_json(409, {"error": "Target state unavailable; cannot review Control guard"})
                        set_review_approval(STORE, existing, target_state, bool(review_request))
                        if not bool(review_request) and existing.get("mode") == "control":
                            payload["mode"] = "shadow"

                    model_change = any(k in payload for k in ("min_value", "max_value", "input_entities", "additional_signal"))
                    disabling = "enabled" in payload and not bool(payload.get("enabled"))
                    leaving_control = existing.get("mode") == "control" and (
                        ("mode" in payload and payload.get("mode") != "control") or model_change or disabling
                    )
                    if leaving_control:
                        try:
                            ENGINE.executor.release_control(existing, reason="mode_or_settings_change")
                        except Exception as exc:
                            return self.send_json(502, {"error": f"Could not release Control safely: {exc}"})

                    if payload.get("mode") == "control":
                        if model_change:
                            return self.send_json(409, {"error": "Save model changes and Train before enabling Control"})
                        if existing.get("training_state") != "qualified":
                            return self.send_json(409, {"error": "Control requires a completed historical benchmark. Use Train/Resume first."})
                        qualification = assess_control_qualification(existing)
                        if not qualification.get("passed"):
                            return self.send_json(409, {"error": qualification.get("reason"), "control_qualification": qualification})
                        try:
                            ENGINE.take_control(existing, refresh=True)
                        except Exception as exc:
                            STORE.event(agent_id, "error", "automation_takeover_failed", str(exc))
                            return self.send_json(502, {"error": f"Control transition failed: {exc}. Any partial handoff was rolled back when possible."})

                    try:
                        agent = STORE.update_agent(agent_id, payload) if payload else STORE.get_agent(agent_id)
                    except Exception:
                        if payload.get("mode") == "control":
                            try:
                                ENGINE.executor.release_control(existing, reason="mode_commit_failed")
                            except Exception:
                                pass
                        raise
                    if payload.get("mode") == "control":
                        ENGINE.release_manual_hold(agent_id)
                    if not agent:
                        return self.send_json(404, {"error": "agent not found"})
                    if model_change:
                        ENGINE.models.pop(agent_id, None)
                        ENGINE.runtime.pop(agent_id, None)
                    return self.send_json(200, agent)
            return self.send_json(404, {"error": "not_found"})
        except Exception as exc:
            traceback.print_exc()
            return self.send_json(500, {"error": str(exc)})

    def do_DELETE(self):
        if not self.require_trusted_client():
            return
        path, _, _ = self.path.partition("?")
        try:
            if not self.require_runtime():
                return
            if path.startswith("/api/agents/") and path.endswith("/learning"):
                agent_id = path.split("/")[3]
                agent = STORE.get_agent(agent_id)
                if HISTORY is None or not agent:
                    return self.send_json(404, {"error": "agent/history engine not found"})
                try:
                    self._release_before_heavy_job(agent, "full_rebuild")
                except Exception as exc:
                    return self.send_json(502, {"error": f"Could not release Control before rebuild: {exc}"})
                if not HISTORY.request_agent_rebuild(
                    agent_id, rebuild_reason="explicit_manual_rebuild"
                ):
                    return self.send_json(409, {"error": "Another heavy job is active"})
                return self.send_json(202, {
                    "ok": True, "state": "training", "rebuild": True,
                    "rebuild_reason": "explicit_manual_rebuild",
                    "learning_path": "rebuild",
                    "message": "Full rebuild scheduled from the beginning of local history",
                })
            if path.startswith("/api/agents/"):
                agent_id = path.split("/")[3]
                agent = STORE.get_agent(agent_id)
                if agent and agent.get("mode") == "control":
                    try:
                        ENGINE.executor.release_control(agent, reason="agent_deleted")
                    except Exception as exc:
                        return self.send_json(502, {"error": f"Could not restore previous controllers before deletion: {exc}"})
                STORE.delete_agent(agent_id)
                ENGINE.models.pop(agent_id, None)
                ENGINE.runtime.pop(agent_id, None)
                return self.send_json(200, {"ok": True})
            return self.send_json(404, {"error": "not_found"})
        except Exception as exc:
            traceback.print_exc()
            return self.send_json(500, {"error": str(exc)})


def shutdown_runtime():
    try:
        if ENGINE is not None:
            try:
                errors = ENGINE.executor.release_all_control(reason="shutdown")
                if errors and STORE is not None:
                    STORE.event(None, "error", "control_shutdown_restore_failed",
                                "Some Control leases could not be restored during shutdown", {"errors": errors})
            except Exception:
                traceback.print_exc()
            if ENGINE.home_bootstrap:
                ENGINE.home_bootstrap.cancel()

        # Stop producers before the final durability barrier. This prevents a late HA
        # event/training callback from refilling a deferred queue after we have drained it.
        if EVENT_STREAM is not None:
            EVENT_STREAM.stop_event.set()
            # Receive can wait for five seconds. The stream then drains state and
            # manual feedback in order, before their downstream writers stop.
            if EVENT_STREAM.is_alive():
                EVENT_STREAM.join(timeout=27.0)
                if EVENT_STREAM.is_alive():
                    print("[shutdown] HA state or manual feedback drain timed out", flush=True)
        if HISTORY is not None:
            HISTORY.stop_event.set()
        if ENGINE is not None:
            # Optional U04b neural observer owns no physical authority or writes.
            # Stop after WS producer, before executor shutdown / durability barrier.
            action_observer = getattr(ENGINE, "universal_action_observer", None)
            if action_observer is not None:
                try:
                    action_observer.stop(timeout=2.0)
                except Exception as exc:
                    print(f"[shutdown] universal action observer: {type(exc).__name__}: {exc}", flush=True)
            observer = getattr(ENGINE, "universal_observer", None)
            if observer is not None:
                try:
                    observer.stop(timeout=2.0)
                except Exception as exc:
                    print(f"[shutdown] universal observer: {type(exc).__name__}: {exc}", flush=True)
            ENGINE.stop_event.set()
            candidate_manager = getattr(ENGINE, "agent_candidates", None)
            if candidate_manager is not None:
                candidate_manager.stop()

            # No new inference/poll work may be admitted after stop_event. Let already
            # running jobs finish before stopping the deferred writers so their final
            # decision/observation rows are included in the durability barrier.
            ENGINE.control_workers.shutdown(wait=True, cancel_futures=True)
            ENGINE.poll_worker.shutdown(wait=True, cancel_futures=True)
            registry_worker = getattr(ENGINE, "registry_worker", None)
            if registry_worker is not None:
                registry_worker.shutdown(wait=True, cancel_futures=True)
            housekeeping_worker = getattr(ENGINE, "housekeeping_worker", None)
            if housekeeping_worker is not None:
                housekeeping_worker.shutdown(wait=True, cancel_futures=True)

            for event_name in (
                "provenance_writer_event",
                "feature_journal_writer_event",
                "fast_light_writer_event",
            ):
                event = getattr(ENGINE, event_name, None)
                if event is not None:
                    event.set()

            for thread_name in (
                "provenance_writer_thread",
                "feature_journal_writer_thread",
                "fast_light_writer_thread",
            ):
                thread = getattr(ENGINE, thread_name, None)
                if thread is not None and thread.is_alive():
                    thread.join(timeout=2.5)

            def shutdown_step(name, callback):
                try:
                    return callback()
                except Exception as exc:
                    print(
                        f"[shutdown] {name} failed: {type(exc).__name__}: {exc}",
                        flush=True,
                    )
                    traceback.print_exc()
                    return None

            collector=getattr(ENGINE,'universal_training_collector',None)
            if collector is not None:
                shutdown_step('universal_training_collector',collector.stop)
            shutdown_step("context", lambda: ENGINE.context.save(force=True))
            candidate_manager = getattr(ENGINE, "agent_candidates", None)
            if candidate_manager is not None and candidate_manager.is_alive():
                candidate_manager.join(timeout=6.0)
            candidate_writer = getattr(candidate_manager, 'candidate_shadow_persistence_writer', None)
            if candidate_writer is not None:
                shutdown_step('candidate_evidence_writer', candidate_writer.close)
            flush_candidates = getattr(candidate_manager, "flush_candidate_shadow_decisions", None)
            if callable(flush_candidates):
                shutdown_step("candidate_shadow_decisions", lambda: flush_candidates(force=True))
            tournament = getattr(ENGINE, "context_tournament", None)
            if tournament is not None:
                deferred = getattr(tournament, '_deferred_observations', None)
                if deferred is not None:
                    shutdown_step("tournament_observer", lambda: deferred.close(timeout=None))
                tournament._shadow_flush_event.set()
                shutdown_step("context_tournament", tournament._flush_background_context)
            shutdown_step("teaching", lambda: ENGINE.teaching.flush(force=True))
            from runtime_background_compute import COMPUTE
            shutdown_step("isolated_compute", COMPUTE.close)
            shutdown_step("archive", lambda: ENGINE.flush_archive(force=True))

            flush_all_provenance = getattr(STORE, "_flush_all_provenance", None)
            if callable(flush_all_provenance):
                shutdown_step("provenance", flush_all_provenance)
            else:
                # Compatibility with older compositions/tests. Each class is attempted
                # independently so one failed audit table cannot suppress the others.
                for name in (
                    "_flush_provenance_events",
                    "_flush_provenance_decisions",
                    "_flush_provenance_acks",
                ):
                    callback = getattr(STORE, name, None)
                    if callable(callback):
                        shutdown_step(name, callback)

            flush_features = getattr(ENGINE, "flush_feature_journal", None)
            if callable(flush_features):
                shutdown_step("feature_journal", flush_features)
            shutdown_step("runtime_events", STORE.flush_events)
    except Exception:
        traceback.print_exc()
    finally:
        stop_cache = getattr(STORE, 'stop_runtime_cache', None)
        if callable(stop_cache):
            try:
                stop_cache()
            except Exception:
                traceback.print_exc()
        stop_retention = getattr(STORE, 'stop_storage_retention', None)
        if callable(stop_retention):
            stop_retention()
        stop_checkpoint = getattr(STORE, "stop_wal_checkpoint", None)
        if callable(stop_checkpoint):
            try:
                stop_checkpoint()
            except Exception:
                traceback.print_exc()
        stop_writer = getattr(STORE, "stop_persistence", None)
        if callable(stop_writer):
            stop_writer()
        stop_keeper = getattr(STORE, "stop_wal_keeper", None)
        if callable(stop_keeper):
            try:
                stop_keeper()
            except Exception:
                traceback.print_exc()


def run_initialize_runtime():
    """Also surface failures in outer runtime wrappers (for example the FIFO queue)."""
    try:
        initialize_runtime()
    except Exception as exc:
        traceback.print_exc()
        set_startup('error', STARTUP.get('step', 0),
                    f'Startup failed: {type(exc).__name__}: {exc}', error=exc)


def main():
    global HTTP_SERVER
    configure_runtime_threads(OPTIONS)
    try:
        nice_by = int(OPTIONS.get("process_nice", 10))
        if nice_by > 0 and hasattr(os, "nice"):
            os.nice(nice_by)
            print(f"Adaptive AI process niceness increased by {nice_by}; Home Assistant keeps CPU priority", flush=True)
    except Exception as exc:
        print(f"[startup] Could not adjust process niceness: {exc}", flush=True)

    server = ThreadingHTTPServer(("0.0.0.0", 8099), Handler)
    HTTP_SERVER = server
    set_startup("http_ready", 0, "Web interface ready; starting Adaptive AI runtime")
    print("Adaptive AI UI listening on :8099", flush=True)
    runtime_thread = threading.Thread(target=run_initialize_runtime, name="adaptive-ai-runtime-init", daemon=True)
    runtime_thread.start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        shutdown_runtime()
        server.server_close()
        HTTP_SERVER = None


if __name__ == "__main__":
    main()
