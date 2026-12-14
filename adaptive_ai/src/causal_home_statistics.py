"""Bounded causal trajectory statistics for training without a manual home backfill.

Only direct presence observations train paths. Raw energy, controlled lights and the
current live graph are never used as occupancy labels or past trajectory statistics.
Compressed internal snapshots bound memory; queries replay only the remaining prefix.
"""
import bisect
from contextlib import closing, nullcontext
import copy
import hashlib
import heapq
import json
import sqlite3
from archive_reads import archive_query, bounded_archive_batch, open_archive_reader
import sys
import zlib
from collections import OrderedDict

from context import archived_state
from home_state import RoomBeliefModel
from sqlite_background import is_sqlite_corruption
from training_budget import TRAINING_BUDGET
from training_snapshot import (
    context_checkpoint_before, shared_causal_history_page, shared_history_before, shared_history_group_snapshot,
)


class CausalHomeStatistics:
    CONTRACT = 'causal_home_statistics_v1'
    FIELDS = ('values', 'sources', 'hypotheses', 'pending', 'last_ts', 'revision')
    ROLES = {'pir', 'radar_occupancy', 'occupancy_binary', 'tracker'}
    PAGE_ROWS = 256

    def __init__(self, connection, context, start, end, *, max_bytes=8 * 1024 * 1024,
                 shared_archive=None, shared_reader=None, ram_index=None):
        self.conn, self.context = connection, context
        self.start, self.end = float(start), float(end)
        self.entities = sorted(eid for eid in context.relevant_entities()
                               if context.evidence_metadata(eid).get('role') in self.ROLES)
        # A global checkpoint is valid even when there are no scoped sensor events.
        self.checkpoint_archive = shared_archive
        self.shared_archive = self._eligible_archive(shared_archive, self.entities, self.end)
        self.shared_reader = shared_reader
        self.shared_pages = 0
        self.index_rows = 0
        self.ram_index = None
        if (ram_index is not None and self.shared_archive is not None
                and ram_index.archive_source == self.shared_archive
                and ram_index.covers(self.start, self.end)
                and set(self.entities).issubset(ram_index.shared_timelines)):
            self.ram_index = ram_index
        self.times, self.snapshots = [], []
        self.max_bytes = int(max_bytes)
        self.bytes = self.rows = 0
        self._cursors = OrderedDict()
        self._cursor_revision = None
        self._window = None
        self.window_bytes = self.window_hits = 0
        self.query_calls = self.query_rows = self.cursor_hits = self.cursor_restores = 0
        self._build_scope = self._scope(context)
        source_digest = hashlib.sha256()
        checkpoint = self._checkpoint()
        self._initial_checkpoint = hashlib.sha256(checkpoint[0].encode()).digest() if checkpoint else None
        source_digest.update(repr(checkpoint[0] if checkpoint else None).encode())
        model = RoomBeliefModel(context.options.get('home_model_half_life_days', 45),
                               json.loads(checkpoint[0]) if checkpoint else None)
        # Existing ON in the initial snapshot is not a fresh arrival.
        for row in self._seeds():
            self._fingerprint_row(source_digest, row)
            self._observe(model, row, learn=False)
        model.reset_movement_state()
        self._checkpoint_dropped = False
        self._prefixes = []
        self.prefix_bytes = self.prefix_hits = 0
        self._save(model, self.start)
        interval = max(300.0, (self.end - self.start) / 64.0)
        boundary = self.start + interval
        last_stamp = self.start
        next_prefix = 128
        for row in self._rows(self.start, self.end):
            self._fingerprint_row(source_digest, row)
            available = self._available(row)
            # Extra seek points must never expire a hypothesis or split ties.
            # Only use a prefix inside the same canonical checkpoint interval.
            if (self.ram_index is not None and self.rows >= next_prefix
                    and last_stamp < available <= boundary and last_stamp > self.times[-1]
                    and self.prefix_bytes < self.max_bytes // 2):
                blob = self._encode(model)
                size = sys.getsizeof(blob) + 128
                if self.prefix_bytes + size <= self.max_bytes // 2:
                    self._prefixes.append((last_stamp, blob))
                    self.prefix_bytes += size
                next_prefix = self.rows + 128
            last_stamp = available
            while boundary < available and boundary < self.end:
                model.expire(boundary)
                self._save(model, boundary)
                boundary += interval
            self._observe(model, row)
            self.rows += 1
        # Canonical checkpoints always have first claim on the budget. A
        # missing canonical checkpoint changes which expiries replay applies.
        if self.bytes + self.prefix_bytes > self.max_bytes or self._checkpoint_dropped:
            self._prefixes.clear()
            self.prefix_bytes = 0
        self.source_fingerprint = source_digest.digest()
        self.identity = hashlib.sha256(
            repr((self.CONTRACT, self.start, self.end, context.registry_revision,
                  tuple(self.entities), self.rows, tuple(self.times))).encode()
            + b''.join(self.snapshots)
        ).hexdigest()[:24]

    @classmethod
    def _scope(cls, context):
        return (context.registry_revision,
                getattr(getattr(context, 'semantic_reliability', None), 'revision', 0),
                context.options.get('home_model_half_life_days', 45),
                tuple(sorted(eid for eid in context.relevant_entities()
                             if context.evidence_metadata(eid).get('role') in cls.ROLES)))

    @staticmethod
    def _fingerprint_row(digest, row):
        # Hash actual source content, including order/receipt metadata. This also
        # detects raw SQL corrections and deletions without a new on-disk index.
        digest.update(repr(tuple(row.get(name) for name in (
            'id', 'entity_id', 'ts', 'received_ts', 'state', 'attributes_json',
            'context_user_id', 'source'))).encode())

    def reusable_for(self, connection, context, start, end, *, shared_archive=None):
        if (connection is not self.conn or context is not self.context
                or float(start) != self.start or float(end) != self.end
                or self._scope(context) != self._build_scope
                or shared_archive != self.checkpoint_archive):
            return False
        checkpoint = self._checkpoint()
        if self.ram_index is not None:
            # The index belongs to this exact frozen generation. Check the
            # mutation fence even when a chunk has no new observations.
            path, boundary, _ = self.shared_archive
            with self._reader(path) as reader:
                with shared_history_group_snapshot(reader, boundary, self.entities):
                    return (hashlib.sha256(checkpoint[0].encode()).digest() if checkpoint else None) == self._initial_checkpoint
        digest = hashlib.sha256()
        digest.update(repr(checkpoint[0] if checkpoint else None).encode())
        for row in self._seeds():
            self._fingerprint_row(digest, row)
        for row in self._rows(self.start, self.end):
            self._fingerprint_row(digest, row)
        return digest.digest() == self.source_fingerprint

    def begin_chunk(self):
        # Tracker IDs change at a chunk boundary. Retain only immutable checkpoints,
        # keeping query counters local to the chunk and the existing 8 MiB budget.
        self._cursors.clear()
        self._cursor_revision = None
        self._window = None
        self.window_bytes = self.window_hits = 0
        self.query_calls = self.query_rows = self.cursor_hits = self.cursor_restores = 0

    @staticmethod
    def _available(row):
        return max(float(row['ts']), float(row.get('received_ts') or row['ts']))

    @staticmethod
    def _eligible_archive(shared_archive, entities, end):
        if shared_archive and entities:
            _, boundary, scope = shared_archive
            if boundary.get("history_window") and set(entities).issubset(scope) and end <= boundary["end_ts"]:
                return shared_archive
        return None

    def _checkpoint(self):
        return context_checkpoint_before(
            self.conn, "home_checkpoints", self.start, self.checkpoint_archive, source=self.shared_reader,
        )

    def _reader(self, path):
        if self.shared_reader is not None:
            return nullcontext(self.shared_reader)
        return closing(open_archive_reader(path))

    def _seeds(self):
        completed = 0
        if self.shared_archive is not None:
            path, boundary, _ = self.shared_archive
            try:
                with self._reader(path) as reader:
                    for entity in self.entities:
                        rows = shared_history_before(reader, boundary, entity, self.start, 1)
                        completed += 1
                        yield from rows
                        TRAINING_BUDGET.checkpoint('home_statistics_seed')
            except sqlite3.DatabaseError as exc:
                if not is_sqlite_corruption(exc):
                    raise
        for entity in self.entities[completed:]:
            with closing(archive_query(self.conn,
                'SELECT * FROM entity_history WHERE entity_id=? AND ts<=? '
                'AND COALESCE(received_ts,ts)<=? ORDER BY ts DESC,id DESC LIMIT 1',
                (entity, self.start, self.start), snapshot=True,
            )) as cursor:
                row = cursor.fetchone()
            if row is not None:
                yield dict(row)
            TRAINING_BUDGET.checkpoint('home_statistics_seed')

    def _indexed_rows(self, lo, hi):
        path, boundary, _ = self.shared_archive
        streams = [stream for eid in self.entities
                   for stream in self.ram_index.timelines[eid].causal_streams(lo, hi)]
        with self._reader(path) as reader:
            def validate():
                with shared_history_group_snapshot(reader, boundary, self.entities):
                    pass
            validate()
            for n, (stamp, _, _, timeline, position) in enumerate(heapq.merge(*streams)):
                if n and n % self.PAGE_ROWS == 0:
                    TRAINING_BUDGET.checkpoint('home_statistics_stream')
                    validate()
                row = timeline.row(position)
                row['causal_at'] = stamp
                self.index_rows += 1
                yield row

    def _rows(self, lo, hi):
        if not self.entities or hi <= lo:
            return
        if self.ram_index is not None:
            yield from self._indexed_rows(lo, hi)
            return
        after = None
        if self.shared_archive is not None:
            from storage import ARCHIVE_REPLAY_PAGE_BYTES

            path, boundary, _ = self.shared_archive
            try:
                with self._reader(path) as reader:
                    while lo < hi:
                        # Bound the SQLite sort even when no page fills.
                        end = min(lo + 3600., hi)
                        after = None
                        while True:
                            with shared_causal_history_page(
                                reader, boundary, self.entities, lo, end, after=after, limit=self.PAGE_ROWS + 1,
                            ) as cursor:
                                rows, has_more = bounded_archive_batch(
                                    cursor, ARCHIVE_REPLAY_PAGE_BYTES, max_rows=self.PAGE_ROWS,
                                )
                            self.shared_pages += 1
                            if not rows:
                                break
                            after = self._causal_key(rows[-1])
                            yield from rows
                            TRAINING_BUDGET.checkpoint('home_statistics_stream')
                            if not has_more:
                                break
                        lo = end
                return
            except sqlite3.DatabaseError as exc:
                if not is_sqlite_corruption(exc):
                    raise
        with closing(self._private_rows(lo, hi)) as rows:
            for row in rows:
                if after is None or self._causal_key(row) > after:
                    yield row

    @staticmethod
    def _causal_key(row):
        return row['causal_at'], row['ts'], row['id']

    def _private_rows(self, lo, hi):
        marks = ','.join('?' for _ in self.entities)
        # The source set contains only sparse direct-presence channels, not raw radar
        # samples. Receive ordering also admits late older events at their real time.
        with closing(archive_query(self.conn,
            f'SELECT *,MAX(ts,COALESCE(received_ts,ts)) AS causal_at FROM entity_history '
            f'WHERE entity_id IN ({marks}) AND ts>? AND ts<=? AND COALESCE(received_ts,ts)<=? '
            'UNION ALL '
            f'SELECT *,MAX(ts,COALESCE(received_ts,ts)) AS causal_at FROM entity_history '
            f'WHERE entity_id IN ({marks}) AND ts<=? AND received_ts>? AND received_ts<=? '
            'ORDER BY causal_at,ts,id',
            (*self.entities, lo, hi, hi, *self.entities, lo, lo, hi), snapshot=True,
        )) as cursor:
            while True:
                rows = cursor.fetchmany(256)
                if not rows:
                    break
                for row in rows:
                    yield dict(row)
                TRAINING_BUDGET.checkpoint('home_statistics_stream')

    def _observe(self, model, row, learn=True):
        eid = row['entity_id']
        model.observe(eid, self.context.area_for(eid),
                      self.context.sensor_probability(eid, archived_state(row)),
                      self._available(row), learn=learn,
                      evidence=self.context.evidence_metadata(eid),
                      event_ts=float(row['ts']), received_ts=self._available(row))

    def _encode(self, model):
        raw = {'stats': model.export(), 'runtime': {name: getattr(model, name) for name in self.FIELDS},
               'area_sources': {area: sorted(ids) for area, ids in model.area_sources.items()},
               'arrivals': list(model.arrivals)}
        return zlib.compress(json.dumps(raw, separators=(',', ':')).encode())

    def _save(self, model, timestamp):
        blob = self._encode(model)
        if self.bytes + len(blob) > self.max_bytes:
            self._checkpoint_dropped = True
            if not self.snapshots:
                raise ValueError('initial causal home checkpoint exceeds memory budget')
            return
        self.times.append(float(timestamp))
        self.snapshots.append(blob)
        self.bytes += len(blob)

    @staticmethod
    def _model_bytes(model):
        # Count the retained Python containers, rather than assuming that a serialized
        # byte is a byte of RAM. Locks are private to each model and are not copied.
        seen = set()
        def size(value):
            if id(value) in seen:
                return 0
            seen.add(id(value))
            result = sys.getsizeof(value)
            if isinstance(value, dict):
                result += sum(size(k) + size(v) for k, v in value.items())
            elif isinstance(value, (list, tuple, set)) or type(value).__name__ == 'deque':
                result += sum(size(v) for v in value)
            return result
        return size({k: v for k, v in vars(model).items() if k != 'lock'})

    @staticmethod
    def _expired_statistics(model, timestamp):
        # Expiry reads movement state and may update graph outcomes. It does
        # not use the retained presence values, source observations or area index.
        view = RoomBeliefModel(model.half_life / 86400.0)
        view.graph = copy.deepcopy(model.graph)
        view.hypotheses = list(model.hypotheses)
        view.pending = model.pending
        view.arrivals.extend(model.arrivals)
        view.expire(timestamp)
        return view.graph, copy.deepcopy(model.dwell), copy.deepcopy(model.calibration)

    def _query_rows(self, lo, hi):
        # A single immutable lookahead shared by the forward and dwell cursors.
        # Never retain a partial receipt group, even on a byte/row boundary.
        if hi <= lo:
            return
        if self.shared_archive is None or self.ram_index is not None:
            yield from self._rows(lo, hi)
            return
        if self._window and self._window[0] <= lo and hi <= self._window[1]:
            path, boundary, _ = self.shared_archive
            with self._reader(path) as reader:
                with shared_history_group_snapshot(reader, boundary, self.entities):
                    pass
            self.window_hits += 1
        else:
            self._window = None
            self.window_bytes = 0
            limit = min((self.max_bytes - self.bytes) // 4,
                        self.max_bytes - self.bytes - sum(c[3] for c in self._cursors.values()))
            if limit < 512 or hi - lo >= 3600.:
                yield from self._rows(lo, hi)
                return
            end = min(self.end, lo + 3600.)
            rows = []
            used = 256
            with closing(self._rows(lo, end)) as stream:
                for row in stream:
                    size = sys.getsizeof(row) + sum(sys.getsizeof(k) + sys.getsizeof(v)
                                                    for k, v in row.items())
                    if len(rows) >= self.PAGE_ROWS or used + size + sys.getsizeof(rows) + 512 > limit:
                        if row['causal_at'] <= hi:
                            # Stream a dense prefix once without a second SQL scan.
                            yield from rows
                            yield row
                            for tail in stream:
                                if tail['causal_at'] > hi:
                                    break
                                yield tail
                            return
                        end = max(hi, rows[-1]['causal_at']) if rows else hi
                        if end == row['causal_at']:
                            while rows and rows[-1]['causal_at'] == end:
                                rows.pop()
                            end = max(hi, rows[-1]['causal_at']) if rows else hi
                        break
                    rows.append(row)
                    used += size
            self.window_bytes = used + sys.getsizeof(rows)
            self._window = (lo, end, rows)
        rows = self._window[2]
        first = bisect.bisect_right(rows, lo, key=lambda row: row['causal_at'])
        for i in range(first, len(rows)):
            if rows[i]['causal_at'] > hi:
                break
            yield rows[i]

    def statistics_at(self, timestamp, *, cursor='default'):
        timestamp = float(timestamp)
        self.query_calls += 1
        if timestamp < self.start:
            # No information from this training window may reach an earlier sample.
            model = RoomBeliefModel(self.context.options.get('home_model_half_life_days', 45))
            return model.graph, model.dwell, model.calibration
        if timestamp > self.end:
            raise ValueError('causal home statistics query outside training window')
        index = max(0, bisect.bisect_right(self.times, timestamp) - 1)
        revision = (
            self.conn.execute('PRAGMA data_version').fetchone()[0],
            self.conn.total_changes,
            self.context.registry_revision,
            getattr(getattr(self.context, 'semantic_reliability', None), 'revision', 0),
            self.context.options.get('home_model_half_life_days', 45),
        )
        if revision != self._cursor_revision:
            self._cursors.clear()
            self._cursor_revision = revision
            self._window = None
            self.window_bytes = 0
        previous = self._cursors.pop(cursor, None)
        lo, blob = self.times[index], self.snapshots[index]
        if self._prefixes:
            pos = bisect.bisect_right(self._prefixes, timestamp, key=lambda pair: pair[0]) - 1
            if pos >= 0 and self._prefixes[pos][0] > lo:
                lo, blob = self._prefixes[pos]
        if previous is not None and previous[0] == index and lo <= previous[1] <= timestamp:
            _, lo, model, model_bytes = previous
            self.cursor_hits += 1
        else:
            self.prefix_hits += int(lo > self.times[index])
            raw = json.loads(zlib.decompress(blob))
            model = RoomBeliefModel(self.context.options.get('home_model_half_life_days', 45), raw['stats'])
            for name, value in raw['runtime'].items():
                setattr(model, name, value)
            model.area_sources = {area: set(ids) for area, ids in raw['area_sources'].items()}
            model.arrivals.extend((area, stamp) for area, stamp in raw['arrivals'])
            model_bytes = None
            self.cursor_restores += 1
        for row in self._query_rows(lo, timestamp):
            self._observe(model, row)
            self.query_rows += 1
            model_bytes = None
        if model_bytes is None:
            model_bytes = self._model_bytes(model)
        remaining = max(0, self.max_bytes - self.bytes - self.prefix_bytes - self.window_bytes)
        if model_bytes <= remaining:
            self._cursors[cursor] = (index, timestamp, model, model_bytes)
            while len(self._cursors) > 2 or sum(item[3] for item in self._cursors.values()) > remaining:
                self._cursors.popitem(last=False)
        # Query-only expiry can teach a missing destination at this timestamp. It must
        # never enter the next prefix, where the legacy replay expires only at actual
        # source events/checkpoint boundaries. Returned dictionaries are private too.
        return self._expired_statistics(model, timestamp)

    def status(self):
        return {'contract': self.CONTRACT, 'direct_sources': len(self.entities),
                'index_rows': self.index_rows, 'shared_pages': self.shared_pages, 'source_rows': self.rows, 'snapshots': len(self.times),
                'prefix_bytes': self.prefix_bytes, 'prefix_hits': self.prefix_hits,
                'compressed_bytes': self.bytes,
                'query_calls': self.query_calls, 'query_rows': self.query_rows,
                'cursor_hits': self.cursor_hits, 'cursor_restores': self.cursor_restores,
                'window_bytes': self.window_bytes, 'window_hits': self.window_hits,
                'cursor_entries': len(self._cursors),
                'cursor_bytes': sum(item[3] for item in self._cursors.values()),
                'max_bytes': self.max_bytes}
