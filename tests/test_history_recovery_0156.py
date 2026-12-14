"""Real on-disk damage fixtures; no synthetic DatabaseError in salvage tests."""
from contextlib import closing
import hashlib
import json
import math
from pathlib import Path
import shutil
import sqlite3
import sys
from tempfile import TemporaryDirectory
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import support
from archive_reads import open_archive_reader
from storage import Store
from history_recovery import prepare_generation, safe_segments, publish_generation, RecoveryUnavailable
from replay import RAMReplayIndex, SQLiteTemporalTracker
from context_engine import ContextEngine
from settings import DEFAULT_OPTIONS
from training_process import agent_config_fingerprint, training_history_scope


class RealRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.source = self.root/'source.db'
        self.store = Store(self.source)
        self.entities = ['switch.target', 'binary_sensor.motion']
        rows = []
        for i in range(2500):
            # Physical row order deliberately differs from timestamp order.
            t = 1000.0 + ((i*47) % 2500)*30
            rows.extend([(self.entities[0], t, 'on' if i%2 else 'off', {}, None, 'ha_history_full'),
                         (self.entities[1], t-2, 'on' if i%2 else 'off', {'device_class':'motion'}, None, 'ha_history_full')])
        self.store.archive_batch(rows)
        with self.store.conn() as c:
            c.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            self.page_size = c.execute('PRAGMA page_size').fetchone()[0]
            root = c.execute("SELECT rootpage FROM sqlite_master WHERE name='entity_history'").fetchone()[0]
            self.expected = [tuple(r) for r in c.execute('SELECT * FROM entity_history ORDER BY id')]
        raw = self.source.read_bytes()
        def leaves(page):
            offset = (page-1)*self.page_size
            header = offset + (100 if page == 1 else 0)
            if raw[header] == 13:
                return [(page,)]
            self.assertEqual(raw[header], 5)
            count = int.from_bytes(raw[header+3:header+5], 'big')
            children = [int.from_bytes(raw[header+8:header+12], 'big')]
            for i in range(count):
                pos = int.from_bytes(raw[header+12+2*i:header+14+2*i], 'big') + offset
                children.append(int.from_bytes(raw[pos:pos+4], 'big'))
            return [leaf for child in children for leaf in leaves(child)]
        self.pages = sorted(leaves(root))
        self.destination = self.root/'generation.db'

    def damage(self, page):
        with self.source.open('r+b') as stream:
            stream.seek((int(page)-1)*self.page_size)
            stream.write(b'\xff')

    def recover(self, **kw):
        return prepare_generation(self.source, self.destination, self.entities, 900, 77000, **kw)

    def test_worker_must_use_parent_bootstrap_and_cannot_recreate_stale_fence(self):
        from training_generation import TrainingBootstrapRequired

        first_source = self.source.read_bytes()
        with self.assertRaises(TrainingBootstrapRequired):
            self.recover(require_bootstrap=True)
        with patch.dict("os.environ", ADAPTIVE_AI_TRAINING_SOURCE_READ_ONLY="1"):
            with self.assertRaises(TrainingBootstrapRequired):
                self.recover()
        self.assertEqual(self.source.read_bytes(), first_source)
        self.assertFalse(self.destination.exists())

        with patch("storage.STORE", self.store):
            self.assertFalse(self.recover(bootstrap_only=True)["reused"])
            self.assertTrue(self.recover(bootstrap_only=True)["reused"])
        with self.store.conn() as connection:
            connection.execute(
                "UPDATE entity_history SET state='changed' WHERE entity_id=? AND ts=?",
                (self.entities[0], 1000),
            )
        with self.assertRaisesRegex(TrainingBootstrapRequired, "prefix changed"):
            self.recover(require_bootstrap=True)
        self.assertFalse(self.destination.exists())

        with patch("storage.STORE", self.store):
            restarted = self.recover(bootstrap_only=True, restart_stale_history=True)
        self.assertFalse(restarted["reused"])
        self.assertTrue(restarted["stale_history_checkpoint_restarted"])
        result = self.recover(require_bootstrap=True)
        self.assertFalse(result["resumed"], "Parent bootstrap does not imply a resumed archive copy")
        with closing(sqlite3.connect(self.destination)) as connection:
            row = connection.execute(
                "SELECT state FROM entity_history WHERE entity_id=? AND ts=?",
                (self.entities[0], 1000),
            ).fetchone()
            self.assertEqual(row, ("changed",))

    @unittest.skipUnless(sys.platform.startswith('linux'), 'supervised Linux scratch policy')
    def test_supervised_replay_rejects_unavailable_or_full_tmpfs_without_disk_fallback(self):
        import storage
        import training_process as process
        import training_scratch as scratch
        from storage_budget import StoragePressure

        agent = self.store.create_agent(support.agent(target_entity=self.entities[0]))
        job = dict(agent_id=agent['id'], options={}, result_path=str(self.root / 'capacity.result.json'),
                   start_ts=900, end_ts=77000, generation_rebuild=True)
        with patch.object(scratch, '_verified_tmpfs', return_value=False):
            with self.assertRaises(StoragePressure) as unavailable:
                process._prepare_parent_generation(SimpleNamespace(), job, self.store)
        self.assertEqual(unavailable.exception.reason, 'training_tmpfs_unavailable')

        directory = process._generation_path(job).parent
        with (patch.object(storage, 'STORE', self.store),
              patch.object(scratch.shutil, 'disk_usage', return_value=SimpleNamespace(free=12 * 1024**2))):
            with self.assertRaises(StoragePressure) as full:
                process._prepare_parent_generation(SimpleNamespace(), job, self.store)
        self.assertEqual(full.exception.reason, 'training_tmpfs_capacity')
        self.assertFalse((self.root / 'history_generations').exists())
        self.assertEqual(list(directory.iterdir()), [])
        directory.rmdir()

    @unittest.skipUnless(sys.platform.startswith('linux'), 'supervised Linux scratch policy')
    def test_interrupted_replay_retires_tmpfs_artifact_only_after_worker_exit(self):
        import training_process as process
        from training_scratch import verify_directory

        job = dict(job_id='abandoned', agent_id='agent', generation_storage='tmpfs',
                   result_path=str(self.root / 'abandoned.result.json'),
                   status_path=str(self.root / 'abandoned.status.json'))
        job_path = self.root / 'abandoned.job.json'
        job['checksum'] = process.descriptor_checksum(job)
        process._atomic_json(job_path, job)
        process._atomic_json(job['status_path'], {'worker_pid': 67532})
        generation = process._generation_path(job)
        verify_directory(generation.parent, create=True)
        self.addCleanup(process._remove_worker_generation, job)
        generation.write_bytes(b'isolated incomplete replay')
        with patch.object(process, '_same_process_alive', return_value=True):
            with self.assertRaises(process.WorkerSQLiteBusy):
                process._retire_abandoned_replay(job, job_path)
        self.assertTrue(generation.is_file())
        with patch.object(process, '_same_process_alive', return_value=False):
            process._retire_abandoned_replay(job, job_path)
        self.assertFalse(generation.exists())

    def test_empty_rebuild_target_stops_before_copying_its_context(self):
        from training_generation import Preparation

        target = 'switch.unobserved'
        configured = self.store.create_agent(support.agent(target_entity=target))
        self.store.archive_batch([(target, 850, 'off', {}, None, 'ha_history_full')])
        entities = self.entities + [target]
        args = (self.source, self.destination, entities, 900, 77000)
        options = dict(agent_id=configured['id'], rebuild=True)
        with patch("storage.STORE", self.store):
            prepare_generation(*args, **options, bootstrap_only=True, source_store=self.store)

        visited = []
        copy = Preparation.copy

        def watch(preparation, table, *args, **kwargs):
            key = kwargs.get('query_key')
            if table == 'entity_history' and key:
                visited.append(key)
            return copy(preparation, table, *args, **kwargs)

        with patch.object(Preparation, 'copy', watch):
            with self.assertRaisesRegex(RecoveryUnavailable, 'no target receipts for switch.unobserved'):
                prepare_generation(*args, **options, require_bootstrap=True)
        self.assertEqual(visited, [])
        self.assertFalse(self.destination.exists())

    def test_segment_synchronization_can_be_reused_after_projection(self):
        from history_recovery import trusted_segment_start

        with closing(sqlite3.connect(self.destination)) as connection, connection:
            connection.executescript("""
                CREATE TABLE recovery_rows(id INTEGER PRIMARY KEY, entity_id TEXT, ts REAL, received_ts REAL);
                INSERT INTO recovery_rows(entity_id,ts,received_ts) VALUES
                    ('a', 1, 9), ('a', 3, 5), ('b', 4, NULL), ('b', 6, 12);
            """)
            connection.executemany('INSERT INTO recovery_rows(entity_id,ts,received_ts) VALUES(?,?,?)',
                                   [('a', 1., 12.)] * 512)
        with closing(sqlite3.connect(self.destination)) as connection:
            self.assertIsNone(trusted_segment_start(connection, ["a", "b"], 6, 10))
            first = trusted_segment_start(connection, ["a", "b"], 1, 10)
            self.assertEqual(first, 5)
        with closing(open_archive_reader(self.destination, segment=(1, 10))) as reader:
            self.assertEqual(reader.execute("SELECT COUNT(*) FROM entity_history").fetchone()[0], 3)

    def test_connection_local_projection_keeps_receipt_bounds_and_checkpoints(self):
        from observation_contract import FeatureJournal

        journal = FeatureJournal(self.store)
        for event, receipt in ((1000, 1000), (1030, 5000), (1125, 1125)):
            journal.record(self.entities[1], support.state(self.entities[1], "on"),
                           event_time=event, received_time=receipt, source="ha_state_changed")
        # A known source gap forces the real recovery views to be built.
        self.recover(http_gaps=[{"entity_id": self.entities[0], "start": 900, "end": 950}])
        with closing(sqlite3.connect(self.destination)) as connection, connection:
            connection.execute(
                "UPDATE recovery_rows SET received_ts=5000 WHERE entity_id=? AND ts=1000",
                (self.entities[0],),
            )
            connection.execute("CREATE TABLE IF NOT EXISTS home_checkpoints(ts REAL, model TEXT)")
            connection.execute("INSERT INTO home_checkpoints(ts,model) VALUES(1000,'{}')")
        # The worker retargets its initialized Store to the private generation.
        self.store.path = str(self.destination)
        self.store.recovery_generation = True
        self.store.checkpointed_archive_reads = True
        self.store.set_replay_segment(990, 1070)
        rows = list(self.store.archive_iter())
        self.assertTrue(rows)
        self.assertTrue(all(990 <= row["ts"] <= 1070 for row in rows))
        self.assertFalse(any(row["received_ts"] == 5000 for row in rows))
        with self.store.conn() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM home_checkpoints").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM main.home_checkpoints").fetchone()[0], 1)
            self.assertEqual(connection.execute("PRAGMA temp_store").fetchone()[0], 2)
            self.assertEqual([row[0] for row in connection.execute(
                "SELECT event_time FROM feature_observation_events ORDER BY event_time"
            )], [1000])
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM main.feature_observation_events"
            ).fetchone()[0], 3)
        with closing(self.store.open_archive_reader()) as first:
            self.store.set_replay_segment(1120, 1150)
            self.assertLessEqual(first.execute("SELECT MAX(ts) FROM entity_history").fetchone()[0], 1070)
            later = list(self.store.archive_iter())
            self.assertTrue(later)
            self.assertTrue(all(1120 <= row["ts"] <= 1150 for row in later))
        with closing(sqlite3.connect(self.destination)) as original:
            self.assertIsNone(original.execute(
                "SELECT name FROM sqlite_master WHERE name='recovery_projection'"
            ).fetchone())

    def test_A_corrupt_index_exact_row_parity(self):
        with self.store.conn() as conn:
            page = conn.execute("SELECT rootpage FROM sqlite_master WHERE name='idx_entity_history_ts'").fetchone()[0]
        self.damage(page)
        report = self.recover()
        with closing(sqlite3.connect(self.destination)) as conn:
            self.assertEqual(conn.execute('SELECT * FROM entity_history ORDER BY id').fetchall(), self.expected)
        self.assertEqual(report['gaps'], [])

    def test_B_table_page_salvage_and_both_replay_paths(self):
        self.damage(self.pages[len(self.pages)//2][0])
        self._source_before=self.source.read_bytes()
        before = hashlib.sha256(self._source_before).hexdigest()
        with self.assertRaises(sqlite3.DatabaseError):
            with closing(sqlite3.connect(self.source)) as conn:
                conn.execute('SELECT * FROM entity_history NOT INDEXED').fetchall()
        report = self.recover()
        self.assertEqual(report['archive_status'], 'ARCHIVE_CORRUPTED')
        self.assertGreater(report['recovered_records'], 4500)
        self.assertLess(report['recovered_records'], 5000)
        self.assertTrue(report['gaps'])
        self.assertTrue(all(g['failure_reason']=='HISTORY_GAP_SQLITE_CORRUPT' for g in report['gaps']))
        # 0.15.8 adds/updates a bounded prefix ledger; payload leaf pages stay
        # untouched. Source-wide bytes include this intentional metadata write.
        after=self.source.read_bytes()
        for page, in self.pages:
            offset=(page-1)*self.page_size
            self.assertEqual(self._source_before[offset:offset+self.page_size],after[offset:offset+self.page_size])
        with closing(sqlite3.connect(self.destination)) as conn:
            conn.row_factory = sqlite3.Row
            index = RAMReplayIndex.build(conn, self.entities, 900, 77000, max_bytes=8*1048576)
            self.assertGreater(index.status()['rows'], 4000)
        segments = safe_segments(report, 900, 77000)
        self.assertGreater(len(segments), 0)
        lo, hi = max(segments, key=lambda x:x[1]-x[0])
        context = ContextEngine(DEFAULT_OPTIONS)
        context.configure({e:support.state(e, 'off') for e in self.entities}, entities={})
        reader = open_archive_reader(self.destination, segment=(lo, hi))
        tracker = SQLiteTemporalTracker(None, self.entities, context, lo, hi, connection=reader)
        try:
            from datetime import datetime, timezone
            with patch('context.iso_from_ts', side_effect=lambda ts: datetime.fromtimestamp(float(ts),timezone.utc).isoformat()):
                tracker.advance(hi)
            self.assertTrue(tracker.state_map)
        finally:
            tracker.close()
            reader.close()

    def test_C_three_fragments_and_no_seed_across_gap(self):
        gaps = [dict(entity_id=self.entities[1], start=10000., end=12000.),
                dict(entity_id=self.entities[1], start=30000., end=32000.)]
        report = self.recover(http_gaps=gaps)
        segments = safe_segments(report, 900., 77000.)
        self.assertEqual(len(segments), 3)
        lo, hi = segments[1]
        with closing(open_archive_reader(self.destination, segment=(lo, hi))) as conn:
            self.assertIsNone(conn.execute('SELECT id FROM entity_history WHERE ts<?', (lo,)).fetchone())
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM entity_history').fetchone()[0],
                             conn.execute('SELECT COUNT(DISTINCT id) FROM entity_history').fetchone()[0])

    def test_E_combined_http_and_physical_damage(self):
        from history_recovery import trusted_segment_start
        from training_snapshot import SharedTrainingPayloadGuard

        agent = self.store.create_agent(support.agent(target_entity=self.entities[0]))
        self.damage(self.pages[3][0])
        options = dict(agent_id=agent['id'], http_gaps=[dict(entity_id=self.entities[0], start=20000., end=21000.)])
        copied_path = self.destination
        copied = self.recover(**options)
        self.destination = self.root / 'shared-salvaged.db'
        report = self.recover(prefer_shared_history=True, **options)
        self.assertEqual(report['history_payload_mode'], 'shared_salvaged_segments')
        self.assertEqual(report['recovered_records'], 0)
        self.assertTrue(report['shared_validation_corruption'])
        self.assertEqual({g['failure_reason'] for g in report['gaps']}, {'HISTORY_GAP_SQLITE_CORRUPT','HISTORY_GAP_HTTP500'})
        segments = safe_segments(report, 900., 77000.)
        self.assertEqual(segments, safe_segments(copied, 900., 77000.))
        self.assertGreater(len(segments), 1)
        guard = SharedTrainingPayloadGuard(segment_source=(
            self.source, report['snapshot_lifecycle']['boundary'], self.entities,
            [self.entities[0]], report['shared_segment_entities'],
        ), damaged_archive=True)
        for segment in segments:
            with (closing(open_archive_reader(self.destination)) as shared,
                  closing(open_archive_reader(copied_path, segment=segment)) as reference):
                guard.install(shared, segment=segment)
                self.assertEqual(trusted_segment_start(shared, self.entities, *segment),
                                 trusted_segment_start(reference, self.entities, *segment))
                sql = 'SELECT * FROM entity_history ORDER BY id'
                self.assertEqual(shared.execute(sql).fetchall(), reference.execute(sql).fetchall())
        guard.require_clean()

    def test_shared_damage_diagnosis_reuses_committed_entities_after_interruption(self):
        from training_generation import Preparation

        target = self.entities[0]
        agent = self.store.create_agent(support.agent(target_entity=target))
        self.damage(self.pages[3][0])
        save = Preparation.save

        def stop_after_target(preparation, *args, **kwargs):
            save(preparation, *args, **kwargs)
            diagnosis = preparation.state.get('history_diagnosis', {}).get('entities', {})
            if preparation.in_recovery and 'seed' in diagnosis.get(target, {}):
                raise InterruptedError('simulated restart after committed diagnosis')

        with patch.object(Preparation, 'save', stop_after_target):
            with self.assertRaisesRegex(InterruptedError, 'after committed diagnosis'):
                self.recover(agent_id=agent['id'], prefer_shared_history=True)
        check = Preparation.check_history_witnesses
        seen = set()

        def record(preparation, entity, *args, **kwargs):
            seen.add(entity)
            return check(preparation, entity, *args, **kwargs)

        with patch.object(Preparation, 'check_history_witnesses', record):
            report = self.recover(agent_id=agent['id'], prefer_shared_history=True)
        self.assertEqual(seen, {self.entities[1]})
        self.assertEqual(report['history_payload_mode'], 'shared_salvaged_segments')
        self.assertTrue(report['resumed'])

    def test_damage_to_covering_index_stops_shared_worker_before_copy(self):
        agent = self.store.create_agent(support.agent(target_entity=self.entities[0]))
        with self.store.conn() as conn:
            page = conn.execute("SELECT rootpage FROM sqlite_master WHERE name='idx_entity_history_entity_ts'").fetchone()[0]
        self.damage(page)
        with self.assertRaisesRegex(RecoveryUnavailable, 'archive copy disabled'):
            self.recover(agent_id=agent['id'], prefer_shared_history=True)
        self.assertFalse(self.destination.exists())

    def test_copied_replay_excludes_exact_gap_edges(self):
        with closing(sqlite3.connect(self.destination)) as conn, conn:
            conn.execute('CREATE TABLE recovery_rows(ts REAL, received_ts REAL)')
            conn.executemany('INSERT INTO recovery_rows VALUES(?,NULL)', [(1867.,), (1868.,), (1869.,)])
        left, right = safe_segments({'gaps': [dict(start_ts=1868., end_ts=1868.)]}, 1867., 1869.)
        self.assertEqual(left[1], math.nextafter(1868., -math.inf))
        for segment, expected in ((left, 1867.), (right, 1869.)):
            with closing(open_archive_reader(self.destination, segment=segment)) as conn:
                self.assertEqual([row['ts'] for row in conn.execute('SELECT ts FROM entity_history')], [expected])

    def test_shared_recorder_projection_preserves_receipt_cutoffs_and_frozen_ids(self):
        from history_recovery import trusted_segment_start
        from training_snapshot import SharedTrainingPayloadGuard, validate

        target = self.entities[0]
        agent = self.store.create_agent(support.agent(target_entity=target))
        self.store.archive_batch([(target, 850., 'seed', {}, None, 'fixture'),
                                  (target, 2055., 'late', {}, None, 'fixture', 2300.)])
        with self.store.conn() as conn:
            conn.execute('CREATE TABLE feature_observation_events(event_key TEXT PRIMARY KEY, entity_id TEXT, '
                         'event_time REAL, received_time REAL)')
            conn.executemany('INSERT INTO feature_observation_events VALUES(?,?,?,?)', [
                ('before', target, 2000., 2001.), ('late', target, 2020., 2300.), ('after', target, 2250., 2251.),
            ])
        gaps = [dict(entity_id=target, start=2100., end=2200.)]
        copied_path = self.destination
        self.recover(agent_id=agent['id'], http_gaps=gaps)
        self.destination = self.root / 'shared-recorder.db'
        report = self.recover(agent_id=agent['id'], http_gaps=gaps, prefer_shared_history=True)
        boundary = report['snapshot_lifecycle']['boundary']
        self.assertEqual(report['history_payload_mode'], 'shared_recorder_segments')
        self.assertEqual(report['shared_segment_entities'][target][0], 850.)
        with patch.dict('os.environ', ADAPTIVE_AI_TRAINING_WORKER='1'):
            worker = Store(self.destination)
        guard = SharedTrainingPayloadGuard(segment_source=(
            self.source, boundary, self.entities, [target], report['shared_segment_entities'],
        ))
        worker.training_shared_payload_guard = guard
        self.store.archive_batch([(target, 2070., 'after-freeze', {}, None, 'fixture')])
        segments = safe_segments(report, 900., 77000.)
        with worker.conn() as shared, closing(open_archive_reader(copied_path)) as copied:
            for lo, hi in segments:
                self.assertEqual(trusted_segment_start(shared, self.entities, lo, hi),
                                 trusted_segment_start(copied, self.entities, lo, hi))
        for (lo, hi), keys in zip(segments, [['before'], ['after']]):
            worker.set_replay_segment(lo, hi)
            with closing(worker.open_archive_reader()) as shared, \
                    closing(open_archive_reader(copied_path, segment=(lo, hi))) as copied:
                self.assertEqual(shared.execute('SELECT * FROM entity_history ORDER BY id').fetchall(),
                                 copied.execute('SELECT * FROM entity_history ORDER BY id').fetchall())
                self.assertEqual([row[0] for row in shared.execute('SELECT event_key FROM feature_observation_events')], keys)
                self.assertEqual(shared.execute('SELECT * FROM home_checkpoints').fetchall(), [])
        guard.require_clean()
        with worker.conn() as shared:
            with self.assertRaisesRegex(sqlite3.DatabaseError, 'not authorized'):
                shared.execute('DELETE FROM replay_source.entity_history')
        with closing(open_archive_reader(self.source)) as live:
            validate(live, boundary)
        with self.store.conn() as writer:
            writer.execute('UPDATE entity_history SET state=? WHERE entity_id=? AND ts=?',
                           ('changed', target, 2055.))
        with closing(open_archive_reader(self.source)) as live:
            with self.assertRaisesRegex(RuntimeError, 'prefix changed: entity_history'):
                validate(live, boundary)

    def test_F_cancellation_does_not_modify_source_and_retry_uses_new_generation(self):
        before = self.source.read_bytes()
        with self.assertRaises(InterruptedError):
            self.recover(cancelled=lambda: True)
        self.assertEqual(before, self.source.read_bytes())
        self.destination = self.root/'retry.db'
        self.assertEqual(self.recover()['status'], 'READY')

    def test_G_unknown_time_loss_excludes_entire_window(self):
        segments = safe_segments(dict(gaps=[dict(start_ts=900, end_ts=77000, failure_reason='HISTORY_UNKNOWN')]),900,77000)
        self.assertEqual(segments, [])

    def test_worker_stops_before_validating_history_when_recorder_gaps_cover_window(self):
        agent = self.store.create_agent(support.agent(target_entity=self.entities[0]))
        gaps = [dict(entity_id=self.entities[0], start=900., end=77000.)]
        with patch('storage.STORE', self.store):
            self.recover(agent_id=agent['id'], bootstrap_only=True)
        with patch('training_generation.Preparation.validate_shared_payload') as validation:
            with self.assertRaisesRegex(RecoveryUnavailable, 'no trustworthy replay interval'):
                self.recover(agent_id=agent['id'], http_gaps=gaps, require_bootstrap=True, prefer_shared_history=True)
        validation.assert_not_called()
        self.assertFalse(self.destination.exists())

    def test_H_wal_snapshot_does_not_leak_concurrent_commits(self):
        inserted = []
        def progress(**fields):
            if not inserted and fields.get('preparation',{}).get('table_name')=='entity_history':
                inserted.append(True)
                self.store.archive_batch([('switch.target', 76500.,'on',{},None,'ha_history_full')])
        report = self.recover(progress=progress)
        self.assertEqual(report['status'], 'READY')
        # The callback runs after the durable prefix boundary was captured.
        self.store.archive_batch([('switch.target', 76501.,'off',{},None,'ha_history_full')])
        with closing(sqlite3.connect(self.destination)) as conn:
            self.assertIsNone(conn.execute('SELECT id FROM entity_history WHERE ts=76500').fetchone())
            self.assertIsNone(conn.execute('SELECT id FROM entity_history WHERE ts=76501').fetchone())

    def test_I_correct_metadata_is_preserved_exactly(self):
        self.store.add_feedback('test',1,1.,-1.,'Correct',{0:1.},user_id='resident',source='manual_feedback')
        with self.store.conn() as conn:
            original_correct = [tuple(row) for row in conn.execute('SELECT * FROM rl_feedback')]
        with self.store.conn() as conn:
            conn.execute("CREATE TABLE correct_fixture(id INTEGER PRIMARY KEY, payload TEXT)")
            conn.execute("INSERT INTO correct_fixture VALUES(1,?)", ('{"label":"user-correct","received_time":1234}',))
        self.recover()
        with closing(sqlite3.connect(self.destination)) as conn:
            self.assertEqual(conn.execute('SELECT * FROM rl_feedback').fetchall(), original_correct)
            # Unknown extension tables retain schema; real Correct dependencies
            # above retain exact rows. The original extension is never modified.
            self.assertEqual(conn.execute('SELECT * FROM correct_fixture').fetchall(), [])
        with self.store.conn() as conn:
            self.assertEqual(conn.execute('SELECT payload FROM correct_fixture').fetchone()[0],'{"label":"user-correct","received_time":1234}')

    def _trained_generation(self):
        agent = self.store.create_agent(support.agent(target_entity=self.entities[0]))
        self.store.add_historical_experience(agent['id'],1,0,0.,1.,30.,{0:1.})
        self.store.save_model(agent['id'],dict(version=11,marker='previous-approved'))
        before = self.store.get_model(agent['id'])
        self.recover(agent_id=agent["id"])
        with patch.dict('os.environ', ADAPTIVE_AI_TRAINING_WORKER='1'):
            staged = Store(self.destination)
        staged.add_historical_experience(agent['id'],4000,1,1.,1.,30.,{0:1.})
        staged.save_model(agent['id'],dict(version=11,marker='trained'))
        staged.set_training_state(agent['id'],'paused',samples=20,shadow_after_completion=True)
        with staged.conn() as conn:
            manifest = json.loads(conn.execute('SELECT payload FROM recovery_manifest').fetchone()[0])
            manifest['status'] = 'TRAINED'
            manifest['publication_token'] = 'trained-fixture'
            conn.execute('UPDATE recovery_manifest SET payload=?',(json.dumps(manifest),))
        return agent,before

    def test_publication_is_atomic_when_lifecycle_update_fails(self):
        agent,before = self._trained_generation()
        with self.store.conn() as conn:
            conn.execute("CREATE TRIGGER fail_publication BEFORE UPDATE ON agents BEGIN SELECT RAISE(ABORT,'test failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            publish_generation(self.store,self.destination,agent['id'],agent_config_fingerprint(agent),agent_config_fingerprint)
        self.assertEqual(self.store.get_model(agent['id']),before)
        self.assertEqual([r['target_history_id'] for r in self.store.list_historical_experiences(agent['id'])],[1])
        with self.store.conn() as conn:
            conn.execute('DROP TRIGGER fail_publication')
        publish_generation(self.store,self.destination,agent['id'],agent_config_fingerprint(agent),agent_config_fingerprint)
        self.assertEqual(self.store.get_model(agent['id'])['marker'],'trained')
        self.assertEqual(self.store.get_agent_config(agent['id'])['mode'],'shadow')
        with self.store.conn() as conn:
            self.assertEqual(json.loads(conn.execute('SELECT model_json FROM training_generation_backup').fetchone()[0]),before)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM historical_experiences WHERE agent_id=? AND generation_id=''",
                (agent['id'],),
            ).fetchone()[0], 1)

    def test_interrupted_publication_resumes_staging_without_exposing_partial_rows(self):
        import storage
        import training_process as process
        from settings import APP_VERSION, TRAINING_REVISION

        agent, before = self._trained_generation()
        aid = agent["id"]
        with patch.dict('os.environ', ADAPTIVE_AI_TRAINING_WORKER='1'):
            trained = Store(self.destination)
        trained.add_historical_experiences_batch([
            dict(agent_id=aid, target_history_id=5000 + index, action_index=1,
                 action_value=1., reward=1., dwell_seconds=30., features={0: 1.})
            for index in range(300)
        ])
        trained.save_model(aid, dict(version=11, marker='trained'))
        with self.store.conn() as conn:
            conn.execute("""CREATE TRIGGER stop_stage BEFORE INSERT ON historical_experiences
                WHEN NEW.generation_id<>'' AND NEW.target_history_id=5150
                BEGIN SELECT RAISE(ABORT,'interrupted page'); END""")
        job = dict(job_id="resume-publication", agent_id=aid, agent_fingerprint=agent_config_fingerprint(agent),
                   training_generation=True, app_version=APP_VERSION, training_revision=TRAINING_REVISION,
                   result_path=str(self.root / "ready.result.json"),
                   context_fingerprint=process.runtime_context_fingerprint({}, {}, dict(process.OPTIONS)))
        job_path = self.root / "ready.job.json"
        if sys.platform.startswith('linux'):
            job['generation_storage'] = 'tmpfs'
        job["checksum"] = process.descriptor_checksum(job)
        process._atomic_json(job_path, job)
        generation_path = process._generation_path(job)
        if job.get('generation_storage') == 'tmpfs':
            from training_scratch import verify_directory

            verify_directory(generation_path.parent, create=True)
        else:
            generation_path.parent.mkdir()
        self.addCleanup(process._remove_worker_generation, dict(job))
        trained_model = trained.get_model(aid)
        shutil.copyfile(self.destination, generation_path)
        process._atomic_json(job["result_path"], dict(
            ok=True, format=process.RESULT_FORMAT, version=process.RESULT_VERSION, job_id=job["job_id"],
            generation_path=str(generation_path), generation_model=trained_model,
            history_recovery={"publication_token": "trained-fixture"}, return_value=301,
        ))
        arguments = (self.store, generation_path, aid, agent_config_fingerprint(agent), agent_config_fingerprint)
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'interrupted page'):
            publish_generation(*arguments, job_id='resume-publication')
        reopened = Store(self.source)
        self.assertEqual(reopened.get_model(aid), before)
        self.assertEqual([row["target_history_id"] for row in reopened.list_historical_experiences(aid)], [1])
        with reopened.conn() as conn:
            generation, count = conn.execute(
                "SELECT generation_id,experience_count FROM training_model_generations WHERE status='staging'",
            ).fetchone()
            self.assertEqual(count, 128)
            before_rows = [tuple(row) for row in conn.execute(
                "SELECT id,target_history_id FROM historical_experiences WHERE generation_id=? ORDER BY id", (generation,),
            )]
            conn.execute('DROP TRIGGER stop_stage')
            conn.execute("""CREATE TRIGGER stop_activation BEFORE UPDATE OF training_experience_generation ON agents
                BEGIN SELECT RAISE(ABORT,'interrupted activation'); END""")
        history = SimpleNamespace(training_process_status={}, training_schema_cache={},
            engine=SimpleNamespace(models={}, context_relevance={}, wake_event=threading.Event()))
        with (
            patch.object(storage, "STORE", reopened),
            patch.object(process, "_snapshot_parent_context", return_value=({}, {}, {})),
            patch.object(process, "_run_isolated_training_attempt_impl") as start_worker,
        ):
            job.pop('generation_storage', None)
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'interrupted activation'):
                process._run_isolated_training_attempt(history, 900, 77000, job, job_path)
            self.assertEqual(reopened.get_model(aid), before)
            self.assertEqual([row["target_history_id"] for row in reopened.list_historical_experiences(aid)], [1])
            with reopened.conn() as conn:
                self.assertEqual(conn.execute(
                    "SELECT status,experience_count FROM training_model_generations WHERE generation_id=?",
                    (generation,),
                ).fetchone()[:], ("ready", 302))
                conn.execute('DROP TRIGGER stop_activation')
                conn.execute("""CREATE TRIGGER no_payload_insert_on_activation BEFORE INSERT ON historical_experiences
                    BEGIN SELECT RAISE(ABORT,'activation wrote replay rows'); END""")
                conn.execute("""CREATE TRIGGER no_payload_delete_on_activation BEFORE DELETE ON historical_experiences
                    BEGIN SELECT RAISE(ABORT,'activation deleted replay rows'); END""")
            generation_path.unlink()
            job.pop('generation_storage', None)
            self.assertEqual(process._run_isolated_training_attempt(history, 900, 77000, job, job_path), 301)
        start_worker.assert_not_called()
        self.assertTrue(history.training_process_status["resumed_publication"])
        self.assertFalse(generation_path.exists())
        active = reopened.list_historical_experiences(aid)
        self.assertEqual(len(active), 302)
        self.assertEqual(reopened.get_model(aid)["_history_watermark"], active[0]["id"])
        self.assertEqual(reopened.get_agent(aid)["historical_count"], len(active))
        with reopened.conn() as conn:
            self.assertEqual(conn.execute(
                "SELECT training_experience_generation FROM agents WHERE id=?", (aid,),
            ).fetchone()[0], generation)
            self.assertEqual([tuple(row) for row in conn.execute(
                "SELECT id,target_history_id FROM historical_experiences WHERE generation_id=? ORDER BY id LIMIT 128",
                (generation,),
            )], before_rows)

    def test_ready_generation_rejects_modified_metadata_after_scratch_loss(self):
        self.store.start_persistence()
        self.addCleanup(self.store.stop_persistence)
        agent, before = self._trained_generation()
        aid = agent['id']
        args = (self.store, self.destination, aid, agent_config_fingerprint(agent), agent_config_fingerprint)
        options = dict(job_id='scratch-loss', publication_token='trained-fixture')

        def interrupt():
            raise InterruptedError('ready')

        with self.assertRaisesRegex(InterruptedError, 'ready'):
            publish_generation(*args, **options, before_activation=interrupt)
        self.destination.unlink()
        with self.store.conn() as conn:
            generation, model = conn.execute(
                "SELECT generation_id,model_json FROM training_model_generations WHERE status='ready'"
            ).fetchone()
            conn.execute("UPDATE training_model_generations SET model_json='{}' WHERE generation_id=?", (generation,))
        with self.assertRaisesRegex(RecoveryUnavailable, 'Staged model'):
            publish_generation(*args, **options)
        with self.store.conn() as conn:
            conn.execute("UPDATE training_model_generations SET model_json=? WHERE generation_id=?", (model, generation))
            conn.execute("INSERT INTO training_experience_segments VALUES(?,?,?)", (generation, 'wrong', 123))
        with self.assertRaisesRegex(RecoveryUnavailable, 'inherited segments'):
            publish_generation(*args, **options)
        self.assertEqual(self.store.get_model(aid), before)
        self.assertEqual(self.store.historical_experience_target_ids(aid), {1})
        with self.store.conn() as conn:
            conn.execute("DELETE FROM training_experience_segments WHERE generation_id=?", (generation,))
        publish_generation(*args, **options)
        published = self.store.get_model(aid)
        self.assertEqual(published['marker'], 'trained')
        publish_generation(*args, **options)
        self.assertEqual(self.store.get_model(aid), published)
        metrics = self.store._persistence.snapshot()
        self.assertEqual(metrics['committed']['generation_activate'], 1)
        self.assertEqual(metrics['committed']['generation_page'], 1)
        self.assertEqual(metrics['failures'], 2)

    def test_correct_arriving_after_staging_prevents_activation(self):
        import history_recovery

        agent, before = self._trained_generation()
        aid = agent["id"]
        stage = history_recovery.stage_experiences

        def late_correct(*args, **kwargs):
            stage(*args, **kwargs)
            self.store.add_feedback(aid, 1, 1., -1., 'Correct', {0: 1.}, user_id='resident', source='manual_feedback')

        with patch.object(history_recovery, "stage_experiences", side_effect=late_correct):
            with self.assertRaisesRegex(RecoveryUnavailable, 'Correct changed'):
                publish_generation(self.store, self.destination, aid, agent_config_fingerprint(agent),
                                   agent_config_fingerprint)
        self.assertEqual(self.store.get_model(aid), before)
        self.assertEqual([row["target_history_id"] for row in self.store.list_historical_experiences(aid)], [1])
        self.assertEqual(len(self.store.list_feedback(aid)), 1)

    def test_resume_copies_only_active_experiences_and_preserves_prior_publication_receipt(self):
        from history_recovery import generation_already_published

        agent, _ = self._trained_generation()
        aid = agent["id"]
        fingerprint = agent_config_fingerprint(agent)
        publish_generation(self.store, self.destination, aid, fingerprint,
                           agent_config_fingerprint, job_id="generation-first")
        previous = self.store.list_historical_experiences(aid)
        self.assertEqual({row["target_history_id"] for row in previous}, {1, 4000})
        with self.store.conn() as conn:
            conn.execute("""INSERT INTO historical_experiences
                (agent_id,generation_id,target_history_id,created_at,action_index,
                 action_value,reward,dwell_seconds,features_json)
                VALUES (?,'unused',99999,'fixture',0,0.,0.,0.,'{}')""", (aid,))
        self.destination = self.root / "resumed-generation.db"
        self.recover(agent_id=aid, rebuild=False)
        with patch.dict('os.environ', ADAPTIVE_AI_TRAINING_WORKER='1'):
            trained = Store(self.destination)
        self.assertEqual(trained.list_historical_experiences(aid), previous)
        self.assertTrue(trained.add_historical_experience(aid, 4100, 1, 1., 1., 30., {0: 1.}))
        trained.save_model(aid, dict(marker='resumed'))
        with trained.conn() as conn:
            manifest = json.loads(conn.execute("SELECT payload FROM recovery_manifest").fetchone()[0])
            manifest.update(status="TRAINED", publication_token="resumed-fixture", rebuild=False)
            conn.execute("UPDATE recovery_manifest SET payload=?", (json.dumps(manifest),))
            conn.execute("UPDATE historical_experiences SET reward=reward+5 WHERE agent_id=? AND target_history_id=1", (aid,))
        with self.assertRaisesRegex(RecoveryUnavailable, "Resume changed or lost an existing experience"):
            publish_generation(self.store, self.destination, aid, fingerprint,
                               agent_config_fingerprint, job_id="generation-second")
        self.assertEqual(self.store.list_historical_experiences(aid), previous)
        with trained.conn() as conn:
            conn.execute("UPDATE historical_experiences SET reward=reward-5 WHERE agent_id=? AND target_history_id=1", (aid,))
        publish_generation(self.store, self.destination, aid, fingerprint,
                           agent_config_fingerprint, job_id="generation-second")
        self.assertEqual(self.store.get_model(aid)["marker"], "resumed")
        self.assertEqual(self.store.historical_experience_target_ids(aid), {1, 4000, 4100})
        current = self.store.list_historical_experiences(aid)
        self.assertEqual([row for row in current if row["target_history_id"] != 4100], previous)
        self.assertFalse(self.store.add_historical_experience(aid, 1, 1, 1., 1., 30., {0: 1.}))
        with self.store.conn() as conn:
            active = conn.execute("SELECT training_experience_generation FROM agents WHERE id=?", (aid,)).fetchone()[0]
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM historical_experiences WHERE agent_id=? AND generation_id=?", (aid, active),
            ).fetchone()[0], 1)
        self.assertTrue(generation_already_published(self.store, aid, "generation-first"))
        self.assertTrue(generation_already_published(self.store, aid, "generation-second"))
        self.destination = self.root / "resumed-again.db"
        self.recover(agent_id=aid, rebuild=False)
        with patch.dict('os.environ', ADAPTIVE_AI_TRAINING_WORKER='1'):
            trained = Store(self.destination)
        self.assertEqual(trained.list_historical_experiences(aid), current)
        trained.add_historical_experience(aid, 4200, 1, 1., 1., 30., {0: 1.})
        trained.save_model(aid, dict(marker='resumed-again'))
        with trained.conn() as conn:
            manifest = json.loads(conn.execute("SELECT payload FROM recovery_manifest").fetchone()[0])
            manifest.update(status="TRAINED", publication_token="resumed-again", rebuild=False)
            conn.execute("UPDATE recovery_manifest SET payload=?", (json.dumps(manifest),))
        publish_generation(self.store, self.destination, aid, fingerprint,
                           agent_config_fingerprint, job_id="generation-third")
        reopened = Store(self.source)
        self.assertEqual(reopened.historical_experience_target_ids(aid), {1, 4000, 4100, 4200})
        self.assertEqual(reopened.list_historical_experiences(aid)[1:], current)
        with reopened.conn() as conn:
            active = conn.execute("SELECT training_experience_generation FROM agents WHERE id=?", (aid,)).fetchone()[0]
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM training_experience_segments WHERE generation_id=?", (active,),
            ).fetchone()[0], 2)

    def test_resume_does_not_reuse_an_expired_experience_watermark(self):
        agent, _ = self._trained_generation()
        aid = agent["id"]
        fingerprint = agent_config_fingerprint(agent)
        publish_generation(self.store, self.destination, aid, fingerprint, agent_config_fingerprint)
        expired = self.store.get_model(aid)["_history_watermark"]
        with self.store.conn() as conn:
            conn.execute("DELETE FROM historical_experiences WHERE agent_id=? AND id=?", (aid, expired))
        existing = self.store.list_historical_experiences(aid)
        self.assertEqual(len(existing), 1)
        self.destination = self.root / "resumed-after-expiry.db"
        self.recover(agent_id=aid, rebuild=False)
        with patch.dict('os.environ', ADAPTIVE_AI_TRAINING_WORKER='1'):
            trained = Store(self.destination)
        self.assertTrue(trained.add_historical_experience(aid, 4100, 1, 1., 1., 30., {0: 1.}))
        self.assertGreater(trained.list_historical_experiences(aid)[0]["id"], expired)
        trained.save_model(aid, dict(marker='resumed-after-expiry'))
        with trained.conn() as conn:
            manifest = json.loads(conn.execute("SELECT payload FROM recovery_manifest").fetchone()[0])
            manifest.update(status="TRAINED", publication_token="resumed-after-expiry", rebuild=False)
            conn.execute("UPDATE recovery_manifest SET payload=?", (json.dumps(manifest),))
        publish_generation(self.store, self.destination, aid, fingerprint, agent_config_fingerprint)
        self.assertEqual(self.store.list_historical_experiences(aid)[1:], existing)
        self.assertEqual(self.store.historical_experience_target_ids(aid), {1, 4100})

    def test_shared_resume_fences_rows_and_revalidates_prefix_before_activation(self):
        from training_snapshot import SharedTrainingPayloadGuard

        agent, _ = self._trained_generation()
        aid = agent['id']
        fingerprint = agent_config_fingerprint(agent)
        publish_generation(self.store, self.destination, aid, fingerprint, agent_config_fingerprint)
        previous = self.store.get_model(aid)
        self.store.add_historical_experience(aid, 9999, 0, 0., 1., 30., {})
        self.destination = self.root / 'shared-resume.db'
        report = self.recover(agent_id=aid, rebuild=False, prefer_shared_history=True)
        ranges = report['shared_resume_experiences']
        self.assertEqual(ranges['watermark'], previous['_history_watermark'])
        with patch.dict('os.environ', ADAPTIVE_AI_TRAINING_WORKER='1'):
            trained = Store(self.destination)
        trained.training_shared_payload_guard = SharedTrainingPayloadGuard((self.source, aid, ranges))
        self.assertEqual(trained.historical_experience_target_ids(aid), {1, 4000})
        self.assertFalse(trained.add_historical_experience(aid, 1, 1, 1., 1., 30., {}))
        # A concurrent source writer must not block a transaction on the private database.
        with self.store.conn() as writer:
            writer.execute('BEGIN IMMEDIATE')
            self.assertTrue(trained.add_historical_experience(aid, 4100, 1, 1., 1., 30., {}))
        trained.save_model(aid, dict(marker='shared-resume'))
        with trained.conn() as conn:
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM historical_experiences').fetchone()[0], 1)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM active_historical_experiences').fetchone()[0], 3)
            manifest = json.loads(conn.execute('SELECT payload FROM recovery_manifest').fetchone()[0])
            manifest.update(status='TRAINED', publication_token='shared-resume', rebuild=False, quality={'experiences': 3})
            conn.execute('UPDATE recovery_manifest SET payload=?', (json.dumps(manifest),))
            with self.assertRaisesRegex(sqlite3.DatabaseError, 'not authorized'):
                conn.execute('DELETE FROM resume_source.historical_experiences')

        def mutate_prefix():
            with self.store.conn() as writer:
                writer.execute('UPDATE historical_experiences SET reward=reward+5 WHERE target_history_id=1')

        with self.assertRaisesRegex(RuntimeError, 'prefix changed: historical_experiences'):
            publish_generation(self.store, self.destination, aid, fingerprint, agent_config_fingerprint,
                               job_id='shared-resume', before_activation=mutate_prefix)
        self.assertEqual(self.store.get_model(aid), previous)
        self.assertEqual(self.store.historical_experience_target_ids(aid), {1, 4000, 9999})

    def test_new_correct_during_training_rejects_publication_without_losing_label(self):
        agent,before = self._trained_generation()
        self.store.add_feedback(agent['id'],1,1.,-1.,'Correct',{0:1.},user_id='resident',source='manual_feedback')
        with self.assertRaisesRegex(RecoveryUnavailable,'Correct changed'):
            publish_generation(self.store,self.destination,agent['id'],agent_config_fingerprint(agent),agent_config_fingerprint)
        self.assertEqual(self.store.get_model(agent['id']),before)
        self.assertEqual(len(self.store.list_feedback(agent['id'])),1)

    def test_quarantine_cache_reuses_diagnosis_and_invalidates_after_source_change(self):
        self.damage(self.pages[3][0])
        first = self.recover()
        self.destination = self.root/'second.db'
        second = self.recover()
        self.assertTrue(second['quarantine_cache_hit'])
        self.assertLess(second['attempts'],first['attempts'])
        with self.store.conn() as conn:
            conn.execute("INSERT INTO app_meta VALUES('cache_invalidation','changed')")
        self.destination = self.root/'third.db'
        self.assertFalse(self.recover()['quarantine_cache_hit'])

    def test_explicit_agent_does_not_require_unrelated_diagnostic_history(self):
        agent = self.store.create_agent(support.agent(target_entity=self.entities[0],input_entities=[self.entities[1]]))
        states = {e:support.state(e,'off') for e in self.entities}
        states['sensor.unrelated_diagnostic'] = support.state('sensor.unrelated_diagnostic','123')
        scope = training_history_scope(dict(agent_id=agent['id'],state_map=states,entity_registry={}),self.store)
        self.assertEqual(scope,set(self.entities))


if __name__ == '__main__':
    unittest.main()
