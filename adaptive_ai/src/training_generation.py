"""Selective, restartable preparation of one immutable training generation.

Payload reads are read-only; a bounded source mutation ledger fences prefixes.
All source tables retain their schema in the worker,
but healthy shared replay only writes metadata and result tables. Validation
cursors and recovery copy cursors resume independently against the same source.
"""
from contextlib import closing, contextmanager
import hashlib
import json
import math
import os
import shutil
from pathlib import Path
import sqlite3
import time

from archive_reads import HISTORY_COVERING_INDEX
from history_recovery import (CORRECT_TABLES, RecoveryUnavailable, quote, correct_fingerprint,
                              correct_predicate, safe_segments)
from model_generations import (INHERITED_EXPERIENCE, active_experience_generation,
                               install_active_experience_view, resume_experience_ranges)
from sqlite_background import is_sqlite_corruption, is_sqlite_busy
from training_budget import TRAINING_BUDGET
from training_snapshot import CONTEXT_CHECKPOINTS, HISTORY_EVENTS, REPLAY_PAYLOAD_TABLES, TrainingInputChanged, archive_entity_snapshot, shared_history_page
from storage_budget import StoragePressure

CONTRACT = 'training-history-generation-v7'
AGENT_TABLES = frozenset(CORRECT_TABLES) | {
    'rl_models', 'historical_experiences', 'tiny_mlp_shadow_models',
    'agent_candidate_generations', 'automatic_reward_experiences',
    'provenance_experiences', 'teaching_rl_jobs',
}
META_KEYS = (
    'room_belief_model_v2', 'shared_home_model_v1', 'adaptive_presence_model_v2',
    'adaptive_presence_model_v1', 'semantic_reliability_v1', 'training_revision',
    'candidate_qualification_complete', 'training_recorder_coverage_v1',
    'training_history_gaps_v1', 'discovery_recorder_gaps_v1',
    'discovery_deep_history_complete',
)


MIB = 1024 * 1024

def scratch_bytes(path):
    total = 0
    for suffix in ('', '-journal', '-wal', '-shm'):
        try:
            total += Path(str(path)+suffix).stat().st_size
        except FileNotFoundError:
            pass
    return total


