"""Exercise the shipped HA receive loop with a blocked state consumer."""

import threading
from unittest.mock import Mock, patch

import pytest
import support  # noqa: F401
import engine as engine_module
from engine import HAEventStream
from test_release_117_ha_websocket_id_order import FakeEngine, FakeWebSocket


def test_socket_keeps_receiving_with_a_blocked_consumer():
    engine = FakeEngine()
    consumer_started = threading.Event()
    release = threading.Event()
    overflow_received = threading.Event()
    receipts = []

    def consume(data):
        receipts.append(data["_hm_state_event_timing"].received_time)
        consumer_started.set()
        assert release.wait(5)

    engine.on_state_changed = consume
    stream = HAEventStream(engine)
    stream.transport.records = 2

    class BurstSocket(FakeWebSocket):
        def recv(self, timeout=None):
            if timeout is None:
                return super().recv(timeout)
            if len(self.loop_messages) == 2:
                assert consumer_started.wait(5)
            if len(self.loop_messages) == 1:
                overflow_received.set()
            return super().recv(timeout)

    socket = BurstSocket()
    socket.loop_messages = [
        {"id": 2, "type": "event", "event": {"data": {
            "entity_id": f"sensor.test_{index}", "new_state": {"state": "on"},
        }}}
        for index in range(3)
    ]
    with patch.object(engine_module, "ws_connect", return_value=socket):
        stream.start()
        try:
            assert overflow_received.wait(5)
            assert engine.wake_event.wait(5)
            pending = stream.transport.snapshot()
            assert pending["records"] == 2
            assert pending["completed"] == 1  # Connection marker only.
            assert pending["lost"] >= 1
            assert engine.state_resync_urgent
        finally:
            stream.stop_event.set()
            release.set()
            stream.join(timeout=5)
    assert not stream.is_alive()
    assert len(receipts) == 2
    assert receipts == sorted(receipts)
    assert stream.transport.snapshot()["bytes"] == 0


def test_byte_budget_rejects_an_oversized_state_frame():
    engine = FakeEngine()
    stream = HAEventStream(engine)
    stream.transport.bytes_limit = 512
    socket = FakeWebSocket()
    socket.loop_messages = [
        {"id": 2, "type": "event", "event": {"data": {
            "entity_id": "sensor.large", "new_state": {"state": "x" * 2048},
        }}},
    ]
    calls = []
    engine.on_state_changed = calls.append
    with patch.object(engine_module, "ws_connect", return_value=socket):
        stream.start()
        try:
            assert engine.wake_event.wait(5)
        finally:
            stream.stop_event.set()
            stream.join(timeout=5)
    assert not stream.is_alive()
    assert not calls
    assert stream.transport.snapshot()["lost"] >= 1
    assert engine.state_resync_urgent


def test_rest_does_not_replace_a_websocket_state_queued_during_the_request(tmp_path):
    import json
    from engine import Engine
    from storage import Store

    store = Store(tmp_path / "test.db")
    entity = "sensor.test"
    older = {"entity_id": entity, "state": "old", "attributes": {},
             "last_updated": "2026-01-01T10:00:00+00:00"}
    newer = dict(older, state="new", last_updated="2026-01-01T10:00:01+00:00")
    poll_started = threading.Event()
    frame_queued = threading.Event()
    errors = []

    def rest_request():
        poll_started.set()
        assert frame_queued.wait(5)
        return [older]

    with patch.object(engine_module, "STORE", store), \
         patch.object(engine_module.HA, "states", side_effect=rest_request):
        engine = Engine()
        stream = HAEventStream(engine)

        def refresh():
            try:
                engine.refresh_states()
            except Exception as exc:
                errors.append(exc)

        poll = threading.Thread(target=refresh)
        poll.start()
        try:
            assert poll_started.wait(5)
            raw = json.dumps({"event": {"data": {"entity_id": entity, "new_state": newer}}})
            receipt = engine_module.now_ts()
            timing = engine_module.state_event_timing({"new_state": newer}, receipt)
            stream._offer("state", (raw, receipt, 0.0, timing), len(raw))
            frame_queued.set()
            stream.transport.worker.start()
            poll.join(timeout=5)
            assert not poll.is_alive()
            assert not errors
            assert engine.state_map[entity] == newer
            assert engine.entity_state_received_ts[entity] == receipt
        finally:
            frame_queued.set()
            poll.join(timeout=6)
            if stream.transport.worker.ident is not None:
                stream.transport.close()

