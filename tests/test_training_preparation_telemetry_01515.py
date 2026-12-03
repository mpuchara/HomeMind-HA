"""Stable non-blocking preparation telemetry under huge active entity streams."""
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import tempfile
import sqlite3
import json
import unittest

import support
from training_generation import Preparation


class PreparationTelemetryTests(unittest.TestCase):
    def test_large_cache_groups_pages_and_keeps_copy_cursor_atomic(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            job = Preparation(path/'source.db',path/'dest.db',[],0.,100.,
                {'training_worker_effective_sqlite_cache_mb': 128},
                lambda:False,lambda **fields:None,'agent')
            with closing(sqlite3.connect(path/'copy.db')) as writer, closing(sqlite3.connect(path/'copy.db')) as reader:
                job.dst = writer
                writer.execute('CREATE TABLE __training_copy_state(id PRIMARY KEY,payload)')
                writer.execute('CREATE TABLE copied(id PRIMARY KEY)')
                job.save()
                writer.execute('INSERT INTO copied VALUES (1)')
                job.state['queries']['history:sensor.a'] = dict(last=1)
                job.pending_batches = 64
                job.pending_bytes = job.memory
                with patch('training_generation.time.monotonic',return_value=job.last_commit+6):
                    job.save(force=False)
                self.assertEqual(reader.execute('SELECT COUNT(*) FROM copied').fetchone()[0],0)
                with patch('training_generation.time.monotonic',return_value=job.last_commit+16):
                    job.save(force=False)
                self.assertEqual(reader.execute('SELECT id FROM copied').fetchall(),[(1,)])
                writer.execute('INSERT INTO copied VALUES (2)')
                job.state['queries']['history:sensor.a']['last'] = 2
                writer.rollback()
                state = json.loads(reader.execute('SELECT payload FROM __training_copy_state').fetchone()[0])
                self.assertEqual(state['queries']['history:sensor.a']['last'],1)
                self.assertEqual(reader.execute('SELECT id FROM copied').fetchall(),[(1,)])
                self.assertEqual(job.copy_commits,2)

    def test_history_counters_and_timestamp_cursor_are_distinct_from_overall_fraction(self):
        with tempfile.TemporaryDirectory() as tmp:
            emitted=[]
            p=Preparation(Path(tmp)/'source.db',Path(tmp)/'dest.db',
                ['binary_sensor.radar','switch.light'],100.,100.+7*86400.,
                {},lambda:False,lambda **k:emitted.append(k),'abc')
            p.schema=[dict(name='entity_history')]*3
            p.state['queries']={'history:binary_sensor.radar':dict(done=False,last=[100.+3*86400.,999])}
            p.state['tables']={'entity_history':dict(query_key='history:binary_sensor.radar',
                current_cursor=[100.+3*86400.,999],source_rows_scanned=4107231,
                payload_rows_fetched=4107231,rows_copied=4107231,committed_batches=8133)}
            # No connection needed in this tiny test: the telemetry reads
            # only in-memory progress and must never trigger SQL.
            p.src=SimpleNamespace(in_transaction=False)
            with patch('training_generation.scratch_bytes',return_value=0):
                p.emit('entity_history','entity_time_keyset',True)
            row=emitted[-1]['preparation']
            self.assertEqual(row['history_entities_total'],2)
            self.assertEqual(row['history_entities_done'],0)
            self.assertEqual(row['history_current_entity'],'binary_sensor.radar')
            self.assertAlmostEqual(row['history_cursor_window_fraction'],3./7,places=4)
            self.assertEqual(row['payload_rows_fetched'],4107231)
            self.assertLessEqual(emitted[-1]['progress'],.09)

if __name__=='__main__':
    unittest.main()