def generation_capacity(source, working, guard):
    """Normal copy capacity, not the corruption-salvage budget.

    Keep room for a second generation-sized allocation (rollback journal,
    indexes or subsequent writes) and the parent's frozen HA reserve.
    Existing committed scratch is credited only to this job, never to peers.
    """
    free = shutil.disk_usage(Path(working).parent).free
    try:
        existing = Path(working).stat().st_size
    except FileNotFoundError:
        existing = 0
    headroom = max(0, free - guard.reserve)
    estimate = max(512*MIB, 2*scratch_bytes(source) + 64*MIB)
    # Credit only the existing main file, once. Existing sidecars already use
    # filesystem space and cannot be credited towards max_page_count.
    return min(int(guard.db_limit), estimate, (existing + headroom)//2)


def generation_pressure(reason, working, limit, reserve):
    free = shutil.disk_usage(Path(working).parent).free
    error = StoragePressure(
        f'Training generation storage: {reason}; scratch={scratch_bytes(working)} bytes, '
        f'generation_limit={limit} bytes, filesystem_free={free} bytes, '
        f'HA_reserve={reserve} bytes; previous model and committed copy retained')
    error.reason = reason
    return error


def sleep_total():
    metrics = TRAINING_BUDGET.snapshot()
    return metrics.get('throttle_sleep_seconds', 0.) + metrics.get('interactive_sleep_seconds', 0.)


def signature(source):
    result = []
    for suffix in ('', '-wal'):
        path = Path(str(source)+suffix)
        stat = path.stat() if path.exists() else None
        result.append([stat.st_size, stat.st_mtime_ns] if stat and (not suffix or stat.st_size>32) else None)
    return result


class TrainingPreparationNoProgress(RecoveryUnavailable):
    """A nonempty keyset page must advance before any destination mutation."""


def advancing_cursor(previous, current, *, table, strategy, rows, job_id, query_key):
    left = tuple(previous) if isinstance(previous, (list, tuple)) else previous
    right = tuple(current) if isinstance(current, (list, tuple)) else current
    if left is not None and not right > left:
        raise TrainingPreparationNoProgress(json.dumps(dict(
            error='TrainingPreparationNoProgress', table_name=table,
            copy_strategy=strategy, previous_cursor=previous, current_cursor=current,
            payload_rows_fetched=rows, job_id=job_id, query_key=query_key)))


class TrainingBootstrapRequired(RecoveryUnavailable):
    """The supervised worker needs a fresh parent-owned source boundary."""



class Preparation:
    def __init__(self, source, destination, entities, start, end, options, cancelled, progress, agent_id, rebuild=False):
        self.source, self.destination = Path(source).resolve(), Path(destination)
        self.entities = sorted(set(entities))
        self.options, self.cancelled, self.progress = options or {}, cancelled, progress
        self.end, self.agent_id = float(end), agent_id
        self.start = max(float(start), self.end-7*86400.)
        self.target_entities = list(self.entities)  # legacy/unscoped caller
        self.rebuild=bool(rebuild)
        self.started, self.cpu_started = time.monotonic(), time.process_time()
        self.throttle = self.sqlite_elapsed = self.sqlite_cpu = self.lock_wait = 0.
        self.recovery_cpu = 0.
        self.recovery_started = None
        self.in_recovery = False
        self.attempts = 0
        self.limit = max(1,min(16384,int(self.options.get('max_recovery_attempts',4096))))
        self.depth = max(1,min(48,int(self.options.get('max_recovery_depth',32))))
        self.seconds = max(1,min(600,float(self.options.get('max_recovery_wall_seconds',120))))
        self.memory = max(1,min(32,int(self.options.get('max_recovery_memory_mb',8))))*1048576
        self.recovery_disk = max(16,min(2048,int(self.options.get('max_recovery_disk_mb',512))))*MIB
        self.disk = self.recovery_disk  # recalculated from the actual filesystem at admission
        self.recovery_start_bytes = 0
        self.reserve = 0
        self.source_signature = signature(self.source)
        self.identity = dict(contract=CONTRACT,source=str(self.source),entities=self.entities,
                             start=self.start,end=self.end,agent_id=agent_id,rebuild=self.rebuild)
        # At most one unfinished preparation per source/agent. Durable prefix
        # versions allow live append/WAL maintenance without invalidating cursors.
        key = hashlib.sha256((str(self.source)+'|'+str(agent_id)+'|'+CONTRACT).encode()).hexdigest()[:24]
        self.working = self.destination.parent/('.preparing-'+key+'.db')
        self.state = dict(identity=self.identity,queries={},tables={})
        self.resumed = False
        self.last_report = 0.
        self.last_disk_check = 0.
        self.pressure = None
        self.bootstrap = False
        self.initial_metadata = None
        self.agent_ids = []
        self.snapshot_max_seconds = 0.
        self.source_sql_max_seconds = 0.
        self.wal_peak_bytes = 0
        self.pending_batches = 0
        self.pending_bytes = 0
        self.copy_commits = 0
        self.durable_copy_progress = None
        # Spend a fraction of the existing worker cache allowance on a longer
        # private transaction. Keep source page and recovery budgets separate.
        self.cache_mb = max(2,min(256,int(self.options.get('training_worker_effective_sqlite_cache_mb',16))))
        self.commit_payload_bytes = max(self.memory,self.cache_mb*MIB//4)
        self.commit_batch_limit = 64 if self.cache_mb < 64 else 256
        self.commit_interval = 5. if self.cache_mb < 64 else 15.
        self.last_commit = time.monotonic()
        self.commit_seconds = 0.
        self.status_write_seconds = 0.
        self.operation = None
        self.operation_vm_steps = 0
        self.operation_started = 0.
        self.last_prefix_check = 0.
        self.failure_stage = 'admission'
        self._history_rate_at = None
        self._history_rate_rows = 0
        self._history_copy_rate = 0.0

    def checkpoint(self):
        if self.cancelled():
            raise InterruptedError('Training history preparation cancelled; copy checkpoint retained')
        before = sleep_total()
        if not self.bootstrap:
            TRAINING_BUDGET.checkpoint('training_history_preparation')
        self.throttle += max(0.,sleep_total()-before)
        from storage_files import worker_storage_budget
        guard=worker_storage_budget()
        operation = 'generation_write' if self.operation is not None else 'source_read'
        if guard.check_operation(operation,refresh=True)!='normal':
            raise guard.pressure()
        wal=Path(str(self.source)+'-wal')
        self.wal_peak_bytes=max(self.wal_peak_bytes,wal.stat().st_size if wal.exists() else 0)
        if time.monotonic()-self.last_disk_check>1.:
            self.last_disk_check=time.monotonic()
            if shutil.disk_usage(self.working.parent).free < self.reserve + 8*MIB:
                raise generation_pressure('generation_disk_reserve', self.working, self.disk, self.reserve)
        # Fail early on a real in-scope mutation instead of spending hours
        # copying a generation we already know cannot be published.
        if self.state.get('boundary',{}).get('entity_scope') is not None and getattr(self,'src',None) is not None:
            now=time.monotonic()
            if now-self.last_prefix_check>=30.:
                from training_snapshot import validate
                validate(self.src,self.state['boundary'])
                self.last_prefix_check=now
        if self.in_recovery and scratch_bytes(self.working)-self.recovery_start_bytes > self.recovery_disk:
            raise RecoveryUnavailable('Additional corruption recovery disk budget exhausted; previous model retained')
        if self.in_recovery and self.active_recovery_cpu() > self.seconds:
            raise RecoveryUnavailable('Active corruption recovery budget exhausted; previous model retained')

    def active_recovery_cpu(self):
        return self.recovery_cpu+(time.process_time()-self.recovery_started if self.recovery_started is not None else 0.)

    def validate_history(self, rows):
        size=sum(sum(len(v.encode('utf-8')) if isinstance(v,str) else len(v) if isinstance(v,bytes) else 8
                     for v in row) for row in rows)
        if size>self.memory:
            raise RecoveryUnavailable('Recovered row batch exceeds preparation memory budget')
        for row in rows:
            if not math.isfinite(float(row['ts'])):
                raise RecoveryUnavailable('Non-finite history timestamp')
            json.loads(row['attributes_json'])
        return size

    def sql(self, connection, method, *args):
        before, cpu = time.monotonic(), time.process_time()
        throttle_before=self.throttle
        try:
            return getattr(connection,method)(*args)
        except sqlite3.OperationalError as exc:
            if self.pressure is not None:
                raise self.pressure from exc
            if getattr(exc,'sqlite_errorcode',0) & 255 in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED):
                self.lock_wait += time.monotonic()-before
            raise
        finally:
            duration, work = time.monotonic()-before, time.process_time()-cpu
            self.sqlite_elapsed += max(0.,duration-(self.throttle-throttle_before))
            self.sqlite_cpu += work
            if connection is getattr(self,'src',None):
                self.source_query_started=before
                self.source_sql_max_seconds=max(self.source_sql_max_seconds,duration)
            elif getattr(connection,'connection',None) is getattr(self,'src',None):
                self.source_sql_max_seconds=max(self.source_sql_max_seconds,time.monotonic()-getattr(self,'source_query_started',before))

    def begin_operation(self, name):
        """Finalization has no history cursor. Publish its own measured work."""
        self.operation = name
        self.failure_stage='finalize:'+name
        self.operation_vm_steps = 0
        self.operation_started = time.monotonic()
        self.emit('entity_history','generation_finalization',True)

    def operation_step(self, steps=10000):
        if self.operation is not None:
            self.operation_vm_steps += steps
            self.emit('entity_history','generation_finalization')

    def end_operation(self):
        self.operation = None

    def emit(self, table, strategy, force=False):
        now = time.monotonic()
        if not force and now-self.last_report < 1.:
            return
        self.last_report = now
        validating = strategy == 'shared_history_validation'
        counters = self.state.get('verified_tables', {}) if validating else self.state['tables']
        metric = dict(counters.get(table) or {})
        if table == 'entity_history' and not self.in_recovery:
            # Progress is *not* the number of records: the source may hold
            # millions of dense radar readings in a single seven-day entity.
            # Report a separate, explicitly time-based current-entity cursor
            # without an expensive COUNT(*) or another source read/transaction.
            prefix = 'verify:history:' if validating else 'history:'
            done = sum(bool(self.state['queries'].get(prefix+entity,{}).get('done'))
                       for entity in self.entities)
            metric['history_entities_done'] = done
            metric['history_entities_total'] = len(self.entities)
            query = str(metric.get('query_key') or '')
            if query.startswith(prefix):
                entity = query[len(prefix):]
                metric['history_current_entity'] = entity
                cursor = metric.get('current_cursor')
                if isinstance(cursor,(tuple,list)) and cursor and isinstance(cursor[0],(int,float)):
                    ts = float(cursor[0])
                    if math.isfinite(ts) and self.end > self.start:
                        metric['history_cursor_ts'] = ts
                        metric['history_cursor_window_fraction'] = round(
                            max(0.,min(1.,(ts-self.start)/(self.end-self.start))),5)
            rows = int(metric.get('source_rows_scanned',0))
            if self._history_rate_at is not None and now > self._history_rate_at + 0.5:
                recent = max(0.,(rows-self._history_rate_rows)/(now-self._history_rate_at))
                # One-second instantaneous rates are noisy under disk sync;
                # a lightweight EMA makes the display stable without I/O.
                self._history_copy_rate = (recent if self._history_copy_rate == 0.
                    else .3*recent+.7*self._history_copy_rate)
            if self._history_rate_at is None or now >= self._history_rate_at + .5:
                self._history_rate_at,self._history_rate_rows = now,rows
            rate_key = 'history_validation_rows_per_second' if validating else 'history_copy_rows_per_second'
            metric[rate_key] = round(self._history_copy_rate, 1)
            metric['training_window_days'] = round((self.end-self.start)/86400.,3)
        metric.update(agent_id=self.agent_id,table_name=table,copy_strategy=strategy,
            stage="Recovering corruption" if self.in_recovery else "Preparing generation",
            elapsed_seconds=round(now-self.started,6),cpu_seconds=round(time.process_time()-self.cpu_started,6),
            sqlite_wait_seconds=round(max(0.,self.sqlite_elapsed-self.sqlite_cpu-self.lock_wait),6),
            sqlite_seconds=round(self.sqlite_elapsed,6),lock_wait_seconds=round(self.lock_wait,6),
            throttle_seconds=round(self.throttle,6),recovery_attempts=self.attempts,
            wal_peak_bytes=self.wal_peak_bytes,source_owned_connections=1,
            explicit_source_transaction_active=bool(self.src.in_transaction),
            snapshot_max_seconds=self.snapshot_max_seconds,
            job_id=self.destination.stem, commit_seconds=self.commit_seconds,
            copy_commits=self.copy_commits, copy_commit_payload_bytes=self.commit_payload_bytes,
            status_write_seconds=self.status_write_seconds, generation_limit_bytes=self.disk,
            generation_scratch_bytes=scratch_bytes(self.working), recovery_disk_limit_bytes=self.recovery_disk)
        message = f"{'Recovering historical data' if self.in_recovery else 'Preparing training history'}: {table}, {metric.get('rows_copied',0):,} records copied"
        detail = 'Recovering historical data' if self.in_recovery else 'Copying required metadata / selected history'
        work_done = metric.get('rows_copied', 0)
        if validating:
            work_done = metric.get('source_rows_scanned', 0)
            message = f"Validating shared history: {table}, {work_done:,} records checked"
            detail = 'Checking the frozen input before training'
        if self.operation is not None:
            metric.update(stage='Finalizing generation',operation=self.operation,
                          operation_vm_steps=self.operation_vm_steps,
                          operation_elapsed_seconds=round(now-self.operation_started,3),
                          query_key=None,current_cursor=None,previous_cursor=None)
            message = 'Finalizing training generation: '+self.operation
            detail = self.operation
        status_started = time.monotonic()
        self.progress(message=message,
            phase_detail=detail,
            preparation=metric,work_done=work_done,work_total=0,
            progress=min(.09,.01+.08*len([x for x in self.state['queries'].values() if x.get('done')])/(len(self.schema)+len(self.entities)+1)))
        self.status_write_seconds += time.monotonic()-status_started

    def save(self, force=True):
        # Recovery keeps its original cadence. Normal copy groups released source
        # pages in the private SQLite cache and commits rows with their cursor.
        batch_limit = 64 if self.in_recovery else self.commit_batch_limit
        payload_limit = self.memory if self.in_recovery else self.commit_payload_bytes
        interval = 5. if self.in_recovery else self.commit_interval
        if (not force and self.pending_batches < batch_limit
                and self.pending_bytes < payload_limit
                and time.monotonic()-self.last_commit < interval):
            return
        started = time.monotonic()
        for metric in self.state['tables'].values():
            pending = metric.pop('pending_batches', 0)
            metric['committed_batches'] = metric.get('committed_batches', 0)+pending
        self.dst.execute('INSERT OR REPLACE INTO __training_copy_state VALUES(1,?)',(json.dumps({k:v for k,v in self.state.items() if k!='source_schema'}),))
        self.dst.commit()
        self.record_durable_copy_progress()
        self.copy_commits += 1
        self.commit_seconds += time.monotonic()-started
        self.last_commit = time.monotonic()
        self.pending_batches = self.pending_bytes = 0

    def record_durable_copy_progress(self):
        if self.state.get('bootstrap_complete'):
            self.durable_copy_progress = (
                sum(metric.get('rows_copied', 0) for metric in self.state['tables'].values())
                + sum(metric.get('source_rows_scanned', 0)
                      for metric in self.state.get('verified_tables', {}).values()),
                sum(query.get('done', False) for query in self.state['queries'].values()),
            )

    def read_page(self, cursor, limit):
        """Consume a keyset page under a byte budget with bounded read-ahead.

        The next query starts at the last *accepted* row, so a row read ahead
        but not copied remains visible on the following page. No source reader
        survives this call's enclosing closing(cursor) block.
        """
        rows, size, fetched = [], 0, 0
        while len(rows) < limit:
            chunk = self.sql(cursor,'fetchmany',min(32,limit-len(rows)))
            if not chunk:
                break
            fetched += len(chunk)
            for row in chunk:
                row_size = sum(len(v.encode('utf-8')) if isinstance(v,str) else
                               len(v) if isinstance(v,bytes) else 16 for v in row)
                if size + row_size > self.memory:
                    if not rows:
                        raise RecoveryUnavailable('Preparation row exceeds memory budget')
                    return rows, size, fetched
                rows.append(row)
                size += row_size
        return rows, size, fetched

    def check_target_archive(self, entity):
        # A healthy empty page can rule out a fresh dwell before copying replay inputs.
        # Corruption still uses normal salvage, which can read through another index.
        try:
            with shared_history_page(
                self.src, self.state['boundary'], entity, self.start, self.end,
                limit=1, execute=lambda sql, params: self.sql(self.src, 'execute', sql, params),
            ) as cursor:
                row = self.sql(cursor, 'fetchone')
        except sqlite3.DatabaseError as exc:
            if not is_sqlite_corruption(exc):
                raise
            return
        if row is None:
            raise RecoveryUnavailable(
                f'History quality insufficient: no target receipts for {entity} in the replay interval'
            )

    def copy(self, table, predicate='', params=(), *, query_key=None, history=False, key='rowid', checkpoint=True, strategy='scoped_sql', physical=False, fence_entity=None, history_range=None, causal_seed=False, verify=False):
        """Keyset paging uses the source's entity/time or agent index, before decoding."""
        query_key = query_key or table
        if verify:
            query_key = 'verify:' + query_key
            strategy = 'shared_history_validation'
        self.failure_stage='copy:'+query_key
        saved = self.state['queries'].get(query_key,{}) if checkpoint else {}
        if saved.get('done'):
            return
        tables = self.state.setdefault('verified_tables', {}) if verify else self.state['tables']
        metric = tables.setdefault(table,dict(source_rows_scanned=0,rows_copied=0,bytes_copied=0,copy_strategy=strategy))
        last = saved.get('last')
        digest = None
        if verify and history and last is None and fence_entity and fence_entity.startswith(('binary_sensor.', 'device_tracker.')):
            import replay_columns
            if replay_columns.worker_mapping() is not None:
                digest = hashlib.sha256()
        metric.update(query_key=query_key,previous_cursor=last,current_cursor=last)
        self.emit(table,strategy,True)
        # Larger archive pages amortize source seeks, guards and durable cursor writes.
        # Entity-scoped metadata has the same indexed, bounded reader contract.
        page_limit = 512 if history or strategy in ('entity_time_keyset', 'shared_history_validation') else 128
        experience_generations = (dict(self.dst.execute("SELECT id,training_experience_generation FROM agents"))
                                  if table == 'historical_experiences' else None)
        while True:
            self.checkpoint()
            if history_range is not None:
                with shared_history_page(
                    self.src, self.state['boundary'], fence_entity, *history_range,
                    after=last, limit=page_limit, causal_seed=causal_seed,
                    execute=lambda sql, params: self.sql(self.src, 'execute', sql, params),
                ) as cursor:
                    batch, size, fetched = self.read_page(cursor, page_limit)
            else:
                where = [f'({predicate})'] if predicate else []
                if table in self.state.get('boundary',{}).get('tables',{}):
                    where.append('rowid<=?')
                    values_boundary=[self.state['boundary']['tables'][table]['upper']]
                else:
                    values_boundary=[]
                values = list(params)+values_boundary
                if last is not None:
                    if key in ('ts,id','event_time,rowid'):
                        stamp, identity = key.split(',')
                        # Tuple keyset lets SQLite seek the composite index rather
                        # than rechecking the entire copied prefix for every batch.
                        where.append(f'({stamp},{identity})>(?,?)'); values += [last[0],last[1]]
                    else:
                        where.append('rowid>?'); values.append(last)
                extra = '' if key == 'ts,id' else 'rowid AS __copy_rowid,'
                sql = f'SELECT {extra}* FROM {quote(table)}'+(' NOT INDEXED' if physical else '')+(' WHERE '+' AND '.join(where) if where else '')+f' ORDER BY {key} LIMIT {page_limit}'
                with archive_entity_snapshot(self.src, self.state.get('boundary', {}), table, fence_entity):
                    with closing(self.sql(self.src,'execute',sql,values)) as cursor:
                        batch, size, fetched = self.read_page(cursor,page_limit)
            if not batch:
                if digest is not None:
                    replay_columns.register(self.state['boundary'], fence_entity, causal_seed, digest.digest())
                if checkpoint:
                    self.state['queries'][query_key] = dict(done=True,last=last)
                    if strategy in ('entity_time_keyset', 'shared_history_validation'):
                        # Empty/small entities no longer cause one fsync apiece.
                        self.pending_batches += 1
                        self.save(force=False)
                    else:
                        self.save()
                break
            if key in ('ts,id','event_time,rowid'):
                stamp, identity = key.split(',')
                new_cursor = [float(batch[-1][stamp]), int(batch[-1]['id' if identity=='id' else '__copy_rowid'])]
            else:
                new_cursor = int(batch[-1]['__copy_rowid'])
            advancing_cursor(last, new_cursor, table=table, strategy=strategy,
                             rows=len(batch), job_id=self.destination.stem, query_key=query_key)
            metric.update(query_key=query_key, previous_cursor=last, current_cursor=new_cursor,
                          last_cursor_advance_at=time.time())
            metric['payload_rows_fetched'] = metric.get('payload_rows_fetched',metric['source_rows_scanned']) + fetched
            metric['payload_read_ahead_rows'] = metric.get('payload_read_ahead_rows',0) + fetched-len(batch)
            metric['source_rows_scanned'] += len(batch)
            page_counter = 'validation_pages' if verify else 'copy_pages'
            metric[page_counter] = metric.get(page_counter, 0) + 1
            if history:
                for row in batch:
                    if not math.isfinite(float(row['ts'])):
                        raise RecoveryUnavailable('Non-finite history timestamp')
                    json.loads(row['attributes_json'])
                    if digest is not None:
                        digest.update(repr(tuple(row)).encode())
            if verify:
                # Save only the validation cursor. Recovery starts with its own
                # copy cursor and never treats these as copied records.
                last = new_cursor
                self.state['queries'][query_key] = dict(done=False, last=last)
                self.pending_batches += 1
                self.save(force=False)
                self.emit(table, strategy)
                continue
            columns = [c for c in batch[0].keys() if c!='__copy_rowid']
            payload = [
                tuple(experience_generations.get(r["agent_id"], "") if c == "generation_id" and experience_generations is not None
                      else r[c] for c in columns)
                for r in batch
            ]
            before = self.dst.total_changes
            self.sql(self.dst,'executemany',f'INSERT OR IGNORE INTO {quote(table)} ({",".join(map(quote,columns))}) VALUES ({",".join("?" for _ in columns)})',
                     payload)
            inserted = self.dst.total_changes-before
            metric['rows_copied'] += inserted
            metric['unique_rows_copied'] = metric['rows_copied']
            metric['duplicate_rows'] = metric.get('duplicate_rows',0)+len(batch)-inserted
            metric['bytes_copied'] += size  # legacy: payload bytes fetched, not physical disk writes
            metric['payload_bytes_fetched'] = metric['bytes_copied']
            metric['inserted_payload_bytes'] = metric.get('inserted_payload_bytes',0)+(
                size if inserted==len(batch) else 0)
            metric['inserted_payload_bytes_exact'] = metric.get('inserted_payload_bytes_exact',True) and inserted in (0,len(batch))
            if inserted:
                metric['last_new_row_at'] = time.time()
            metric['pending_batches'] = metric.get('pending_batches',0)+1
            self.pending_batches += 1
            self.pending_bytes += size
            last = new_cursor
            if checkpoint:
                self.state['queries'][query_key] = dict(done=False,last=last)
                self.save(force=False)
            self.emit(table,strategy)
        self.emit(table,strategy,True)

    def validate_shared_payload(self, tables, ordered_entities, targets):
        """Validate the precise archive input without writing historical rows."""
        for entity in ordered_entities:
            query_key = 'history:' + entity
            self.copy('entity_history', query_key=query_key, history=True, key='ts,id',
                      fence_entity=entity, history_range=(self.start, self.end), verify=True)
            if self.rebuild and entity in targets and self.state['queries']['verify:' + query_key]['last'] is None:
                raise RecoveryUnavailable(
                    f'History quality insufficient: no target receipts for {entity} in the replay interval'
                )
            self.copy('entity_history', query_key='seed:' + entity, history=True, key='ts,id',
                      fence_entity=entity, history_range=(self.start, self.end), causal_seed=True, verify=True)
        seeds = {entity: self.state['queries']['verify:seed:' + entity]['last'] for entity in ordered_entities}
        self.validate_shared_metadata(tables, seeds)

    def validate_shared_metadata(self, tables, seeds):
        provenance_tables = [name for name in ('provenance_events', 'provenance_history_links') if name in tables]
        for entity in self.target_entities if provenance_tables else ():
            seed = seeds.get(entity)
            for name in provenance_tables:
                self.copy_event_window(name, entity, self.start, self.end, verify=True)
                if seed is not None:
                    # The normal path may have verified a different seed before
                    # falling back to the physical diagnosis.
                    self.copy_event_window(name, entity, seed[0], seed[0], suffix=f':seed:{seed[1]}', verify=True)
        if 'feature_observation_events' in tables:
            for entity in self.entities:
                self.copy_event_window('feature_observation_events', entity, self.start, self.end, verify=True)
        for name in sorted(CONTEXT_CHECKPOINTS.keys() & tables.keys()):
            predicate, params, _ = self.table_plan(tables[name])
            self.copy(name, predicate, params, verify=True)
        self.save()

    def check_history_witnesses(self, entity, keys, diagnosis, depth=0):
        """Check payload by primary key without routing through the suspect index."""
        marks = ','.join('?' for _ in keys)
        try:
            with closing(self.sql(self.src, 'execute',
                         f'SELECT * FROM entity_history NOT INDEXED WHERE id IN ({marks}) ORDER BY id',
                         [key[0] for key in keys])) as cursor:
                rows, _, _ = self.read_page(cursor, len(keys))
            expected = dict(keys)
            if any(row['entity_id'] != entity or row['ts'] != expected.get(row['id']) for row in rows):
                raise RecoveryUnavailable('History covering index disagrees with source payload')
            self.validate_history(rows)
            if len(rows) == len(keys):
                return []
            verified_ids = {row['id'] for row in rows}
            damaged = [key for key in keys if key[0] not in verified_ids]
        except sqlite3.DatabaseError as exc:
            if not is_sqlite_corruption(exc):
                raise
            damaged = keys
            diagnosis['attempts'] += 1
            if diagnosis['attempts'] > self.limit:
                raise RecoveryUnavailable('History diagnosis attempt budget exhausted; previous model retained') from exc
            if depth >= self.depth:
                return damaged
        if len(keys) == 1:
            return damaged
        # A partial read can also mean the page reached its byte limit. Check
        # its unread keys before concluding that a timestamp is unavailable.
        middle = max(1, len(damaged) // 2)
        parts = (damaged[:middle], damaged[middle:])
        return [key for part in parts if part
                for key in self.check_history_witnesses(entity, part, diagnosis, depth + 1)]

    def diagnose_history_damage(self, ordered_entities):
        """Persist only verified cursors, readable seeds and missing timestamps."""
        diagnosis = self.state.setdefault('history_diagnosis', dict(entities={}, gaps=[], attempts=0))
        upper = self.state['boundary']['tables'][HISTORY_EVENTS]['upper']
        metric = self.state.setdefault('verified_tables', {}).setdefault(
            HISTORY_EVENTS, dict(source_rows_scanned=0, rows_copied=0, bytes_copied=0))
        self.in_recovery = True
        self.recovery_started = time.process_time()
        self.recovery_start_bytes = scratch_bytes(self.working)
        try:
            for entity in ordered_entities:
                query_key = 'diagnose:history:' + entity
                progress = self.state['queries'].setdefault(query_key, dict(done=False, last=None))
                entry = diagnosis['entities'].setdefault(entity, dict(has_rows=False))
                while not progress['done']:
                    self.checkpoint()
                    after = progress['last']
                    sql_after = ' AND (ts,id)>(?,?)' if after else ''
                    with archive_entity_snapshot(self.src, self.state['boundary'], HISTORY_EVENTS, entity):
                        with closing(self.sql(self.src, 'execute', f'''SELECT id,ts FROM entity_history
                            INDEXED BY {HISTORY_COVERING_INDEX} WHERE entity_id=? AND ts BETWEEN ? AND ? AND id<=?
                            {sql_after} ORDER BY ts,id LIMIT 128''',
                            (entity, self.start, self.end, upper, *tuple(after or ())))) as cursor:
                            keys = [tuple(row) for row in self.sql(cursor, 'fetchall')]
                        damaged = self.check_history_witnesses(entity, keys, diagnosis) if keys else []
                    if keys:
                        end = (keys[-1][1], keys[-1][0])
                        advancing_cursor(after, end, table=HISTORY_EVENTS, strategy='shared_history_validation',
                                         rows=len(keys), job_id=self.destination.stem, query_key=query_key)
                        progress['last'] = end
                        entry['has_rows'] |= len(damaged) < len(keys)
                        if len(diagnosis['gaps']) + len(damaged) > self.limit:
                            raise RecoveryUnavailable('History damage map exceeds recovery budget; previous model retained')
                        diagnosis['gaps'].extend(dict(entity_id=entity, start_ts=stamp, end_ts=stamp,
                            source='local_archive', failure_reason='HISTORY_GAP_SQLITE_CORRUPT',
                            recovery_attempts=diagnosis['attempts']) for _, stamp in damaged)
                        metric['source_rows_scanned'] += len(keys)
                        metric['validation_pages'] = metric.get('validation_pages', 0) + 1
                    else:
                        progress['done'] = True
                    metric.update(query_key=query_key, previous_cursor=after, current_cursor=progress['last'])
                    self.pending_batches += 1
                    self.save(force=False)
                    self.emit(HISTORY_EVENTS, 'shared_history_validation')
                if 'seed' not in entry:
                    self.checkpoint()
                    with archive_entity_snapshot(self.src, self.state['boundary'], HISTORY_EVENTS, entity):
                        row = self.sql(self.src, 'execute', f'''SELECT id,ts FROM entity_history
                            INDEXED BY {HISTORY_COVERING_INDEX} WHERE entity_id=? AND ts<? AND id<=?
                            ORDER BY ts DESC,id DESC LIMIT 1''', (entity, self.start, upper)).fetchone()
                        unreadable = self.check_history_witnesses(entity, [tuple(row)], diagnosis) if row else []
                    entry['seed'] = (row[1], row[0]) if row and not unreadable else None
                    if unreadable:
                        self.state.setdefault('unreadable_causal_seeds', []).append(entity)
                    self.save()
            return diagnosis
        finally:
            self.recovery_cpu = self.active_recovery_cpu()
            self.recovery_started = None
            self.in_recovery = False

    def context_checkpoint_floor(self):
        days = max(1., min(7., float(self.options.get('agent_training_history_days', 7))),
                   min(7., float(self.options.get('agent_training_long_memory_days', 7))))
        horizons = str(self.options.get('prediction_horizons_seconds', '1')).replace(';', ',').split(',')
        guard = max(30., float(self.options.get('temporal_long_seconds', 300)),
                    float(self.options.get('fast_precursor_off_seconds', 120)),
                    *[float(value.strip()) for value in horizons if value.strip()])
        return max(0., min(self.start, self.end - days * 86400.) - guard)

    def table_plan(self, item):
        name = item['name']
        columns = {r[1] for r in self.src.execute(f'PRAGMA table_info({quote(name)})')}
        ids = self.agent_ids
        marks = ','.join('?' for _ in ids)
        entity_marks = ','.join('?' for _ in self.entities)
        if name=='agents':
            return '',(), 'all_controller_configuration'
        if name=='app_meta':
            return 'key IN ('+','.join('?' for _ in META_KEYS)+')',META_KEYS,'shared_training_context_keys'
        if name=='entity_history_revision':
            return '',(), 'single_archive_revision'
        if name in CORRECT_TABLES:
            predicate, values = correct_predicate(self.src,name,ids)
            return predicate,values,'correct_dependency'
        if name in AGENT_TABLES:
            if self.rebuild and name in ('rl_models','historical_experiences'):
                return None  # a rebuild clears these only inside the generation
            if 'agent_id' in columns and ids:
                if name == 'historical_experiences':
                    active = active_experience_generation(self.dst, self.agent_id)
                    return (f'agent_id=? AND (generation_id=? OR {INHERITED_EXPERIENCE})',
                            (self.agent_id, active, active), 'selected_agent_generation')
                if name in ('rl_models','historical_experiences','tiny_mlp_shadow_models'):
                    return 'agent_id=?',(self.agent_id,),'selected_agent'
                return f'agent_id IN ({marks})',ids,'agent_family'
            if self.agent_id is None:
                if name == 'historical_experiences':
                    return 'id IN (SELECT id FROM active_historical_experiences)', (), 'active_generations'
                return '',(),'legacy_fixture_scope'
            # No guessing a relation: keep schema, do not silently mis-scope Correct.
            if name in CORRECT_TABLES:
                raise RecoveryUnavailable(f'Unknown Correct dependency layout: {name}')
        if name=='tiny_mlp_correct_samples' and 'batch_id' in columns:
            return f'batch_id IN (SELECT batch_id FROM tiny_mlp_correct_batches WHERE agent_id IN ({marks}))',ids,'correct_batch_dependency'
        if name in ('provenance_events','provenance_history_links','feature_observation_events'):
            # Historical replay only loads provenance for target_history_id,
            # never for every high-rate context/radar sensor.
            selected = self.target_entities if name.startswith('provenance_') else self.entities
            slots = ','.join('?' for _ in selected)
            return f'entity_id IN ({slots}) AND event_time>=? AND event_time<=?',(*selected,self.start,self.end),'entity_time'
        if name in ('home_checkpoints','adaptive_presence_checkpoints'):
            # Keep all as-of checkpoints that recent/optional sparse replay can
            # consume, plus its one older seed. A single start checkpoint would
            # silently change later logical chunks and older sparse replay.
            lower = self.state.get('boundary', {}).get('context_checkpoint_floor')
            if lower is None:
                lower = self.context_checkpoint_floor()
            upper=self.state.get('boundary',{}).get('tables',{}).get(name,{}).get('upper')
            seed_boundary=' AND rowid<=?' if upper is not None else ''
            values=(lower,self.end,lower)+((upper,) if upper is not None else ())
            return '(ts>=? AND ts<=?) OR ts=(SELECT MAX(ts) FROM '+quote(name)+' WHERE ts<?'+seed_boundary+')',values,'causal_checkpoint_window_and_seed'
        return None

    def read_initial_metadata(self, connection):
        initial={}
        buffered_bytes=0
        started=time.perf_counter()
        tables={item['name']:item for item in self.state['source_schema'] if item['type']=='table'}
        for name in ('agents','app_meta','entity_history_revision','rl_models','tiny_mlp_shadow_models'):
            if name not in tables:
                continue
            plan=self.table_plan(tables[name])
            if not plan:
                self.state['tables'][name]=dict(source_rows_scanned=0,rows_copied=0,bytes_copied=0,copy_strategy='schema_only_rebuild')
                continue
            predicate,params,strategy=plan
            rows=[]
            with closing(connection.execute('SELECT * FROM '+quote(name)+(' WHERE '+predicate if predicate else ''),params)) as cursor:
                while True:
                    batch=cursor.fetchmany(128)
                    if not batch: break
                    if self.cancelled():
                        raise InterruptedError('Initial metadata snapshot cancelled')
                    buffered_bytes+=sum(sum(len(v.encode('utf-8')) if isinstance(v,str) else len(v) if isinstance(v,bytes) else 16 for v in row) for row in batch)
                    if buffered_bytes>self.memory:
                        raise RecoveryUnavailable('Initial controller/context snapshot exceeds memory budget')
                    if time.perf_counter()-started>1.:
                        raise RecoveryUnavailable('Initial controller/context snapshot exceeded bounded admission time')
                    rows.extend(batch)
            initial[name]=(rows,strategy)
        model=connection.execute('SELECT model_json FROM rl_models WHERE agent_id=?',(self.agent_id,)).fetchone() if self.agent_id else None
        self.state['model_fingerprint']=hashlib.sha256(model[0].encode()).hexdigest() if model else None
        if model and not self.rebuild and 'historical_experiences' in self.state['boundary']['tables']:
            base = active_experience_generation(connection, self.agent_id)
            watermark = int(json.loads(model[0]).get('_history_watermark') or 0)
            if watermark > 0:
                upper = self.state['boundary']['tables']['historical_experiences']['upper']
                self.state['resume_experience_ranges'] = resume_experience_ranges(connection, base, watermark, upper)
        neural=connection.execute('SELECT * FROM tiny_mlp_shadow_models WHERE agent_id=?',(self.agent_id,)).fetchone() if self.agent_id and 'tiny_mlp_shadow_models' in tables else None
        self.state['neural_fingerprint']=hashlib.sha256(json.dumps(tuple(neural),default=str).encode()).hexdigest() if neural else None
        # These rows were buffered atomically, never copied across transactions.
        # Publication checks the selected model hashes; another agent's model
        # update must not invalidate this job's historical input.
        for name in ('rl_models','tiny_mlp_shadow_models'):
            self.state['boundary']['tables'].pop(name,None)
        if self.rebuild:
            self.state['boundary']['tables'].pop('historical_experiences',None)
        return initial

    def discard_checkpoint(self):
        # Only the selected job's disposable copy and its SQLite sidecars.
        for suffix in ('', '-journal', '-wal', '-shm'):
            Path(str(self.working)+suffix).unlink(missing_ok=True)

    @contextmanager
    def source_writer(self, guard, store):
        if store is None:
            # Standalone archive preparation is also used by isolated recovery fixtures.
            with closing(sqlite3.connect(self.source, timeout=2.0)) as connection:
                connection.execute('PRAGMA synchronous=NORMAL')
                page_size = connection.execute('PRAGMA page_size').fetchone()[0]
                connection.execute(f'PRAGMA max_page_count={max(1, guard.db_limit // page_size)}')
                connection.row_factory = sqlite3.Row
                yield connection
            return
        if Path(store.path).resolve() != self.source:
            raise RecoveryUnavailable('Parent Store does not own the training source path')
        if not store.lock.acquire(timeout=.25):
            raise sqlite3.OperationalError('database is locked')
        try:
            with store.background_sqlite(retryable=False, timeout_ms=2000), store.conn() as connection:
                yield connection
        finally:
            store.lock.release()

    def run(self, http_gaps, *, bootstrap_only=False, require_bootstrap=False, source_store=None,
            prefer_shared_history=False, volatile=False):
        require_bootstrap = require_bootstrap or os.environ.get("ADAPTIVE_AI_TRAINING_SOURCE_READ_ONLY") == "1"
        if volatile:
            from training_scratch import TMPFS_RESERVE, generation_limit, verify_directory

            verify_directory(self.destination.parent)
        else:
            self.destination.parent.mkdir(parents=True,exist_ok=True)
        if self.destination.exists():
            raise RecoveryUnavailable('Training generation already exists')
        if self.working.is_symlink():
            raise RecoveryUnavailable('Training preparation checkpoint is a symbolic link')
        if self.working.exists():
            try:
                with closing(sqlite3.connect(self.working)) as old:
                    record=old.execute('SELECT payload FROM __training_copy_state WHERE id=1').fetchone()
                    reusable=bool(record and json.loads(record[0]).get('identity')==self.identity and json.loads(record[0]).get('bootstrap_complete'))
            except sqlite3.Error as exc:
                # A busy reader does not prove that committed scratch is invalid.
                if is_sqlite_busy(exc):
                    raise
                reusable=False
            except ValueError:
                reusable=False
            if not reusable:
                if require_bootstrap:
                    raise TrainingBootstrapRequired('Parent training checkpoint is incomplete')
                self.discard_checkpoint()
        if require_bootstrap and not self.working.exists():
            raise TrainingBootstrapRequired('Parent training checkpoint is missing')
        from training_snapshot import install, capture, validate
        from storage_files import worker_storage_budget
        guard = worker_storage_budget()
        if volatile:
            self.reserve = TMPFS_RESERVE
            existing = self.working.stat().st_size if self.working.is_file() else 0
            self.disk = generation_limit(self.working.parent, existing_bytes=existing,
                                         maximum_bytes=guard.db_limit)
        else:
            self.reserve = guard.reserve
            self.disk = generation_capacity(self.source, self.working, guard)
        if self.disk < 16*MIB or self.disk < scratch_bytes(self.working):
            raise generation_pressure('generation_capacity', self.working, self.disk, self.reserve)
        self.checkpoint()
        self.failure_stage='validate_retained_prefix' if self.working.exists() else 'source_fence'
        if self.working.exists():
            with closing(sqlite3.connect(self.working)) as old:
                saved=json.loads(old.execute('SELECT payload FROM __training_copy_state WHERE id=1').fetchone()[0])
                saved['source_schema']=json.loads(old.execute('SELECT payload FROM __training_source_schema WHERE id=1').fetchone()[0])
            with closing(sqlite3.connect(self.source.as_uri()+'?mode=ro',uri=True,timeout=.2)) as fence:
                validate(fence,saved['boundary'])
            self.state['boundary']=saved['boundary']
            self.state['source_schema']=saved['source_schema']
            if bootstrap_only:
                return {'reused': True, 'boundary_owner': 'parent'}
        else:
            # Registering the bounded fence IS a source metadata write. It uses
            # ordinary source admission/page limits; read-only resume does not.
            from storage_files import worker_storage_budget
            guard=worker_storage_budget()
            if guard.check(refresh=True)!='normal':
                raise guard.pressure()
            with closing(sqlite3.connect(self.source.as_uri()+'?mode=ro',uri=True,timeout=.2)) as metadata:
                metadata.row_factory=sqlite3.Row
                with self.source_writer(guard, source_store) as fence:
                    wal_mode=fence.execute('PRAGMA journal_mode').fetchone()[0]=='wal'
                    # Acquire the writer slot before any reads/ledger writes, avoiding
                    # a deferred read->write upgrade (SQLITE_BUSY_SNAPSHOT).
                    # Install and capture must use one transaction, not two acquisitions.
                    fence.execute('BEGIN IMMEDIATE')
                    snapshot_started=time.perf_counter()
                    try:
                        install(fence)
                        self.src=fence
                        if self.agent_id:
                            target=fence.execute('SELECT target_entity FROM agents WHERE id=?',(self.agent_id,)).fetchone()
                            if target is None:
                                raise RecoveryUnavailable('Selected agent is missing')
                            self.target_entities=[target[0]]
                        self.state['boundary']=capture(fence,self.end,self.entities,
                            entity_scopes={'provenance_events':self.target_entities,
                                           'provenance_history_links':self.target_entities},
                            start_ts=self.start, owner=self.agent_id)
                        self.state['boundary']['context_checkpoint_floor'] = self.context_checkpoint_floor()
                        self.state['source_schema']=[dict(row) for row in fence.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT GLOB '__training_*'").fetchall()]
                        self.agent_ids=[row[0] for row in fence.execute('SELECT id FROM agents WHERE target_entity=(SELECT target_entity FROM agents WHERE id=?)',(self.agent_id,))] if self.agent_id else []
                        if wal_mode:
                            # Establish the committed reader snapshot while the writer
                            # slot still excludes concurrent mutations. Only internal
                            # fence metadata differs between the two views.
                            metadata.execute('BEGIN')
                            with closing(metadata.execute('SELECT 1 FROM sqlite_master LIMIT 1')) as cursor:
                                cursor.fetchone()
                        else:
                            self.initial_metadata=self.read_initial_metadata(fence)
                        fence.commit()
                        self.snapshot_max_seconds=max(self.snapshot_max_seconds,time.perf_counter()-snapshot_started)
                    except Exception:
                        fence.rollback()
                        raise
                if wal_mode:
                    self.failure_stage='initial_metadata_snapshot'
                    # Resolve table plans against the same pinned reader as the rows.
                    self.src = metadata
                    self.initial_metadata=self.read_initial_metadata(metadata)
        self.failure_stage='open_generation'
        self.source_signature=signature(self.source)
        with closing(sqlite3.connect(self.source.as_uri()+'?mode=ro',uri=True,timeout=5)) as self.src, \
                closing(sqlite3.connect(self.working,timeout=5)) as self.dst:
            self.src.row_factory = sqlite3.Row
            self.src.execute('PRAGMA query_only=ON')
            if volatile:
                self.src.execute('PRAGMA temp_store=MEMORY')
                self.dst.execute('PRAGMA temp_store=MEMORY')
            # Payload budget and SQLite page cache are different resources.
            # Split the already RAM-admitted worker cache across these two connections.
            self.src.execute(f'PRAGMA cache_size=-{self.cache_mb*512}')
            self.dst.execute(f'PRAGMA cache_size=-{self.cache_mb*512}')
            # Only the private, disposable copy uses WAL/NORMAL. This removes
            # the two filesystem syncs per tiny rollback-journal transaction.
            # A lost power-cycle tail is reconstructed from the atomic cursor.
            self.dst.execute('PRAGMA journal_mode=WAL').fetchone()
            self.dst.execute('PRAGMA synchronous=NORMAL')
            self.dst.execute('PRAGMA wal_autocheckpoint=1024')
            self.dst.execute('PRAGMA journal_size_limit=4194304')
            page_size = self.dst.execute('PRAGMA page_size').fetchone()[0]
            self.dst.execute(f'PRAGMA max_page_count={self.disk//page_size}')
            def interrupt(throttle=True):
                from storage_files import worker_storage_budget
                from storage_budget import StoragePressure
                try:
                    before=sleep_total()
                    if throttle and not self.bootstrap:
                        TRAINING_BUDGET.checkpoint('training_history_sql_vm')
                    self.throttle+=max(0.,sleep_total()-before)
                    guard=worker_storage_budget()
                    operation = 'generation_write' if throttle and self.operation is not None else 'source_read'
                    if guard.check_operation(operation,refresh=False)!='normal':
                        self.pressure=guard.pressure()
                        return 1
                except StoragePressure as exc:
                    self.pressure=exc
                    return 1
                if self.cancelled() or (self.in_recovery and self.active_recovery_cpu()>self.seconds):
                    return 1
                # VM counters are accepted only in named finalization operations,
                # never as a substitute for advancing an ordinary copy cursor.
                if throttle:
                    try:
                        self.operation_step()
                    except StoragePressure as exc:
                        self.pressure=exc
                        return 1
                return 0
            self.src.set_progress_handler(lambda: interrupt(False),10000)
            self.dst.set_progress_handler(interrupt,10000)
            self.schema = self.state['source_schema'] if 'source_schema' in self.state else []
            tables = {x['name']:x for x in self.schema if x['type']=='table' and not x['name'].startswith(('sqlite_','__training_'))}
            self.agent_ids = []
            if self.agent_id:
                self.agent_ids = [r[0] for r in self.src.execute('SELECT id FROM agents WHERE target_entity=(SELECT target_entity FROM agents WHERE id=?)',(self.agent_id,))]
            try:
                previous = self.dst.execute('SELECT payload FROM __training_copy_state WHERE id=1').fetchone()
            except sqlite3.OperationalError as exc:
                if is_sqlite_busy(exc) or 'no such table' not in str(exc).lower():
                    raise
                previous = None
            if previous:
                self.state = json.loads(previous[0])
                self.state['source_schema']=json.loads(self.dst.execute('SELECT payload FROM __training_source_schema WHERE id=1').fetchone()[0])
                self.schema=self.state['source_schema']
                tables={x['name']:x for x in self.schema if x['type']=='table' and not x['name'].startswith(('sqlite_','__training_'))}
                if self.state['identity']!=self.identity:
                    raise RecoveryUnavailable('Preparation checkpoint source mismatch')
                self.record_durable_copy_progress()
                self.resumed = not self.state.pop("parent_bootstrap_pending", False)
                self.snapshot_max_seconds = float(self.state.get("snapshot_max_seconds", 0))
                if self.dst.execute("SELECT 1 FROM sqlite_master WHERE name='recovery_manifest'").fetchone():
                    ready=json.loads(self.dst.execute('SELECT payload FROM recovery_manifest').fetchone()[0])
                    self.begin_operation('Validate retained generation (quick_check)')
                    valid_ready = ready.get('status')=='READY' and self.sql(self.dst,'execute','PRAGMA quick_check').fetchone()[0]=='ok'
                    self.end_operation()
                    if valid_ready:
                        ready['resumed']=True
                        ready['generation_limit_bytes']=self.disk
                        self.finish_scratch()
                        ready['preparation_resume_wall_seconds'] = time.monotonic() - self.started
                        self.dst.close()
                        os.replace(self.working,self.destination)
                        return ready
            else:
                for item in tables.values():
                    self.dst.execute(item['sql'])
                self.dst.execute('CREATE TABLE __training_copy_state(id INTEGER PRIMARY KEY,payload TEXT NOT NULL)')
                # Immutable catalog is stored ONCE, not serialized/journalled with
                # every 128-row progress checkpoint on a multi-month archive.
                self.dst.execute('CREATE TABLE __training_source_schema(id INTEGER PRIMARY KEY,payload TEXT NOT NULL)')
                self.dst.execute('INSERT INTO __training_source_schema VALUES(1,?)',(json.dumps(self.state['source_schema']),))
                self.save()
            install_active_experience_view(self.dst)
            from training_snapshot import validate
            # A bounded initial transaction captures mutable controller/context
            # metadata together. Large immutable prefixes use persisted fences.
            if not self.state.get('bootstrap_complete'):
                self.checkpoint()
                initial=self.initial_metadata
                if initial is None:
                    raise RecoveryUnavailable('Incomplete initial snapshot cannot be resumed; previous model retained')
                # All throttling, local disk writes and progress callbacks happen
                # AFTER the source reader is released, including configuration.
                for name,(rows,strategy) in initial.items():
                    metric=self.state['tables'].setdefault(name,dict(source_rows_scanned=0,rows_copied=0,bytes_copied=0,copy_strategy=strategy))
                    for offset in range(0,len(rows),128):
                        self.checkpoint()
                        batch=rows[offset:offset+128]
                        columns=batch[0].keys()
                        self.sql(self.dst,'executemany','INSERT OR IGNORE INTO '+quote(name)+' ('+','.join(map(quote,columns))+') VALUES('+','.join('?' for _ in columns)+')',[tuple(row) for row in batch])
                        metric['source_rows_scanned']+=len(batch)
                        metric['rows_copied']+=len(batch)
                        metric['bytes_copied']+=sum(sum(len(v.encode('utf-8')) if isinstance(v,str) else len(v) if isinstance(v,bytes) else 16 for v in row) for row in batch)
                    self.state['queries'][name]=dict(done=True)
                    self.save()
                    self.emit(name,strategy,True)
                self.state['bootstrap_complete']=True
                self.state['snapshot_max_seconds'] = self.snapshot_max_seconds
                if bootstrap_only:
                    self.state['parent_bootstrap_pending'] = True
                self.save()
                self.initial_metadata=None
                initial.clear()
                rows=batch=None
            if bootstrap_only:
                return {'reused': False, 'boundary_owner': 'parent'}
            if self.agent_id:
                self.agent_ids=[r[0] for r in self.dst.execute('SELECT id FROM agents WHERE target_entity=(SELECT target_entity FROM agents WHERE id=?)',(self.agent_id,))]
                target=self.dst.execute('SELECT target_entity FROM agents WHERE id=?',(self.agent_id,)).fetchone()
                if target is None:
                    raise RecoveryUnavailable('Selected agent is missing from frozen configuration')
                self.target_entities=[target[0]]
                if require_bootstrap and self.rebuild and target[0] in self.entities:
                    self.check_target_archive(target[0])
            known_gaps = [
                dict(entity_id=gap['entity_id'], start_ts=float(gap.get('start_ts', gap.get('start'))),
                     end_ts=float(gap.get('end_ts', gap.get('end'))), source='ha_recorder',
                     failure_reason=('HISTORY_GAP_HTTP500' if not gap.get('failure_reason')
                                     or 'HTTP500' in gap.get('failure_reason', '') else 'HISTORY_UNKNOWN'),
                     recovery_attempts=0)
                for gap in http_gaps if gap.get('entity_id') in self.entities
            ]
            if require_bootstrap and known_gaps and not safe_segments({'gaps': known_gaps}, self.start, self.end):
                raise RecoveryUnavailable('History quality insufficient: no trustworthy replay interval')
            targets = set(self.target_entities) & set(self.entities)
            ordered_entities = sorted(self.entities, key=lambda entity: (entity not in targets, entity))
            prior_payload_copy = any(self.state['tables'].get(name, {}).get('rows_copied')
                                     for name in REPLAY_PAYLOAD_TABLES)
            can_share_history = bool(
                prefer_shared_history and targets and not prior_payload_copy
                and self.state['boundary'].get('history_window')
                and 'context_checkpoint_floor' in self.state['boundary']
            )
            shared_history = can_share_history and not self.state.get('shared_validation_corruption')
            if shared_history:
                try:
                    self.validate_shared_payload(tables, ordered_entities, targets)
                except sqlite3.DatabaseError as exc:
                    if not is_sqlite_corruption(exc):
                        raise
                    shared_history = False
                    self.state['shared_validation_corruption'] = self.failure_stage
                    self.save()
            diagnosis = None
            damaged_stage = self.state.get('shared_validation_corruption', '')
            if (can_share_history and damaged_stage.startswith(('copy:verify:history:', 'copy:verify:seed:'))
                    and not self.state.get('history_diagnosis_rejected')):
                try:
                    candidate = self.diagnose_history_damage(ordered_entities)
                    if candidate['gaps'] or known_gaps:
                        self.validate_shared_metadata(tables, {entity: item['seed']
                                                              for entity, item in candidate['entities'].items()})
                        diagnosis = candidate
                        shared_history = True
                except sqlite3.DatabaseError as exc:
                    if not is_sqlite_corruption(exc) and 'no such index' not in str(exc).lower():
                        raise
                if diagnosis is None:
                    self.state['history_diagnosis_rejected'] = True
                    self.save()
            if prefer_shared_history and not shared_history:
                raise RecoveryUnavailable(
                    'No trustworthy shared history projection; archive copy disabled, previous model retained'
                )
            # Normal metadata copying has no corruption time budget; all work still
            # uses cooperative CPU throttling, bounded batches, disk quota and cancel.
            shared_segments = shared_history and (bool(known_gaps) or diagnosis is not None)
            resume_ranges = self.state.get('resume_experience_ranges') if shared_history and not shared_segments else None
            if self.state['tables'].get('historical_experiences', {}).get('rows_copied'):
                resume_ranges = None
            for name,item in tables.items():
                if name in ('entity_history','agents','app_meta','entity_history_revision','rl_models','tiny_mlp_shadow_models'):
                    continue
                if shared_history and name in CONTEXT_CHECKPOINTS:
                    continue
                plan = self.table_plan(item)
                if plan is None:
                    self.state['tables'].setdefault(name,dict(source_rows_scanned=0,rows_copied=0,bytes_copied=0,copy_strategy='schema_only_not_a_training_dependency'))
                    continue
                predicate,params,strategy = plan
                if strategy=='entity_time':
                    # Copy these after the authoritative history, including at
                    # most one pre-window causal seed's target provenance.
                    continue
                else:
                    if name == 'historical_experiences' and resume_ranges is not None:
                        self.state['tables'][name] = dict(source_rows_scanned=0, rows_copied=0, bytes_copied=0,
                                                          copy_strategy='shared_resume_prefix')
                    else:
                        self.copy(name,predicate,params,strategy=strategy)
                    if name == 'historical_experiences' and self.agent_id:
                        model = self.dst.execute("SELECT model_json FROM rl_models WHERE agent_id=?", (self.agent_id,)).fetchone()
                        watermark = int(json.loads(model[0]).get('_history_watermark') or 0) if model else 0
                        self.dst.execute(
                            "INSERT INTO sqlite_sequence(name,seq) SELECT 'historical_experiences',? "
                            "WHERE NOT EXISTS (SELECT 1 FROM sqlite_sequence WHERE name='historical_experiences')", (watermark,),
                        )
                        self.dst.execute(
                            "UPDATE sqlite_sequence SET seq=MAX(seq,?) WHERE name='historical_experiences'", (watermark,),
                        )
            def guard_row(table):
                metric=self.state['tables'][table]
                metric['version_guard_rows_scanned']=metric.get('version_guard_rows_scanned',0)+1
                if metric['version_guard_rows_scanned']%128==0:
                    self.checkpoint()
                    self.emit(table,'correct_version_guard')
            # Guard reads are separately visible; they are not copy output rows.
            for metric in self.state['tables'].values():
                metric['version_guard_rows_scanned']=0
            report = dict(contract=CONTRACT,status='BUILDING',source=str(self.source),agent_id=self.agent_id,
                gaps=[],skipped_records=None,archive_status='HISTORY_OK',source_signature=self.source_signature,
                correct_agent_ids=self.agent_ids or None,correct_fingerprint=correct_fingerprint(self.dst,self.agent_ids or None,guard_row),
                row_counter_semantics='source_rows_scanned counts accepted rows; payload_rows_fetched includes bounded read-ahead; version guards separate; catalog/key probes excluded',
                sqlite_wait_estimated=True)
            report['model_fingerprint'] = self.state['model_fingerprint']
            if self.agent_id:
                report['neural_fingerprint'] = self.state.get('neural_fingerprint')
            if diagnosis is not None:
                self.attempts = diagnosis['attempts']
                report.update(archive_status='ARCHIVE_CORRUPTED', recovery_strategy='shared_covering_keys',
                              gaps=list(diagnosis['gaps']))
            if not shared_history:
                failed = []
                for entity in ordered_entities:
                    query_key = 'history:' + entity
                    try:
                        self.copy('entity_history', query_key=query_key, history=True, key='ts,id',
                                  strategy='entity_time_keyset', fence_entity=entity, history_range=(self.start, self.end))
                    except sqlite3.DatabaseError as exc:
                        if not is_sqlite_corruption(exc):
                            raise
                        failed.append(entity)
                        report.update(archive_status='ARCHIVE_CORRUPTED',sqlite_errorcode=getattr(exc,'sqlite_errorcode',None),
                                      sqlite_errorname=getattr(exc,'sqlite_errorname',None),recovery_strategy='selected_covering_keys')
                    else:
                        # Only a successfully read, empty target interval is conclusive.
                        # Corrupt paths still go through recovery, and Resume may have
                        # existing experience. A causal seed alone cannot complete a dwell.
                        if (require_bootstrap and self.rebuild and self.agent_id and entity in targets
                                and self.state['queries'][query_key]['last'] is None):
                            raise RecoveryUnavailable(
                                f'History quality insufficient: no target receipts for {entity} in the replay interval'
                            )
                self.save()
                if failed:
                    self.recover(failed,report)
                # A single older row is a causal seed, never a replay sample.
                # An unreadable old seed is not evidence of any state; wait for
                # the first actual observation in the seven-day window instead.
                for entity in self.entities:
                    try:
                        self.copy('entity_history', query_key='seed:'+entity, history=True, key='ts,id',
                                  strategy='entity_time_keyset', fence_entity=entity,
                                  history_range=(self.start, self.end), causal_seed=True)
                    except sqlite3.DatabaseError as exc:
                        if not is_sqlite_corruption(exc):
                            raise
                        self.state.setdefault('unreadable_causal_seeds',[])
                        if entity not in self.state['unreadable_causal_seeds']:
                            self.state['unreadable_causal_seeds'].append(entity)
                self.save()
                for name in ('provenance_events','provenance_history_links','feature_observation_events'):
                    if name not in tables:
                        continue
                    selected=self.target_entities if name.startswith('provenance_') else self.entities
                    for entity in selected:
                        self.copy_event_window(name,entity,self.start,self.end)
                        if name.startswith('provenance_'):
                            seed=self.dst.execute('SELECT ts FROM entity_history WHERE entity_id=? AND ts<? LIMIT 1',(entity,self.start)).fetchone()
                            if seed:
                                self.copy_event_window(name,entity,float(seed[0]),float(seed[0]),suffix=':seed')
                    self.save()
            report['gaps'].extend(self.state.get('metadata_gaps',[]))
            report['unreadable_causal_seeds']=self.state.get('unreadable_causal_seeds',[])
            report['metadata_recoveries']=self.state.get('metadata_recoveries',[])
            report['training_window']=dict(start_ts=self.start,end_ts=self.end,max_days=7,
                target_provenance_entities=self.target_entities,causal_seed_only_before_start=True)
            if report['metadata_recoveries']:
                report['archive_status']='ARCHIVE_CORRUPTED'
            validate(self.src,self.state['boundary'])
            report['gaps'].extend(known_gaps)
            index_seconds = 0.
            skipped_retention_indexes = []
            for item in self.schema:
                if item['type']=='index':
                    # The private worker never runs the runtime retention service.
                    # Leave replay indexes, uniqueness and the source schema intact.
                    if (item['name'].startswith('idx_storage_retention_')
                            and item['sql'].upper().startswith('CREATE INDEX ')):
                        skipped_retention_indexes.append(item['name'])
                        continue
                    self.begin_operation('Build index '+item['name'])
                    self.checkpoint()
                    index_started = time.monotonic()
                    self.sql(self.dst,'execute',item['sql'].replace('CREATE INDEX ','CREATE INDEX IF NOT EXISTS ',1).replace('CREATE UNIQUE INDEX ','CREATE UNIQUE INDEX IF NOT EXISTS ',1))
                    self.dst.commit()
                    index_seconds += time.monotonic() - index_started
                    self.end_operation()
            self.begin_operation('Count copied history')
            copied_records=self.sql(self.dst,'execute','SELECT COUNT(*) FROM entity_history').fetchone()[0]
            self.end_operation()
            report.update(recovered_records=copied_records,attempts=self.attempts,
                recovery_wall_seconds=time.monotonic()-self.started,recovery_active_cpu_seconds=self.recovery_cpu,
                preparation_cpu_seconds=time.process_time()-self.cpu_started,throttle_seconds=self.throttle,
                sqlite_wait_seconds=max(0.,self.sqlite_elapsed-self.sqlite_cpu-self.lock_wait),lock_wait_seconds=self.lock_wait,
                generation_limit_bytes=self.disk, recovery_disk_limit_bytes=self.recovery_disk,
                copy_tables=self.state['tables'],resumed=self.resumed,availability='PARTIAL' if report['gaps'] else 'HISTORY_OK')
            report['history_payload_mode'] = 'shared_verified' if shared_history else 'copied_generation'
            if diagnosis is not None:
                report['history_payload_mode'] = 'shared_salvaged_segments'
                report['shared_segment_entities'] = {
                    entity: item['seed'] for entity, item in diagnosis['entities'].items()
                    if item['has_rows'] or item['seed'] is not None
                }
            elif shared_segments:
                verified = self.state['queries']
                report['history_payload_mode'] = 'shared_recorder_segments'
                report['shared_segment_entities'] = {
                    entity: seed for entity in ordered_entities
                    if ((seed := verified['verify:seed:' + entity]['last']) is not None
                        or verified['verify:history:' + entity]['last'] is not None)
                }
            if resume_ranges is not None:
                report['shared_resume_experiences'] = resume_ranges
            report['shared_validation_tables'] = self.state.get('verified_tables', {})
            if self.state.get('shared_validation_corruption'):
                report['shared_validation_corruption'] = self.state['shared_validation_corruption']
            report['preparation_index_seconds'] = index_seconds
            report['skipped_retention_indexes'] = skipped_retention_indexes
            report['preparation_checkpoint_commit_seconds'] = self.commit_seconds
            report['copy_commits'] = self.copy_commits
            report['copy_commit_payload_bytes'] = self.commit_payload_bytes
            self.begin_operation('Finalize recovery projection and manifest')
            if report['gaps']:
                self.dst.execute('ALTER TABLE entity_history RENAME TO recovery_rows')
                self.dst.execute('CREATE VIEW entity_history AS SELECT * FROM recovery_rows')
                if 'feature_observation_events' in tables:
                    self.dst.execute('ALTER TABLE feature_observation_events RENAME TO recovery_observation_rows')
                    self.dst.execute('CREATE VIEW feature_observation_events AS SELECT * FROM recovery_observation_rows')
            else:
                self.dst.execute('CREATE VIEW recovery_rows AS SELECT * FROM entity_history')
            validate(self.src,self.state['boundary'])
            report['snapshot_lifecycle']=dict(max_explicit_transaction_seconds=self.snapshot_max_seconds,
                max_source_execute_seconds=self.source_sql_max_seconds,wal_peak_bytes=self.wal_peak_bytes,
                owned_source_connections=1,owned_generation_connections=1,
                source_readers_between_batches=0,reader_count_scope='owned preparation only; SQLite exposes no global reader count',
                consistency='durable rowid prefix fences; updates/deletes/reused ids invalidate; new appends deferred',
                boundary=self.state['boundary'])
            report['status']='READY'
            self.dst.execute('CREATE TABLE recovery_manifest(payload TEXT NOT NULL)')
            self.dst.execute('INSERT INTO recovery_manifest VALUES(?)',(json.dumps(report),))
            self.dst.commit()
            self.end_operation()
            self.begin_operation('Validate generation (quick_check)')
            if self.sql(self.dst,'execute','PRAGMA quick_check').fetchone()[0]!='ok':
                raise RecoveryUnavailable('Recovered generation failed quick_check')
            self.end_operation()
            self.finish_scratch()
            report['preparation_wall_seconds'] = time.monotonic() - self.started
            self.emit('entity_history','complete',True)
        os.replace(self.working,self.destination)
        return report

    def finish_scratch(self):
        """Publish a standalone, durable DB, never rename a live WAL pair."""
        self.begin_operation('Checkpoint isolated generation WAL')
        self.dst.execute('PRAGMA synchronous=FULL')
        busy, _, _ = self.dst.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        if busy:
            raise RecoveryUnavailable('Isolated generation checkpoint busy')
        mode = self.dst.execute('PRAGMA journal_mode=DELETE').fetchone()[0]
        if mode.lower()!='delete':
            raise RecoveryUnavailable('Isolated generation WAL not sealed')
        self.end_operation()

    def copy_event_window(self, table, entity, lo, hi, suffix='', *, verify=False):
        """Required provenance/observation metadata: read-only recovery, no fake origin."""
        key=table+':'+entity+suffix
        predicate='entity_id=? AND event_time>=? AND event_time<=?'
        params=(entity,lo,hi)
        if verify:
            self.copy(table, predicate, params, query_key=key, key='event_time,rowid',
                      fence_entity=entity, verify=True)
            return
        try:
            self.copy(table,predicate,params,query_key=key,key='event_time,rowid',strategy='entity_time_keyset',fence_entity=entity)
            return
        except sqlite3.DatabaseError as exc:
            if not is_sqlite_corruption(exc):
                raise
        self.in_recovery=True
        self.recovery_started=time.process_time()
        self.recovery_start_bytes=scratch_bytes(self.working)
        recovery=dict(table=table,entity_id=entity,start_ts=lo,end_ts=hi,strategy='covering_index')
        try:
            self.recover_event_keys(table,entity,lo,hi)
        except sqlite3.DatabaseError as exc:
            if not is_sqlite_corruption(exc):
                raise
            # An index can be damaged while every payload row is healthy.
            # One rowid-ordered physical pass, not repeated OFFSET scans.
            recovery['strategy']='physical_rowid'
            try:
                self.copy(table,predicate,params,query_key=key+':physical',key='rowid',
                          strategy='entity_time_keyset',physical=True,fence_entity=entity)
            except sqlite3.DatabaseError as physical_error:
                if not is_sqlite_corruption(physical_error):
                    raise
                raise RecoveryUnavailable(
                    f'Unmapped SQLite damage in {table}, entity={entity}, interval={lo}..{hi}; '
                    'cannot verify training provenance; previous model retained') from physical_error
        finally:
            self.recovery_cpu=self.active_recovery_cpu()
            self.recovery_started=None
            self.in_recovery=False
        self.state.setdefault('metadata_recoveries',[]).append(recovery)
        self.state['queries'][key]=dict(done=True,last=self.state['queries'].get(key,{}).get('last'))
        self.save()
        self.emit(table,'metadata_recovered',True)

    def recover_event_keys(self, table, entity, lo, hi):
        """Map damaged payload rows using independently readable time/rowid keys."""
        indexes=[]
        for row in self.src.execute('PRAGMA index_list('+quote(table)+')').fetchall():
            name=row[1]
            cols=[r[2] for r in self.src.execute('PRAGMA index_info('+quote(name)+')')]
            if cols[:2]==['entity_id','event_time']:
                indexes.append(name)
        if not indexes:
            raise sqlite3.DatabaseError('database disk image is malformed')
        upper=self.state['boundary']['tables'][table]['upper']
        def read_keys(keys,depth=0):
            self.checkpoint()
            self.attempts+=1
            if self.attempts>self.limit:
                raise RecoveryUnavailable('Metadata recovery attempt budget exhausted; previous model retained')
            marks=','.join('?' for _ in keys)
            try:
                with archive_entity_snapshot(self.src, self.state['boundary'], table, entity):
                    with closing(self.sql(self.src,'execute',f'SELECT rowid AS __copy_rowid,* FROM {quote(table)} NOT INDEXED WHERE rowid IN ({marks}) ORDER BY rowid',[k[0] for k in keys])) as cursor:
                        rows,size,_=self.read_page(cursor,len(keys))
                if len(rows)!=len(keys):
                    if len(keys)>1:
                        mid=len(keys)//2
                        read_keys(keys[:mid],depth+1);read_keys(keys[mid:],depth+1)
                        return
                    raise RecoveryUnavailable('Metadata witness row missing; previous model retained')
                expected=dict(keys)
                for row in rows:
                    if row['entity_id']!=entity or float(row['event_time'])!=expected[row['__copy_rowid']]:
                        raise RecoveryUnavailable('Metadata witness mismatch; previous model retained')
            except sqlite3.DatabaseError as exc:
                if not is_sqlite_corruption(exc):
                    raise
                if len(keys)>1 and depth<self.depth:
                    mid=len(keys)//2
                    read_keys(keys[:mid],depth+1);read_keys(keys[mid:],depth+1)
                    return
                for _,stamp in keys:
                    # Missing provenance MUST NOT turn our own commands into
                    # independent demonstrations. Exclude the affected time.
                    gap=dict(entity_id=entity,start_ts=stamp,end_ts=stamp,source=table,
                             failure_reason='HISTORY_GAP_SQLITE_CORRUPT',recovery_attempts=self.attempts)
                    gaps=self.state.setdefault('metadata_gaps',[])
                    if not any(x['source']==table and x['entity_id']==entity and x['start_ts']==stamp for x in gaps):
                        gaps.append(gap)
                return
            columns=[c for c in rows[0].keys() if c!='__copy_rowid']
            before=self.dst.total_changes
            self.sql(self.dst,'executemany',f'INSERT OR IGNORE INTO {quote(table)} ({",".join(map(quote,columns))}) VALUES ({",".join("?" for _ in columns)})',
                     [tuple(r[c] for c in columns) for r in rows])
            metric=self.state['tables'][table]
            metric['source_rows_scanned']+=len(rows)
            metric['rows_copied']+=self.dst.total_changes-before
            metric['bytes_copied']+=size
            metric['pending_batches']=metric.get('pending_batches',0)+1
            self.pending_bytes+=size
            self.pending_batches+=1
        last_error=None
        for index in indexes:
            last=None
            try:
                while True:
                    self.checkpoint()
                    after=' AND (event_time,rowid)>(?,?)' if last else ''
                    args=(entity,lo,hi,upper)+tuple(last or ())
                    with archive_entity_snapshot(self.src, self.state['boundary'], table, entity):
                        with closing(self.sql(self.src,'execute',f'SELECT rowid,event_time FROM {quote(table)} INDEXED BY {quote(index)} WHERE entity_id=? AND event_time>=? AND event_time<=? AND rowid<=?'+after+' ORDER BY event_time,rowid LIMIT 128',args)) as cursor:
                            batch=self.sql(cursor,'fetchall')
                    if not batch:
                        return
                    next_cursor=(float(batch[-1][1]),int(batch[-1][0]))
                    advancing_cursor(last,next_cursor,table=table,strategy='metadata_witness',rows=len(batch),job_id=self.destination.stem,query_key=entity)
                    read_keys([(int(r[0]),float(r[1])) for r in batch])
                    metric=self.state['tables'][table]
                    metric.update(query_key=table+':'+entity+':witness:'+index,
                                  previous_cursor=last,current_cursor=next_cursor,
                                  last_cursor_advance_at=time.time())
                    last=next_cursor
                    self.save(force=False)
                    self.emit(table,'metadata_witness')
            except sqlite3.DatabaseError as exc:
                if not is_sqlite_corruption(exc):
                    raise
                last_error=exc
        raise last_error

    def recover(self, failed, report):
        """Prefer selected entity keys from a healthy covering index, never all keys."""
        self.in_recovery = True
        self.recovery_start_bytes = scratch_bytes(self.working)
        self.recovery_started = time.process_time()
        cache_key=hashlib.sha256((str(self.source)+'|'+','.join(failed)).encode()).hexdigest()[:20]
        cache_path=self.destination.parent/('.quarantine-'+cache_key+'.json')
        try:
            cache=json.loads(cache_path.read_text(encoding='utf-8'))
        except (OSError,ValueError):
            cache={}
        known={int(k):v for k,v in cache.get('missing',{}).items()
               if self.start<=v['start_ts']<=self.end} if cache.get('signature')==self.source_signature else {}
        missing=dict(known)
        report['quarantine_cache_hit']=bool(known)
        self.dst.execute('CREATE TABLE IF NOT EXISTS recovery_witness(id INTEGER PRIMARY KEY,entity_id TEXT,ts REAL)')
        self.dst.commit()
        mapping = False
        for index in ('idx_entity_history_entity_ts','sqlite_autoindex_entity_history_1'):
            self.checkpoint()
            self.dst.execute('DELETE FROM recovery_witness')
            try:
                for entity in failed:
                    last=None
                    while True:
                        self.checkpoint()
                        predicate=' AND (ts,id)>(?,?)' if last else ''
                        params=(entity,self.start,self.end,self.state['boundary']['tables']['entity_history']['upper'])+tuple((last[0],last[1]) if last else ())
                        with closing(self.sql(self.src,'execute',f'SELECT id,entity_id,ts FROM entity_history INDEXED BY {quote(index)} WHERE entity_id=? AND ts>=? AND ts<=? AND rowid<=?'+predicate+' ORDER BY ts,id LIMIT 128',params)) as cursor:
                            batch=self.sql(cursor,'fetchall')
                        if not batch:
                            break
                        advancing_cursor(last, (batch[-1]['ts'],batch[-1]['id']), table='entity_history', strategy='recovery_witness', rows=len(batch), job_id=self.destination.stem, query_key=entity)
                        self.dst.executemany('INSERT OR IGNORE INTO recovery_witness VALUES(?,?,?)',[tuple(r) for r in batch])
                        self.dst.commit()
                        last=(batch[-1]['ts'],batch[-1]['id'])
                mapping=True
                break
            except sqlite3.DatabaseError as exc:
                if not is_sqlite_corruption(exc) and 'no such index' not in str(exc):
                    raise
        self.dst.commit()
        def read_keys(keys, depth=0):
            fresh=[]
            for key in keys:
                if key in known:
                    report['gaps'].append(known[key])
                else:
                    fresh.append(key)
            keys=fresh
            if not keys:
                return
            self.checkpoint()
            self.attempts += 1
            if self.attempts>self.limit:
                raise RecoveryUnavailable('History recovery attempt budget exhausted; previous model retained')
            try:
                marks=','.join('?' for _ in keys)
                with closing(self.sql(self.src,'execute',f'SELECT * FROM entity_history NOT INDEXED WHERE id IN ({marks}) ORDER BY id',keys)) as cursor:
                    rows=self.sql(cursor,'fetchall')
                if rows:
                    size=self.validate_history(rows)
                    columns=rows[0].keys()
                    before=self.dst.total_changes
                    self.dst.executemany('INSERT OR IGNORE INTO entity_history VALUES('+','.join('?' for _ in columns)+')',[tuple(r) for r in rows])
                    metric=self.state['tables']['entity_history']
                    metric['source_rows_scanned']+=len(rows)
                    metric['rows_copied']+=self.dst.total_changes-before
                    metric['bytes_copied']+=size
                self.dst.commit()
            except sqlite3.DatabaseError as exc:
                if not is_sqlite_corruption(exc):
                    raise
                if len(keys)==1 or depth>=self.depth:
                    for key in keys:
                        row=self.dst.execute('SELECT entity_id,ts FROM recovery_witness WHERE id=?',(key,)).fetchone()
                        if row:
                            gap=dict(entity_id=row[0],start_ts=row[1],end_ts=row[1],source='local_archive',failure_reason='HISTORY_GAP_SQLITE_CORRUPT',recovery_attempts=self.attempts)
                            report['gaps'].append(gap)
                            missing[key]=gap
                    return
                mid=len(keys)//2
                read_keys(keys[:mid],depth+1);read_keys(keys[mid:],depth+1)
        if mapping:
            with closing(self.dst.execute('SELECT w.id FROM recovery_witness w WHERE NOT EXISTS(SELECT 1 FROM entity_history h WHERE h.id=w.id) ORDER BY w.id')) as cursor:
                while True:
                    batch=cursor.fetchmany(128)
                    if not batch:
                        break
                    read_keys([r[0] for r in batch])
                    self.emit('entity_history','selected_covering_keys')
        else:
            # With every entity index unreadable there is no trustworthy id map.
            # Retain 0.15.6's bounded PK-range fallback, filtering in SQLite, never
            # decoding/copying another device's history into Python or the generation.
            maximum=self.state['boundary']['tables']['entity_history']['upper']
            marks=','.join('?' for _ in failed)
            def physical(lo,hi,depth=0):
                self.checkpoint();self.attempts+=1
                if self.attempts>self.limit:
                    raise RecoveryUnavailable('History recovery attempt budget exhausted; previous model retained')
                try:
                    with closing(self.sql(self.src,'execute',f'SELECT * FROM entity_history NOT INDEXED WHERE id BETWEEN ? AND ? AND entity_id IN ({marks}) AND ts>=? AND ts<=? ORDER BY id',(lo,hi,*failed,self.start,self.end))) as cursor:
                        rows=self.sql(cursor,'fetchall')
                    if rows:
                        size=self.validate_history(rows)
                        before=self.dst.total_changes
                        self.dst.executemany('INSERT OR IGNORE INTO entity_history VALUES('+','.join('?' for _ in rows[0].keys())+')',[tuple(r) for r in rows])
                        metric=self.state['tables']['entity_history']
                        metric['source_rows_scanned']+=len(rows)
                        metric['rows_copied']+=self.dst.total_changes-before
                        metric['bytes_copied']+=size
                    self.dst.commit()
                except sqlite3.DatabaseError as exc:
                    if not is_sqlite_corruption(exc):
                        raise
                    if lo==hi or depth>=self.depth:
                        report['gaps'].append(dict(entity_id='*',start_ts=self.start,end_ts=self.end,source='local_archive',failure_reason='HISTORY_UNKNOWN',recovery_attempts=self.attempts))
                        return
                    mid=(lo+hi)//2;physical(lo,mid,depth+1);physical(mid+1,hi,depth+1)
            for lo in range(1,maximum+1,128):
                physical(lo,min(maximum,lo+127))
            report['recovery_strategy']='bounded_pk_ranges_sql_filtered_no_readable_entity_index'
        if signature(self.source)==self.source_signature:
            temp=cache_path.with_suffix('.'+self.destination.name+'.tmp')
            temp.write_text(json.dumps(dict(signature=self.source_signature,missing=missing)),encoding='utf-8')
            os.replace(temp,cache_path)
        self.checkpoint()
        self.recovery_cpu=self.active_recovery_cpu()
        self.recovery_started=None
        self.in_recovery=False


def prepare_generation(source,destination,entities,start,end,*,options=None,cancelled=lambda:False,
                       progress=lambda **kw:None,http_gaps=(),agent_id=None,rebuild=False,
                       restart_stale_history=False, bootstrap_only=False, require_bootstrap=False,
                       source_store=None, prefer_shared_history=False, volatile=False):
    # A retry closes its connections before waiting or opening another snapshot.
    entities=tuple(entities)
    deadline=None
    retries=0
    busy_wait_seconds=0.
    restarted_history = False
    while True:
        preparation = Preparation(source,destination,entities,start,end,options,cancelled,progress,agent_id,rebuild)
        try:
            report=preparation.run(http_gaps, bootstrap_only=bootstrap_only,
                                   require_bootstrap=require_bootstrap, source_store=source_store,
                                   prefer_shared_history=prefer_shared_history, volatile=volatile)
            report['sqlite_busy_retries']=retries
            report['sqlite_busy_wait_seconds']=round(busy_wait_seconds,3)
            if restarted_history:
                report['stale_history_checkpoint_restarted'] = True
            return report
        except TrainingInputChanged as exc:
            if (require_bootstrap and exc.table == HISTORY_EVENTS
                    and preparation.failure_stage == 'validate_retained_prefix'):
                raise TrainingBootstrapRequired('Parent training history prefix changed before worker start') from exc
            if (not restart_stale_history or restarted_history or exc.table != HISTORY_EVENTS
                    or preparation.failure_stage != 'validate_retained_prefix'):
                raise
            if cancelled():
                raise InterruptedError('Training history restart cancelled') from exc
            # This retained copy was rejected before any page was used. Capture
            # a new boundary once. A mutation during the new attempt still fails.
            preparation.discard_checkpoint()
            restarted_history = True
            message = 'Stale history checkpoint retired; rebuilding the same interval from a fresh snapshot'
            progress(message=message, phase_detail='restart_stale_history', progress=None, work_done=0,
                     preparation=dict(stage=message, rows_copied=0))
            print('[training] ' + message, flush=True)
        except StoragePressure as exc:
            if getattr(exc, 'reason', None) == 'wal_budget':
                exc.durable_copy_progress = preparation.durable_copy_progress
            raise
        except sqlite3.OperationalError as exc:
            if getattr(exc, 'sqlite_errorcode', 0) & 255 == sqlite3.SQLITE_FULL:
                raise generation_pressure('sqlite_full', preparation.working,
                                          preparation.disk, preparation.reserve) from exc
            if not is_sqlite_busy(exc):
                raise
            retries+=1
            if deadline is None:
                deadline=time.monotonic()+90.
            if retries>=10 or time.monotonic()>=deadline:
                error=StoragePressure('SQLite busy retry budget exhausted during '+preparation.failure_stage+
                                      '; previous model and committed preparation retained')
                error.reason='sqlite_busy_exhausted'
                raise error from exc
            delay=min(4.,.25*2**min(retries-1,4),max(0.,deadline-time.monotonic()))
            details=dict(stage='Waiting for SQLite',operation=preparation.failure_stage,
                         sqlite_busy_retries=retries,sqlite_errorcode=getattr(exc,'sqlite_errorcode',None),
                         sqlite_errorname=getattr(exc,'sqlite_errorname',None),
                         retry_delay_seconds=delay,copy_strategy='sqlite_busy_wait',
                         generation_scratch_bytes=scratch_bytes(preparation.working))
            progress(message='Waiting for SQLite writer; training will retry',
                     phase_detail=preparation.failure_stage,progress=None,work_done=0,preparation=details)
            print('[training] SQLite busy: '+json.dumps(details),flush=True)
            began=time.monotonic()
            until=began+delay
            while time.monotonic()<until:
                if cancelled():
                    raise InterruptedError('SQLite preparation retry cancelled')
                time.sleep(min(.1,max(0.,until-time.monotonic())))
            busy_wait_seconds+=time.monotonic()-began
            if cancelled():
                raise InterruptedError('SQLite preparation retry cancelled')