def test_consumer_session_failure_is_visible_and_blocks_control():
    from contextlib import contextmanager
    from executor import Executor

    @contextmanager
    def unavailable_session():
        raise OSError("database unavailable")
        yield

    engine = FakeEngine()
    engine.refresh_states = lambda: {}
    stream = HAEventStream(engine)
    executor = Executor(engine)
    stream.transport.session = unavailable_session
    stream.transport.worker.start()
    try:
        assert engine.wake_event.wait(5)
        assert stream.transport.snapshot()["failed"]
    finally:
        stream.transport.close()
    assert not stream.transport.worker.is_alive()
    assert stream.transport.snapshot()["lost"] == 1
    assert engine.state_resync_urgent
    assert "database unavailable" in engine.ws_error
    with patch("executor.HA.service") as service:
        try:
            executor._service("light", "turn_on", {"entity_id": "light.test"})
        except RuntimeError as exc:
            assert "until HA state reconciliation" in str(exc)
        else:
            raise AssertionError("Control dispatched during a transport failure")
        service.assert_not_called()
        executor._service("automation", "turn_on", {"entity_id": "automation.restore"},
                          restoring_ownership=True)
        service.assert_called_once_with("automation", "turn_on", {"entity_id": "automation.restore"})

def test_consumer_reopens_session_after_transient_failure():
    from contextlib import contextmanager

    engine = FakeEngine()
    stream = HAEventStream(engine)
    failed = threading.Event()
    calls = []

    @contextmanager
    def flaky_session():
        if not failed.is_set():
            failed.set()
            raise OSError("transient database failure")
        yield

    stream.transport.session = flaky_session
    engine.on_state_changed = calls.append
    stream.transport.worker.start()
    try:
        assert engine.wake_event.wait(5)
        with stream.transport.condition:
            assert stream.transport.condition.wait_for(
                lambda: not stream.transport.failed, timeout=5
            )
        assert stream.transport.checkpoint() == (0, 1)
        assert stream.transport.offer("connection", (True, 1.0), 1)
        assert stream.transport.wait_through(1, timeout=5)
        assert not calls
        assert engine.state_resync_urgent
    finally:
        stream.transport.close()

