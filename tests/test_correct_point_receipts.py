import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import support
import manual_feedback_workflow
from agent_workflow_actions import ensure_workflow_tables
from storage import Store


class CorrectPointReceiptsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "addon.db"
        self.store = Store(self.path)
        ensure_workflow_tables(self.store)
        self.agent = {"id": "test-agent", "target_entity": "switch.fixture"}
        self.generation = {"generation_id": "test-generation", "generation_number": 2}
        self.prepare = Mock(return_value=({"switch.fixture": {"state": "off"}}, {}, {}))
        self.record = Mock(side_effect=self.record_label)
        manager = SimpleNamespace(
            store=self.store,
            engine=SimpleNamespace(
                manual_feedback_journal=object(),
                rl_teaching=SimpleNamespace(add_feedback_label=self.record),
                teaching=SimpleNamespace(point_context=self.prepare),
            ),
            workflow_add_correct_label=Mock(), workflow_undo_correct_label=Mock(),
            workflow_correct_commit=Mock(), workflow_change_decision=Mock(),
            workflow_correct_point=Mock(return_value={
                "desired": 0.0, "current": 0.0, "context_complete": True,
            }),
        )
        patches = (
            patch.object(manual_feedback_workflow, "_resolve_history_generation",
                         side_effect=lambda *_: (dict(self.generation), self.agent)),
            patch.object(self.store, "get_model", return_value={"version": 1}),
            patch.object(manual_feedback_workflow, "_retire_same_correct_point"),
            patch.object(manual_feedback_workflow, "_manual_value",
                         side_effect=lambda _agent, _state, desired: desired),
            patch.object(manual_feedback_workflow, "teaching_signature", return_value={"test": 1}),
        )
        for change in patches:
            change.start()
            self.addCleanup(change.stop)
        manual_feedback_workflow.install(manager)
        self.manager = manager
        self.save = manager.workflow_add_correct_label

    def record_label(self, agent, desired, sample_ts, **kwargs):
        with self.store.conn() as connection:
            self.assertEqual(connection.execute("PRAGMA synchronous").fetchone()[0], 2)
            row = connection.execute(
                "INSERT INTO app_meta VALUES('fixture-label', ?)", (str(desired),),
            )
        return {"ok": True, "label_id": row.lastrowid, "desired_value": desired,
                "sample_ts": sample_ts}

    def submit(self, desired=1, request_id="fixture-request"):
        return self.save("test-generation", desired, 123.0, request_id=request_id,
                         expected_generation_id="test-generation", expected_generation_number=2)

    def test_committed_result_is_replayed_after_restart_and_generation_change(self):
        result = self.submit()
        self.assertTrue(result["durable"])
        self.generation["generation_number"] = 3
        # A new Store models restart with empty process-local caches.
        self.store = Store(self.path)
        self.manager.store = self.store
        self.assertEqual(self.submit(), result)
        self.prepare.assert_called_once()
        self.record.assert_called_once()
        with self.assertRaisesRegex(ValueError, "different Correct point"):
            self.submit(desired=0)
        with self.assertRaisesRegex(ValueError, "Generation changed"):
            self.submit(request_id="new-point")

    def test_receipt_insert_failure_rolls_back_label_and_allows_identical_retry(self):
        with self.store.conn() as connection:
            connection.execute("""CREATE TRIGGER reject_receipt BEFORE INSERT
                ON agent_correct_point_receipts BEGIN SELECT RAISE(ABORT, 'fixture'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "fixture"):
            self.submit()
        with self.store.conn() as connection:
            self.assertIsNone(connection.execute(
                "SELECT 1 FROM app_meta WHERE key='fixture-label'").fetchone())
            connection.execute("DROP TRIGGER reject_receipt")
        self.assertTrue(self.submit()["durable"])

    def test_concurrent_retries_under_real_writer_contention_commit_once(self):
        with closing(sqlite3.connect(self.path, isolation_level=None)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                self.submit()
            writer.execute("ROLLBACK")
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.submit) for _ in range(2)]
            results = [future.result(timeout=3) for future in futures]
        self.assertEqual(results[0], results[1])
        self.record.assert_called_once()
        with self.store.conn() as connection:
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")


class CoordinatedPointReceiptsTests(CorrectPointReceiptsTests):
    def setUp(self):
        super().setUp()
        self.store.start_persistence()
        self.addCleanup(self.store.stop_persistence)

    def test_owner_transaction_and_caller_publication(self):
        from threading import get_ident
        caller = get_ident()
        writes, publications = [], []

        def publish():
            with closing(sqlite3.connect(self.path)) as conn:
                row = conn.execute("SELECT * FROM app_meta WHERE key='fixture-label'").fetchone()
                publications.append((get_ident(), row[1]))

        def write(*args, **kwargs):
            writes.append(get_ident())
            self.store.after_correct_label_commit(publish)
            return self.record_label(*args, **kwargs)

        self.record.side_effect = write
        result = self.submit()
        self.assertEqual(self.submit(), result)
        self.assertEqual(writes, [self.store._persistence.worker.ident])
        self.assertEqual(publications, [(caller, "1.0")])
