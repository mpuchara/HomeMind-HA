"""Exercise the shipped HA receive loop with a blocked state consumer."""

import threading
from unittest.mock import patch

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
            executor._dispatch_service("light", "turn_on", {"entity_id": "light.test"})
        except RuntimeError as exc:
            assert "until HA state reconciliation" in str(exc)
        else:
            raise AssertionError("Control dispatched during a transport failure")
        service.assert_not_called()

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