@pytest.mark.parametrize("with_model, state_gap", [(False, False), (True, False), (True, True)])
def test_blocked_manual_feedback_write_does_not_delay_next_state(tmp_path, with_model, state_gap):
    from types import SimpleNamespace
    from engine import Engine
    import json
    from context import context_scalar
    from manual_context_learning import _ensure_table
    from manual_feedback_lifecycle import install_runtime
    from manual_feedback_rl import JournaledRLTeaching
    from manual_feedback_unified import UnifiedManualFeedbackJournal
    from provenance_runtime import install as install_provenance
    from storage import Store

    store = Store(tmp_path / "test.db")
    sensor = "sensor.room_temperature"
    agent = store.create_agent(support.agent(
        mode="paused", training_state="waiting", input_entities=[sensor],
    ))
    target = agent["target_entity"]
    change = support.state(target, "on") | {"context": {"user_id": "operator", "id": "manual"}}
    sensor_after = support.state(sensor, "22", unit_of_measurement="°C", device_class="temperature")
    sensor_before = dict(sensor_after, state="20")
    entered = threading.Event()
    release = threading.Event()
    received = threading.Event()

    def frame(state):
        return {"id": 2, "type": "event", "event": {"data": {
            "entity_id": state["entity_id"], "new_state": state,
        }}}

    class ManualSocket(FakeWebSocket):
        def recv(self, timeout=None):
            if timeout is not None and len(self.loop_messages) == 1:
                assert entered.wait(5)
            if timeout is not None and not self.loop_messages:
                received.set()
                stream.stop_event.wait(0.1)
            return super().recv(timeout)

    socket = ManualSocket()
    socket.loop_messages = [frame(change), frame(sensor_after)]

    with patch.object(engine_module, "STORE", store), \
         patch.object(engine_module, "ws_connect", return_value=socket):
        engine = Engine()
        engine.state_map = {target: support.state(target), sensor: sensor_before}
        engine.manual_feedback_journal = UnifiedManualFeedbackJournal(store)
        engine.rl_teaching = JournaledRLTeaching(store, engine)
        def enqueue(*_args):
            entered.set()
            assert release.wait(5)
            return {"generation_id": "candidate"}

        engine.agent_candidates = SimpleNamespace(enqueue=Mock(side_effect=enqueue))
        if with_model:
            engine.context.configure(engine.state_map)
            store.save_model(agent["id"], engine.policy(agent).serialize())
        core = SimpleNamespace(ENGINE=engine, STORE=store, runtime_available=lambda: True)
        _ensure_table(store)
        install_runtime(core)
        install_provenance(core)
        record = engine.manual_feedback_journal.record

        expect_candidate = with_model and not state_gap

        def slow_record(**kwargs):
            if not expect_candidate:
                entered.set()
                assert release.wait(5)
            return record(**kwargs)

        stream = HAEventStream(engine)
        if state_gap:
            engine.state_resync_urgent = True
        with patch.object(engine.manual_feedback_journal, "record", side_effect=slow_record):
            stream.start()
            try:
                assert received.wait(5)
                sequence, _ = stream.transport.checkpoint()
                assert stream.transport.wait_through(sequence, 5)
                assert engine.state_map[sensor] == sensor_after
                assert engine.runtime[agent["id"]]["manual_override_until"] > engine_module.now_ts()
                if expect_candidate:
                    assert len(engine.rl_teaching.labels(agent["id"])) == 1
                else:
                    assert engine.manual_feedback_journal.latest(agent["id"]) is None
            finally:
                release.set()
                stream.stop_event.set()
                stream.join(timeout=5)
                engine.stop_event.set()
                engine.provenance_writer_event.set()
                engine.provenance_writer_thread.join(timeout=5)
        assert not stream.is_alive()
        assert not engine.provenance_writer_thread.is_alive()

    transport = stream.manual_feedback_transport.snapshot()
    assert transport["lost"] == 0, transport["last_gap"]
    row = engine.manual_feedback_journal.latest(agent["id"])
    assert row["correct_action"] == 1
    if expect_candidate:
        engine.agent_candidates.enqueue.assert_called_once_with(agent["id"], "manual_feedback")
        assert len(engine.rl_teaching.labels(agent["id"])) == 1
    else:
        engine.agent_candidates.enqueue.assert_not_called()
    with store.conn() as connection:
        snapshot = connection.execute(
            "SELECT snapshot_json FROM manual_context_feedback WHERE agent_id = ?", (agent["id"],)
        ).fetchone()
        if state_gap:
            assert snapshot is None
            assert row["context_signature"]["meta:context_complete"] == 0.0
        else:
            assert snapshot is not None
            stored_value = json.loads(snapshot["snapshot_json"])[sensor]["v"]
            assert stored_value == round(context_scalar(sensor, sensor_before, agent), 8)
            assert stored_value != round(context_scalar(sensor, sensor_after, agent), 8)

