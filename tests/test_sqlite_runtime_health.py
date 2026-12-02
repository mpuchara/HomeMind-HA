import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import support
from sqlite_health import StorageQuarantined
from storage import Store
from storage_retention import StorageRetention
from wal_checkpoint import WALCheckpointWorker


class SQLiteRuntimeHealthTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "addon.db"
        self.store = Store(self.path)

    def test_bad_table_latches_write_block_but_healthy_reads_still_work(self):
        with closing(sqlite3.connect(self.path)) as conn, conn:
            conn.execute("CREATE TABLE damaged_fixture(x)")
            conn.execute("INSERT INTO damaged_fixture VALUES (17)")
            size = conn.execute("PRAGMA page_size").fetchone()[0]
            root = conn.execute(
                "SELECT rootpage FROM sqlite_master WHERE name='damaged_fixture'"
            ).fetchone()[0]
        # Test fixture only. Invalidate the b-tree page type without touching schema.
        with self.path.open("r+b") as file:
            file.seek((root - 1) * size)
            file.write(b"\0")

        with self.assertRaises(sqlite3.DatabaseError) as failure:
            with self.store.conn() as conn:
                conn.execute("SELECT * FROM damaged_fixture").fetchall()
        self.assertEqual(failure.exception.sqlite_errorcode & 255, sqlite3.SQLITE_CORRUPT)
        health = self.store.sqlite_snapshot()["integrity_health"]
        self.assertEqual(health["state"], "DATABASE CORRUPTED")
        self.assertEqual(health["error_counts"], {"SQLITE_CORRUPT": 1})
        with self.store.conn() as conn:
            conn.execute("BEGIN")
            self.assertIsNone(conn.execute(
                "SELECT value FROM app_meta WHERE key='blocked'").fetchone())
            with self.assertRaises(StorageQuarantined):
                conn.execute("INSERT INTO app_meta VALUES ('blocked','yes')")
        with self.assertRaises(StorageQuarantined):
            with self.store.correct_label_transaction():
                self.fail("unavailable transaction entered")
        self.assertEqual(StorageRetention(self.store, 14).run_once(), 0)
        worker = WALCheckpointWorker(self.store)
        self.assertFalse(worker.reclaim(None, {}))

    def test_busy_and_full_are_counted_without_permanent_quarantine(self):
        with closing(sqlite3.connect(self.path, isolation_level=None)) as other:
            other.execute("BEGIN IMMEDIATE")
            with self.assertRaises(sqlite3.OperationalError):
                with self.store.background_sqlite(timeout_ms=0), self.store.conn() as conn:
                    conn.execute("INSERT INTO app_meta VALUES ('fixture','test')")
            other.execute("ROLLBACK")
        self.assertEqual(self.store.sqlite_snapshot()["integrity_health"]["state"], "DATABASE BUSY")

        with self.assertRaises(sqlite3.OperationalError):
            with self.store.conn() as conn:
                pages = conn.execute("PRAGMA page_count").fetchone()[0]
                conn.execute(f"PRAGMA max_page_count={pages}")
                conn.execute("INSERT INTO app_meta VALUES ('oversized', zeroblob(2097152))")
        health = self.store.sqlite_snapshot()["integrity_health"]
        self.assertEqual(health["state"], "STORAGE PRESSURE")
        self.assertEqual(health["error_counts"], {"SQLITE_BUSY": 1, "SQLITE_FULL": 1})
        self.assertFalse(health["write_blocked"])
        with self.store.conn() as conn:
            conn.execute("INSERT INTO app_meta VALUES ('fixture','recovered')")
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_quarantine_during_an_open_write_rolls_it_back(self):
        broken = self.path.with_name("broken-fixture.db")
        broken.write_bytes(b"fixture that is not a SQLite database")
        with self.assertRaises(sqlite3.DatabaseError) as failure:
            with closing(sqlite3.connect(broken)) as candidate:
                candidate.execute("SELECT COUNT(*) FROM sqlite_master")
        self.assertEqual(failure.exception.sqlite_errorcode & 255, sqlite3.SQLITE_NOTADB)

        with self.assertRaises(StorageQuarantined):
            with self.store.conn() as conn:
                conn.execute("INSERT INTO app_meta VALUES ('uncommitted','no')")
                # Inject the error at the commit boundary of a healthy fixture.
                self.store.sqlite_health.observe(failure.exception)
        with self.store.conn() as conn:
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM app_meta WHERE key='uncommitted'").fetchone())
            self.assertEqual(conn.execute("PRAGMA quick_check").fetchone()[0], "ok")
