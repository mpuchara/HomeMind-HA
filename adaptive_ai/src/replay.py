"""Bounded-memory historical views. Large timelines and held-out vectors stay on disk."""
import bisect
import copy
import hashlib
import json
import math
import sqlite3
from contextlib import ExitStack, closing
from archive_reads import archive_query, archive_read_snapshot, bounded_archive_rows, open_archive_reader
import threading
import time
from array import array
from collections import defaultdict, deque, OrderedDict
from adaptive_presence import AdaptivePresenceModel
from context import archived_state, TemporalHistory, state_scalar
from home_state import RoomBeliefModel
from training_budget import TRAINING_BUDGET


class ReplayQueryCache:
    """Bounded per-training LRU for small immutable historical query results.

    Two temporal trackers serve onset and persistence replay. They often ask SQLite for
    the same bounded seed/interval rows. Sharing those exact results in RAM removes repeat
    reads without materializing the whole archive or weakening durability.
    """
    def __init__(self, max_rows=8192, max_entry_rows=1024, copy_rows=True):
        self.max_rows = max(0, int(max_rows))
        self.max_entry_rows = max(1, int(max_entry_rows))
        # Empty results consume Python keys/containers too. A row-only budget
        # allowed tens of thousands of negative entries across persistent chunks.
        self.max_entries = min(4096, self.max_rows)
        # Default keeps the historical defensive-copy contract. A private persistent
        # training worker can opt into read-only row sharing to avoid tens of thousands
        # of transient dict allocations across logical chunks.
        self.copy_rows = bool(copy_rows)
        self.rows = 0
        self.data = OrderedDict()
        self.hits = 0
        self.misses = 0
        self.evictions = 0

    @staticmethod
    def _key(sql, params):
        return (str(sql), tuple(params or ()))

    def get(self, sql, params):
        if self.max_rows <= 0:
            self.misses += 1
            return None
        key = self._key(sql, params)
        value = self.data.pop(key, None)
        if value is None:
            self.misses += 1
            return None
        self.data[key] = value
        self.hits += 1
        return (
            [dict(row) for row in value]
            if self.copy_rows else list(value)
        )

    def put(self, sql, params, rows):
        if self.max_rows <= 0:
            return
        rows = (
            [dict(row) for row in (rows or ())]
            if self.copy_rows else list(rows or ())
        )
        if len(rows) > self.max_entry_rows or len(rows) > self.max_rows:
            return
        key = self._key(sql, params)
        previous = self.data.pop(key, None)
        if previous is not None:
            self.rows -= len(previous)
        self.data[key] = rows
        self.rows += len(rows)
        while (self.rows > self.max_rows or len(self.data) > self.max_entries) and self.data:
            _, evicted = self.data.popitem(last=False)
            self.rows -= len(evicted)
            self.evictions += 1

    def status(self):
        requests = self.hits + self.misses
        return {
            "rows": int(self.rows),
            "entries": len(self.data),
            "hits": int(self.hits),
            "misses": int(self.misses),
            "evictions": int(self.evictions),
            "max_rows": int(self.max_rows),
            "max_entry_rows": int(self.max_entry_rows),
            "max_entries": int(self.max_entries),
            "copy_rows": bool(self.copy_rows),
            "hit_rate": (float(self.hits) / requests) if requests else None,
        }


class ReplayStateCache:
    """Small tracker-local LRU of decoded, read-only historical states.

    Forward replay repeatedly retains the same 64 samples per sensor and renders
    overlapping home windows. Decode their JSON/timestamps once. Content keys include
    every field consumed by archived_state, so corrected rows and journal receipt
    metadata cannot reuse an older interpretation. Nothing is persisted to disk.
    """
    def __init__(self, max_entries=512, max_units=1024 * 1024):
        self.max_entries = max(0, int(max_entries))
        self.max_units = max(0, int(max_units))
        self.data = OrderedDict()
        self.units = self.hits = self.misses = self.evictions = 0

    def state(self, row):
        key = (row["entity_id"], row.get("state"), row.get("attributes_json"),
               row.get("context_user_id"), row["ts"])
        item = self.data.pop(key, None)
        if item is not None:
            self.data[key] = item
            self.hits += 1
            return item[0]
        self.misses += 1
        value = archived_state(row)
        # Charge decoded object overhead as well as raw text. Large attributes bypass
        # the cache; both the entry count and the retained payload have hard caps.
        units = 1024 + 8 * sum(len(str(part)) for part in key if part is not None)
        if self.max_entries and units <= self.max_units:
            self.data[key] = (value, units)
            self.units += units
            while len(self.data) > self.max_entries or self.units > self.max_units:
                _, (_, removed_units) = self.data.popitem(last=False)
                self.units -= removed_units
                self.evictions += 1
        return value

    def clear(self):
        self.data.clear()
        self.units = 0

    def status(self):
        return {"entries": len(self.data), "units": self.units,
                "max_entries": self.max_entries, "max_units": self.max_units,
                "hits": self.hits, "misses": self.misses, "evictions": self.evictions}



class _RAMEntityTimeline:
    """Compact columnar entity_history slice used by RAMReplayIndex.

    Rows are kept as primitive arrays plus a tiny per-entity string dictionary.  Dict rows
    are reconstructed only for the existing replay API boundary, so SQLite transport and
    repeated row deserialization disappear without changing downstream semantics.
    """

    def __init__(self, entity_id):
        self.entity_id = str(entity_id)
        self.ids = array("q")
        self.ts = array("d")
        self.received_raw = array("d")
        self.available = array("d")
        self.state_codes = array("I")
        self.attributes_codes = array("I")
        self.user_codes = array("I")
        self.source_codes = array("I")
        self._strings = [None, ""]
        self._string_codes = {None: 0, "": 1}
        self._string_bytes = 0
        self.received_order = array("I")
        self.received_sorted = array("d")

    def _code(self, value):
        key = None if value is None else str(value)
        existing = self._string_codes.get(key)
        if existing is not None:
            return existing
        code = len(self._strings)
        self._strings.append(key)
        self._string_codes[key] = code
        self._string_bytes += len(key.encode("utf-8", errors="replace"))
        return code

    def append(self, row):
        row_id = int(row["id"])
        event_ts = float(row["ts"])
        raw_received = row["received_ts"]
        received = float(raw_received) if raw_received is not None else math.nan
        availability = event_ts if raw_received is None else float(raw_received)
        self.ids.append(row_id)
        self.ts.append(event_ts)
        self.received_raw.append(received)
        self.available.append(availability)
        self.state_codes.append(self._code(row["state"]))
        self.attributes_codes.append(self._code(row["attributes_json"]))
        self.user_codes.append(self._code(row["context_user_id"]))
        self.source_codes.append(self._code(row["source"]))

    def __len__(self):
        return len(self.ids)

    @staticmethod
    def _reordered(values, order):
        return array(values.typecode, (values[i] for i in order))

    def finalize(self):
        count = len(self.ids)
        # Archive pages normally arrive in event order. Late receipts or
        # descending seeds can break it, including ties on the timestamp.
        if any(self.ts[i] < self.ts[i - 1] or
               (self.ts[i] == self.ts[i - 1] and self.ids[i] < self.ids[i - 1])
               for i in range(1, count)):
            order = sorted(range(count), key=lambda i: (self.ts[i], self.ids[i]))
            self.ids = self._reordered(self.ids, order)
            self.ts = self._reordered(self.ts, order)
            self.received_raw = self._reordered(self.received_raw, order)
            self.available = self._reordered(self.available, order)
            self.state_codes = self._reordered(self.state_codes, order)
            self.attributes_codes = self._reordered(self.attributes_codes, order)
            self.user_codes = self._reordered(self.user_codes, order)
            self.source_codes = self._reordered(self.source_codes, order)
        if all(self.available[i] >= self.available[i - 1] for i in range(1, count)):
            self.received_order = array("I", range(count))
            self.received_sorted = self.available[:]
            return
        receive_order = sorted(
            range(count),
            key=lambda i: (self.available[i], self.ts[i], self.ids[i]),
        )
        self.received_order = array("I", receive_order)
        self.received_sorted = array(
            "d", (self.available[i] for i in receive_order)
        )

    def _decode(self, code):
        return self._strings[int(code)]

    def row(self, position):
        raw_received = float(self.received_raw[position])
        return {
            "id": int(self.ids[position]),
            "entity_id": self.entity_id,
            "ts": float(self.ts[position]),
            "received_ts": None if math.isnan(raw_received) else raw_received,
            "state": self._decode(self.state_codes[position]),
            "attributes_json": self._decode(self.attributes_codes[position]),
            "context_user_id": self._decode(self.user_codes[position]),
            "source": self._decode(self.source_codes[position]),
        }

    def bulk_before(self, ts, count):
        ts = float(ts)
        wanted = max(1, int(count))
        position = bisect.bisect_right(self.ts, ts)
        chosen = []
        while position > 0 and len(chosen) < wanted:
            position -= 1
            if float(self.available[position]) <= ts:
                chosen.append(position)
        chosen.reverse()
        return [self.row(i) for i in chosen]

    def causal_streams(self, lo, hi):
        # Split by the later clock. Each stream is already sorted by
        # (availability, event time, row ID), including equal receipts.
        def events():
            for i in range(bisect.bisect_right(self.ts, lo), bisect.bisect_right(self.ts, hi)):
                if self.available[i] <= self.ts[i]:
                    yield self.ts[i], self.ts[i], self.ids[i], self, i

        def late():
            for j in range(bisect.bisect_right(self.received_sorted, lo),
                           bisect.bisect_right(self.received_sorted, hi)):
                i = self.received_order[j]
                if self.available[i] > self.ts[i]:
                    yield self.available[i], self.ts[i], self.ids[i], self, i

        return events(), late()

    def interval_rows(self, lo, hi, per_entity_limit=None):
        lo, hi = float(lo), float(hi)
        if hi <= lo:
            return []

        positions = set()

        # Rows whose event itself entered the causal interval.
        left = bisect.bisect_right(self.ts, lo)
        right = bisect.bisect_right(self.ts, hi)
        for position in range(left, right):
            if float(self.available[position]) <= hi:
                positions.add(position)

        # Late rows whose event is older than the previous cursor but whose local
        # receive/availability time entered (lo, hi].
        receive_left = bisect.bisect_right(self.received_sorted, lo)
        receive_right = bisect.bisect_right(self.received_sorted, hi)
        for receive_position in range(receive_left, receive_right):
            position = int(self.received_order[receive_position])
            if float(self.ts[position]) <= lo:
                positions.add(position)

        ordered = sorted(
            positions,
            key=lambda i: (self.ts[i], self.ids[i]),
        )
        if per_entity_limit is not None:
            ordered = ordered[-max(1, int(per_entity_limit)):]
        return [self.row(i) for i in ordered]

    def payload_bytes(self):
        arrays = (
            self.ids, self.ts, self.received_raw, self.available,
            self.state_codes, self.attributes_codes, self.user_codes,
            self.source_codes, self.received_order, self.received_sorted,
        )
        primitive_bytes = sum(len(values) * values.itemsize for values in arrays)
        # Exact logical payload retained by the column buffers + UTF-8 string content.
        # This intentionally excludes CPython allocator/container overhead.
        return int(primitive_bytes + self._string_bytes)

    def memory_bytes(self):
        # Conservative admission estimate: payload plus list/dict/hash-table/reference
        # overhead. It is not process RSS; supervisor RSS remains the hard outer guard.
        return int(self.payload_bytes() + len(self._strings) * 128 + 512)


