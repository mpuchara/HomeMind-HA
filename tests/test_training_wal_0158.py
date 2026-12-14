"""Real WAL/read-mark and durable-prefix regressions, not mocked SQLite errors."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import support
import test_training_generation_0157 as selective_fixture
from training_generation import Preparation
from training_snapshot import capture, validate
from storage_budget import StoragePressure
from wal_checkpoint import WALCheckpointWorker


class TrainingWALTests(unittest.TestCase):
    def setUp(self):
        self.fixture=selective_fixture.SelectivePreparationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.store=self.fixture.store

    def test_01_real_wal_reader_starvation_control_and_released_batches(self):
        store=self.store
        store.start_wal_keeper()
        self.addCleanup(store.stop_wal_keeper)
        worker=WALCheckpointWorker(store)
        worker.quiesce_seconds=0
        worker.RECLAIM_THRESHOLD_BYTES=1
        worker.RECLAIM_INTERVAL_SECONDS=0
        worker.RECLAIM_PRESSURE_INTERVAL_SECONDS=0
        reports={}
        for variant in ('long_reader','bounded_copy'):
            samples=[]
            with closing(sqlite3.connect(store.path,isolation_level=None)) as writer, \
                 closing(sqlite3.connect(store.path,isolation_level=None)) as maintenance, \
                 closing(sqlite3.connect(store.path,isolation_level=None)) as reader:
                writer.execute('PRAGMA wal_autocheckpoint=0')
                maintenance.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
                start=time.monotonic()
                if variant=='long_reader':
                    reader.execute('BEGIN')
                    reader.execute('SELECT * FROM agents').fetchall()
                def step():
                    if len(samples)>=64:
                        return
                    before=time.perf_counter()
                    writer.execute("INSERT INTO events(created_at,level,kind,message) VALUES('WAL fixture','info','ingress',?)",('x'*16384,))
                    write_ms=(time.perf_counter()-before)*1000
                    result=worker.checkpoint(maintenance)
                    path=Path(store.path+'-wal')
                    size=path.stat().st_size if path.exists() else 0
                    samples.append(dict(wal_bytes=size,write_ms=write_ms,**result))
                    worker.reclaim(maintenance,result)
                if variant=='long_reader':
                    for _ in range(64): step()
                else:
                    original=Preparation.checkpoint
                    def checkpoint(preparation):
                        original(preparation)
                        if not preparation.bootstrap and preparation.state.get('bootstrap_complete'):
                            self.assertFalse(preparation.src.in_transaction)
                            step()
                    with patch.object(Preparation,'checkpoint',checkpoint):
                        report=self.fixture.prepare()
                    self.assertEqual(report['status'],'READY')
                    while len(samples)<64: step()
                self.assertEqual(len(samples),64)
                reader.rollback()
                final=worker.checkpoint(maintenance)
                worker.reclaim(maintenance,final)
                reports[variant]=dict(samples=samples,wal_peak_bytes=max(x['wal_bytes'] for x in samples),
                    wal_after_bytes=Path(store.path+'-wal').stat().st_size,
                    held_snapshot_seconds=time.monotonic()-start if variant=='long_reader' else report['snapshot_lifecycle']['max_explicit_transaction_seconds'],
                    snapshot_lifecycle=report['snapshot_lifecycle'] if variant=='bounded_copy' else None)
        self.assertGreater(reports['long_reader']['samples'][-1]['remaining_frames'],0)
        self.assertTrue(all(x['remaining_frames']==0 for x in reports['bounded_copy']['samples']))
        self.assertLess(reports['bounded_copy']['wal_peak_bytes'],reports['long_reader']['wal_peak_bytes']/4)
        self.assertEqual(reports['bounded_copy']['wal_after_bytes'],0)
        self.wal_report=reports
        self.__class__.last_wal_report=reports

    def test_02_actual_soft_wal_pressure_releases_and_resumes_same_copy(self):
        store=self.store
        store.start_wal_keeper()
        self.addCleanup(store.stop_wal_keeper)
        # Test-only small budget makes a real threshold crossing inexpensive.
        # Production option minima and defaults are unchanged.
        store.storage_budget.wal_limit=256*1024
        stopped=[]
        def progress(**fields):
            if fields.get('preparation',{}).get('table_name')=='entity_history' and not stopped:
                stopped.append(True)
                with closing(sqlite3.connect(store.path)) as writer:
                    writer.execute('PRAGMA wal_autocheckpoint=0')
                    for _ in range(12):
                        writer.execute("INSERT INTO events(created_at,level,kind,message) VALUES('fixture','info','ingress',?)",('y'*16384,))
                    writer.commit()
        with patch('storage_files.worker_storage_budget',return_value=store.storage_budget):
            with self.assertRaises(StoragePressure) as raised:
                self.fixture.prepare(progress=progress)
            self.assertEqual(raised.exception.reason,'wal_budget')
            # No connection left by failed preparation can pin the read mark.
            with closing(sqlite3.connect(store.path,timeout=0)) as maintenance:
                busy,_,_=maintenance.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
                self.assertEqual(busy,0)
            self.assertEqual(store.storage_budget.sample()['level'],'normal')
            report=self.fixture.prepare()
        self.assertTrue(report['resumed'])
        self.assertEqual(report['status'],'READY')

    def test_03_live_appends_do_not_leak_but_prefix_changes_fail_closed(self):
        inserted=[]
        def progress(**fields):
            if not inserted and fields.get('preparation',{}).get('table_name')=='entity_history':
                inserted.append(True)
                self.store.archive_batch([('switch.target',76500.,'on',{},None,'ha_history_full')])
        report=self.fixture.prepare(progress=progress)
        with sqlite3.connect(self.fixture.fixture.destination) as conn:
            self.assertIsNone(conn.execute('SELECT id FROM entity_history WHERE ts=76500').fetchone())
        boundary=report['snapshot_lifecycle']['boundary']
        with self.store.conn() as conn:
            conn.execute("UPDATE entity_history SET state='changed' WHERE id=1")
        with self.store.conn() as conn, self.assertRaisesRegex(RuntimeError,'prefix changed'):
            validate(conn,boundary)

    def test_shared_source_window_and_seed_match_frozen_copy_after_live_append(self):
        from archive_reads import open_archive_reader
        from training_snapshot import shared_history_page

        entity = "switch.target"
        lo, hi = 4000, 77000
        # The fixture's selective generation captures [900, 77000]. A point inside
        # that interval can be checked against the exact materialized generation.
        report = self.fixture.prepare()
        boundary = report["snapshot_lifecycle"]["boundary"]
        self.store.archive_batch([(entity, 76501.5, "late", {}, None, "live")])
        with closing(open_archive_reader(self.store.path)) as source, closing(
            open_archive_reader(self.fixture.fixture.destination)
        ) as generation:
            expected = generation.execute(
                "SELECT * FROM entity_history WHERE entity_id=? AND ts BETWEEN ? AND ? ORDER BY ts,id",
                (entity, lo, hi),
            ).fetchall()
            after = None
            actual = []
            while True:
                with shared_history_page(source, boundary, entity, lo, hi, after=after, limit=73) as page:
                    rows = page.fetchall()
                if not rows:
                    break
                actual.extend(rows)
                after = (rows[-1]["ts"], rows[-1]["id"])
                self.assertFalse(source.in_transaction)
            self.assertEqual([tuple(row) for row in actual], [tuple(row) for row in expected])
            with shared_history_page(source, boundary, entity, lo, hi, causal_seed=True) as page:
                seed = page.fetchone()
            expected_seed = generation.execute(
                "SELECT * FROM entity_history WHERE entity_id=? AND ts<? ORDER BY ts DESC,id DESC LIMIT 1",
                (entity, lo),
            ).fetchone()
            self.assertEqual(tuple(seed), tuple(expected_seed))
            with self.assertRaisesRegex(ValueError, "outside the frozen"):
                with shared_history_page(source, boundary, entity, 0, hi):
                    self.fail("uncaptured interval exposed")

    def test_shared_driver_resumes_private_copy_after_read_failure_without_duplicates(self):
        from history import training_driver_rows
        import training_snapshot

        entity = "switch.target"
        self.store.archive_batch([(entity, 850., "off", {}, None, "test", 1200.)])
        report = self.fixture.prepare()
        boundary = report["snapshot_lifecycle"]["boundary"]
        from storage import Store
        generation = Store(self.fixture.fixture.destination)
        generation.checkpointed_archive_reads = True
        expected = list(generation.archive_iter(800, 77000, [entity]))
        self.store.archive_batch([(entity, 76501.5, "new", {}, None, "live")])
        args = (generation, (self.store.path, boundary, {entity}), 800, 77000, {entity})
        self.assertEqual(list(training_driver_rows(*args)), expected)

        original = training_snapshot.shared_history_page

        def fail_second_page(*args, **kwargs):
            previous = kwargs.get("after")
            if previous is not None and previous[0] > 1000:
                raise sqlite3.DatabaseError("database disk image is malformed")
            return original(*args, **kwargs)

        timings = {}
        with patch.object(training_snapshot, "shared_history_page", side_effect=fail_second_page) as reads:
            self.assertEqual(list(training_driver_rows(*args, timings=timings)), expected)
        self.assertGreaterEqual(reads.call_count, 3)
        self.assertEqual(timings["replay_driver_source"], "frozen_shared_archive_then_generation")

        from training_snapshot import TrainingInputChanged
        with closing(training_driver_rows(*args)) as rows:
            seed = next(rows)
            self.assertEqual(seed["ts"], 850.)
            with self.store.conn() as writer:
                writer.execute("UPDATE entity_history SET state='changed' WHERE id=?", (seed["id"],))
            with self.assertRaises(TrainingInputChanged):
                next(rows)

    def test_group_replay_matches_private_archive_across_ties_pages_and_slices(self):
        from history import training_driver_rows
        from storage import Store
        import training_snapshot

        target, motion = self.fixture.fixture.entities
        self.store.archive_batch([
            (target, 850., "on", {}, None, "test"),
            (motion, 850., "off", {}, None, "test"),
            (target, 4500., "on", {}, None, "test"),
            (motion, 4500., "off", {}, None, "test"),
            *((target if n % 2 else motion, 1100. + n // 2, str(n % 3), {}, None, "test")
              for n in range(520)),
        ])
        report = self.fixture.prepare()
        boundary = report["snapshot_lifecycle"]["boundary"]
        private = Store(self.fixture.fixture.destination)
        private.checkpointed_archive_reads = True
        self.store.archive_batch([(motion, 1120.25, "external", {}, None, "live")])
        entities = {target, motion}
        source = (self.store.path, boundary, entities)
        for start, end in ((800., 851.), (800., 5000.), (4500., 4500.)):
            expected = list(private.archive_iter(start, end, entities))
            self.assertEqual(list(training_driver_rows(private, source, start, end, entities)), expected)
        expected = list(private.archive_iter(800., 5000., entities))
        page = training_snapshot.shared_history_group_page

        def fail_second_history_page(*args, **kwargs):
            if not kwargs["seed"] and kwargs["after"] is not None and kwargs["after"][0] > 900.:
                raise sqlite3.DatabaseError("database disk image is malformed")
            return page(*args, **kwargs)

        timings = {}
        with patch.object(training_snapshot, "shared_history_group_page", side_effect=fail_second_history_page):
            self.assertEqual(list(training_driver_rows(
                private, source, 800., 5000., entities, timings=timings,
                source_metric="screening_history_source",
            )), expected)
        self.assertEqual(timings["screening_history_source"], "frozen_shared_archive_then_generation")
        with closing(training_driver_rows(private, source, 800., 5000., entities)) as rows:
            next(rows)
            with self.store.conn() as writer:
                writer.execute("UPDATE entity_history SET state='changed' WHERE entity_id=? AND ts=1100", (motion,))
            with self.assertRaises(training_snapshot.TrainingInputChanged):
                list(rows)

    def test_ram_index_from_shared_pages_matches_private_index_at_both_sides_of_floor(self):
        from archive_reads import open_archive_reader
        from replay import RAMReplayIndex

        entity = "switch.target"
        self.store.archive_batch([
            (entity, 850., "off", {}, None, "test", 1200.),
            (entity, 990., "on", {}, None, "test", 1010.),
        ])
        report = self.fixture.prepare()
        boundary = report["snapshot_lifecycle"]["boundary"]
        source = (self.store.path, boundary, {entity})
        self.store.archive_batch([(entity, 975., "external", {}, None, "live")])
        with closing(open_archive_reader(self.fixture.fixture.destination)) as private:
            for start in (800., 1000.):
                params = (private, [entity], start, 2000., 4 * 1024 * 1024)
                reference = RAMReplayIndex.build(*params)
                shared = RAMReplayIndex.build(*params, shared_archive=source)
                self.assertEqual(shared.status()["shared_index_entities"], 1)
                for stamp in (1000., 1100., 1300., 1950.):
                    self.assertEqual(shared.bulk_before([entity], stamp, 64),
                                     reference.bulk_before([entity], stamp, 64))
                for lo, hi in ((1000, 1100), (1100, 1250), (1250, 1950)):
                    self.assertEqual(shared.interval_rows([entity], lo, hi),
                                     reference.interval_rows([entity], lo, hi))

    def test_grouped_sparse_queries_match_private_snapshot(self):
        from context_engine import ContextEngine
        from replay import SQLiteTemporalTracker
        from settings import DEFAULT_OPTIONS
        from storage import Store
        from training_snapshot import TrainingInputChanged

        entities = [f"sensor.group_{n}" for n in range(5)]
        self.fixture.fixture.entities.extend(entities)
        self.store.archive_batch([
            (eid, ts, str(i), {}, None, "test", received)
            for eid in entities for i, (ts, received) in enumerate(
                [(840., 840.), (850., 1015.), (980., 1016.), (1010., 1010.), (1016., 1016.)])
        ])
        boundary = self.fixture.prepare()["snapshot_lifecycle"]["boundary"]
        self.store.archive_batch([(entities[0], 1014., "new", {}, None, "live")])
        private = Store(self.fixture.fixture.destination)
        args = private, entities, ContextEngine(DEFAULT_OPTIONS), 900, 77000
        with closing(SQLiteTemporalTracker(*args)) as ref, closing(SQLiteTemporalTracker(
                *args, shared_archive=(self.store.path, boundary, set(entities)))) as shared:
            for stamp in (1000., 1010., 1015., 1016.):
                for method, params in (("_sqlite_base_bulk_before", (stamp, 1)),
                                       ("_sqlite_base_interval_rows", (stamp-20., stamp))):
                    before = shared.stats()["sql_queries"]
                    actual = getattr(shared, method)(iter(entities), *params)
                    expected = getattr(ref, method)(entities, *params)
                    self.assertEqual(list(map(dict, actual)), list(map(dict, expected)))
                    self.assertEqual(shared.stats()["sql_queries"], before + 1)
            with self.store.conn() as c:
                c.execute("UPDATE entity_history SET state='changed' WHERE entity_id=? AND ts=1010",
                          (entities[0],))
            with self.assertRaises(TrainingInputChanged):
                shared._sqlite_base_bulk_before(entities, 1016., 1)

    def test_full_home_belief_window_matches_frozen_copy_across_pages(self):
        from context_engine import ContextEngine
        from replay import SQLiteTemporalTracker
        from settings import DEFAULT_OPTIONS
        from storage import Store
        from support import state
        import training_snapshot

        entity = "switch.target"
        motion = "binary_sensor.motion"
        # A dense target makes the shared raw archive read cross a page boundary.
        self.store.archive_batch([
            (entity, 850., "off", {}, None, "test", 1015.),
            (entity, 960., "on", {}, None, "test", 1015.),
            *((entity, 1010. + i / 1000., str(i % 2), {}, None, "test") for i in range(520)),
        ])
        report = self.fixture.prepare()
        boundary = report["snapshot_lifecycle"]["boundary"]
        private = Store(self.fixture.fixture.destination)
        context = ContextEngine(DEFAULT_OPTIONS)
        context.configure({motion: state(motion, "off", device_class="motion"),
                           entity: state(entity, "off")},
                          entities={motion: {"area_id": "home"}, entity: {"area_id": "home"}})
        with patch.object(context, "relevant_entities", return_value=[entity]):
            reference = SQLiteTemporalTracker(private, [entity], context, 900, 77000)
            shared = SQLiteTemporalTracker(private, [entity], context, 900, 77000,
                                           shared_archive=(self.store.path, boundary, {entity}))
        try:
            self.store.archive_batch([(entity, 1012., "external", {}, None, "live")])
            for stamp in (1014., 1015., 1025., 1015.):
                reference.advance(stamp)
                shared.advance(stamp)
                self.assertEqual(shared._home_seed_rows, reference._home_seed_rows)
                self.assertEqual(shared._home_window_rows, reference._home_window_rows)
                self.assertEqual(shared.history.home_context.forecast(entity, stamp),
                                 reference.history.home_context.forecast(entity, stamp))
                self.assertFalse(shared._shared_archive_reader.in_transaction)
            self.assertGreaterEqual(shared.stats()["shared_history_delta_pages"], 3)
            self.assertGreater(len(shared._home_window_rows), 512)
            expected = reference._home_interval_rows([entity], 985., 1015.)
            self.assertEqual({row["ts"] for row in expected if row["ts"] < 985.}, {850., 960.})
            read = training_snapshot.shared_history_delta_page

            def fail_second_page(*args, **kwargs):
                if kwargs["after"] is not None:
                    raise sqlite3.DatabaseError("database disk image is malformed")
                return read(*args, **kwargs)

            with patch.object(training_snapshot, "shared_history_delta_page", side_effect=fail_second_page) as pages:
                self.assertEqual(shared._home_interval_rows([entity], 985., 1015.), expected)
            self.assertEqual(pages.call_count, 2)
            self.assertFalse(shared._shared_archive_reader.in_transaction)
        finally:
            reference.close()
            shared.close()

    def test_causal_home_checkpoint_is_shared_even_without_presence_sensors(self):
        from archive_reads import open_archive_reader
        from causal_home_statistics import CausalHomeStatistics
        from context_engine import ContextEngine
        from settings import DEFAULT_OPTIONS
        from training_snapshot import SharedTrainingPayloadGuard

        with self.store.conn() as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS home_checkpoints(ts REAL PRIMARY KEY,model TEXT NOT NULL)')
            conn.execute('INSERT INTO home_checkpoints VALUES(?,?)', (800., '{}'))
        report = self.fixture.prepare()
        boundary = report['snapshot_lifecycle']['boundary']
        source = (self.store.path, boundary, set(self.fixture.fixture.entities))
        context = ContextEngine(DEFAULT_OPTIONS)
        with closing(open_archive_reader(self.fixture.fixture.destination)) as private:
            guard = SharedTrainingPayloadGuard()
            private.set_authorizer(guard.authorize)
            stats = CausalHomeStatistics(private, context, 900., 5000., shared_archive=source)
            self.assertEqual(stats.entities, [])
            self.assertEqual(stats._checkpoint()[0], '{}')
            self.assertTrue(stats.reusable_for(private, context, 900., 5000., shared_archive=source))
            guard.require_clean()

    def test_causal_home_statistics_match_frozen_copy_in_global_receipt_order(self):
        from archive_reads import open_archive_reader
        import causal_home_statistics as stats
        from context_engine import ContextEngine
        from settings import DEFAULT_OPTIONS
        from training_snapshot import TrainingInputChanged

        hall, room = "binary_sensor.motion", "binary_sensor.other_room"
        self.fixture.fixture.entities.append(room)
        states = {entity: support.state(entity, "off", device_class="motion") for entity in (hall, room)}
        context = ContextEngine(DEFAULT_OPTIONS)
        context.configure(states, entities={hall: {"area_id": "hall"}, room: {"area_id": "room"}})
        attrs = {"device_class": "motion"}
        self.store.archive_batch([
            (hall, 850., "on", attrs, None, "test", 885.),
            (room, 825., "off", attrs, None, "test", 825.),
            (room, 940., "off", attrs, None, "test", 1021.),
            (hall, 1019., "on", attrs, None, "test", 1021.),
            (room, 1019., "off", attrs, None, "test", 1021.),
            (hall, 4000., "off", attrs, None, "test", 4425.),
            *((hall if n % 2 else room, 1100. + n / 1000., "on" if n % 3 else "off",
               attrs, None, "test", 1200.) for n in range(520)),
        ])
        report = self.fixture.prepare()
        boundary = report["snapshot_lifecycle"]["boundary"]
        source = (self.store.path, boundary, set(self.fixture.fixture.entities))
        self.store.archive_batch([(hall, 1120., "new", attrs, None, "live", 1200.)])
        with closing(open_archive_reader(self.fixture.fixture.destination)) as private:
            legacy = stats.CausalHomeStatistics(private, context, 825., 5000.)
            shared = stats.CausalHomeStatistics(private, context, 825., 5000., shared_archive=source)
            from replay import RAMReplayIndex
            index = RAMReplayIndex.build(private, shared.entities, 825., 5000., max_bytes=8*1024*1024,
                                         shared_archive=source)
            indexed = stats.CausalHomeStatistics(private, context, 825., 5000., shared_archive=source,
                                                 ram_index=index)
            self.assertGreater(indexed.index_rows, 520)
            self.assertEqual(indexed.shared_pages, 0)
            self.assertEqual(indexed.source_fingerprint, legacy.source_fingerprint)
            self.assertEqual(indexed.identity, legacy.identity)
            with patch.object(indexed, '_rows', side_effect=AssertionError('repeated full scan')):
                self.assertTrue(indexed.reusable_for(private, context, 825., 5000., shared_archive=source))
            self.assertEqual(len(shared.entities), 2)
            self.assertGreater(shared.status()["shared_pages"], 3)
            self.assertEqual(shared.source_fingerprint, legacy.source_fingerprint)
            self.assertEqual(shared.identity, legacy.identity)
            expected_rows = list(legacy._rows(825., 5000.))
            self.assertEqual(list(shared._rows(825., 5000.)), expected_rows)
            for stamp in (884., 885., 1020., 1021., 1200., 1199., 4424., 4425., 4800.):
                expected = legacy.statistics_at(stamp)
                self.assertEqual(shared.statistics_at(stamp), expected)
                self.assertEqual(indexed.statistics_at(stamp), expected)
            self.assertGreater(indexed.prefix_hits, 0)
            self.assertLessEqual(indexed.prefix_bytes + indexed.bytes + indexed.status()['cursor_bytes'],
                                 indexed.max_bytes)
            self.assertGreater(shared.window_hits, 0)
            status = shared.status()
            self.assertLessEqual(status['window_bytes'] + status['compressed_bytes'] + status['cursor_bytes'],
                                 status['max_bytes'])
            self.assertTrue(shared.reusable_for(private, context, 825., 5000., shared_archive=source))
            read = stats.shared_causal_history_page

            def fail_second_page(*args, **kwargs):
                if kwargs["after"] is not None:
                    raise sqlite3.DatabaseError("database disk image is malformed")
                return read(*args, **kwargs)

            with patch.object(stats, "shared_causal_history_page", side_effect=fail_second_page):
                self.assertEqual(list(shared._rows(825., 5000.)), expected_rows)
            shared.begin_chunk()
            self.assertEqual(list(shared._query_rows(825., 885.)),
                             [r for r in expected_rows if r['causal_at'] <= 885.])
            with closing(shared._rows(825., 5000.)) as rows:
                next(rows)
                with self.store.conn() as writer:
                    writer.execute("UPDATE entity_history SET state='changed' WHERE entity_id=? AND ts=940", (room,))
                with self.assertRaises(TrainingInputChanged):
                    list(rows)
            with self.assertRaises(TrainingInputChanged):
                list(shared._query_rows(825., 885.))
            with self.assertRaises(TrainingInputChanged):
                indexed.reusable_for(private, context, 825., 5000., shared_archive=source)

    def test_training_count_matches_copy_across_count_slices(self):
        from storage import Store
        from training_snapshot import TrainingInputChanged, frozen_archive_window_fingerprint, frozen_training_history_count

        entity = "switch.target"
        self.store.archive_batch([(entity, stamp, "on", {}, None, "test")
                                  for stamp in (810., 820., 22499., 22500., 22501.)])
        report = self.fixture.prepare()
        boundary = report["snapshot_lifecycle"]["boundary"]
        private = Store(self.fixture.fixture.destination)
        source = (self.store.path, boundary, set(self.fixture.fixture.entities))
        self.store.archive_batch([(entity, 22500.5, "new", {}, None, "live")])
        for start, end, scope in ((800., 821., [entity]), (800., 77000., None),
                                  (900., 77000., [entity]), (22500., 22500., [entity])):
            expected = private.archive_count(start, end, scope)
            with patch.object(private, "archive_count", side_effect=AssertionError("private count")):
                self.assertEqual(frozen_training_history_count(private, source, start, end, scope), expected)
        for start, end in ((800., 821.), (800., 77000.), (900., 22500.), (22500., 22500.)):
            expected = private.archive_window_fingerprint([entity], start, end)
            with patch.object(private, "archive_window_fingerprint", side_effect=AssertionError("private fingerprint")):
                self.assertEqual(frozen_archive_window_fingerprint(private, source, [entity], start, end), expected)
        with self.store.conn() as writer:
            writer.execute("UPDATE entity_history SET state='changed' WHERE entity_id=? AND ts=22500", (entity,))
        with self.assertRaises(TrainingInputChanged):
            frozen_training_history_count(private, source, 900., 77000., [entity])

    def test_shared_context_checkpoints_ignore_appends_and_reject_prefix_mutation(self):
        from archive_reads import open_archive_reader
        from replay import SQLiteTemporalTracker
        from training_snapshot import TrainingInputChanged, context_checkpoint_before

        with self.store.conn() as writer:
            writer.execute("CREATE TABLE home_checkpoints(ts REAL PRIMARY KEY,model TEXT)")
            writer.execute("CREATE TABLE IF NOT EXISTS adaptive_presence_checkpoints(ts REAL PRIMARY KEY,model_json TEXT)")
            for table in ("home_checkpoints", "adaptive_presence_checkpoints"):
                writer.executemany(f"INSERT INTO {table} VALUES (?,?)",
                                   [(-40., '{"marker":-40}'), (-30., '{"marker":-30}'),
                                    (850., '{"marker":850}'), (900., '{"marker":900}'), (1010., '{"marker":1010}')])
        report = self.fixture.prepare()
        source = (self.store.path, report["snapshot_lifecycle"]["boundary"], {"switch.target"})
        self.assertLess(source[1]["context_checkpoint_floor"], 875.)
        with self.store.conn() as writer:
            for table in ("home_checkpoints", "adaptive_presence_checkpoints"):
                writer.execute(f"INSERT INTO {table} VALUES (1020.,'{{}}')")
        path = self.fixture.fixture.destination
        store = SimpleNamespace(path=path)
        context = SimpleNamespace(options={}, relevant_entities=lambda: [])
        with closing(open_archive_reader(path)) as private, closing(open_archive_reader(self.store.path)) as live:
            for table in ("home_checkpoints", "adaptive_presence_checkpoints"):
                for stamp in (-35., -20., 875., 900., 1010., 1050.):
                    self.assertEqual(context_checkpoint_before(private, table, stamp, source, source=live),
                                     context_checkpoint_before(private, table, stamp))
                    self.assertFalse(live.in_transaction)
            traced = []
            private.set_trace_callback(traced.append)
            for stamp in (875., 1050.):
                with closing(SQLiteTemporalTracker(store, [], context, stamp, 1200.,
                                                   connection=private, shared_archive=source)):
                    self.assertFalse(any("FROM home_checkpoints" in sql or "FROM adaptive_presence_checkpoints" in sql
                                         for sql in traced))
            with self.store.conn() as writer:
                writer.execute("UPDATE home_checkpoints SET model='{}' WHERE ts=1010")
            with self.assertRaises(TrainingInputChanged):
                context_checkpoint_before(private, "home_checkpoints", 1050., source, source=live)

    def test_shared_feature_journal_matches_private_causal_merge(self):
        from archive_reads import open_archive_reader
        from observation_contract import FeatureJournal, ObservationSQLiteTemporalTracker
        from training_snapshot import TrainingInputChanged

        entity = "switch.target"
        self.store.archive_batch([(entity, 850., "on", {}, None, "test", 885.)])
        journal = FeatureJournal(self.store, clock=lambda: 1100.)
        for key, event, receipt, value in (
            ("before-floor", 899., 905., "on"),
            ("at-floor", 900., 905., "on"),
            ("late", 960., 1030., "on"),
            ("on-time", 1010., 1010., "off"),
            ("same-event-later", 1010., 1011., "on"),
            ("future-receipt", 1020., 1200., "off"),
        ):
            self.assertEqual(journal.record(
                entity, support.state(entity, value), event_time=event,
                received_time=receipt, source="fixture", event_key=key,
            ), key)
        report = self.fixture.prepare()
        boundary = report["snapshot_lifecycle"]["boundary"]
        private = SimpleNamespace(path=self.fixture.fixture.destination)
        context = SimpleNamespace(options={}, relevant_entities=lambda: [])
        reference = ObservationSQLiteTemporalTracker(private, [entity], context, 900, 77000)
        shared = ObservationSQLiteTemporalTracker(private, [entity], context, 900, 77000,
                                                  shared_archive=(self.store.path, boundary, {entity}))
        try:
            journal.record(entity, support.state(entity, "off"), event_time=1025.,
                           received_time=1030., source="fixture", event_key="new-after-capture")
            for stamp in (902., 1000., 1010., 1030., 1200., 995.):
                self.assertEqual(shared._bulk_before([entity], stamp, 4),
                                 reference._bulk_before([entity], stamp, 4))
            for lo, hi in ((900., 1010.), (1010., 1030.), (1030., 1200.)):
                self.assertEqual(shared._interval_rows([entity], lo, hi),
                                 reference._interval_rows([entity], lo, hi))
                self.assertEqual(shared._home_seed_interval_rows([entity], lo, hi),
                                 reference._home_seed_interval_rows([entity], lo, hi))
            fast = shared._feature_interval_rows([entity], 1010., 1030.)
            self.assertEqual([row["id"] for row in fast], ["feature:late", "feature:same-event-later"])
            self.assertEqual(shared.stats()["shared_feature_lookups"], 13)
            self.assertFalse(shared._shared_archive_reader.in_transaction)
            for start in (880., 990.):
                builder = ObservationSQLiteTemporalTracker.build_transition_edge_index
                private_index = builder(private, [entity], start, 1250.)
                traced = []
                with closing(open_archive_reader(private.path)) as conn:
                    conn.set_trace_callback(traced.append)
                    shared_index = builder(private, [entity], start, 1250., connection=conn,
                                           shared_archive=shared.shared_archive)
                self.assertEqual(private_index.records, shared_index.records)
                self.assertEqual(shared_index.status()["shared_feature_entities"], 1)
                self.assertEqual(traced, [])
            with patch("training_snapshot.shared_feature_index_page",
                       side_effect=sqlite3.DatabaseError("database disk image is malformed")):
                fallback = builder(private, [entity], 990., 1250., shared_archive=shared.shared_archive)
            self.assertEqual(fallback.records, private_index.records)
            self.assertEqual(fallback.status()["shared_feature_entities"], 0)
            with self.store.conn() as writer:
                writer.execute("UPDATE feature_observation_events SET state='changed' WHERE event_key='late'")
            with self.assertRaises(TrainingInputChanged):
                shared._interval_rows([entity], 1010., 1030.)
            with self.assertRaises(TrainingInputChanged):
                builder(private, [entity], 990., 1250., shared_archive=shared.shared_archive)
        finally:
            reference.close()
            shared.close()

    def test_shared_target_provenance_matches_frozen_generation(self):
        import long_memory
        from history import stateful_continuation_seed_rows, training_history_reader
        from provenance import ProvenanceJournal
        from storage import Store
        from training_snapshot import TrainingInputChanged

        entity = "switch.target"
        self.store.archive_batch([
            (entity, 825., "on", {}, None, "test"),
            (entity, 850., "off", {}, None, "test"),
            (entity, 995., "on", {}, None, "test"),
            (entity, 996., "off", {}, None, "test"),
        ])
        ProvenanceJournal(self.store)

        def link(name, archive_time, event_time):
            with self.store.conn() as writer:
                writer.execute(
                    "INSERT INTO provenance_events(event_id,contract_version,event_time,received_time,"
                    "entity_id,source,origin) VALUES (?,1,?,?,?,'fixture','own_command')",
                    (name, event_time, archive_time, entity),
                )
                writer.execute("INSERT INTO provenance_history_links VALUES(?,?,?)",
                               (entity, archive_time, name))

        link("seed-link", 995., 850.)
        link("causal-seed", 850., 850.)
        link("excluded-prefix", 825., 825.)
        with self.store.conn() as reader:
            ids = {row["ts"]: row["id"] for row in reader.execute(
                "SELECT ts,id FROM entity_history WHERE entity_id=? AND ts IN (825,850,995,996)",
                (entity,),
            )}
        report = self.fixture.prepare()
        boundary = report["snapshot_lifecycle"]["boundary"]
        private = Store(self.fixture.fixture.destination)
        read = long_memory.replay_window_provenance
        expected = read(private, 900., 1100., [entity])
        self.assertEqual([item["event_id"] for item in expected.values()], ["seed-link"])
        link("new-link", 996., 996.)
        source = (self.store.path, boundary, {entity})
        with patch.object(long_memory, "_replay_provenance_pages",
                          wraps=long_memory._replay_provenance_pages) as pages:
            self.assertEqual(read(private, 900., 1100., [entity], source), expected)
            self.assertEqual(read(private, 800., 1100., [entity], source),
                             read(private, 800., 1100., [entity]))
        self.assertEqual(pages.call_count, 3)
        self.assertIs(pages.call_args_list[1].args[-1], boundary)
        expected_ids = long_memory.selected_history_provenance(private, ids.values())
        self.assertEqual(expected_ids[ids[850.]]["event_id"], "causal-seed")
        self.assertIsNone(expected_ids[ids[825.]]["event_id"])
        self.assertIsNone(expected_ids[ids[996.]]["event_id"])
        with patch.object(long_memory, "selected_history_provenance", wraps=long_memory.selected_history_provenance) as local:
            self.assertEqual(long_memory.frozen_selected_history_provenance(
                private, {entity: ids.values()}, source), expected_ids)
        local.assert_called_once_with(private, [])
        args = (private, [self.fixture.agent], {entity: [self.fixture.agent]}, 825., 996.)
        expected_seed = stateful_continuation_seed_rows(*args)
        with patch.object(private, "archive_iter", side_effect=AssertionError("private continuation scan")):
            self.assertEqual(stateful_continuation_seed_rows(*args, shared_archive=source), expected_seed)
        scan = (private, self.fixture.agent, [0., 1.], 825., 2000., 2000., 10)
        expected = long_memory.collect_sparse_dwells(*scan)
        self.assertTrue(expected[0])
        with patch.object(private, "archive_iter", side_effect=AssertionError("private sparse scan")):
            self.assertEqual(long_memory.collect_sparse_dwells(
                *scan, archive_reader=training_history_reader(private, source)), expected)
        with self.store.conn() as writer:
            writer.execute("UPDATE provenance_events SET origin='user' WHERE event_id='seed-link'")
        with self.assertRaises(TrainingInputChanged):
            read(private, 900., 1100., [entity], source)
        with self.assertRaises(TrainingInputChanged):
            long_memory.frozen_selected_history_provenance(private, {entity: [ids[995.]]}, source)

    def test_tracker_point_reads_match_private_generation_and_reject_prefix_mutation(self):
        from types import SimpleNamespace
        from replay import SQLiteTemporalTracker
        from training_snapshot import TrainingInputChanged

        entity = "switch.target"
        self.store.archive_batch([
            (entity, 850., "off", {}, None, "test", 1200.),
            (entity, 990., "on", {}, None, "test", 1010.),
        ])
        report = self.fixture.prepare()
        boundary = report["snapshot_lifecycle"]["boundary"]
        store = SimpleNamespace(path=self.fixture.fixture.destination)
        context = SimpleNamespace(options={}, relevant_entities=lambda: [])
        reference = SQLiteTemporalTracker(store, [entity], context, 900, 77000)
        live = SQLiteTemporalTracker(store, [entity], context, 900, 77000,
                                     shared_archive=(self.store.path, boundary, {entity}))
        try:
            self.store.archive_batch([(entity, 975., "external", {}, None, "live")])
            for stamp in (950, 1000, 1200, 980):
                self.assertEqual(reference._base_bulk_before([entity], stamp, 4),
                                 live._base_bulk_before([entity], stamp, 4))
            for lo, hi in ((950, 1000), (1000, 1100), (1100, 1250)):
                self.assertEqual(
                    reference._base_interval_rows([entity], lo, hi, per_entity_limit=4),
                    live._base_interval_rows([entity], lo, hi, per_entity_limit=4),
                )
            self.assertEqual(live.stats()["shared_history_lookups"], 7)
            self.assertFalse(live._shared_archive_reader.in_transaction)
            with self.store.conn() as writer:
                writer.execute("UPDATE entity_history SET state='changed' WHERE entity_id=? AND ts=990", (entity,))
            with self.assertRaises(TrainingInputChanged):
                live._base_bulk_before([entity], 1200., 4)
        finally:
            reference.close()
            live.close()

    def test_page_uses_same_read_snapshot_as_entity_fence(self):
        from archive_reads import open_archive_reader
        from training_snapshot import TrainingInputChanged, archive_entity_snapshot, install

        entity = "switch.target"
        with self.store.conn() as writer:
            row = writer.execute(
                "SELECT id,state FROM entity_history WHERE entity_id=? AND ts>=? ORDER BY ts LIMIT 1",
                (entity, 900),
            ).fetchone()
            payload_id, original = tuple(row)
            install(writer)
            boundary = capture(writer, 77000, [entity], start_ts=900, owner=self.fixture.agent["id"])

        with closing(open_archive_reader(self.store.path)) as reader:
            with archive_entity_snapshot(reader, boundary, "entity_history", entity):
                with self.store.conn() as writer:
                    writer.execute("UPDATE entity_history SET state='changed' WHERE id=?", (payload_id,))
                actual = reader.execute("SELECT state FROM entity_history WHERE id=?", (payload_id,)).fetchone()
                self.assertEqual(actual[0], original)
            self.assertFalse(reader.in_transaction)
            with self.assertRaisesRegex(TrainingInputChanged, "entity=switch.target"):
                with archive_entity_snapshot(reader, boundary, "entity_history", entity):
                    self.fail("a stale page passed the fence")
            self.assertFalse(reader.in_transaction)

    def test_copy_rejects_next_page_before_fetching_mutated_prefix(self):
        from training_snapshot import TrainingInputChanged

        original_read = Preparation.read_page
        history_pages = []

        def mutate_after_first_page(preparation, cursor, count):
            result = original_read(preparation, cursor, count)
            if preparation.failure_stage == "copy:history:switch.target" and result[0]:
                history_pages.append(len(result[0]))
                if len(history_pages) == 1:
                    self.assertTrue(preparation.src.in_transaction)
                    with self.store.conn() as writer:
                        writer.execute("UPDATE entity_history SET state='changed' WHERE id=?",
                                       (result[0][0]["id"],))
            return result

        with patch.object(Preparation, "read_page", mutate_after_first_page):
            with self.assertRaisesRegex(TrainingInputChanged, "entity=switch.target"):
                self.fixture.prepare()
        self.assertEqual(len(history_pages), 1)
        self.assertFalse(self.fixture.fixture.destination.exists())

    def test_04_resume_rejects_mutated_prefix_after_worker_exit(self):
        stop=[]
        def progress(**fields):
            if fields.get('preparation',{}).get('table_name')=='entity_history': stop.append(True)
        with self.assertRaises(InterruptedError):
            self.fixture.prepare(progress=progress,cancelled=lambda:bool(stop))
        with self.store.conn() as conn:
            conn.execute('DELETE FROM entity_history WHERE id=1')
        with self.assertRaisesRegex(RuntimeError,'prefix changed'):
            self.fixture.prepare()
        self.assertFalse(self.fixture.fixture.destination.exists())

    def test_05_storage_admission_distinguishes_isolated_work_and_writes(self):
        budget=self.store.storage_budget
        budget.sample()
        with budget.lock:
            budget.stats.update(level='paused',reason='database_budget')
        self.assertEqual(budget.check_operation('source_read',refresh=False),'normal')
        self.assertEqual(budget.check_operation('generation_write',refresh=False),'normal')
        with budget.lock: budget.stats.update(reason='wal_budget')
        self.assertEqual(budget.check_operation('source_read',refresh=False),'paused')
        self.assertEqual(budget.check_operation('generation_write',refresh=False),'normal')
        with budget.lock: budget.stats.update(level='blocked')
        self.assertEqual(budget.check_operation('generation_write',refresh=False),'blocked')

    def test_06_supervisor_retries_same_descriptor_after_real_wal_maintenance(self):
        import storage
        import training_process as process
        store=self.store
        store.start_wal_keeper()
        self.addCleanup(store.stop_wal_keeper)
        store.storage_budget.wal_limit=256*1024
        worker=WALCheckpointWorker(store)
        worker.POLL_SECONDS=.02
        worker.quiesce_seconds=0
        store._wal_checkpoint_worker=worker
        self.addCleanup(worker.stop)
        history=SimpleNamespace(stop_event=__import__('threading').Event(),job_cancel_event=None,
                                training_process_status={})
        job=dict(agent_id=self.fixture.agent['id'],job_id='wal-resume',generation_rebuild=True,training_generation=True)
        calls=[]
        def attempt(history,start,end,descriptor,path):
            calls.append((descriptor['job_id'],start,end,descriptor['generation_rebuild']))
            def progress(**fields):
                if len(calls)==1 and fields.get('preparation',{}).get('table_name')=='entity_history':
                    with closing(sqlite3.connect(store.path)) as writer:
                        writer.execute('PRAGMA wal_autocheckpoint=0')
                        writer.execute("INSERT INTO events(created_at,level,kind,message) VALUES('fixture','info','ingress',?)",('z'*200000,))
                        writer.commit()
            try:
                result=self.fixture.prepare(progress=progress)
            except StoragePressure:
                worker.start()
                raise
            self.assertTrue(result['resumed'])
            return 42
        with patch.object(storage,'STORE',store), patch.object(process,'_job_dir',return_value=self.fixture.fixture.root), \
             patch('storage_files.worker_storage_budget',return_value=store.storage_budget), \
             patch.object(process,'_run_isolated_training_attempt',side_effect=attempt):
            self.assertEqual(process._supervise_generation(history,900,77000,job,self.fixture.fixture.root/'wal.job.json'),42)
            self.assertFalse(process._resume_path(job['agent_id']).exists())
        self.assertEqual(len(calls),2)
        self.assertEqual(calls[0],calls[1])
        self.assertGreater(worker.snapshot()['recovery_requests'],0)

    def test_07_durable_wait_descriptor_is_recovered_without_rebuild(self):
        import storage
        import training_process as process
        store=self.store
        agent=self.fixture.agent
        job=dict(agent_id=agent['id'],job_id='persisted',start_ts=900,end_ts=77000,
                 app_version=process.APP_VERSION,agent_fingerprint=process.agent_config_fingerprint(agent))
        with patch.object(storage,'STORE',store),patch.object(process,'_job_dir',return_value=self.fixture.fixture.root), \
             patch('storage_files.worker_storage_budget',return_value=store.storage_budget):
            marker=process._resume_path(agent['id'])
            process._atomic_json(marker,dict(source=str(Path(store.path).resolve()),job=job,
                job_path=str(self.fixture.fixture.root/'persisted.job.json'),state='waiting_wal',attempts=2))
            self.assertEqual(list(process.pending_training_agents(store)),[agent['id']])
            with patch.object(process,'_supervise_generation',return_value=42) as supervise:
                self.assertTrue(process.resume_deferred_training(SimpleNamespace(),agent['id']))
                self.assertEqual(supervise.call_args.args[3]['job_id'],'persisted')
                self.assertEqual(supervise.call_args.args[-1]['attempts'],2)
            job['options_fingerprint']=process.training_options_fingerprint(dict(process.OPTIONS))
            process._atomic_json(marker,dict(source=str(Path(store.path).resolve()),job=job,
                job_path=str(self.fixture.fixture.root/'persisted.job.json'),state='exhausted',attempts=5))
            self.assertEqual(list(process.pending_training_agents(store)),[])
            with patch.object(process,'_supervise_generation',return_value=42) as supervise:
                self.assertTrue(process.resume_deferred_training(SimpleNamespace(),agent['id']))
                self.assertEqual(supervise.call_args.args[-1]['attempts'],0)
            for previous_version, state, attempts in (
                ('0.15.27', 'exhausted', 5), ('0.15.28', 'waiting_wal', 2),
                ('0.15.28', 'exhausted', 5),
            ):
                with self.subTest(previous_version=previous_version, state=state):
                    job.update(app_version=previous_version, training_generation=True,
                               training_revision=process.TRAINING_REVISION)
                    job['checksum']=process.descriptor_checksum(job)
                    process._atomic_json(marker,dict(source=str(Path(store.path).resolve()),job=job,
                        job_path=str(self.fixture.fixture.root/'persisted.job.json'),state=state,
                        attempts=attempts,wal_copy_progress=[123, 4]))
                    with (
                        patch.object(process,'APP_VERSION','0.16.0'),
                        patch.object(process,'_supervise_generation',return_value=42) as supervise,
                    ):
                        self.assertTrue(process.resume_deferred_training(SimpleNamespace(),agent['id']))
                        resumed_job=supervise.call_args.args[3]
                        self.assertEqual(resumed_job['app_version'],'0.16.0')
                        self.assertEqual(supervise.call_args.args[-1]['attempts'],0 if state=='exhausted' else attempts)
                        self.assertEqual(supervise.call_args.args[-1]['wal_copy_progress'],[123, 4])

    def test_08_killed_waiting_supervisor_recovers_durable_job(self):
        import storage
        import training_process as process
        store=self.store
        store.start_wal_keeper()
        self.addCleanup(store.stop_wal_keeper)
        store.save_model(self.fixture.agent['id'],dict(marker='approved-before-kill'))
        previous=store.get_model(self.fixture.agent['id'])
        with closing(sqlite3.connect(store.path)) as writer:
            writer.execute('PRAGMA wal_autocheckpoint=0')
            writer.execute("INSERT INTO events(created_at,level,kind,message) VALUES('fixture','info','ingress',?)",('k'*200000,))
            writer.commit()
        root=self.fixture.fixture.root
        code='''
import sys,threading
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0,sys.argv[1])
import storage,training_process as process
from training_generation import prepare_generation
store=storage.Store(sys.argv[2]); storage.STORE=store
store.storage_budget.wal_limit=256*1024
root=Path(sys.argv[3]); process._job_dir=lambda:root
agent=store.get_agent_config(sys.argv[4])
job=dict(agent_id=agent['id'],job_id='kill-wait',start_ts=900,end_ts=77000,training_generation=True,
 app_version=process.APP_VERSION,agent_fingerprint=process.agent_config_fingerprint(agent))
history=SimpleNamespace(stop_event=threading.Event(),job_cancel_event=None,training_process_status={})
process._run_isolated_training_attempt=lambda *args:prepare_generation(store.path,root/'killed.generation.db',
 ['switch.target','binary_sensor.motion'],900,77000,agent_id=agent['id'])
process._supervise_generation(history,900,77000,job,root/'kill-wait.job.json')
'''
        with (root/'killed-supervisor.log').open('w') as log:
            child=subprocess.Popen([sys.executable,'-c',code,str(Path(process.__file__).parent),
                store.path,str(root),self.fixture.agent['id']],stdout=log,stderr=subprocess.STDOUT)
            try:
                marker=root/('resume-'+__import__('hashlib').sha256(self.fixture.agent['id'].encode()).hexdigest()[:24]+'.json')
                deadline=time.monotonic()+15
                while time.monotonic()<deadline and child.poll() is None:
                    try:
                        if json.loads(marker.read_text())['state']=='waiting_wal': break
                    except (OSError,ValueError,KeyError): pass
                    time.sleep(.01)
                self.assertTrue(marker.exists(),(root/'killed-supervisor.log').read_text())
                self.assertEqual(json.loads(marker.read_text())['state'],'waiting_wal')
            finally:
                if child.poll() is None: child.kill()
                child.wait(timeout=15)
        with closing(sqlite3.connect(store.path,timeout=0)) as maintenance:
            self.assertEqual(maintenance.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0],0)
        history=SimpleNamespace(stop_event=__import__('threading').Event(),job_cancel_event=None,training_process_status={})
        def resumed_attempt(*args):
            return 42 if self.fixture.prepare()['status']=='READY' else 0
        with patch.object(storage,'STORE',store),patch.object(process,'_job_dir',return_value=root), \
             patch.object(process,'_run_isolated_training_attempt',side_effect=resumed_attempt):
            self.assertEqual(list(process.pending_training_agents(store)),[self.fixture.agent['id']])
            self.assertTrue(process.resume_deferred_training(history,self.fixture.agent['id']))
        self.assertEqual(store.get_model(self.fixture.agent['id']),previous)

    def test_09_future_prefix_enrichment_is_outside_input_but_time_move_invalidates(self):
        self.store.archive_batch([('switch.target',1000000.,'off',{},None,'live')])
        report=self.fixture.prepare()
        boundary=report['snapshot_lifecycle']['boundary']
        with self.store.conn() as conn:
            conn.execute("UPDATE entity_history SET state='enriched' WHERE ts=1000000")
            validate(conn,boundary)

        with self.store.conn() as conn:
            conn.execute('UPDATE entity_history SET ts=70001 WHERE ts=1000000')
        with self.store.conn() as conn,self.assertRaisesRegex(RuntimeError,'prefix changed'):
            validate(conn,boundary)

    def test_10_repeated_deferral_is_bounded_and_not_automatically_requeued(self):
        import storage
        import training_process as process
        store=self.store
        agent=self.fixture.agent
        store.save_model(agent['id'],dict(marker='approved'))
        before=store.get_model(agent['id'])
        stop=SimpleNamespace(wait=lambda seconds:False,is_set=lambda:False)
        history=SimpleNamespace(stop_event=stop,job_cancel_event=None,training_process_status={})
        job=dict(agent_id=agent['id'],job_id='bounded',training_generation=True)
        with patch.object(storage,'STORE',store),patch.object(process,'_job_dir',return_value=self.fixture.fixture.root), \
             patch.object(process,'_run_isolated_training_attempt',side_effect=store.storage_budget.pressure('wal_budget')) as attempt:
            with self.assertRaises(StoragePressure) as raised:
                process._supervise_generation(history,900,77000,job,self.fixture.fixture.root/'bounded.job.json')
            self.assertEqual(raised.exception.reason,'wal_retry_exhausted')
            self.assertEqual(attempt.call_count,5)
            self.assertEqual(list(process.pending_training_agents(store)),[])
        self.assertEqual(store.get_model(agent['id']),before)

    def test_repeated_real_wal_pauses_with_committed_progress_finish_the_same_copy(self):
        self._assert_repeated_wal_pauses_resume_preparation(prefer_shared_history=False)

    def test_repeated_real_wal_pauses_resume_shared_history_validation(self):
        self._assert_repeated_wal_pauses_resume_preparation(prefer_shared_history=True)

    def _assert_repeated_wal_pauses_resume_preparation(self, *, prefer_shared_history):
        import storage
        import training_process as process
        store = self.store
        store.start_wal_keeper()
        self.addCleanup(store.stop_wal_keeper)
        store.archive_batch([('switch.target',10000.25+i,'on',{},None,'live') for i in range(4000)])
        self.fixture.prepare()
        destination = self.fixture.fixture.destination
        with closing(sqlite3.connect(destination)) as reference:
            expected = reference.execute('SELECT * FROM entity_history ORDER BY id').fetchall()
        destination.unlink()
        with closing(sqlite3.connect(store.path,timeout=0)) as maintenance:
            self.assertEqual(maintenance.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0],0)
        store.storage_budget.wal_limit = 256*1024
        history = SimpleNamespace(stop_event=SimpleNamespace(wait=lambda _:False,is_set=lambda:False),
                                  job_cancel_event=None,training_process_status={})
        job = dict(agent_id=self.fixture.agent['id'], job_id='progress-through-wal', training_generation=True)
        durable_pauses = []
        original_checkpoint = Preparation.checkpoint
        def pressure_between_pages(preparation):
            preparation.commit_batch_limit = 1
            progress = preparation.durable_copy_progress
            if len(durable_pauses)<6 and progress and progress[0] >= (len(durable_pauses)+1)*512:
                durable_pauses.append(progress)
                with closing(sqlite3.connect(store.path)) as writer:
                    writer.execute('PRAGMA wal_autocheckpoint=0')
                    writer.execute("INSERT INTO events(created_at,level,kind,message) VALUES('fixture','info','wal',?)",('w'*160000,))
                    writer.commit()
            return original_checkpoint(preparation)
        def attempt(*args):
            try:
                return self.fixture.prepare(prefer_shared_history=prefer_shared_history)
            except StoragePressure as exc:
                self.assertEqual(exc.reason,'wal_budget')
                self.assertEqual(exc.durable_copy_progress,durable_pauses[-1])
                with closing(sqlite3.connect(store.path,timeout=0)) as maintenance:
                    self.assertEqual(maintenance.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0],0)
                raise
        with patch.object(storage,'STORE',store), patch.object(process,'_job_dir',return_value=self.fixture.fixture.root), \
             patch('storage_files.worker_storage_budget',return_value=store.storage_budget), \
             patch.object(Preparation,'checkpoint',pressure_between_pages), \
             patch.object(process,'_run_isolated_training_attempt',side_effect=attempt):
            report = process._supervise_generation(history,900,77000,job,self.fixture.fixture.root/'progress.job.json')
        self.assertEqual(len(durable_pauses),6)
        self.assertEqual(report['status'],'READY')
        self.assertTrue(report['resumed'])
        with closing(sqlite3.connect(destination)) as actual:
            self.assertEqual(actual.execute('SELECT * FROM entity_history ORDER BY id').fetchall(),
                             [] if prefer_shared_history else expected)
            self.assertEqual(actual.execute('PRAGMA quick_check').fetchone(),('ok',))
        if prefer_shared_history:
            self.assertEqual(report['history_payload_mode'], 'shared_verified')
            self.assertEqual(report['shared_validation_tables']['entity_history']['source_rows_scanned'], len(expected))

    def test_worker_bootstrap_rejection_retries_once_under_parent_supervision(self):
        import storage
        import training_process as process
        from history_recovery import RecoveryUnavailable

        job = {"agent_id": self.fixture.agent["id"], "training_generation": True}
        root = self.fixture.fixture.root
        marker = root / "resume.json"
        history = SimpleNamespace(training_process_status={})
        invalid = process.WorkerBootstrapRequired("parent prefix changed")
        with patch.object(storage, "STORE", self.store), patch.object(
            process, "_resume_path", return_value=marker
        ):
            with patch.object(process, "_run_isolated_training_attempt",
                              side_effect=[invalid, "ok"]) as run:
                self.assertEqual(process._supervise_generation(history, 900, 77000, job, root / "job.json"), "ok")
                self.assertEqual(run.call_count, 2)
                self.assertFalse(marker.exists())
            with patch.object(process, "_run_isolated_training_attempt",
                              side_effect=[invalid, invalid]) as run:
                with self.assertRaisesRegex(RecoveryUnavailable, "parent prefix changed"):
                    process._supervise_generation(history, 900, 77000, job, root / "job.json")
                self.assertEqual(run.call_count, 2)
                self.assertFalse(marker.exists())

    def test_11_metadata_and_prefix_share_one_atomic_capture(self):
        import threading
        with self.store.conn() as connection:
            connection.execute("INSERT OR REPLACE INTO app_meta VALUES('shared_home_model_v1','{\"version\":1}')")
        attempted,done=threading.Event(),threading.Event()
        errors=[]
        def change_context():
            try:
                with closing(sqlite3.connect(self.store.path,timeout=5)) as writer:
                    attempted.set()
                    writer.execute("UPDATE app_meta SET value='{\"version\":2}' WHERE key='shared_home_model_v1'")
                    writer.commit()
                done.set()
            except Exception as exc:
                errors.append(exc)
        threads=[]
        original=Preparation.read_initial_metadata
        def read_initial(preparation,connection):
            thread=threading.Thread(target=change_context)
            threads.append(thread)
            thread.start()
            self.assertTrue(attempted.wait(2))
            self.assertTrue(done.wait(5),'writer blocked by the pinned metadata reader')
            return original(preparation,connection)
        with patch.object(Preparation,'read_initial_metadata',read_initial):
            self.fixture.prepare(bootstrap_only=True, source_store=self.store)
        self.fixture.prepare(require_bootstrap=True)
        for thread in threads: thread.join(5)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(errors,[])
        self.assertTrue(done.is_set())
        with closing(sqlite3.connect(self.fixture.fixture.destination)) as connection:
            self.assertEqual(json.loads(connection.execute("SELECT value FROM app_meta WHERE key='shared_home_model_v1'").fetchone()[0]),dict(version=1))

    def test_12_unrelated_model_updates_do_not_invalidate_buffered_models(self):
        self.store.save_model(self.fixture.agent['id'],dict(marker='selected'))
        changed=[]
        def progress(**fields):
            if fields.get('preparation',{}).get('table_name')=='entity_history' and not changed:
                self.store.save_model(self.fixture.other['id'],dict(marker='other-updated'))
                changed.append(True)
        report=self.fixture.prepare(progress=progress)
        self.assertEqual(report['status'],'READY')
        self.assertNotIn('rl_models',report['snapshot_lifecycle']['boundary']['tables'])
        self.assertEqual(self.store.get_model(self.fixture.other['id'])['marker'],'other-updated')

    def test_13_selected_neural_change_is_guarded_at_publication(self):
        from tiny_mlp_shadow import ensure_tables
        from history_recovery import publish_generation,RecoveryUnavailable
        from training_process import agent_config_fingerprint
        ensure_tables(self.store)
        self.fixture.prepare()
        with sqlite3.connect(self.fixture.fixture.destination) as generation:
            manifest=json.loads(generation.execute('SELECT payload FROM recovery_manifest').fetchone()[0])
            manifest['status']='TRAINED'
            generation.execute('UPDATE recovery_manifest SET payload=?',(json.dumps(manifest),))
        with self.store.conn() as connection:
            connection.execute("INSERT INTO tiny_mlp_shadow_models(agent_id,backend,backend_version,feature_schema_id,feature_mask_id,model_json,created_ts,updated_ts) VALUES(?,'fixture',1,'fixture','fixture','{}',1,1)",(self.fixture.agent['id'],))
        with self.assertRaisesRegex(RecoveryUnavailable,'neural model changed'):
            publish_generation(self.store,self.fixture.fixture.destination,self.fixture.agent['id'],
                               agent_config_fingerprint(self.fixture.agent),agent_config_fingerprint)

    def test_committed_model_consumes_leftover_running_descriptor_after_restart(self):
        from history_recovery import publish_generation, generation_already_published
        from tiny_mlp_shadow import ensure_tables
        import training_process as process

        ensure_tables(self.store)
        agent = self.fixture.agent
        aid = agent['id']
        self.store.save_model(aid, {'marker': 'previous'})
        self.fixture.prepare()
        prepared = self.fixture.fixture.destination
        with closing(sqlite3.connect(prepared)) as generation, generation:
            manifest = json.loads(generation.execute('SELECT payload FROM recovery_manifest').fetchone()[0])
            manifest['status'] = 'TRAINED'
            generation.execute('UPDATE recovery_manifest SET payload=?', (json.dumps(manifest),))
            generation.execute('UPDATE rl_models SET model_json=? WHERE agent_id=?',
                               (json.dumps({'marker': 'trained'}), aid))
        stamp = process.agent_config_fingerprint(agent)
        job_id = 'committed-before-parent-crash'
        with patch.object(process, '_job_dir', return_value=self.fixture.fixture.root):
            marker = process._resume_path(aid)
            process._atomic_json(marker, dict(source=str(Path(self.store.path).resolve()),
                                             state='running', job=dict(job_id=job_id, agent_id=aid)))
            self.assertEqual(list(process.pending_training_agents(self.store)), [aid])
            publish_generation(self.store, prepared, aid, stamp, process.agent_config_fingerprint, job_id=job_id)
            self.assertTrue(generation_already_published(self.store, aid, job_id))
            self.assertEqual(list(process.pending_training_agents(self.store)), [])
            self.assertFalse(marker.exists())
            self.assertEqual(self.store.get_model(aid)['marker'], 'trained')
            # Replaying a receipt cannot replace the live model or discard new feedback.
            self.store.save_model(aid, {'marker': 'newer'})
            publish_generation(self.store, prepared, aid, stamp, process.agent_config_fingerprint, job_id=job_id)
            self.assertEqual(self.store.get_model(aid)['marker'], 'newer')

    def test_14_generation_keeps_frozen_policy_without_rebinding_untrusted_env(self):
        from storage_budget import StorageBudget
        from settings import OPTIONS
        source=self.store.storage_budget
        path=self.fixture.fixture.root/'isolated.db'
        with patch.dict(os.environ,source.worker_environment()):
            with self.assertRaisesRegex(StoragePressure,'invalid inherited worker budget'):
                StorageBudget(path,OPTIONS)
            generation=source.generation_budget(path,16*1048576)
        self.assertEqual(generation.path,path)
        self.assertEqual(generation.db_limit,min(source.db_limit,16*1048576))
        for key in ('reserve','hard_reserve','wal_limit','auto_pool_bytes','auto_use_percent'):
            self.assertEqual(getattr(generation,key),getattr(source,key))
        self.assertIsNot(generation.lock,source.lock)
        self.assertIsNot(generation.stats,source.stats)

        from storage_files import atomic_text
        from training_scratch import TMPFS_RESERVE

        volatile = source.generation_budget(path, 16 * 1048576, volatile=True)
        self.assertEqual(volatile.reserve, TMPFS_RESERVE)
        self.assertEqual(volatile.db_limit, 16 * 1048576)
        with (patch('storage_files.worker_storage_budget', return_value=volatile),
              patch.object(source, 'sample', return_value={'sample_error': None}),
              patch('storage_files.shutil.disk_usage', return_value=SimpleNamespace(free=source.reserve - 1))):
            with self.assertRaisesRegex(StoragePressure, 'worker file would consume disk reserve'):
                atomic_text(path.parent / 'tmpfs-result.json', '{}')


if __name__=='__main__':
    unittest.main()
