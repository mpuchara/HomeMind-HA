"""Read the same archive rows through a table scan if an index is corrupt."""
from contextlib import closing, contextmanager
from pathlib import Path
import math
import re
import sqlite3
import sys

from sqlite_background import is_sqlite_corruption


_TABLE = re.compile(
    r"\bFROM\s+entity_history\b(?:\s+INDEXED\s+BY\s+\w+)?",
    re.IGNORECASE,
)
_fallback_reported = False


class ArchiveReadCursor:
    def __init__(self, connection, sql, parameters, *, snapshot=False):
        self.connection = connection
        self.sql = sql
        self.parameters = tuple(parameters)
        self.delivered = 0
        self.retried = False
        self.cursor = None
        self.revision = None
        self.owns_snapshot = snapshot and not connection.in_transaction
        try:
            if self.owns_snapshot:
                connection.execute("BEGIN")
                connection.execute("SELECT rootpage FROM sqlite_master LIMIT 1").fetchone()
            self.revision = self._revision()
            self.cursor = connection.execute(sql, self.parameters)
        except sqlite3.DatabaseError as exc:
            if self.revision is None:
                self.close()
                raise
            try:
                self._retry(exc)
            except BaseException:
                self.close()
                raise

    def _revision(self):
        return (
            self.connection.execute("PRAGMA data_version").fetchone()[0],
            self.connection.total_changes,
        )

    def _retry(self, error):
        global _fallback_reported
        if self.retried or not is_sqlite_corruption(error):
            raise error
        if self.cursor is not None:
            self.cursor.close()
        # A resumed query must see the same archive as the rows already returned.
        # Otherwise its offset could omit a newly inserted row or repeat a row.
        if self._revision() != self.revision:
            raise error
        sql = _TABLE.sub("FROM entity_history NOT INDEXED", self.sql)
        if sql == self.sql or "NOT INDEXED NOT INDEXED" in sql.upper():
            raise error
        if self.delivered and not re.search(r"\bORDER\s+BY\b", self.sql, re.IGNORECASE):
            raise error
        self.retried = True
        if not _fallback_reported:
            print("[history] SQLite archive read failed; retrying the same query without indexes", flush=True)
            _fallback_reported = True
        self.cursor = self.connection.execute(sql, self.parameters)
        if self._revision() != self.revision:
            self.cursor.close()
            raise error
        remaining = self.delivered
        while remaining:
            batch = self.cursor.fetchmany(min(256, remaining))
            if not batch:
                raise error
            remaining -= len(batch)

    def _fetch(self, method, *args):
        try:
            try:
                result = getattr(self.cursor, method)(*args)
            except sqlite3.DatabaseError as exc:
                self._retry(exc)
                result = getattr(self.cursor, method)(*args)
        except BaseException:
            self.close()
            raise
        self.delivered += (int(result is not None) if method == "fetchone" else len(result))
        if self.owns_snapshot and (method == "fetchall" or not result):
            self.close()
        return result

    def fetchone(self):
        return self._fetch("fetchone")

    def fetchmany(self, size=256):
        return self._fetch("fetchmany", size)

    def fetchall(self):
        return self._fetch("fetchall")

    def __iter__(self):
        return self

    def __next__(self):
        row = self.fetchone()
        if row is None:
            raise StopIteration
        return row

    def close(self):
        if self.cursor is not None:
            self.cursor.close()
        if self.owns_snapshot:
            self.connection.rollback()
            self.owns_snapshot = False


def archive_query(connection, sql, parameters=(), *, snapshot=False):
    if not sql.lstrip().upper().startswith("SELECT") or not _TABLE.search(sql):
        return connection.execute(sql, parameters)
    return ArchiveReadCursor(connection, sql, parameters, snapshot=snapshot)

@contextmanager
def archive_read_snapshot(connection):
    """Keep related reads in one snapshot without retaining it during replay."""
    owns_snapshot = not connection.in_transaction
    if owns_snapshot:
        connection.execute("BEGIN")
    try:
        yield
    finally:
        if owns_snapshot:
            connection.rollback()


def install_replay_segment(connection, segment):
    """Expose the worker's segment through connection-local views."""
    lo, hi = map(float, segment)
    if not math.isfinite(lo) or not math.isfinite(hi) or hi < lo:
        raise ValueError("Invalid replay segment bounds")
    connection.execute("PRAGMA temp_store=MEMORY")
    catalog = {row[0]: row[1] for row in connection.execute(
        "SELECT name,type FROM main.sqlite_master WHERE name IN "
        "('recovery_rows','recovery_observation_rows','home_checkpoints','adaptive_presence_checkpoints')"
    )}
    if catalog.get("recovery_rows") != "table":
        raise RuntimeError("Replay segment requires a recovered archive")
    connection.execute(
        f"CREATE TEMP VIEW entity_history AS SELECT * FROM main.recovery_rows "
        f"WHERE ts BETWEEN {lo!r} AND {hi!r} AND (received_ts IS NULL OR received_ts<={hi!r})"
    )
    if catalog.get("recovery_observation_rows") == "table":
        connection.execute(
            f"CREATE TEMP VIEW feature_observation_events AS SELECT * FROM main.recovery_observation_rows "
            f"WHERE event_time BETWEEN {lo!r} AND {hi!r} AND received_time<={hi!r}"
        )
    for table in ("home_checkpoints", "adaptive_presence_checkpoints"):
        if table in catalog:
            connection.execute(f"CREATE TEMP VIEW {table} AS SELECT * FROM main.{table} WHERE 0")