class RAMReplayIndex:
    """Bounded entity_history materialization for one selected-agent replay pass.

    Coverage is exact for [cover_start, cover_end].  We load:
      * the latest seed rows that were causally visible at cover_start,
      * all later event-time rows visible by cover_end,
      * old-event rows that become visible later through received_ts.

    That is sufficient to answer the existing as-of and incremental interval contracts
    without future leakage. Entities that do not fit the adaptive budget remain SQLite
    backed; callers may mix RAM and SQLite results in the same query.
    """

    CONTRACT = "ram_replay_index_v1"
    MIN_SEED_ROWS = 64
    DEFAULT_SEED_ROWS = 512
    FETCH_ROWS = 512

    def __init__(self, cover_start, cover_end, max_bytes, seed_rows=None):
        self.cover_start = float(cover_start)
        self.cover_end = float(cover_end)
        self.max_bytes = max(0, int(max_bytes))
        self.seed_rows = max(
            self.MIN_SEED_ROWS,
            int(seed_rows or self.DEFAULT_SEED_ROWS),
        )
        self.timelines = {}
        self.requested_entities = []
        self.fallback_entities = []
        self.rows = 0
        self.estimated_bytes = 0
        self.actual_bytes = 0
        self.build_seconds = 0.0
        self.sql_queries = 0
        self.rows_loaded = 0
        self.shared_index_entities = 0
        self.column_hits = self.column_stores = 0
        self.shared_timelines = set()
        self.archive_source = None
        self.lookup_calls = 0
        self.lookup_rows = 0
        self.fallback_lookups = 0
        self.budget_exhausted = False

    @staticmethod
    def _dedupe_entities(entity_ids):
        out, seen = [], set()
        for eid in entity_ids or ():
            eid = str(eid)
            if not eid or eid in seen:
                continue
            seen.add(eid)
            out.append(eid)
        return out

    def _load_query(self, connection, timeline, sql, params, remaining_bytes):
        with closing(archive_query(connection, sql, params, snapshot=True)) as cursor:
            self.sql_queries += 1
            for count, row in enumerate(cursor, 1):
                timeline.append(row)
                self.rows_loaded += 1
                # Admit before fetching the next row. A burst of large attributes
                # must not overshoot the budget by one full fetchmany batch.
                if timeline.memory_bytes() * 2 > remaining_bytes:
                    return False
                if count % self.FETCH_ROWS == 0:
                    TRAINING_BUDGET.checkpoint("ram_replay_index_rows")
            TRAINING_BUDGET.checkpoint("ram_replay_index_rows")
            return True

    def _load_entity(self, connection, eid, remaining_bytes):
        timeline = _RAMEntityTimeline(eid)

        seed_sql = (
            "SELECT * FROM ("
            "SELECT id,entity_id,ts,received_ts,state,attributes_json,context_user_id,source "
            "FROM entity_history WHERE entity_id=? AND ts<=? "
            "AND COALESCE(received_ts,ts)<=? "
            "ORDER BY ts DESC,id DESC LIMIT ?"
            ") ORDER BY ts,id"
        )
        if not self._load_query(
            connection, timeline, seed_sql,
            (eid, self.cover_start, self.cover_start, self.seed_rows),
            remaining_bytes,
        ):
            return None

        event_sql = (
            "SELECT id,entity_id,ts,received_ts,state,attributes_json,context_user_id,source "
            "FROM entity_history WHERE entity_id=? AND ts>? AND ts<=? "
            "AND COALESCE(received_ts,ts)<=? ORDER BY ts,id"
        )
        if not self._load_query(
            connection, timeline, event_sql,
            (eid, self.cover_start, self.cover_end, self.cover_end),
            remaining_bytes,
        ):
            return None

        # Disjoint late-receipt branch: ts<=cover_start excludes every row from the
        # event-time branch and received_ts>cover_start excludes every causal seed.
        late_sql = (
            "SELECT id,entity_id,ts,received_ts,state,attributes_json,context_user_id,source "
            "FROM entity_history WHERE entity_id=? AND received_ts>? AND received_ts<=? "
            "AND ts<=? ORDER BY ts,id"
        )
        if not self._load_query(
            connection, timeline, late_sql,
            (eid, self.cover_start, self.cover_end, self.cover_start),
            remaining_bytes,
        ):
            return None

        timeline.finalize()
        return timeline

    def _load_shared_entity(self, reader, boundary, eid, remaining_bytes):
        from training_snapshot import shared_history_asof_page, shared_history_page

        import replay_columns
        from training_snapshot import archive_entity_snapshot, HISTORY_EVENTS

        key = replay_columns.key_for(boundary, eid, self)
        if key is not None:
            mapping = replay_columns.worker_mapping()
            cached = _RAMEntityTimeline(eid)
            if mapping is not None and replay_columns.load(mapping, key, cached, remaining_bytes):
                with archive_entity_snapshot(reader, boundary, HISTORY_EVENTS, eid):
                    self.column_hits += 1
                    return cached
            del cached
        timeline = _RAMEntityTimeline(eid)
        floor = boundary["history_window"]["start_ts"]

        def append(row):
            timeline.append(row)
            self.rows_loaded += 1
            return timeline.memory_bytes() * 2 <= remaining_bytes

        if floor <= self.cover_start:
            self.sql_queries += 1
            with shared_history_asof_page(reader, boundary, eid, self.cover_start, self.seed_rows) as page:
                for row in page:
                    if not append(row):
                        return None

        self.sql_queries += 1
        with shared_history_page(reader, boundary, eid, floor, floor, causal_seed=True, limit=1) as page:
            seed = page.fetchone()
        if seed is not None:
            stamp = float(seed["ts"])
            received = seed["received_ts"]
            available = max(stamp, float(received) if received is not None else stamp)
            if (available <= self.cover_end
                    and (self.cover_start < floor or available > self.cover_start)
                    and not append(seed)):
                return None

        def load_window(lo, hi, *, late=False):
            if lo > hi:
                return True
            after = None
            while True:
                self.sql_queries += 1
                with shared_history_page(
                    reader, boundary, eid, lo, hi, after=after, limit=self.FETCH_ROWS,
                    received_by=self.cover_end, received_after=self.cover_start if late else None,
                ) as page:
                    size = 0
                    for row in page:
                        after = (float(row["ts"]), int(row["id"]))
                        size += 1
                        if not append(row):
                            return False
                TRAINING_BUDGET.checkpoint("ram_shared_replay_page")
                if size < self.FETCH_ROWS:
                    return True

        # A timestamp at the left boundary belongs to seeds or to the late branch.
        if not load_window(max(floor, math.nextafter(self.cover_start, math.inf)), self.cover_end):
            return None
        if not load_window(floor, self.cover_start, late=True):
            return None
        timeline.finalize()
        if key is not None and mapping is not None and replay_columns.save(mapping, key, timeline):
            self.column_stores += 1
        return timeline

    @classmethod
    def build(cls, connection, entity_ids, cover_start, cover_end, max_bytes,
              seed_rows=None, shared_archive=None):
        index = cls(cover_start, cover_end, max_bytes, seed_rows=seed_rows)
        index.requested_entities = cls._dedupe_entities(entity_ids)
        index.archive_source = shared_archive
        started = time.perf_counter()

        if index.max_bytes <= 0 or index.cover_end <= index.cover_start:
            index.fallback_entities = list(index.requested_entities)
            index.build_seconds = round(time.perf_counter() - started, 6)
            return index

        from sqlite_background import is_sqlite_corruption

        with ExitStack() as stack:
            shared_reader = None
            if (shared_archive and (shared_archive[1].get("history_window") or {}).get("start_ts") is not None
                    and index.cover_end <= shared_archive[1]["end_ts"]
                    and index.cover_end >= shared_archive[1]["history_window"]["start_ts"]):
                shared_reader = stack.enter_context(closing(open_archive_reader(shared_archive[0])))
            for eid in index.requested_entities:
                remaining = index.max_bytes - index.estimated_bytes
                if remaining < 256 * 1024:
                    index.budget_exhausted = True
                    index.fallback_entities.append(eid)
                    continue
                used_shared = False
                try:
                    if shared_reader is not None and eid in shared_archive[2]:
                        try:
                            timeline = index._load_shared_entity(shared_reader, shared_archive[1], eid, remaining)
                        except sqlite3.DatabaseError as exc:
                            if not is_sqlite_corruption(exc):
                                raise
                            timeline = index._load_entity(connection, eid, remaining)
                        else:
                            used_shared = True
                    else:
                        timeline = index._load_entity(connection, eid, remaining)
                except MemoryError:
                    # The validated clean SQLite generation remains authoritative.
                    # Retain already indexed entities if this optimization runs out of RAM.
                    timeline = None
                except sqlite3.DatabaseError as exc:
                    print('[history] archive_read_failed '+json.dumps(dict(
                        entity_id=eid, training_phase='ram_replay_index', archive_query_type='entity_timeline',
                        query_start_ts=index.cover_start, query_end_ts=index.cover_end,
                        sqlite_errorcode=getattr(exc,'sqlite_errorcode',None),
                        sqlite_errorname=getattr(exc,'sqlite_errorname',None),
                        recovery_strategy='clean_generation_required', recovery_result='failed')),flush=True)
                    raise
                if timeline is None:
                    index.budget_exhausted = True
                    index.fallback_entities.append(eid)
                    continue
                estimated_entity_bytes = timeline.memory_bytes()
                if index.estimated_bytes + estimated_entity_bytes > index.max_bytes:
                    index.budget_exhausted = True
                    index.fallback_entities.append(eid)
                    continue
                index.timelines[eid] = timeline
                if used_shared:
                    index.shared_index_entities += 1
                    index.shared_timelines.add(eid)
                index.rows += len(timeline)
                index.actual_bytes += timeline.payload_bytes()
                index.estimated_bytes += estimated_entity_bytes
                TRAINING_BUDGET.checkpoint("ram_replay_index_entity")

        indexed = set(index.timelines)
        for eid in index.requested_entities:
            if eid not in indexed and eid not in index.fallback_entities:
                index.fallback_entities.append(eid)
        index.build_seconds = round(time.perf_counter() - started, 6)
        return index

    def covers(self, lo, hi=None):
        lo = float(lo)
        hi = lo if hi is None else float(hi)
        return lo >= self.cover_start - 1e-9 and hi <= self.cover_end + 1e-9

    def bulk_before(self, entity_ids, ts, count):
        ids = self._dedupe_entities(entity_ids)
        self.lookup_calls += 1
        if not self.covers(ts) or int(count) > self.seed_rows:
            self.fallback_lookups += len(ids)
            return [], ids

        rows, fallback = [], []
        for eid in ids:
            timeline = self.timelines.get(eid)
            if timeline is None:
                fallback.append(eid)
                continue
            rows.extend(timeline.bulk_before(ts, count))
        self.lookup_rows += len(rows)
        self.fallback_lookups += len(fallback)
        return rows, fallback

    def interval_rows(self, entity_ids, lo, hi, per_entity_limit=None):
        ids = self._dedupe_entities(entity_ids)
        self.lookup_calls += 1
        if not self.covers(lo, hi):
            self.fallback_lookups += len(ids)
            return [], ids

        rows, fallback = [], []
        for eid in ids:
            timeline = self.timelines.get(eid)
            if timeline is None:
                fallback.append(eid)
                continue
            rows.extend(timeline.interval_rows(lo, hi, per_entity_limit))
        self.lookup_rows += len(rows)
        self.fallback_lookups += len(fallback)
        return rows, fallback

    def entity_rows(self, entity_id, max_rows=None):
        """Return this index's immutable causal source slice for one RAM-backed entity.

        The row list is reconstructed only for one-time secondary index construction.
        Ordinary replay continues to use the compact columnar timeline directly. A
        secondary-index admission cap is checked before any row dicts are materialized.
        """
        timeline = self.timelines.get(str(entity_id))
        if timeline is None:
            return None
        if max_rows is not None and len(timeline) > max(0, int(max_rows)):
            return None
        return [timeline.row(i) for i in range(len(timeline))]

    def status(self):
        return {
            "contract": self.CONTRACT,
            "cover_start": self.cover_start,
            "index_state": ('RAM_INDEX_OK' if not self.fallback_entities else
                            'RAM_INDEX_PARTIAL' if self.timelines else 'RAM_INDEX_UNAVAILABLE'),
            "cover_end": self.cover_end,
            "requested_entities": len(self.requested_entities),
            "indexed_entities": len(self.timelines),
            "fallback_entities": len(self.fallback_entities),
            "rows": int(self.rows),
            "seed_rows": int(self.seed_rows),
            "max_bytes": int(self.max_bytes),
            "estimated_bytes": int(self.estimated_bytes),
            "actual_bytes": int(self.actual_bytes),
            "budget_exhausted": bool(self.budget_exhausted),
            "build_seconds": float(self.build_seconds),
            "sql_queries": int(self.sql_queries),
            "rows_loaded": int(self.rows_loaded),
            "shared_index_entities": int(self.shared_index_entities),
            "column_hits": self.column_hits, "column_stores": self.column_stores,
            "lookup_calls": int(self.lookup_calls),
            "lookup_rows": int(self.lookup_rows),
            "fallback_lookups": int(self.fallback_lookups),
        }


