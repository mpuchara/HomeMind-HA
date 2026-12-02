"""0.14.132 deferred persistence and shutdown durability regressions."""
from pathlib import Path
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from provenance import ProvenanceJournal
from provenance_runtime import install as install_provenance
from storage import Store
from support import state
import test_executor as executor_fixture


ROOT = Path(__file__).resolve().parents[1]


class ProvenanceOverflowTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.temp.name) / "test.db")
        self.journal = ProvenanceJournal(self.store, clock=lambda: 1000.0)

    def tearDown(self):
        self.temp.cleanup()

    def test_pending_event_overflow_preserves_every_event_when_sync_flush_fails(self):
        self.journal._pending_event_limit = 2
        original = self.journal.flush_events_batch
        self.journal.flush_events_batch = Mock(side_effect=RuntimeError("sqlite busy"))
        try:
            for index in range(3):
                event_id, inserted = self.journal.record_event(
                    "light.kitchen",
                    state("light.kitchen", "on" if index % 2 else "off"),
                    event_time=100.0 + index,
                    received_time=100.0 + index,
                    source="ha_state_changed",
                    origin="own_command",
                    event_id=f"event-{index}",
                )
                self.assertTrue(inserted)
                self.assertEqual(event_id, f"event-{index}")
        finally:
            self.journal.flush_events_batch = original

        self.assertEqual(self.journal.pending_event_count(), 3)
        self.assertEqual(self.journal._dropped_pending_events, 0)
        self.assertEqual(self.journal._pending_event_overflow_sync, 1)
        self.assertEqual(self.journal._pending_event_overflow_errors, 1)
        self.assertGreaterEqual(self.journal._max_pending_events, 3)
        for index in range(3):
            self.assertEqual(
                self.journal.event(f"event-{index}")["origin"], "own_command"
            )

        self.assertEqual(self.journal.flush_events_batch(10), 3)
        self.assertEqual(self.journal.pending_event_count(), 0)
        fresh = ProvenanceJournal(self.store, clock=lambda: 2000.0)
        for index in range(3):
            self.assertEqual(fresh.event(f"event-{index}")["origin"], "own_command")


class DeferredDecisionRetryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = executor_fixture.ExecutorTests()
        self.fixture.setUp()
        self.core = SimpleNamespace(STORE=self.fixture.store, ENGINE=self.fixture.e)
        install_provenance(self.core)

    def tearDown(self):
        self.fixture.e.stop_event.set()
        event = getattr(self.fixture.e, "provenance_writer_event", None)
        if event is not None:
            event.set()
        thread = getattr(self.fixture.e, "provenance_writer_thread", None)
        if thread is not None:
            thread.join(timeout=1.0)
        self.fixture.tearDown()

    def test_failed_shadow_batch_flush_is_requeued_and_retryable(self):
        f = self.fixture
        f.store.update_agent(f.a["id"], {"mode": "shadow"})
        shadow = f.store.get_agent_config(f.a["id"])
        f.e.agent_configs = {f.a["id"]: dict(shadow)}

        result = f.e.executor.submit(f.intent(), {0: 1.0}, 1)
        self.assertEqual(result["status"], "SHADOW")
        before = f.e.provenance_deferred_snapshot()
        self.assertGreaterEqual(before["decisions"]["pending"], 1)

        original = f.e.provenance.record_decisions_batch
        f.e.provenance.record_decisions_batch = Mock(
            side_effect=RuntimeError("transient sqlite failure")
        )
        try:
            with self.assertRaises(RuntimeError):
                f.store._flush_provenance_decisions()
        finally:
            f.e.provenance.record_decisions_batch = original

        failed = f.e.provenance_deferred_snapshot()
        self.assertEqual(failed["decisions"]["pending"], before["decisions"]["pending"])
        self.assertGreaterEqual(failed["decisions"]["errors"], 1)

        flushed = f.store._flush_provenance_decisions()
        self.assertGreaterEqual(flushed, 1)
        after = f.e.provenance_deferred_snapshot()
        self.assertEqual(after["decisions"]["pending"], 0)

    def test_sparse_shadow_turns_reduce_transaction_count_with_exact_persisted_rows(self):
        f = self.fixture
        f.e.stop_event.set()
        f.e.provenance_writer_event.set()
        f.e.provenance_writer_thread.join(timeout=2.0)
        self.assertFalse(f.e.provenance_writer_thread.is_alive())
        f.store.update_agent(f.a["id"], {"mode": "shadow"})
        f.e.agent_configs = {f.a["id"]: f.store.get_agent_config(f.a["id"])}
        start = time.time() - 1.0
        clock = SimpleNamespace(monotonic=lambda: tick)

        def replay(coalesce_sparse):
            nonlocal tick
            trace = []
            with f.store.connection_session() as connection:
                connection.set_trace_callback(trace.append)
                try:
                    for turn in range(8):
                        tick = float(turn * 2)
                        for item in range(4):
                            index = turn * 4 + item
                            result = f.e.executor.submit(
                                f.intent(intent_id=f"sparse-{index}", created_at=start + index * .001, ttl=120),
                                {0: 1.0}, 1,
                            )
                            self.assertEqual(result["status"], "SHADOW")
                        f.store._flush_all_provenance(max_event_batches=4, coalesce_sparse=coalesce_sparse)
                    tick = 18.0
                    f.store._flush_all_provenance(max_event_batches=4, coalesce_sparse=coalesce_sparse)
                    rows = connection.execute(
                        "SELECT * FROM provenance_decisions ORDER BY created_time"
                    ).fetchall()
                finally:
                    connection.set_trace_callback(None)
            return trace.count("COMMIT"), [tuple(row) for row in rows]

        tick = 0.0
        with patch("provenance_runtime.time", clock):
            before_commits, before = replay(False)
            with f.store.conn() as connection:
                connection.execute("DELETE FROM provenance_decisions")
            after_commits, after = replay(True)
        self.assertEqual((before_commits, after_commits), (8, 2))
        self.assertEqual(len(after), 32)
        self.assertEqual(after, before)

        # A manual read barrier can still drain a fresh sparse batch.
        with patch("provenance_runtime.time", clock):
            result = f.e.executor.submit(f.intent(), {0: 1.0}, 1)
            self.assertEqual(result["status"], "SHADOW")
            self.assertEqual(f.store._flush_all_provenance(coalesce_sparse=True)["decisions"], 0)
            self.assertIsNotNone(f.e.provenance.decision(result["intent_id"]))

            linked = f.e.executor.submit(f.intent(teaching_id=7), {0: 1.0}, 1)
            self.assertEqual(linked["status"], "SHADOW")
            self.assertEqual(f.store._flush_all_provenance(coalesce_sparse=True)["decisions"], 1)
            self.assertIsNotNone(f.e.provenance.decision(linked["intent_id"]))


class ShutdownContractTests(unittest.TestCase):
    def test_deferred_writer_hooks_are_exposed_for_explicit_shutdown_drain(self):
        provenance = (ROOT / "adaptive_ai/src/provenance_runtime.py").read_text()
        observation = (ROOT / "adaptive_ai/src/observation_contract.py").read_text()
        self.assertIn("store._flush_all_provenance = flush_all_provenance", provenance)
        self.assertIn("engine.provenance_writer_thread = writer_thread", provenance)
        self.assertIn("engine.provenance_writer_event = deferred_event", provenance)
        self.assertIn("engine.flush_feature_journal = flush_feature_journal", observation)
        self.assertIn("engine.feature_journal_writer_thread = writer_thread", observation)
        self.assertIn("engine.feature_journal_writer_event = journal_event", observation)

    def test_shutdown_stops_producers_before_final_durability_barrier(self):
        source = (ROOT / "adaptive_ai/src/main.py").read_text()
        start = source.index("def shutdown_runtime():")
        end = source.index("\ndef run_initialize_runtime", start)
        shutdown = source[start:end]
        self.assertLess(
            shutdown.index("EVENT_STREAM.stop_event.set()"),
            shutdown.index("flush_all_provenance"),
        )
        self.assertLess(
            shutdown.index("ENGINE.stop_event.set()"),
            shutdown.index("flush_all_provenance"),
        )
        self.assertIn("EVENT_STREAM.join(timeout=6.0)", shutdown)
        self.assertIn("shutdown(wait=True, cancel_futures=True)", shutdown)
        self.assertIn("thread.join(timeout=2.5)", shutdown)
        self.assertIn('getattr(ENGINE, "flush_feature_journal", None)', shutdown)
        self.assertIn('shutdown_step("provenance", flush_all_provenance)', shutdown)
        self.assertIn('shutdown_step("feature_journal", flush_features)', shutdown)


if __name__ == "__main__":
    unittest.main()