def install_recorder_segment(connection, segment, path, boundary, entities, targets, seeds):
    """Project a verified Recorder-gap segment from the read-only source."""
    floor = float(boundary['history_window']['start_ts'])
    end = float(boundary['end_ts'])
    lo, hi = map(float, segment) if segment is not None else (floor, end)
    if not all(math.isfinite(value) for value in (floor, end, lo, hi)) or hi < lo:
        raise ValueError('Invalid Recorder replay bounds')
    connection.execute('PRAGMA temp_store=MEMORY')
    connection.execute('ATTACH DATABASE ? AS recorder_source', (Path(path).resolve().as_uri() + '?mode=ro',))
    cache = connection.execute('PRAGMA main.cache_size').fetchone()[0]
    cache_kib = (-cache if cache < 0 else cache * connection.execute('PRAGMA main.page_size').fetchone()[0] // 1024)
    source_kib = max(1, cache_kib // 4)
    connection.execute(f'PRAGMA main.cache_size=-{max(1, cache_kib - source_kib)}')
    connection.execute(f'PRAGMA recorder_source.cache_size=-{source_kib}')
    connection.execute('''CREATE TEMP TABLE recorder_scope(
        entity_id TEXT PRIMARY KEY, is_target INTEGER, seed_ts REAL, seed_id INTEGER) WITHOUT ROWID''')
    connection.executemany('INSERT INTO recorder_scope VALUES(?,?,?,?)',
                           [(entity, entity in targets, *(seeds.get(entity) or (None, None))) for entity in entities])
    upper = int(boundary['tables']['entity_history']['upper'])
    receipt_bound = '' if segment is None else f'AND (h.received_ts IS NULL OR h.received_ts<={hi!r})'
    seed_bound = '' if segment is None else f'AND h.ts BETWEEN {lo!r} AND {hi!r} {receipt_bound}'
    connection.execute(f'''CREATE TEMP VIEW recovery_rows AS
        SELECT h.* FROM temp.recorder_scope s CROSS JOIN recorder_source.entity_history h
        WHERE h.entity_id=s.entity_id AND h.id<={upper}
          AND h.ts BETWEEN {max(floor, lo)!r} AND {min(end, hi)!r} {receipt_bound}
        UNION ALL SELECT h.* FROM temp.recorder_scope s CROSS JOIN recorder_source.entity_history h
        WHERE h.id=s.seed_id AND h.entity_id=s.entity_id AND h.id<={upper} {seed_bound}''')
    if segment is not None:
        connection.execute('CREATE TEMP VIEW entity_history AS SELECT * FROM temp.recovery_rows')
        feature_fence = boundary['tables'].get('feature_observation_events')
        if feature_fence is not None:
            feature_upper = int(feature_fence['upper'])
            connection.execute(f'''CREATE TEMP VIEW feature_observation_events AS
                SELECT f.* FROM temp.recorder_scope s CROSS JOIN recorder_source.feature_observation_events f
                WHERE f.entity_id=s.entity_id AND f.rowid<={feature_upper}
                  AND f.event_time BETWEEN {max(floor, lo)!r} AND {min(end, hi)!r} AND f.received_time<={hi!r}''')
        for table in ('provenance_events', 'provenance_history_links'):
            if table in boundary['tables']:
                provenance_upper = int(boundary['tables'][table]['upper'])
                connection.execute(f'''CREATE TEMP VIEW {table} AS
                    SELECT p.* FROM temp.recorder_scope s CROSS JOIN recorder_source.{table} p
                    WHERE s.is_target=1 AND p.entity_id=s.entity_id AND p.rowid<={provenance_upper}
                      AND (p.event_time BETWEEN {floor!r} AND {end!r} OR p.event_time=s.seed_ts)''')
        connection.execute('CREATE TEMP VIEW home_checkpoints(ts,model) AS SELECT NULL,NULL WHERE 0')
        connection.execute('CREATE TEMP VIEW adaptive_presence_checkpoints(ts,model_json) AS SELECT NULL,NULL WHERE 0')
    connection.commit()  # The scope insert only opened a TEMP transaction.


def open_archive_reader(path, *, segment=None):
    connection = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro",
                                 uri=True, timeout=30)
    connection.row_factory = sqlite3.Row
    try:
        if segment is not None:
            install_replay_segment(connection, segment)
        return connection
    except BaseException:
        connection.close()
        raise


def bounded_archive_batch(cursor, max_bytes, *, max_rows=None):
    """Return bounded rows and whether one additional row was read ahead."""
    page = []
    used = 0
    for record in cursor:
        row = dict(record)
        size = sys.getsizeof(row) + sum(sys.getsizeof(value) for value in row.values())
        if (max_rows is not None and len(page) == max_rows) or (page and used + size > max_bytes):
            return page, True
        page.append(row)
        used += size
    return page, False


def bounded_archive_rows(cursor, max_bytes):
    """Materialize a byte-bounded page with at most one row read-ahead."""
    return bounded_archive_batch(cursor, max_bytes)[0]


def archive_page(connection, sql, parameters, max_bytes):
    with closing(archive_query(connection, sql, parameters, snapshot=True)) as cursor:
        return bounded_archive_rows(cursor, max_bytes)