class HistoricalContextSnapshot:
    """Immutable replay snapshot restored into a tracker's private mutable view.

    RoomBelief movement hypotheses and AdaptivePresence hysteresis are runtime state, so
    sharing a live model instance between cursors would be incorrect.  Capture only the
    fully rendered as-of state and deep-copy it back into each cursor on a cache hit.
    Learned graph/dwell/calibration statistics remain owned by that cursor's checkpoint.
    """

    HOME_RUNTIME_FIELDS = (
        "values", "sources", "area_sources", "arrivals", "hypotheses",
        "boundary_hints", "pending", "updated", "last_ts",
        "last_decay_ts", "revision",
    )

    def __init__(self, home_runtime, adaptive_runtime, adaptive_cache, units):
        self.home_runtime = home_runtime
        self.adaptive_runtime = adaptive_runtime
        self.adaptive_cache = adaptive_cache
        self.units = max(1, int(units))

    @classmethod
    def capture(cls, view):
        home_runtime = {
            name: copy.deepcopy(getattr(view.home, name))
            for name in cls.HOME_RUNTIME_FIELDS
        }
        adaptive_runtime = copy.deepcopy(view.adaptive.__dict__)
        adaptive_cache = copy.deepcopy(view.adaptive_cache)
        units = (
            len(home_runtime.get("sources") or {})
            + 2 * len(home_runtime.get("values") or {})
            + 8 * len(home_runtime.get("hypotheses") or ())
            + 2 * len(home_runtime.get("boundary_hints") or ())
            + 4 * len(adaptive_runtime.get("live") or {})
            + len(adaptive_cache or {})
        )
        return cls(home_runtime, adaptive_runtime, adaptive_cache, units)

    def restore(self, view):
        for name, value in self.home_runtime.items():
            setattr(view.home, name, copy.deepcopy(value))
        adaptive = AdaptivePresenceModel()
        adaptive.__dict__.update(copy.deepcopy(self.adaptive_runtime))
        view.adaptive = adaptive
        view.adaptive_cache = copy.deepcopy(self.adaptive_cache)


class HistoricalContextCache:
    """Bounded per-training LRU for exact causal home-context snapshots.

    Keys are built by SQLiteTemporalTracker from exact replay time, event/receipt
    watermark, rendered-row fingerprint, topology/reliability revisions, checkpoint
    identity and the caller's feature-contract namespace.  The cache never shares a
    mutable RoomBeliefModel between trackers.
    """

    def __init__(self, max_entries=32, max_units=8192):
        self.max_entries = max(0, int(max_entries))
        self.max_units = max(0, int(max_units))
        self.units = 0
        self.data = OrderedDict()
        self.hits = 0
        self.misses = 0
        self.puts = 0
        self.evictions = 0
        self.lock = threading.RLock()

    def get(self, key):
        if self.max_entries <= 0 or self.max_units <= 0:
            with self.lock:
                self.misses += 1
            return None
        with self.lock:
            value = self.data.pop(key, None)
            if value is None:
                self.misses += 1
                return None
            self.data[key] = value
            self.hits += 1
            return value

    def put(self, key, snapshot):
        if (
            self.max_entries <= 0 or self.max_units <= 0
            or snapshot is None or int(snapshot.units) > self.max_units
        ):
            return False
        with self.lock:
            previous = self.data.pop(key, None)
            if previous is not None:
                self.units -= int(previous.units)
            self.data[key] = snapshot
            self.units += int(snapshot.units)
            self.puts += 1
            while (
                len(self.data) > self.max_entries or self.units > self.max_units
            ) and self.data:
                _, evicted = self.data.popitem(last=False)
                self.units -= int(evicted.units)
                self.evictions += 1
        return True

    def status(self):
        with self.lock:
            requests = self.hits + self.misses
            return {
                "entries": len(self.data),
                "units": int(self.units),
                "hits": int(self.hits),
                "misses": int(self.misses),
                "puts": int(self.puts),
                "evictions": int(self.evictions),
                "max_entries": int(self.max_entries),
                "max_units": int(self.max_units),
                "hit_rate": (float(self.hits) / requests) if requests else None,
                "snapshot_contract": "immutable_restore_v1",
            }