def test_gap_persists_receipt_bounds_to_diagnostic_events(tmp_path):
    from storage import Store

    store = Store(tmp_path / "test.db")
    engine = FakeEngine()
    stream = HAEventStream(engine)
    transport = stream.transport
    transport.records = 1
    assert transport.offer("connection", (True, 1.0), 1, received_at=1.0)
    assert not transport.offer("state", None, 1, received_at=10.0)
    assert not transport.offer("state", None, 1, received_at=12.0)

    with patch.object(engine_module, "STORE", store):
        transport.worker.start()
        try:
            assert transport.wait_through(1, timeout=5)
        finally:
            transport.close()

    assert engine.state_resync_urgent
    store.flush_events()
    reopened = Store(store.path)
    gap = next(event["data"] for event in reopened.list_events()
               if event["kind"] == "ha_event_transport_gap")
    assert gap == {"reason": "state_event_queue_overflow", "first_received": 10.0,
                   "last_received": 12.0, "count": 2, "lost_total": 2, "lane": "state"}

def test_manual_hold_release_cannot_be_undone_by_an_older_feedback(tmp_path):
    import sqlite3
    from engine import Engine
    from storage import Store

    store = Store(tmp_path / "test.db")
    agent = support.agent()
    aid = agent["id"]
    hold = f"manual_hold:{aid}"
    source = f"manual_hold_source:{aid}"
    with patch.object(engine_module, "STORE", store):
        engine = Engine()
        rt = engine.runtime.setdefault(aid, {})
        assert engine.set_manual_hold(agent, rt, 10.0)
        first_until = rt["manual_override_until"]
        with store.conn() as connection:
            connection.execute(
                "CREATE TRIGGER reject_hold_clear BEFORE UPDATE ON app_meta "
                "WHEN NEW.key LIKE 'manual_hold_source:%' AND NEW.value='' "
                "BEGIN SELECT RAISE(ABORT, 'internal fixture'); END"
            )
        with pytest.raises(sqlite3.IntegrityError):
            engine.release_manual_hold(aid)
        assert rt["manual_override_until"] == first_until
        assert float(store.meta_get(hold)) == first_until
        assert store.meta_get(source) == "explicit_user_v8"
        with store.conn() as connection:
            connection.execute("DROP TRIGGER reject_hold_clear")

        with patch.object(engine_module, "now_ts", return_value=20.0):
            engine.release_manual_hold(aid)
        assert not engine.set_manual_hold(agent, rt, 10.0)
        assert rt["manual_override_until"] == 0.0
        reopened = Store(store.path)
        assert reopened.meta_get(hold) == "0"
        assert reopened.meta_get(source) == ""


def test_gap_callback_failure_keeps_receipt_bounds_and_consumer_alive():
    from contextlib import nullcontext
    from threading import Event
    from state_event_transport import StateEventTransport

    delivered, consumed = [], []
    retry = Event()
    release = Event()

    def report(gap):
        delivered.append(gap)
        if len(delivered) == 1:
            raise OSError('sink unavailable')
        retry.set()
        assert release.wait(5)

    transport = StateEventTransport(lambda kind, data: consumed.append(data), report,
                                    nullcontext, records=1, bytes_limit=4)
    transport.worker.start()
    try:
        assert not transport.offer('state', 'large', 5, received_at=35.)
        assert retry.wait(5)
        assert not transport.wait_through(0, .05)
        assert transport.snapshot()['failed']
        release.set()
        with transport.condition:
            assert transport.condition.wait_for(lambda: not transport.failed, timeout=5)
        assert delivered[0] == delivered[1]
        assert delivered[1]['first_received'] == delivered[1]['last_received'] == 35.
        assert transport.snapshot()['report_failures'] == 1
        assert transport.checkpoint() == (0, 1)
        assert transport.offer('state', 'next', 4)
        assert transport.wait_through(1, 5)
        assert consumed == ['next']
    finally:
        release.set()
        transport.close()
