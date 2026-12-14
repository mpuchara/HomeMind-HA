"""Durable, idempotent admission for interactive generation workflow requests.

Correct labels are already durable when they are added.  This module makes the final
"Apply Correct" step equally durable without doing Candidate orchestration on the HTTP
thread.  The request is committed first, acknowledged with HTTP 202, and a tiny worker
later asks the existing generation workflow to create/coalesce the child Candidate.

The worker never performs historical training itself.  Candidate training remains owned by
TrainingQueue and therefore keeps the single-heavy-job safety boundary.
"""
from __future__ import annotations

from persistence_coordinator import persist_schema
import json
import threading
import time
import uuid
from urllib.parse import unquote, urlsplit

from sqlite_background import connection_session, is_sqlite_busy
from sqlite_health import StorageQuarantined, is_quarantined


CONTRACT_VERSION = 1
ACTION_CORRECT = "correct"
STATE_ACCEPTED = "accepted"
STATE_PROCESSING = "processing"
STATE_DONE = "done"
STATE_FAILED = "failed"


def ensure_tables(store):
    def create_schema(c):
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS agent_workflow_requests (
                request_id TEXT PRIMARY KEY,
                generation_ref TEXT NOT NULL,
                action TEXT NOT NULL,
                state TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                result_json TEXT NOT NULL DEFAULT '{}',
                error TEXT,
                created_ts REAL NOT NULL,
                started_ts REAL,
                finished_ts REAL,
                updated_ts REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_agent_workflow_requests_state_created
                ON agent_workflow_requests(state,created_ts);
            """
        )

    persist_schema(store, 'workflow_request_queue', create_schema)


def _json(raw, default=None):
    try:
        return json.loads(raw or "{}")
    except Exception:
        return {} if default is None else default


def _request_id(value=None):
    raw = str(value or "").strip()
    if not raw:
        return uuid.uuid4().hex
    if len(raw) > 128:
        raise ValueError("request_id is too long")
    if any(ord(ch) < 33 or ord(ch) > 126 for ch in raw):
        raise ValueError("request_id contains unsupported characters")
    return raw


class WorkflowRequestQueue(threading.Thread):
    daemon = True

    def __init__(self, manager, *, poll_seconds=30.0, start_worker=True):
        super().__init__(name="adaptive-ai-workflow-requests")
        self.manager = manager
        self.store = manager.store
        self.poll_seconds = max(0.05, float(poll_seconds))
        self.stop_event = threading.Event()
        self.wake_event = threading.Event()
        ensure_tables(self.store)
        self._recover()
        if start_worker:
            self.start()

    def _recover(self):
        # A process can stop after claiming a request but before Candidate orchestration
        # commits.  Re-admit that request on startup; the request_id and generation
        # workflow coalescing make replay deterministic and idempotent.
        def recover(c):
            c.execute(
                """UPDATE agent_workflow_requests
                   SET state=?,started_ts=NULL,updated_ts=?
                   WHERE state=?""",
                (STATE_ACCEPTED, time.time(), STATE_PROCESSING),
            )

        self.store.persist("workflow.recover", recover)

    @staticmethod
    def _public(row):
        if row is None:
            return None
        row = dict(row)
        return {
            "ok": row.get("state") != STATE_FAILED,
            "request_id": row["request_id"],
            "generation_ref": row["generation_ref"],
            "action": row["action"],
            "state": row["state"],
            "created_ts": row.get("created_ts"),
            "started_ts": row.get("started_ts"),
            "finished_ts": row.get("finished_ts"),
            "result": _json(row.get("result_json"), {}),
            "error": row.get("error"),
            "durable": True,
        }

    def status(self, request_id):
        rid = _request_id(request_id)
        with self.store.conn() as c:
            row = c.execute(
                "SELECT * FROM agent_workflow_requests WHERE request_id=?",
                (rid,),
            ).fetchone()
        return self._public(row)

    def enqueue_correct(self, generation_ref, request_id=None):
        rid = _request_id(request_id)
        ref = str(generation_ref or "").strip()
        if not ref:
            raise ValueError("generation reference is required")
        existing = self.status(rid)
        if existing is not None:
            if existing["action"] != ACTION_CORRECT or existing["generation_ref"] != ref:
                raise ValueError("request_id already belongs to a different workflow request")
            return existing
        if is_quarantined(self.store):
            self.store.sqlite_health.require_writable()

        now = time.time()
        read_parent = getattr(self.manager, "workflow_correct_parent_token", None)
        parent = read_parent(ref) if callable(read_parent) else None
        payload = json.dumps({"generation_ref": ref, "parent": parent}, separators=(",", ":"))
        def enqueue(c):
            existing = c.execute(
                "SELECT * FROM agent_workflow_requests WHERE request_id=?",
                (rid,),
            ).fetchone()
            if existing is not None:
                if str(existing["action"]) != ACTION_CORRECT or str(existing["generation_ref"]) != ref:
                    raise ValueError("request_id already belongs to a different workflow request")
                result = self._public(existing)
            else:
                c.execute(
                    """INSERT INTO agent_workflow_requests
                       (request_id,generation_ref,action,state,payload_json,result_json,error,
                        created_ts,started_ts,finished_ts,updated_ts)
                       VALUES(?,?,?,?,?,'{}',NULL,?,NULL,NULL,?)""",
                    (rid, ref, ACTION_CORRECT, STATE_ACCEPTED, payload, now, now),
                )
                result = {
                    "ok": True,
                    "request_id": rid,
                    "generation_ref": ref,
                    "action": ACTION_CORRECT,
                    "state": STATE_ACCEPTED,
                    "created_ts": now,
                    "started_ts": None,
                    "finished_ts": None,
                    "result": {},
                    "error": None,
                    "durable": True,
                }
            return result

        result = self.store.persist("workflow.enqueue_correct", enqueue, durable=True)
        self.wake_event.set()
        return result

    def _claim_next(self):
        with self.store.conn() as c:
            row = c.execute(
                """SELECT * FROM agent_workflow_requests
                   WHERE state=? ORDER BY created_ts,request_id LIMIT 1""",
                (STATE_ACCEPTED,),
            ).fetchone()
        if row is None:
            return None
        now = time.time()
        def claim(c):
            updated = c.execute(
                """UPDATE agent_workflow_requests
                   SET state=?,started_ts=COALESCE(started_ts,?),updated_ts=?
                   WHERE request_id=? AND state=?""",
                (STATE_PROCESSING, now, now, row["request_id"], STATE_ACCEPTED),
            )
            return updated.rowcount == 1

        with self.store.background_sqlite(retryable=False):
            if not self.store.persist("workflow.claim", claim):
                return None
        claimed = dict(row)
        claimed["state"] = STATE_PROCESSING
        claimed["started_ts"] = claimed.get("started_ts") or now
        return claimed

    def _finish(self, request_id, *, state, result=None, error=None, has_parent=False):
        raw = json.dumps(result or {}, separators=(",", ":"), default=str)
        while not self.stop_event.is_set():
            try:
                def finish(c):
                    now = time.time()
                    if state == STATE_FAILED and has_parent:
                        c.execute(
                            """UPDATE agent_correct_operations SET status='failed'
                               WHERE operation_id=? AND status='prepared'""", (request_id,)
                        )
                    c.execute(
                        """UPDATE agent_workflow_requests
                           SET state=?,result_json=?,error=?,finished_ts=?,updated_ts=?
                           WHERE request_id=? AND state=?""",
                        (state, raw, error, None if state == STATE_ACCEPTED else now,
                         now, request_id, STATE_PROCESSING),
                    )
                with self.store.background_sqlite(retryable=False):
                    self.store.persist("workflow.finish", finish)
                return True
            except Exception as exc:
                if not is_sqlite_busy(exc):
                    raise
                self.stop_event.wait(0.25)
        # Restart recovery will re-admit the processing row if shutdown interrupted
        # acknowledgement. The same operation ID replays an already-committed result.
        return False

    def process_once(self):
        row = self._claim_next()
        if row is None:
            return False
        rid = row["request_id"]
        parent = _json(row.get("payload_json")).get("parent")
        options = {"admitted_parent": parent} if parent is not None else {}
        try:
            if str(row.get("action")) != ACTION_CORRECT:
                raise ValueError(f"Unsupported workflow action: {row.get('action')}")
            with connection_session(self.store):
                result = self.manager.workflow_correct_commit(
                    str(row["generation_ref"]), request_id=rid, **options
                )
        except Exception as exc:
            if isinstance(exc, StorageQuarantined):
                return http.send_json(503, {"error": str(exc), "storage_state": "DATABASE CORRUPTED"})
            if is_sqlite_busy(exc):
                self._finish(rid, state=STATE_ACCEPTED)
                self.stop_event.wait(0.25)
                return True
            error = f"{type(exc).__name__}: {exc}"
            if self._finish(rid, state=STATE_FAILED, error=error, has_parent=parent is not None):
                self.store.event(
                    None, "error", "workflow_request_failed", f"Durable Correct request failed: {error}",
                    {"request_id": rid, "generation_ref": row["generation_ref"]},
                )
        else:
            if self._finish(rid, state=STATE_DONE, result=result):
                self.store.event(
                    None, "info", "workflow_request_done",
                    "Durable Correct request created/coalesced a child Candidate",
                    {
                        "request_id": rid,
                        "generation_ref": row["generation_ref"],
                        "child_generation_id": (result or {}).get("child_generation_id"),
                    },
                )
        return True

    def run(self):
        while not self.stop_event.is_set():
            # Clear before claiming: an admission committed before this clear is
            # found by SELECT; an admission after an empty SELECT sets the event
            # and wakes the wait. Clearing after wait could lose that notification.
            self.wake_event.clear()
            try:
                progressed = self.process_once()
            except Exception as exc:
                if not is_sqlite_busy(exc):
                    raise
                self.stop_event.wait(0.25)
                continue
            if progressed:
                continue
            if self.stop_event.is_set():
                break
            # Admission/stop wake immediately. This is only a recovery fallback
            # for writes from another process, not interactive request latency.
            self.wake_event.wait(self.poll_seconds)

    def stop(self):
        self.stop_event.set()
        self.wake_event.set()



def register_routes(registry, manager):
    """Bind durable Correct request admission/status to ExplicitRouteRegistry."""
    queue = manager.workflow_requests

    def status(http, params):
        request_id = unquote(params["request_id"])
        try:
            result = queue.status(request_id)
        except ValueError as exc:
            return http.send_json(400, {"error": str(exc)})
        if result is None:
            return http.send_json(404, {"error": "workflow request not found"})
        return http.send_json(200, result)

    def correct(http, params):
        ref = unquote(params["ref"])
        try:
            payload = http.read_json()
            payload = payload if isinstance(payload, dict) else {}
            with connection_session(getattr(queue, "store", None)):
                accepted = queue.enqueue_correct(ref, payload.get("request_id"))
            return http.send_json(202, accepted)
        except ValueError as exc:
            return http.send_json(409, {"error": str(exc)})
        except Exception as exc:
            if is_sqlite_busy(exc):
                return http.send_json(503, {"error": "SQLite is busy; retry this Correct request ID"})
            return http.send_json(
                500,
                {
                    "error": (
                        "Could not durably accept Correct request: "
                        f"{type(exc).__name__}: {exc}"
                    )
                },
            )

    registry.register(
        "GET",
        "workflow_request.status",
        r"^/api/agent-workflow-requests/(?P<request_id>[^/]+)$",
        status,
        require_trusted=True,
        require_runtime=True,
        priority=230,
    )
    registry.register(
        "POST",
        "workflow_request.correct",
        r"^/api/agent-workflow/(?P<ref>[^/]+)/correct$",
        correct,
        require_trusted=True,
        require_runtime=True,
        priority=230,
    )
    return registry

def install(manager, *, start_worker=True, legacy_http=True):
    if getattr(manager, "_workflow_request_queue_installed", False):
        return manager

    queue = WorkflowRequestQueue(manager, start_worker=start_worker)
    handler = manager.core.Handler
    original_get = handler.do_GET if legacy_http else None
    original_post = handler.do_POST if legacy_http else None
    original_stop = manager.stop

    def do_get(http):
        parsed = urlsplit(http.path)
        tokens = parsed.path.strip("/").split("/")
        if len(tokens) == 3 and tokens[:2] == ["api", "agent-workflow-requests"]:
            if not http.require_trusted_client() or not http.require_runtime():
                return
            request_id = unquote(tokens[2])
            try:
                status = queue.status(request_id)
            except ValueError as exc:
                return http.send_json(400, {"error": str(exc)})
            if status is None:
                return http.send_json(404, {"error": "workflow request not found"})
            return http.send_json(200, status)
        return original_get(http)

    def do_post(http):
        parsed = urlsplit(http.path)
        tokens = parsed.path.strip("/").split("/")
        if len(tokens) == 4 and tokens[:2] == ["api", "agent-workflow"] and tokens[3] == ACTION_CORRECT:
            if not http.require_trusted_client() or not http.require_runtime():
                return
            ref = unquote(tokens[2])
            try:
                payload = http.read_json()
                payload = payload if isinstance(payload, dict) else {}
                accepted = queue.enqueue_correct(ref, payload.get("request_id"))
                return http.send_json(202, accepted)
            except ValueError as exc:
                return http.send_json(409, {"error": str(exc)})
            except Exception as exc:
                return http.send_json(
                    500,
                    {"error": f"Could not durably accept Correct request: {type(exc).__name__}: {exc}"},
                )
        return original_post(http)

    def stop_with_requests():
        queue.stop()
        return original_stop()

    if legacy_http:
        handler.do_GET = do_get
        handler.do_POST = do_post
    manager.stop = stop_with_requests
    manager.workflow_requests = queue
    manager._workflow_request_queue_installed = True
    manager.workflow_request_contract = (
        "correct_commit_is_durable_idempotent_202_then_async_candidate_orchestration"
    )
    manager.workflow_request_contract_version = CONTRACT_VERSION
    manager.workflow_request_http_contract = (
        "explicit_registry_final_composition_legacy_http_optional"
    )
    return manager