class ExactFeatureRowsRevision:
    """Exact immutable rowset identity with a precomputed in-process hash.

    Cache lifetime is one worker chunk. Python's hash is only an acceleration hint:
    equality always compares the complete immutable row identity tuple, so collisions
    cannot produce a false cache hit.
    """

    __slots__ = ("rows", "_hash")

    def __init__(self, rows):
        self.rows = tuple(rows or ())
        self._hash = hash(self.rows)

    def __hash__(self):
        return self._hash

    def __eq__(self, other):
        return (
            isinstance(other, ExactFeatureRowsRevision)
            and self.rows == other.rows
        )


class HistoricalFeatureSnapshot:
    """Immutable exact-as-of training feature bundle.

    Ridge features/meta and the optional compact Tiny MLP observation are captured once.
    Every cache hit returns fresh mutable containers, so policy/update callers cannot
    mutate the retained cache entry.
    """

    def __init__(self, feature_items, meta, neural_feature_ids, neural_values, units):
        self.feature_items = tuple(feature_items)
        meta = dict(meta or {})
        self.home_forecast_items = tuple(
            sorted(dict(meta.get("home_forecast") or {}).items())
        )
        self.home_known = bool(meta.get("home_known"))
        self.reconstruction_complete = bool(
            meta.get("reconstruction_complete", True)
        )
        self.neural_feature_ids = (
            None if neural_feature_ids is None else tuple(neural_feature_ids)
        )
        self.neural_values = (
            None if neural_values is None else bytes(neural_values)
        )
        self.units = max(1, int(units))

    @classmethod
    def capture(cls, features, meta, neural_observation=None):
        feature_items = tuple(
            sorted(
                (int(key), float(value))
                for key, value in dict(features or {}).items()
            )
        )
        neural_feature_ids = None
        neural_bytes = None
        neural_units = 0
        if neural_observation is not None:
            neural_feature_ids = tuple(
                neural_observation.get("feature_ids") or ()
            )
            raw_values = neural_observation.get("values")
            if raw_values is not None:
                if isinstance(raw_values, array):
                    values = array("f", raw_values)
                else:
                    values = array("f", (float(v) for v in raw_values))
                neural_bytes = values.tobytes()
                neural_units = len(values) + len(neural_feature_ids)
        compact_meta = dict(meta or {})
        home_forecast = dict(compact_meta.get("home_forecast") or {})
        units = (
            len(feature_items) * 2
            + len(home_forecast) * 2
            + 8
            + neural_units
        )
        return cls(
            feature_items,
            meta,
            neural_feature_ids,
            neural_bytes,
            units,
        )

    @property
    def has_neural(self):
        return self.neural_feature_ids is not None

    def restore(self):
        neural = None
        if self.neural_feature_ids is not None:
            values = array("f")
            if self.neural_values:
                values.frombytes(self.neural_values)
            neural = {
                "feature_ids": self.neural_feature_ids,
                "values": values,
            }
        return (
            dict(self.feature_items),
            {
                "home_forecast": dict(self.home_forecast_items),
                "home_known": bool(self.home_known),
                "reconstruction_complete": bool(
                    self.reconstruction_complete
                ),
            },
            neural,
        )


class HistoricalFeatureSnapshotCache:
    """Bounded per-training LRU for exact causal feature snapshots."""

    CONTRACT = "historical_feature_snapshot_cache_v1"

    def __init__(self, max_entries=256, max_units=32768):
        self.max_entries = max(0, int(max_entries))
        self.max_units = max(0, int(max_units))
        self.units = 0
        self.data = OrderedDict()
        self.hits = 0
        self.misses = 0
        self.puts = 0
        self.evictions = 0
        self.builds = 0
        self.neural_builds = 0
        self.build_seconds = 0.0
        self._timestamps = set()
        self._timestamp_cap = max(64, self.max_entries * 4)
        self._timestamp_overflow = 0
        self.lock = threading.RLock()

    def get(self, key):
        if self.max_entries <= 0 or self.max_units <= 0:
            with self.lock:
                self.misses += 1
            return None
        with self.lock:
            value = self.data.pop(key, None)
            if value is None:
                self.misses += 1
                return None
            self.data[key] = value
            self.hits += 1
            return value

    def put(self, key, snapshot, timestamp=None):
        if (
            self.max_entries <= 0
            or self.max_units <= 0
            or snapshot is None
            or int(snapshot.units) > self.max_units
        ):
            return False
        with self.lock:
            previous = self.data.pop(key, None)
            if previous is not None:
                self.units -= int(previous.units)
            self.data[key] = snapshot
            self.units += int(snapshot.units)
            self.puts += 1
            if timestamp is not None:
                timestamp_key = round(float(timestamp), 9)
                if (
                    timestamp_key in self._timestamps
                    or len(self._timestamps) < self._timestamp_cap
                ):
                    self._timestamps.add(timestamp_key)
                else:
                    self._timestamp_overflow += 1
            while (
                len(self.data) > self.max_entries
                or self.units > self.max_units
            ) and self.data:
                _, evicted = self.data.popitem(last=False)
                self.units -= int(evicted.units)
                self.evictions += 1
        return True

    def record_build(self, seconds, neural=False):
        with self.lock:
            self.builds += 1
            if neural:
                self.neural_builds += 1
            self.build_seconds += max(0.0, float(seconds))

    def record_neural_build(self):
        with self.lock:
            self.neural_builds += 1

    def status(self):
        with self.lock:
            requests = self.hits + self.misses
            return {
                "contract": self.CONTRACT,
                "entries": len(self.data),
                "units": int(self.units),
                "max_entries": int(self.max_entries),
                "max_units": int(self.max_units),
                "hits": int(self.hits),
                "misses": int(self.misses),
                "duplicate_hits": int(self.hits),
                "puts": int(self.puts),
                "evictions": int(self.evictions),
                "builds": int(self.builds),
                "neural_builds": int(self.neural_builds),
                "unique_feature_timestamps": len(self._timestamps),
                "unique_feature_timestamps_saturated": bool(
                    self._timestamp_overflow
                ),
                "unique_feature_timestamp_overflow": int(
                    self._timestamp_overflow
                ),
                "unique_feature_timestamp_cap": int(self._timestamp_cap),
                "build_seconds": round(float(self.build_seconds), 6),
                "hit_rate": (
                    float(self.hits) / requests if requests else None
                ),
                "snapshot_contract": "immutable_restore_v1",
            }


class BoundedUsage:
    """Discovery needs a count and last transition, not the entire target history."""
    def __init__(self):
        self.count, self.last = 0, None

    def append(self, item):
        self.count += 1
        self.last = item

    def __len__(self):
        return self.count

    def __getitem__(self, index):
        if index != -1 or self.last is None:
            raise IndexError(index)
        return self.last


class DeferredUpdates:
    """Compatibility queue with prequential test-then-learn semantics."""
    def __init__(self, policies):
        self.policies = policies
        self.count = 0
        self.closed = False

    def append(self, update):
        if self.closed:
            raise RuntimeError("DeferredUpdates is closed")
        if len(update) == 6:
            policy, horizon, action, features, reward, ts = update
            # Preserve the exact legacy call shape for every existing unweighted path.
            policy.update(int(horizon), int(action), features, float(reward), float(ts))
        elif len(update) == 7:
            policy, horizon, action, features, reward, ts, sample_mass = update
            policy.update(
                int(horizon), int(action), features, float(reward), float(ts),
                sample_mass=float(sample_mass),
            )
        elif len(update) == 8:
            (
                policy, horizon, action, features, reward, ts,
                sample_mass, evidence_weight,
            ) = update
            policy.update(
                int(horizon), int(action), features, float(reward), float(ts),
                sample_mass=float(sample_mass),
                evidence_weight=float(evidence_weight),
            )
        else:
            raise ValueError(
                "Deferred update must have 6 legacy fields, 7 fields with sample_mass, "
                "or 8 fields with sample_mass and evidence_weight"
            )
        self.count += 1

    def __len__(self):
        return self.count

    def __iter__(self):
        return iter(())

    def close(self):
        self.closed = True

    def __del__(self):
        self.close()


class HistoricalHomeView:
    def __init__(self, context, raw, adaptive_raw=None):
        self.context, self.raw = context, raw
        self.adaptive_raw = dict(adaptive_raw or {})
        self.home = RoomBeliefModel(context.options.get('home_model_half_life_days', 45), raw)
        self.stats = self.home.graph, self.home.dwell, self.home.calibration
        # Private replay only. One entry per source, discarded on reset.
        self.home.replay_terms = {}
        self.home.replay_adaptive_rows = {}
        self.adaptive = AdaptivePresenceModel(self.adaptive_raw)
        self.adaptive_cache = {}

    def reset(self):
        self.home = RoomBeliefModel(self.context.options.get('home_model_half_life_days', 45))
        self.home.graph, self.home.dwell, self.home.calibration = self.stats
        # Virtual ON/hysteresis is runtime-only. Calibration is durable/versioned, so
        # reset to the causal checkpoint and rebuild only runtime state from events.
        # Private replay only. One entry per source, discarded on reset.
        self.home.replay_terms = {}
        self.home.replay_adaptive_rows = {}
        self.adaptive = AdaptivePresenceModel(self.adaptive_raw)
        self.adaptive_cache = {}

    def observe_adaptive(self, area, ts):
        if not area:
            return
        self.context.prepare_home_reliability(self.home, area, ts)
        # Adaptive hysteresis consumes the forecast and raw sources, never
        # the diagnostic deep copies returned to external forecast callers.
        base = self.home.forecast(area, ts, include_evidence=False)
        self.context.augment_home_forecast(
            self.home, area, base, ts,
            presence_model=self.adaptive,
            cache=self.adaptive_cache,
        )

    def forecast(self, target, ts):
        area = self.context.area_for(target)
        self.context.prepare_home_reliability(self.home, area, ts)
        base = self.home.forecast(area, ts)
        return self.context.augment_home_forecast(
            self.home, area, base, ts,
            presence_model=self.adaptive,
            cache=self.adaptive_cache,
        )


class SQLiteTemporalTracker:
    """Causal, bounded-memory replay cursor with incremental forward advancement.

    0.14.24 rebuilt every selected entity with one indexed SQLite query per entity on
    every feature timestamp. On a Pi that turned one chronological replay into thousands
    of tiny SQLite reads and repeatedly reconstructed the same 64-sample histories.

    The 0.14.25 contract is:
    * first access / rewind -> one bounded bulk as-of rebuild per SQLite variable chunk;
    * forward access -> consume only rows in (current_ts, requested_ts];
    * same timestamp -> zero SQLite work;
    * room-belief reconstruction keeps the previous exact 30-second causal semantics,
      but seeds are fetched with one window query rather than one query per source;
    * at most 64 selected-input samples are retained per entity.

    Rewinds remain supported because overlapping agent dwells can ask for timestamps in
    different orders. A rewind is deliberately a bulk rebuild, never a forward cursor
    that would leak future state into an earlier sample.
    """

    HISTORY_SAMPLES = 64
    # Small chunks are intentional: on Raspberry Pi one large UNION query can hold a
    # CPU core/SQLite connection long enough to starve Ingress despite a good average
    # training duty cycle. Python already merges/sorts the bounded result afterwards.
    SQL_ENTITY_CHUNK = 32
    # Forward RoomBelief state only depends on the latest pre-window seed plus the exact
    # last 30 seconds of events. Scanning every home-source row across a multi-minute/hour
    # gap is therefore wasted work and can materialize hundreds of MB on chatty HA homes.
    # For a large jump, rebuild the exact as-of 30 s view instead of accumulating the gap.
    HOME_FORWARD_REBUILD_GAP_SECONDS = 60.0

    def __init__(self, store, watched, context, start, end, query_cache=None,
                 home_context_cache=None, context_cache_contract=None,
                 connection=None, ram_replay_index=None,
                 transition_edge_index=None, home_statistics=None, shared_archive=None):
        self._owns_connection = connection is None
        reader = getattr(store, "open_archive_reader", None)
        self.conn = connection if connection is not None else (
            reader() if reader is not None else open_archive_reader(store.path)
        )
        self.conn.row_factory = sqlite3.Row
        self.shared_archive = shared_archive
        self._shared_archive_reader = None
        self._shared_archive_unreadable = set()
        self._archive_received_index = bool(self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' "
            "AND name='idx_entity_history_received_ts' AND tbl_name='entity_history'").fetchone())
        context_options = dict(getattr(context, "options", {}) or {})
        # Keep the realtime/parent tracker at the historical 2 MB cache. Only an
        # isolated worker receives the larger effective value from its resource profile.
        sqlite_cache_mb = int(
            context_options.get("training_worker_effective_sqlite_cache_mb", 2) or 2
        )
        sqlite_cache_mb = max(2, min(64, sqlite_cache_mb))
        self.sqlite_cache_kib = sqlite_cache_mb * 1024
        self.conn.execute(f'PRAGMA cache_size=-{self.sqlite_cache_kib}')
        self.watched = sorted(set(watched or ()))
        self.context = context
        self.query_cache = query_cache
        self.home_context_cache = home_context_cache
        self.home_statistics = home_statistics
        self.ram_replay_index = ram_replay_index
        self.transition_edge_index = transition_edge_index
        self.context_cache_contract = str(
            context_cache_contract or "historical_home_context_v1"
        )
        self.start = float(start)
        self.end = float(end)
        self.home_entities = sorted(set(context.relevant_entities()))
        self.state_map = {}
        self.history = TemporalHistory(maxlen=self.HISTORY_SAMPLES)
        self.current_ts = None
        self._watched_rows = {}
        self._watched_entity_fingerprints = {}
        self.state_cache = ReplayStateCache()
        self._home_seed_rows = {}
        self._home_window_rows = []
        self._home_cache_ts = None
        self._last_home_context_cache_key = None
        self._closed = False
        self._metrics = {
            "advances": 0,
            "same_ts_hits": 0,
            "forward_advances": 0,
            "bulk_rebuilds": 0,
            "rewinds": 0,
            "sql_queries": 0,
            "rows_loaded": 0,
            "home_rebuilds": 0,
            "home_render_executes": 0,
            "home_context_cache_hits": 0,
            "home_context_cache_misses": 0,
            "home_cache_full_rebuilds": 0,
            "home_cache_forward_updates": 0,
            "home_gap_rebuilds": 0,
            "max_home_forward_gap_seconds": 0.0,
            "legacy_asof_queries_estimate": 0,
            "sqlite_cache_kib": int(self.sqlite_cache_kib),
            "shared_sqlite_connection": not self._owns_connection,
            "ram_index_lookups": 0,
            "ram_index_rows": 0,
            "ram_index_lookup_seconds": 0.0,
            "shared_history_lookups": 0,
            "shared_history_delta_pages": 0,
            "sqlite_fallback_lookups": 0,
            "sqlite_fallback_seconds": 0.0,
            "transition_edge_index_lookups": 0,
            "transition_edge_index_hits": 0,
            "transition_edge_index_fallbacks": 0,
            "transition_edge_cursor_rewinds": 0,
            "transition_edge_rows_applied": 0,
            "transition_edge_scan_rows_avoided_estimate": 0,
        }
        row = self._context_checkpoint("home_checkpoints", "model")
        checkpoint_raw = row[0] if row else None
        self._home_checkpoint_revision = (
            hashlib.sha256(str(checkpoint_raw).encode("utf-8")).hexdigest()[:16]
            if checkpoint_raw is not None else "none"
        )
        adaptive_row = self._context_checkpoint("adaptive_presence_checkpoints", "model_json")
        self.home_view = HistoricalHomeView(
            context, json.loads(checkpoint_raw) if checkpoint_raw else None,
            json.loads(adaptive_row[0]) if adaptive_row else None,
        )

    def _context_checkpoint(self, table, column):
        if self.shared_archive is not None:
            from training_snapshot import context_checkpoint_before

            self._metrics["sql_queries"] += 1
            return context_checkpoint_before(self.conn, table, self.start, self.shared_archive)
        try:
            row = self.conn.execute(
                f"SELECT {column} FROM {table} WHERE ts<? ORDER BY ts DESC LIMIT 1", (self.start,),
            ).fetchone()
        except sqlite3.OperationalError:
            return None
        self._metrics["sql_queries"] += 1
        return row

    @classmethod
    def _chunks(cls, entity_ids):
        ids = sorted(set(str(x) for x in (entity_ids or ()) if x))
        for offset in range(0, len(ids), cls.SQL_ENTITY_CHUNK):
            yield ids[offset:offset + cls.SQL_ENTITY_CHUNK]

    @staticmethod
    def _availability_time(row):
        value = row.get("_feature_received_time")
        if value is None:
            value = row.get("received_ts")
        if value is None:
            value = row.get("ts")
        return float(value or 0.0)

    @classmethod
    def _row_order(cls, row):
        # Feature vectors remain ordered on event time; receive time is a causal
        # availability tie-breaker. Legacy rows with unknown receive time fall back to ts.
        raw_id = row.get("id")
        received = cls._availability_time(row)
        try:
            return (float(row.get("ts") or 0.0), received, 0, int(raw_id))
        except (TypeError, ValueError):
            return (float(row.get("ts") or 0.0), received, 1, str(raw_id or ""))

    @classmethod
    def _home_causal_order(cls, row):
        raw_id = row.get("id")
        try:
            suffix = (0, int(raw_id))
        except (TypeError, ValueError):
            suffix = (1, str(raw_id or ""))
        return (cls._availability_time(row), float(row.get("ts") or 0.0), *suffix)

    def _fetch_rows(self, sql, params):
        if self.query_cache is not None:
            cached = self.query_cache.get(sql, params)
            if cached is not None:
                self._metrics["ram_query_hits"] = int(self._metrics.get("ram_query_hits") or 0) + 1
                return cached
        with closing(archive_query(self.conn, sql, params, snapshot=True)) as cursor:
            rows = [dict(row) for row in cursor.fetchall()]
        self._metrics["sql_queries"] += 1
        self._metrics["rows_loaded"] += len(rows)
        if self.query_cache is not None:
            self.query_cache.put(sql, params, rows)
        return rows

    def _shared_group(self, entities, lo, hi, *, latest):
        from archive_reads import bounded_archive_batch
        from sqlite_background import is_sqlite_corruption
        from storage import ARCHIVE_REPLAY_PAGE_BYTES
        from training_snapshot import shared_latest_page, shared_causal_history_page

        if not self.shared_archive or len(entities) < 4:
            return None
        path, boundary, scope = self.shared_archive
        if (not boundary.get('history_window') or hi > boundary['end_ts']
                or len(set(entities)) != len(entities)
                or any(e not in scope or e in self._shared_archive_unreadable for e in entities)):
            return None
        result = []
        try:
            if self._shared_archive_reader is None:
                self._shared_archive_reader = open_archive_reader(path)
            reader = self._shared_archive_reader
            if not latest and not hasattr(self, "_shared_receipt_index"):
                self._shared_receipt_index = bool(reader.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='index' "
                    "AND name='idx_entity_history_received_ts' AND tbl_name='entity_history'").fetchone())
            for i in range(0, len(entities), 32):
                group = entities[i:i+32]
                page = (shared_latest_page(reader, boundary, group, hi) if latest else
                        shared_causal_history_page(reader, boundary, group, lo, hi, limit=513,
                                                   receipt_index=self._shared_receipt_index))
                with page as cursor:
                    rows, extra = bounded_archive_batch(cursor, ARCHIVE_REPLAY_PAGE_BYTES, max_rows=512)
                self._metrics['sql_queries'] += 1
                if extra:
                    # Keep dense or oversized groups on the keyset path.
                    return None
                if not latest:
                    self._metrics['shared_history_delta_pages'] += 1
                    columns = ('id', 'entity_id', 'ts', 'received_ts', 'state', 'attributes_json',
                               'context_user_id', 'source')
                    rows = [{key: row[key] for key in columns} for row in rows]
                result.extend(rows)
                TRAINING_BUDGET.checkpoint('temporal_shared_group')
        except sqlite3.DatabaseError as exc:
            if not is_sqlite_corruption(exc):
                raise
            return None
        self._metrics['shared_history_lookups'] += len(entities)
        self._metrics['rows_loaded'] += len(result)
        return result, []

    def _shared_history_asof_rows(self, entity_ids, ts, count, *, since=None):
        from training_snapshot import shared_history_before

        if count == 1 and since is None:
            entity_ids = list(entity_ids)
            grouped = self._shared_group(entity_ids, ts, ts, latest=True)
            if grouped is not None:
                return grouped

        def read(connection, boundary, entity):
            return shared_history_before(connection, boundary, entity, ts, count, since=since)

        return self._read_shared_history(entity_ids, ts if since is None else since, ts, read)

    def _shared_history_delta_rows(self, entity_ids, lo, hi):
        from storage import ARCHIVE_REPLAY_PAGE_BYTES
        from training_snapshot import shared_history_delta_page

        if 0 < hi - lo <= 30.:
            entity_ids = list(entity_ids)
            grouped = self._shared_group(entity_ids, lo, hi, latest=False)
            if grouped is not None:
                return grouped

        def read(connection, boundary, entity):
            rows = []
            after = None
            while True:
                with shared_history_delta_page(connection, boundary, entity, lo, hi, after=after) as cursor:
                    page = bounded_archive_rows(cursor, ARCHIVE_REPLAY_PAGE_BYTES)
                self._metrics["sql_queries"] += 1
                self._metrics["shared_history_delta_pages"] += 1
                TRAINING_BUDGET.checkpoint("temporal_shared_delta_page")
                if not page:
                    return rows
                rows.extend(page)
                after = (page[-1]["ts"], page[-1]["id"])

        return self._read_shared_history(entity_ids, lo, hi, read, paged=True)

    def _read_shared_history(self, entity_ids, lo, hi, read, *, paged=False,
                             window_name="history_window", unreadable=None,
                             metric="shared_history_lookups"):
        if self.shared_archive is None:
            return [], entity_ids
        from sqlite_background import is_sqlite_corruption

        path, boundary, scoped_entities = self.shared_archive
        window = boundary.get(window_name) or {}
        if "start_ts" not in window or not lo <= hi <= boundary["end_ts"]:
            return [], entity_ids
        if unreadable is None:
            unreadable = self._shared_archive_unreadable
        result, remaining = [], []
        for entity in entity_ids:
            if entity not in scoped_entities or entity in unreadable:
                remaining.append(entity)
                continue
            try:
                if self._shared_archive_reader is None:
                    self._shared_archive_reader = open_archive_reader(path)
                rows = read(self._shared_archive_reader, boundary, entity)
            except sqlite3.DatabaseError as exc:
                if not is_sqlite_corruption(exc):
                    raise
                unreadable.add(entity)
                remaining.append(entity)
            else:
                result.extend(rows)
                self._metrics[metric] += 1
                if not paged:
                    self._metrics["sql_queries"] += 1
                self._metrics["rows_loaded"] += len(rows)
            TRAINING_BUDGET.checkpoint("temporal_shared_before_query")
        return result, remaining

    def _sqlite_base_bulk_before(self, entity_ids, ts, count):
        """Last count rows per entity using indexed LIMIT subqueries."""
        count = max(1, int(count))
        result, entity_ids = self._shared_history_asof_rows(entity_ids, ts, count)
        for ids in self._chunks(entity_ids):
            parts, params = [], []
            for eid in ids:
                parts.append(
                    "SELECT * FROM ("
                    "SELECT id,entity_id,ts,received_ts,state,attributes_json,context_user_id,source "
                    "FROM entity_history WHERE entity_id=? AND ts<=? "
                    "AND COALESCE(received_ts,ts)<=? "
                    "ORDER BY ts DESC,id DESC LIMIT ?)"
                )
                params.extend([eid, float(ts), float(ts), count])
            if not parts:
                continue
            sql = " UNION ALL ".join(parts)
            result.extend(self._fetch_rows(sql, params))
            TRAINING_BUDGET.checkpoint("temporal_before_query")
        result.sort(key=self._row_order)
        return result

    def _sqlite_base_interval_rows(self, entity_ids, lo, hi, per_entity_limit=None):
        if float(hi) <= float(lo):
            return []
        if per_entity_limit is None:
            result, entity_ids = self._shared_history_delta_rows(entity_ids, float(lo), float(hi))
        else:
            result, entity_ids = self._shared_history_asof_rows(
                entity_ids, float(hi), max(1, int(per_entity_limit)), since=float(lo),
            )
        columns = "id,entity_id,ts,received_ts,state,attributes_json,context_user_id,source"
        # The late-receipt branch must seek by receipt time, not scan the entire
        # old entity prefix. Reuse the existing index; no schema/disk growth.
        late_table = "entity_history" + (
            " INDEXED BY idx_entity_history_received_ts" if self._archive_received_index else "")
        for ids in self._chunks(entity_ids):
            marks = ",".join("?" for _ in ids)
            if per_entity_limit is None:
                sql = (
                    f"SELECT {columns} "
                    f"FROM entity_history WHERE entity_id IN ({marks}) "
                    "AND ts>? AND ts<=? AND COALESCE(received_ts,ts)<=? "
                    "UNION ALL "
                    f"SELECT {columns} FROM {late_table} WHERE entity_id IN ({marks}) "
                    "AND ts<=? AND received_ts>? AND received_ts<=? ORDER BY ts,id"
                )
                params = [*ids, float(lo), float(hi), float(hi),
                          *ids, float(lo), float(lo), float(hi)]
            else:
                limit = max(1, int(per_entity_limit))
                parts, params = [], []
                for eid in ids:
                    # Each disjoint branch may contribute to the final newest K rows.
                    # Keep its newest K, then merge with the original SQL ts/id order.
                    parts.extend([
                        f"SELECT * FROM (SELECT {columns} FROM entity_history WHERE entity_id=? "
                        "AND ts>? AND ts<=? AND COALESCE(received_ts,ts)<=? "
                        "ORDER BY ts DESC,id DESC LIMIT ?)",
                        f"SELECT * FROM (SELECT {columns} FROM {late_table} WHERE entity_id=? "
                        "AND ts<=? AND received_ts>? AND received_ts<=? "
                        "ORDER BY ts DESC,id DESC LIMIT ?)"])
                    params.extend([eid, float(lo), float(hi), float(hi), limit,
                                   eid, float(lo), float(lo), float(hi), limit])
                sql = " UNION ALL ".join(parts)
            rows = self._fetch_rows(sql, params)
            if per_entity_limit is not None:
                grouped = defaultdict(list)
                for row in rows:
                    grouped[row['entity_id']].append(row)
                rows = [row for group in grouped.values()
                        for row in sorted(group, key=lambda r: (float(r['ts']), int(r['id'])))[-limit:]]
            result.extend(rows)
            TRAINING_BUDGET.checkpoint("temporal_forward_query")
        result.sort(key=self._row_order)
        return result


    def _base_bulk_before(self, entity_ids, ts, count):
        if self.ram_replay_index is None:
            return self._sqlite_base_bulk_before(entity_ids, ts, count)

        started = time.perf_counter()
        rows, fallback = self.ram_replay_index.bulk_before(
            entity_ids, float(ts), int(count)
        )
        self._metrics["ram_index_lookups"] += 1
        self._metrics["ram_index_rows"] += len(rows)
        self._metrics["ram_index_lookup_seconds"] += time.perf_counter() - started

        if fallback:
            fallback_started = time.perf_counter()
            rows.extend(self._sqlite_base_bulk_before(fallback, ts, count))
            self._metrics["sqlite_fallback_lookups"] += 1
            self._metrics["sqlite_fallback_seconds"] += (
                time.perf_counter() - fallback_started
            )
        rows.sort(key=self._row_order)
        return rows

    def _base_interval_rows(self, entity_ids, lo, hi, per_entity_limit=None):
        if self.ram_replay_index is None:
            return self._sqlite_base_interval_rows(
                entity_ids, lo, hi, per_entity_limit=per_entity_limit
            )

        started = time.perf_counter()
        rows, fallback = self.ram_replay_index.interval_rows(
            entity_ids, float(lo), float(hi),
            per_entity_limit=per_entity_limit,
        )
        self._metrics["ram_index_lookups"] += 1
        self._metrics["ram_index_rows"] += len(rows)
        self._metrics["ram_index_lookup_seconds"] += time.perf_counter() - started

        if fallback:
            fallback_started = time.perf_counter()
            rows.extend(self._sqlite_base_interval_rows(
                fallback, lo, hi, per_entity_limit=per_entity_limit
            ))
            self._metrics["sqlite_fallback_lookups"] += 1
            self._metrics["sqlite_fallback_seconds"] += (
                time.perf_counter() - fallback_started
            )
        rows.sort(key=self._row_order)
        return rows

    def _compact_rows(self, rows, count):
        """Base archive has unique IDs; subclasses may merge additional observation rows."""
        unique = {}
        for row in rows:
            unique[str(row.get("id"))] = row
        ordered = sorted(unique.values(), key=self._row_order)
        return ordered[-max(1, int(count)):]

    def _bulk_before(self, entity_ids, ts, count=HISTORY_SAMPLES):
        return self._base_bulk_before(entity_ids, ts, count)

    def _interval_rows(self, entity_ids, lo, hi):
        # Only the final bounded history per selected input can affect features at hi.
        return self._base_interval_rows(
            entity_ids, lo, hi, per_entity_limit=self.HISTORY_SAMPLES
        )

    def _home_seed_interval_rows(self, entity_ids, lo, hi):
        # Seed advancement follows the same source contract as _bulk_before(). The base
        # tracker has only entity_history; observation-contract subclasses add their fast
        # received-time journal here so the moving t-30 seed remains exact.
        # Only the newest eligible row per entity can replace the prior seed.
        return self._base_interval_rows(entity_ids, lo, hi, per_entity_limit=1)

    def _home_interval_rows(self, entity_ids, lo, hi):
        # Deliberately raw archive only. Observation-contract v12 historically augmented
        # the as-of seed with its fast journal but replayed the recent home window from
        # entity_history. Keep that semantic boundary unchanged.
        return self._base_interval_rows(entity_ids, lo, hi, per_entity_limit=None)

    def _before(self, eid, ts, count=HISTORY_SAMPLES):
        # Compatibility surface for transition queries and Teach. The implementation is
        # now the same bulk path used by replay, even for a single entity.
        rows = self._bulk_before([eid], float(ts), int(count))
        return self._compact_rows(rows, count)

    @classmethod
    def _feature_rows_fingerprint(cls, rows):
        return ExactFeatureRowsRevision(
            cls._home_row_fingerprint(row)
            for row in (rows or ())
        )

    def _set_entity_rows(self, eid, rows):
        compact = self._compact_rows(rows, self.HISTORY_SAMPLES)
        if compact:
            self._watched_rows[eid] = compact
            # Compute the cryptographic row fingerprint lazily only if feature snapshot
            # reuse actually asks for a revision. Cache-disabled replay therefore keeps
            # the 0.14.112 tracker cost.
            self._watched_entity_fingerprints[eid] = None
            dq = deque(maxlen=self.HISTORY_SAMPLES)
            for row in compact:
                sample = (float(row["ts"]), self.state_cache.state(row))
                if dq and abs(float(dq[-1][0]) - sample[0]) < 1e-6:
                    dq[-1] = sample
                else:
                    dq.append(sample)
            self.history.samples[eid] = dq
            self.state_map[eid] = dq[-1][1]
        else:
            self._watched_rows.pop(eid, None)
            self._watched_entity_fingerprints.pop(eid, None)
            self.history.samples.pop(eid, None)
            self.state_map.pop(eid, None)

    def _rebuild_watched(self, ts):
        rows = self._bulk_before(self.watched, ts, self.HISTORY_SAMPLES)
        grouped = defaultdict(list)
        for row in rows:
            grouped[row["entity_id"]].append(row)
        self.state_map = {}
        self.history = TemporalHistory(maxlen=self.HISTORY_SAMPLES)
        self._watched_rows = {}
        for eid in self.watched:
            self._set_entity_rows(eid, grouped.get(eid, ()))
            # Preserve the 0.14.18 cooperative boundary while eliminating its N+1 SQL.
            TRAINING_BUDGET.checkpoint("temporal_watched_entity")

    def _forward_watched(self, lo, hi):
        rows = self._interval_rows(self.watched, lo, hi)
        grouped = defaultdict(list)
        for row in rows:
            grouped[row["entity_id"]].append(row)
        for eid, new_rows in grouped.items():
            self._set_entity_rows(eid, list(self._watched_rows.get(eid, ())) + new_rows)
            TRAINING_BUDGET.checkpoint("temporal_watched_entity")

    @staticmethod
    def _home_row_fingerprint(row):
        return (
            str(row.get("entity_id") or ""),
            str(row.get("id") or ""),
            float(row.get("ts") or 0.0),
            float(row.get("_feature_received_time") or row.get("ts") or 0.0),
            str(row.get("state") or ""),
            str(row.get("attributes_json") or ""),
            str(row.get("source") or ""),
            str(row.get("quality") or ""),
        )

    def _historical_context_cache_key(self, ts):
        if self.home_context_cache is None:
            return None
        ts = float(ts)
        digest = hashlib.blake2b(digest_size=16)
        event_watermark = 0.0
        received_watermark = 0.0

        for eid in sorted(self._home_seed_rows):
            row = self._home_seed_rows[eid]
            item = self._home_row_fingerprint(row)
            digest.update(repr(("seed", item)).encode("utf-8"))
            event_watermark = max(event_watermark, float(item[2]))
            received_watermark = max(received_watermark, float(item[3]))
        for row in sorted(self._home_window_rows, key=self._home_causal_order):
            event_ts = float(row["ts"])
            received_ts = self._availability_time(row)
            if event_ts > ts or received_ts > ts:
                continue
            item = self._home_row_fingerprint(row)
            digest.update(repr(("window", item)).encode("utf-8"))
            event_watermark = max(event_watermark, event_ts)
            received_watermark = max(received_watermark, received_ts)

        reliability = getattr(self.context, "semantic_reliability", None)
        reliability_revision = int(getattr(reliability, "revision", 0) or 0)
        topology_revision = int(getattr(self.context, "registry_revision", 0) or 0)
        return (
            "historical_home_context_v2_causal_receive",
            self.context_cache_contract,
            type(self).__name__,
            ts,
            event_watermark,
            received_watermark,
            topology_revision,
            reliability_revision,
            self._home_checkpoint_revision,
            int(RoomBeliefModel.VERSION),
            int(getattr(RoomBeliefModel, "TIME_CONTRACT_VERSION", 1) or 1),
            int(AdaptivePresenceModel.VERSION),
            tuple(self.home_entities),
            digest.hexdigest(),
        )

    def _render_home_cache(self, ts):
        """Render the exact 30-second causal Room Belief view from cached rows.

        Event time controls evidence freshness. Receive time controls when evidence may
        affect movement/transition hypotheses. A late packet therefore cannot leak into
        an as-of replay before it was locally available.
        """
        ts = float(ts)
        view = self.home_view
        if self.home_statistics is not None:
            view.stats = self.home_statistics.statistics_at(ts, cursor=id(self))
            view.home.graph, view.home.dwell, view.home.calibration = view.stats
            self._home_checkpoint_revision = self.home_statistics.identity
        self._metrics["home_rebuilds"] += 1
        cache_key = self._historical_context_cache_key(ts)
        self._last_home_context_cache_key = cache_key
        if cache_key is not None:
            snapshot = self.home_context_cache.get(cache_key)
            if snapshot is not None:
                snapshot.restore(view)
                self.history.home_context = view
                self._metrics["home_context_cache_hits"] += 1
                return
            self._metrics["home_context_cache_misses"] += 1

        self._metrics["home_render_executes"] += 1
        view.reset()
        cutoff = ts - 30.0
        ids = self.home_entities
        seeded_areas = set()

        for eid in ids:
            row = self._home_seed_rows.get(eid)
            if row is not None:
                event_ts = float(row["ts"])
                received_ts = self._availability_time(row)
                if event_ts <= cutoff and received_ts <= cutoff:
                    st = self.state_cache.state(row)
                    area = self.context.area_for(eid)
                    view.home.observe(
                        eid, area, self.context.sensor_probability(eid, st),
                        received_ts, learn=False,
                        evidence=self.context.evidence_metadata(eid),
                        event_ts=event_ts, received_ts=received_ts,
                    )
                    if area:
                        seeded_areas.add(area)
            TRAINING_BUDGET.checkpoint("temporal_home_seed")

        view.home.reset_movement_state()
        for area in sorted(seeded_areas):
            view.observe_adaptive(area, cutoff)

        for row in sorted(self._home_window_rows, key=self._home_causal_order):
            event_ts = float(row["ts"])
            received_ts = self._availability_time(row)
            if event_ts > ts or received_ts > ts:
                continue
            if event_ts <= cutoff and received_ts <= cutoff:
                continue
            eid = row["entity_id"]
            area = self.context.area_for(eid)
            probability = self.context.sensor_probability(eid, self.state_cache.state(row))
            view.home.observe(
                eid, area, probability, received_ts,
                learn=False, evidence=self.context.evidence_metadata(eid),
                event_ts=event_ts, received_ts=received_ts,
            )
            self.context.calibrate_adaptive_from_home_event(
                view.home, view.adaptive, eid, area, probability, event_ts, received_ts
            )
            view.observe_adaptive(area, received_ts)
            TRAINING_BUDGET.checkpoint("temporal_home_event")

        self.history.home_context = view
        if cache_key is not None:
            self.home_context_cache.put(
                cache_key, HistoricalContextSnapshot.capture(view)
            )

    def _rebuild_home_cache(self, ts):
        cutoff = float(ts) - 30.0
        ids = self.home_entities
        seeds = self._bulk_before(ids, cutoff, 1) if ids else []
        self._home_seed_rows = {row["entity_id"]: row for row in seeds}
        self._home_window_rows = (
            self._home_interval_rows(ids, cutoff, ts) if ids else []
        )
        self._home_window_rows.sort(key=self._row_order)
        self._home_cache_ts = float(ts)
        self._metrics["home_cache_full_rebuilds"] += 1
        self._render_home_cache(ts)

    def _forward_home_cache(self, lo, hi):
        """Advance the exact 30-second Room Belief view with bounded peak memory.

        A long forward jump does not need every intermediate home-source event. The final
        causal view is completely determined by one latest row per source at hi-30 s and
        raw events in (hi-30 s, hi]. For gaps above the bounded incremental threshold,
        rebuild that exact view directly. This is semantically equivalent to advancing
        through the entire gap, but prevents one unbounded SQLite fetch/list allocation.
        """
        lo, hi = float(lo), float(hi)
        gap = max(0.0, hi - lo)
        self._metrics["max_home_forward_gap_seconds"] = max(
            float(self._metrics.get("max_home_forward_gap_seconds") or 0.0), gap
        )
        if gap > float(self.HOME_FORWARD_REBUILD_GAP_SECONDS):
            self._metrics["home_gap_rebuilds"] += 1
            self._rebuild_home_cache(hi)
            TRAINING_BUDGET.checkpoint("temporal_home_gap_rebuild")
            return

        ids = self.home_entities
        old_cutoff = lo - 30.0
        cutoff = hi - 30.0
        new_rows = (
            self._home_interval_rows(ids, lo, hi) if ids and float(hi) > float(lo) else []
        )
        seed_advances = (
            self._home_seed_interval_rows(ids, old_cutoff, cutoff)
            if ids and cutoff > old_cutoff else []
        )
        combined = list(self._home_window_rows)
        combined.extend(new_rows)
        combined.sort(key=self._home_causal_order)

        retained = []
        seeds = dict(self._home_seed_rows)
        for row in sorted(seed_advances, key=self._row_order):
            previous = seeds.get(row["entity_id"])
            if previous is None or self._row_order(row) >= self._row_order(previous):
                seeds[row["entity_id"]] = row
            TRAINING_BUDGET.checkpoint("temporal_home_seed_advance")
        for row in combined:
            received_ts = self._availability_time(row)
            if float(row["ts"]) <= cutoff and received_ts <= cutoff:
                # A row becomes a seed only after it was causally available by cutoff.
                previous = seeds.get(row["entity_id"])
                if previous is None or self._row_order(row) >= self._row_order(previous):
                    seeds[row["entity_id"]] = row
            else:
                retained.append(row)
            TRAINING_BUDGET.checkpoint("temporal_home_cache_advance")

        self._home_seed_rows = seeds
        self._home_window_rows = retained
        self._home_cache_ts = float(hi)
        self._metrics["home_cache_forward_updates"] += 1
        self._render_home_cache(hi)

    def advance(self, ts):
        ts = min(float(ts), self.end)
        TRAINING_BUDGET.checkpoint("temporal_advance_start")
        self._metrics["advances"] += 1

        if self.current_ts is not None and abs(ts - float(self.current_ts)) <= 1e-9:
            self._metrics["same_ts_hits"] += 1
            TRAINING_BUDGET.checkpoint("temporal_advance_done")
            return

        # Approximate the old query count for on-device diagnostics: one selected-input
        # query per watched entity, one seed query per home source, plus one recent-window
        # query. Edge lookups are intentionally excluded from both sides.
        self._metrics["legacy_asof_queries_estimate"] += (
            len(self.watched) + len(self.home_entities) + (1 if self.home_entities else 0)
        )

        previous_ts = self.current_ts
        if previous_ts is None:
            self._metrics["bulk_rebuilds"] += 1
            self._rebuild_watched(ts)
            self._rebuild_home_cache(ts)
        elif ts > float(previous_ts):
            self._metrics["forward_advances"] += 1
            self._forward_watched(float(previous_ts), ts)
            self._forward_home_cache(float(previous_ts), ts)
        else:
            self._metrics["rewinds"] += 1
            self._metrics["bulk_rebuilds"] += 1
            self._rebuild_watched(ts)
            self._rebuild_home_cache(ts)
        self.current_ts = ts
        TRAINING_BUDGET.checkpoint("temporal_advance_done")


    def feature_snapshot_revision(self, entity_ids, ts):
        """Exact causal revision token for cross-tracker feature-cache reuse."""
        ts = min(float(ts), self.end)
        if self.current_ts is None or abs(float(self.current_ts) - ts) > 1e-9:
            self.advance(ts)
        ids = sorted(set(str(eid) for eid in (entity_ids or ()) if eid))
        entity_revisions = []
        for eid in ids:
            fingerprint = self._watched_entity_fingerprints.get(eid)
            if (
                fingerprint is None
                and eid in self._watched_rows
            ):
                fingerprint = self._feature_rows_fingerprint(
                    self._watched_rows.get(eid) or ()
                )
                self._watched_entity_fingerprints[eid] = fingerprint
            entity_revisions.append((eid, fingerprint))
        return (
            "historical_feature_source_v1",
            self.context_cache_contract,
            type(self).__name__,
            round(ts, 9),
            self._last_home_context_cache_key,
            tuple(entity_revisions),
        )

    def _edges(self, eid, lo, hi):
        with archive_read_snapshot(self.conn):
            previous = self._before(eid, lo, 1)
            rows = self._base_interval_rows([eid], lo, hi, per_entity_limit=None)
        prev = state_scalar(self.state_cache.state(previous[-1])) if previous else None
        for row in rows:
            cur = state_scalar(self.state_cache.state(row))
            if prev is not None and cur is not None:
                if cur > .25 and prev <= .25:
                    yield row["ts"], True
                elif cur < -.25 and prev >= -.25:
                    yield row["ts"], False
            prev = cur
            TRAINING_BUDGET.checkpoint("temporal_edge_scan")

    def directional_transition_before(self, eid, at_ts, positive, window):
        latest = None
        for ts, direction in self._edges(eid, float(at_ts) - float(window), at_ts):
            if direction == positive:
                latest = ts
        return latest

    def first_directional_transition_after(self, eid, start, end, positive):
        for ts, direction in self._edges(eid, start, end):
            if direction == positive:
                return ts
        return None

    def observation_known_between(self, entity_ids, start, end):
        """Bounded negative-evidence gate; a sensing gap is never proof of absence."""
        ids = sorted(set(entity_ids or ()))
        if not ids:
            return False
        rows = self._base_interval_rows(ids, float(start), float(end), per_entity_limit=4097)
        counts = {}
        for row in rows:
            eid = str(row["entity_id"])
            counts[eid] = counts.get(eid, 0) + 1
            if (counts[eid] > 4096
                    or str(row.get("state") or "").lower() in ("unknown", "unavailable", "none", "")
                    or state_scalar(self.state_cache.state(row)) is None):
                return False
        return True

    def stats(self):
        out = dict(self._metrics)
        legacy = int(out.get("legacy_asof_queries_estimate") or 0)
        actual = int(out.get("sql_queries") or 0)
        out.update({
            "current_ts": self.current_ts,
            "watched_entities": len(self.watched),
            "home_entities": len(self.home_entities),
            "home_window_rows": len(self._home_window_rows),
            "home_seed_entities": len(self._home_seed_rows),
            "history_samples_per_entity": self.HISTORY_SAMPLES,
            "decoded_state_cache": self.state_cache.status(),
            "home_context_cache_enabled": self.home_context_cache is not None,
            "context_cache_contract": self.context_cache_contract,
            "ram_replay_index_enabled": self.ram_replay_index is not None,
            "ram_replay_index_contract": (
                getattr(self.ram_replay_index, "CONTRACT", None)
                if self.ram_replay_index is not None else None
            ),
            "transition_edge_index_enabled": self.transition_edge_index is not None,
            "transition_edge_index_contract": (
                getattr(self.transition_edge_index, "CONTRACT", None)
                if self.transition_edge_index is not None else None
            ),
            "query_reduction_ratio": (
                max(0.0, 1.0 - (actual / legacy)) if legacy > 0 else None
            ),
        })
        return out

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.state_cache.clear()
        if self._shared_archive_reader is not None:
            self._shared_archive_reader.close()
            self._shared_archive_reader = None
        if self._owns_connection:
            try:
                self.conn.close()
            except Exception:
                pass

    def __del__(self):
        self.close()

