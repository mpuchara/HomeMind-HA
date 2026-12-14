"""Durable ingestion boundaries without retaining a WAL reader.

Only the parent installs the small mutation ledger. Workers read payloads through
short autocommit statements. Inserts above the captured rowid boundary belong to
the next training input. Updates/deletes/reused ids in a fenced prefix invalidate
it, including between processes or across a crash. No original payload is changed.
"""
import hashlib
import json
import math
import sqlite3
import uuid
from collections import Counter
from contextlib import closing, contextmanager
from pathlib import Path

from archive_reads import archive_read_snapshot, open_archive_reader
from sqlite_background import is_sqlite_corruption

ENTITY_PREFIX_TABLES = {'entity_history':'ts', 'feature_observation_events':'event_time',
                        'provenance_events':'event_time', 'provenance_history_links':'event_time'}
FEATURE_EVENTS = 'feature_observation_events'
FEATURE_FENCES = '__training_feature_windows'
HISTORY_EVENTS = 'entity_history'
HISTORY_FENCES = '__training_history_windows'
WINDOWS = {FEATURE_EVENTS: ('feature', FEATURE_FENCES), HISTORY_EVENTS: ('history', HISTORY_FENCES)}
CONTEXT_CHECKPOINTS = {'home_checkpoints': 'model', 'adaptive_presence_checkpoints': 'model_json'}
REPLAY_PAYLOAD_TABLES = frozenset(CONTEXT_CHECKPOINTS) | {
    HISTORY_EVENTS, FEATURE_EVENTS, 'provenance_events', 'provenance_history_links',
}


class TrainingInputChanged(RuntimeError):
    def __init__(self, table, reason):
        self.table = table
        super().__init__(f'Training input prefix changed: {table}; {reason}; previous model retained')


class SharedTrainingPayloadGuard:
    """Require the verified worker projections for shared training inputs."""

    def __init__(self, experience_source=None, *, segment_source=None, damaged_archive=False):
        self.denied_table = None
        self.experience_source = experience_source
        self.segment_source = segment_source
        self.damaged_archive = damaged_archive

    def install(self, connection, *, segment=None, include_experiences=True):
        if self.segment_source is not None and (segment is not None or not self.damaged_archive):
            from archive_reads import install_shared_replay_segment

            install_shared_replay_segment(connection, segment, *self.segment_source, damaged=self.damaged_archive)
        if include_experiences and self.experience_source is not None:
            from model_generations import install_shared_resume_experiences

            install_shared_resume_experiences(connection, *self.experience_source)
        connection.set_authorizer(self.authorize)

    def authorize(self, action, table, column, database, source):
        if self.segment_source is None:
            unavailable_payload = action == sqlite3.SQLITE_READ and table in REPLAY_PAYLOAD_TABLES
        else:
            unavailable_payload = action == sqlite3.SQLITE_READ and database == 'main' and (
                table in REPLAY_PAYLOAD_TABLES or table in ('recovery_rows', 'recovery_observation_rows'))
        attachment = bool(self.experience_source or self.segment_source)
        unsafe_source_access = attachment and action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH)
        if database == 'resume_source':
            unsafe_source_access = (action != sqlite3.SQLITE_READ or table != 'historical_experiences'
                                    or source != 'active_historical_experiences')
        if database == 'replay_source':
            unsafe_source_access = action != sqlite3.SQLITE_READ or (table, source) not in (
                (HISTORY_EVENTS, 'recovery_rows'), (FEATURE_EVENTS, FEATURE_EVENTS),
                ('provenance_events', 'provenance_events'), ('provenance_history_links', 'provenance_history_links'))
        if unavailable_payload or unsafe_source_access:
            if self.denied_table is None:
                self.denied_table = table
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def require_clean(self):
        if self.denied_table is not None:
            from history_recovery import RecoveryUnavailable

            raise RecoveryUnavailable(
                f'Frozen training history unavailable for {self.denied_table}; previous model retained'
            )


def changed_columns(columns, excluded=()):
    fields = (f'OLD.{quote(column)} IS NOT NEW.{quote(column)}'
              for column in columns if column not in excluded)
    return '(' + ' OR '.join([*fields, 'OLD.rowid IS NOT NEW.rowid']) + ')'


def install_trigger(connection, name, sql, legacy=None):
    existing = connection.execute('SELECT sql FROM sqlite_master WHERE name=?', (name,)).fetchone()
    if existing is not None and existing[0] == sql:
        return
    if existing is not None:
        if existing[0] != legacy:
            raise RuntimeError('Training mutation guard definition mismatch: ' + name)
        connection.execute('DROP TRIGGER ' + quote(name))
    connection.execute(sql)


@contextmanager
def protect_training_inputs(store, owner=None):
    """Coordinate routine retention with the supervised child; no held SQLite lock."""
    # Small scheduling fixtures and legacy read-only adapters own no retention.
    if not hasattr(store, 'lock'):
        yield
        return
    with store.lock:
        readers = getattr(store, '_training_input_readers', None)
        if readers is None:
            readers = store._training_input_readers = Counter()
        readers[owner] += 1
    try:
        yield
    finally:
        with store.lock:
            readers[owner] -= 1
            if not readers[owner]:
                del readers[owner]


def retention_protected(store, table):
    # Caller holds Store.lock; actual storage emergencies remain authoritative.
    from training_generation import AGENT_TABLES
    return bool(getattr(store, '_training_input_readers', 0)) and (
        table in ENTITY_PREFIX_TABLES or table in AGENT_TABLES or
        table in ('home_checkpoints','adaptive_presence_checkpoints'))


def feature_retention_filter(connection, store):
    """Keep valid windows of supervised jobs out of routine eviction; caller holds Store.lock."""
    owners = tuple(owner for owner in getattr(store, '_training_input_readers', ()) if owner is not None)
    if not owners or not connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (FEATURE_FENCES,)).fetchone():
        return '', ()
    marks = ','.join('?' for _ in owners)
    return (f' AND NOT EXISTS (SELECT 1 FROM {FEATURE_FENCES} AS fence '
            f'WHERE fence.entity_id={FEATURE_EVENTS}.entity_id AND fence.owner IN ({marks}) '
            f'AND {FEATURE_EVENTS}.rowid<=fence.boundary '
            f'AND {FEATURE_EVENTS}.event_time BETWEEN fence.start_ts AND fence.end_ts '
            'AND fence.operation IS NULL)', owners)


def quote(name):
    return '"'+name.replace('"', '""')+'"'


def install(connection):
    connection.execute('CREATE TABLE IF NOT EXISTS __training_prefix_versions '
                       '(name TEXT PRIMARY KEY, epoch INTEGER NOT NULL, boundary INTEGER NOT NULL, end_ts REAL NOT NULL)')
    connection.execute('CREATE TABLE IF NOT EXISTS __training_source_identity '
                       '(id INTEGER PRIMARY KEY CHECK(id=1), token TEXT NOT NULL)')
    connection.execute('INSERT OR IGNORE INTO __training_source_identity VALUES(1,?)',(uuid.uuid4().hex,))
    connection.execute('CREATE TABLE IF NOT EXISTS __training_entity_prefix_versions '
                       '(table_name TEXT NOT NULL,entity_id TEXT NOT NULL,epoch INTEGER NOT NULL,'
                       'boundary INTEGER NOT NULL,end_ts REAL NOT NULL,PRIMARY KEY(table_name,entity_id))')
    # Config and shared context are captured together in the initial short read.
    # Operational telemetry is never a training dependency.
    from training_generation import AGENT_TABLES
    dependencies=set(AGENT_TABLES)|{'entity_history','feature_observation_events',
        'provenance_events','provenance_history_links','home_checkpoints','adaptive_presence_checkpoints'}
    tables={r[0]:r[1] for r in connection.execute("SELECT name,sql FROM sqlite_master WHERE type='table'")}
    for table in sorted(dependencies & tables.keys()):
        if 'WITHOUT ROWID' in (tables[table] or '').upper():
            raise RuntimeError('Training boundary requires rowid: '+table)
        literal="'"+table.replace("'","''")+"'"
        feature_columns = ([r[1] for r in connection.execute('PRAGMA table_info('+quote(table)+')')]
                           if table == FEATURE_EVENTS else [])
        connection.execute('INSERT OR IGNORE INTO __training_prefix_versions VALUES(?,0,0,-1e300)',(table,))
        for operation, predicate in [('INSERT','NEW.rowid'),('DELETE','OLD.rowid'),
                                     ('UPDATE','MIN(OLD.rowid,NEW.rowid)')]:
            name='__training_fence_'+table+'_'+operation.lower()
            stamp={'entity_history':'ts','feature_observation_events':'event_time',
                   'provenance_events':'event_time','provenance_history_links':'event_time',
                   'home_checkpoints':'ts','adaptive_presence_checkpoints':'ts'}.get(table)
            time_guard=''
            if stamp:
                cutoff=f'(SELECT end_ts FROM __training_prefix_versions WHERE name={literal})'
                if operation=='UPDATE':
                    time_guard=f' AND (OLD.{stamp}<={cutoff} OR NEW.{stamp}<={cutoff})'
                else:
                    moment=('OLD.' if operation=='DELETE' else 'NEW.')+stamp
                    time_guard=f' AND {moment}<={cutoff}'
            sql=(f'CREATE TRIGGER {quote(name)} AFTER {operation} ON {quote(table)} '
                 f'WHEN {predicate}<=(SELECT boundary FROM __training_prefix_versions WHERE name={literal})'+time_guard+' '
                 f'BEGIN UPDATE __training_prefix_versions SET epoch=epoch+1 WHERE name={literal}; END')
            legacy = None
            if feature_columns and operation == 'UPDATE':
                legacy = sql
                sql = sql.replace(' BEGIN UPDATE ', ' AND '+changed_columns(feature_columns, ('protected_until',))
                                  +' BEGIN UPDATE ', 1)
            install_trigger(connection, name, sql, legacy)
        if table in ENTITY_PREFIX_TABLES:
            _install_entity_guard(connection, table, ENTITY_PREFIX_TABLES[table])
        if table in WINDOWS:
            columns = feature_columns or [r[1] for r in connection.execute('PRAGMA table_info('+quote(table)+')')]
            stamp = ENTITY_PREFIX_TABLES[table]
            if {'entity_id', stamp}.issubset(columns):
                _install_window_guards(connection, table, stamp, columns)


def _install_entity_guard(connection, table, stamp):
    columns = [r[1] for r in connection.execute('PRAGMA table_info('+quote(table)+')')]
    if 'entity_id' not in columns or stamp not in columns:
        return
    literal = "'"+table+"'"
    ledger = '__training_entity_prefix_versions'
    # mutation_revision is bookkeeping, not a change to replay input. All
    # actual payload fields (including timestamp, entity, source and received
    # time) remain guarded. Old and new membership both matter on a key move.
    changed = ' OR '.join('OLD.'+quote(c)+' IS NOT NEW.'+quote(c)
                         for c in columns if c!='mutation_revision')
    for operation, versions in [('INSERT',('NEW',)),('DELETE',('OLD',)),('UPDATE',('OLD','NEW'))]:
        name = '__training_fence_scope_'+table+'_'+operation.lower()
        matches = ' OR '.join(f'(entity_id={v}.entity_id AND {v}.rowid<=boundary AND {v}.{stamp}<=end_ts)' for v in versions)
        # Most realtime rows are appended above every frozen boundary. Avoid
        # even looking up a per-entity ledger row on this hot path.
        bound = f'(SELECT boundary FROM __training_prefix_versions WHERE name={literal})'
        cutoff = f'(SELECT end_ts FROM __training_prefix_versions WHERE name={literal})'
        possible = ' OR '.join(f'({v}.rowid<={bound} AND {v}.{stamp}<={cutoff})' for v in versions)
        guard = ' WHEN ('+possible+')'
        if operation=='UPDATE':
            guard += f' AND ({changed} OR OLD.rowid IS NOT NEW.rowid)'
        members = ','.join(v+'.entity_id' for v in versions)
        sql = (f'CREATE TRIGGER {quote(name)} AFTER {operation} ON {quote(table)}'+guard+
               f' BEGIN UPDATE {ledger} SET epoch=epoch+1 WHERE table_name={literal} '
               f'AND entity_id IN ({members}) AND ({matches}); END')
        legacy = None
        if table == FEATURE_EVENTS and operation == 'UPDATE':
            legacy = sql
            sql = sql.replace(f'({changed} OR OLD.rowid IS NOT NEW.rowid)',
                              changed_columns(columns, ('protected_until', 'mutation_revision')), 1)
        install_trigger(connection, name, sql, legacy)


def _install_window_guards(connection, table, stamp, columns):
    # One durable slot per owner, indexed by entity for the mutation hot path.
    # Retain only the first affecting operation. There is no per-event log.
    kind, fences = WINDOWS[table]
    connection.execute(f'CREATE TABLE IF NOT EXISTS {fences} ('
                       'entity_id TEXT NOT NULL, owner TEXT NOT NULL, token TEXT NOT NULL, '
                       'boundary INTEGER NOT NULL, start_ts REAL NOT NULL, end_ts REAL NOT NULL, '
                       'operation TEXT, PRIMARY KEY(entity_id,owner)) WITHOUT ROWID')
    connection.execute(f'CREATE INDEX IF NOT EXISTS {fences}_owner ON {fences}(owner)')
    bound = f"(SELECT boundary FROM __training_prefix_versions WHERE name='{table}')"
    end = f"(SELECT end_ts FROM __training_prefix_versions WHERE name='{table}')"
    for operation, versions in [('INSERT', ('NEW',)), ('DELETE', ('OLD',)), ('UPDATE', ('OLD', 'NEW'))]:
        name = f'__training_fence_{kind}_window_' + operation.lower()
        possible = ' OR '.join(f'({v}.rowid<={bound} AND {v}.{stamp}<={end})' for v in versions)
        condition = f'({possible})'
        if operation == 'UPDATE':
            metadata = ('protected_until', 'mutation_revision') if table == FEATURE_EVENTS else ('mutation_revision',)
            condition += ' AND ' + changed_columns(columns, metadata)
        entity_ids = ','.join(v+'.entity_id' for v in versions)
        members = ' OR '.join(f'(entity_id={v}.entity_id AND {v}.rowid<=boundary '
                              f'AND {v}.{stamp} BETWEEN start_ts AND end_ts)' for v in versions)
        sql = (f'CREATE TRIGGER {quote(name)} AFTER {operation} ON {table} WHEN {condition} '
               f"BEGIN UPDATE {fences} SET operation='{operation}' WHERE operation IS NULL "
               f'AND entity_id IN ({entity_ids}) AND ({members}); END')
        install_trigger(connection, name, sql)


def schema_manifest(connection, names=None):
    objects={r[0]:r[1] for r in connection.execute(
        "SELECT name,sql FROM sqlite_master WHERE sql IS NOT NULL")}
    if names is None:
        tables={r[0] for r in connection.execute('SELECT name FROM __training_prefix_versions')}
        names=tables|{'agents','app_meta','entity_history_revision',
                      '__training_prefix_versions','__training_source_identity','__training_entity_prefix_versions'}
        names |= {name for name in ('training_experience_segments', 'active_historical_experiences') if name in objects}
        names|={name for name in objects if name.startswith('__training_fence_')}
        names |= {fences for _, fences in WINDOWS.values() if fences in objects}
    return {name:hashlib.sha256(objects[name].encode()).hexdigest() if objects.get(name) is not None else None for name in sorted(names)}


def _history_seed_floor(connection, entity, start_ts, upper):
    try:
        row = connection.execute(
            'SELECT ts FROM entity_history WHERE entity_id=? AND ts<? AND rowid<=? '
            'ORDER BY ts DESC,id DESC LIMIT 1', (entity, start_ts, upper)).fetchone()
    except sqlite3.DatabaseError as exc:
        if not is_sqlite_corruption(exc):
            raise
        row = None
    # If there is no known seed, any existing physical row moved before start
    # could become one. Keep the conservative prefix on an unreadable index too.
    return float(row[0]) if row else -1e300


def _history_seed_floors(connection, entities, start_ts, upper):
    if not entities:
        return []
    filename = next(row[2] for row in connection.execute('PRAGMA database_list') if row[1] == 'main')
    if not filename:
        return [_history_seed_floor(connection, entity, start_ts, upper) for entity in entities]
    # BEGIN IMMEDIATE already excludes changes to history. Read the keys on
    # a separate connection so index damage cannot poison the ledger writer.
    uri = Path(filename).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=.2)) as reader:
        return [_history_seed_floor(reader, entity, start_ts, upper) for entity in entities]


def capture(connection, end_ts, entities=None, entity_scopes=None, *, start_ts=None, owner=None):
    """Register a boundary under a write transaction with no pending archive payload writes."""
    bounds={}
    for name,epoch,_ in connection.execute('SELECT name,epoch,boundary FROM __training_prefix_versions').fetchall():
        # AUTOINCREMENT's durable high-water survives a corrupt final payload
        # page and deleted tail rows. Explicit reuse below it invalidates fences.
        row=connection.execute('SELECT seq FROM sqlite_sequence WHERE name=?',(name,)).fetchone()
        if row is None:
            row=connection.execute(f'SELECT rowid FROM {quote(name)} NOT INDEXED ORDER BY rowid DESC LIMIT 1').fetchone()
        upper=int(row[0]) if row else 0
        connection.execute('UPDATE __training_prefix_versions SET boundary=MAX(boundary,?),end_ts=MAX(end_ts,?) WHERE name=?',(upper,float(end_ts),name))
        bounds[name]=dict(epoch=int(epoch),upper=upper)
    result = dict(token=connection.execute('SELECT token FROM __training_source_identity WHERE id=1').fetchone()[0],
                  tables=bounds,end_ts=float(end_ts),schema=schema_manifest(connection))
    if entities is not None:
        entities = sorted(set(entities))
        scoped = {}
        for table in ENTITY_PREFIX_TABLES:
            if table not in bounds or not connection.execute(
                    'SELECT 1 FROM sqlite_master WHERE name=?',
                    ('__training_fence_scope_'+table+'_update',)).fetchone():
                continue
            upper = bounds[table]['upper']
            selected = sorted(set((entity_scopes or {}).get(table, entities)))
            if table in WINDOWS and start_ts is not None and owner is not None:
                kind, fences = WINDOWS[table]
                token = uuid.uuid4().hex
                connection.execute(f'DELETE FROM {fences} WHERE owner=?', (owner,))
                if connection.execute("SELECT 1 FROM sqlite_master WHERE name='agents' AND type='table'").fetchone():
                    connection.execute(f'DELETE FROM {fences} WHERE NOT EXISTS '
                                       f'(SELECT 1 FROM agents WHERE id={fences}.owner)')
                floor = float(start_ts)
                lower = (_history_seed_floors(connection, selected, floor, upper)
                         if table == HISTORY_EVENTS else [floor] * len(selected))
                connection.executemany(
                    f'INSERT INTO {fences} VALUES(?,?,?,?,?,?,NULL)',
                    ((entity, owner, token, upper, lower_ts, float(end_ts))
                     for entity, lower_ts in zip(selected, lower)))
                window = dict(owner=owner, token=token, count=len(selected))
                window['start_ts'] = floor
                result[kind + '_window'] = window
                continue
            connection.executemany(
                'INSERT INTO __training_entity_prefix_versions VALUES(?,?,0,?,?) '
                'ON CONFLICT(table_name,entity_id) DO UPDATE SET '
                'boundary=MAX(boundary,excluded.boundary),end_ts=MAX(end_ts,excluded.end_ts)',
                [(table,entity,upper,float(end_ts)) for entity in selected])
            epochs = {r[0]:int(r[1]) for r in connection.execute(
                'SELECT entity_id,epoch FROM __training_entity_prefix_versions WHERE table_name=?',(table,))}
            scoped[table] = {entity:epochs[entity] for entity in selected}
        result['entity_scope'] = scoped
    return result


@contextmanager
def archive_entity_snapshot(connection, boundary, table, entity):
    """Check one entity fence in the same short read snapshot as its payload."""
    expected = boundary.get("tables", {}).get(table)
    kind, fences = WINDOWS.get(table, (None, None))
    window = boundary.get(kind + "_window") if kind else None
    scoped = boundary.get("entity_scope", {}).get(table)
    if entity is None or expected is None or (window is None and scoped is None):
        yield
        return

    with archive_read_snapshot(connection):
        if window is not None:
            floor_clause = " AND start_ts=?" if table == FEATURE_EVENTS else ""
            floors = (window["start_ts"],) if floor_clause else ()
            row = connection.execute(
                f"SELECT operation FROM {fences} WHERE entity_id=? AND owner=? "
                f"AND token=? AND boundary=? AND end_ts=?{floor_clause}",
                (entity, window["owner"], window["token"], expected["upper"], boundary["end_ts"], *floors),
            ).fetchone()
            if row is None or row[0] is not None:
                reason = "window superseded" if row is None else str(row[0])
                raise TrainingInputChanged(table, f"{reason}; entity={entity}")
        else:
            row = connection.execute(
                "SELECT epoch,boundary,end_ts FROM __training_entity_prefix_versions "
                "WHERE table_name=? AND entity_id=?", (table, entity),
            ).fetchone()
            if (row is None or row[0] != scoped.get(entity)
                    or row[1] < expected["upper"] or row[2] < boundary["end_ts"]):
                raise TrainingInputChanged(table, f"entity={entity}")
        yield


@contextmanager
def shared_history_page(connection, boundary, entity, lo, hi, *, after=None, limit=512,
                        causal_seed=False, execute=None, received_by=None, received_after=None):
    """Read either an ordered window page or its single pre-window seed."""
    if execute is None:
        execute = connection.execute
    upper = boundary["tables"][HISTORY_EVENTS]["upper"]
    lo, hi = float(lo), float(hi)
    scope_start = boundary.get("history_window", {}).get("start_ts")
    if (scope_start is not None and lo < scope_start) or lo > min(hi, boundary["end_ts"]):
        raise ValueError("Requested history range falls outside the frozen training window")
    if causal_seed:
        sql = (
            "SELECT * FROM (SELECT * FROM entity_history WHERE entity_id=? AND ts<? AND id<=? "
            "ORDER BY ts DESC,id DESC LIMIT 1) WHERE 1=1"
        )
        values = [entity, lo, upper]
    else:
        sql = "SELECT * FROM entity_history WHERE entity_id=? AND ts>=? AND ts<=? AND id<=?"
        values = [entity, lo, min(hi, boundary["end_ts"]), upper]
        if received_by is not None:
            sql += " AND COALESCE(received_ts,ts)<=?"
            values.append(received_by)
        if received_after is not None:
            sql += " AND received_ts>?"
            values.append(received_after)
    if after is not None:
        sql += " AND (ts,id)>(?,?)"
        values.extend(after)
    sql += " ORDER BY ts,id LIMIT ?"
    values.append(max(1, int(limit)))
    with archive_entity_snapshot(connection, boundary, HISTORY_EVENTS, entity):
        with closing(execute(sql, values)) as cursor:
            yield cursor


@contextmanager
def shared_history_asof_page(connection, boundary, entity, ts, count, *, since=None):
    """Match the generation's as-of rows, including only its one pre-window seed."""
    start = boundary["history_window"]["start_ts"]
    upper = boundary["tables"][HISTORY_EVENTS]["upper"]
    ts = float(ts)
    since = float(since) if since is not None else None
    if not (ts if since is None else since) <= ts <= boundary["end_ts"]:
        raise ValueError("As-of lookup falls outside the frozen training window")
    count = max(1, int(count))
    columns = "id,entity_id,ts,received_ts,state,attributes_json,context_user_id,source"
    event_lower = "ts>=?" if since is None else "ts>=? AND ts>?"
    lower = [start] if since is None else [start, since]
    branches = [
        f"SELECT * FROM (SELECT {columns} FROM entity_history "
        f"WHERE entity_id=? AND {event_lower} AND ts<=? AND id<=? "
        "AND COALESCE(received_ts,ts)<=? ORDER BY ts DESC,id DESC LIMIT ?)"
    ]
    values = [entity, *lower, ts, upper, ts, count]
    if since is not None:
        branches.append(
            f"SELECT * FROM (SELECT {columns} FROM entity_history "
            "WHERE entity_id=? AND ts>=? AND ts<=? AND id<=? AND received_ts>? AND received_ts<=? "
            "ORDER BY ts DESC,id DESC LIMIT ?)"
        )
        values.extend((entity, start, since, upper, since, ts, count))
    seed_delta = " AND (ts>? OR received_ts>?)" if since is not None else ""
    branches.append(
        f"SELECT * FROM (SELECT {columns} FROM entity_history WHERE entity_id=? AND ts<? AND id<=? "
        "ORDER BY ts DESC,id DESC LIMIT 1) "
        f"WHERE ts<=? AND COALESCE(received_ts,ts)<=?{seed_delta}"
    )
    values.extend((entity, start, upper, ts, ts))
    if since is not None:
        values.extend((since, since))
    values.append(count)
    sql = " UNION ALL ".join(branches) + " ORDER BY ts DESC,id DESC LIMIT ?"
    with archive_entity_snapshot(connection, boundary, HISTORY_EVENTS, entity):
        with closing(connection.execute(sql, values)) as cursor:
            yield cursor


def shared_history_before(connection, boundary, entity, ts, count, *, since=None):
    with shared_history_asof_page(connection, boundary, entity, ts, count, since=since) as cursor:
        return [dict(row) for row in cursor]


@contextmanager
def shared_history_delta_page(connection, boundary, entity, lo, hi, *, after=None, limit=512):
    """Page the generation's causal interval, including newly received older events."""
    start = boundary["history_window"]["start_ts"]
    if not lo < hi <= boundary["end_ts"]:
        raise ValueError("Requested history range falls outside the frozen training window")
    values = dict(entity=entity, start=start, lo=lo, hi=hi,
                  upper=boundary["tables"][HISTORY_EVENTS]["upper"], limit=limit)
    keyset = ""
    if after is not None:
        keyset = " AND (ts,id)>(:last_ts,:last_id)"
        values["last_ts"], values["last_id"] = after
    columns = "id,entity_id,ts,received_ts,state,attributes_json,context_user_id,source"
    sql = (
        f"SELECT {columns} FROM entity_history WHERE entity_id=:entity AND id<=:upper "
        f"AND ts>=:start AND ts>:lo AND ts<=:hi AND COALESCE(received_ts,ts)<=:hi{keyset} "
        "UNION ALL "
        f"SELECT {columns} FROM entity_history WHERE entity_id=:entity AND id<=:upper "
        f"AND ts>=:start AND ts<=:lo AND received_ts>:lo AND received_ts<=:hi{keyset} "
        "UNION ALL "
        f"SELECT {columns} FROM (SELECT {columns} FROM entity_history WHERE entity_id=:entity "
        "AND ts<:start AND id<=:upper ORDER BY ts DESC,id DESC LIMIT 1) "
        "WHERE ((ts>:lo AND ts<=:hi AND COALESCE(received_ts,ts)<=:hi) "
        f"OR (ts<=:lo AND received_ts>:lo AND received_ts<=:hi)){keyset} ORDER BY ts,id LIMIT :limit"
    )
    with archive_entity_snapshot(connection, boundary, HISTORY_EVENTS, entity):
        with closing(connection.execute(sql, values)) as cursor:
            yield cursor


@contextmanager
def shared_feature_index_page(connection, boundary, entity, lo, hi, *, seed=False, after=None, limit=512):
    """Read bounded chronological feature inputs or the transition index seed."""
    floor = boundary["feature_window"]["start_ts"]
    if not lo <= hi <= boundary["end_ts"]:
        raise ValueError("Requested feature range falls outside the frozen training window")
    values = dict(entity=entity, floor=floor, lo=lo, hi=hi, limit=limit,
                  upper=boundary["tables"][FEATURE_EVENTS]["upper"])
    columns = ("event_key,entity_id,event_time,received_time,state,attributes_json,"
               "last_changed,last_updated,source,quality")
    base = (f"SELECT {columns} FROM feature_observation_events "
            "WHERE entity_id=:entity AND event_time>=:floor AND rowid<=:upper")
    keyset = ""
    if after is not None:
        values["event"], values["received"], values["key"] = after
        comparison = "<" if seed else ">"
        keyset = f" AND (event_time,received_time,event_key){comparison}(:event,:received,:key)"
    if seed:
        sql = (base + " AND event_time<=:lo AND received_time<=:lo" + keyset
               + " ORDER BY event_time DESC,received_time DESC,event_key DESC LIMIT :limit")
    else:
        sql = (base + " AND event_time>:lo AND event_time<=:hi AND received_time<=:hi" + keyset
               + " UNION ALL " + base + " AND event_time<=:lo AND received_time>:lo AND received_time<=:hi"
               + keyset + " ORDER BY event_time,received_time,event_key LIMIT :limit")
    with archive_entity_snapshot(connection, boundary, FEATURE_EVENTS, entity):
        with closing(connection.execute(sql, values)) as cursor:
            yield cursor


@contextmanager
def shared_history_group_snapshot(connection, boundary, entities):
    """Validate all inputs of a merged history page in its read snapshot."""
    window = boundary["history_window"]
    upper = boundary["tables"][HISTORY_EVENTS]["upper"]
    entities = set(entities)
    if not entities:
        yield
        return
    with archive_read_snapshot(connection):
        marks = ",".join("?" for _ in entities)
        with closing(connection.execute(
            f"SELECT entity_id,operation FROM {HISTORY_FENCES} "
            f"WHERE owner=? AND token=? AND boundary=? AND end_ts=? AND entity_id IN ({marks})",
            (window["owner"], window["token"], upper, boundary["end_ts"], *sorted(entities)),
        )) as cursor:
            for entity, operation in cursor:
                if operation is not None:
                    raise TrainingInputChanged(HISTORY_EVENTS, f"{operation}; entity={entity}")
                entities.remove(entity)
        if entities:
            raise TrainingInputChanged(HISTORY_EVENTS, f"window superseded; entity={min(entities)}")
        yield


@contextmanager
def shared_history_group_page(connection, boundary, entities, lo, hi, *, after=None, seed=False, limit=257):
    """Page multiple captured entities in the archive's original (ts, id) order."""
    floor = boundary["history_window"]["start_ts"]
    if not entities or not lo <= hi <= boundary["end_ts"] or (not seed and lo < floor):
        raise ValueError("Invalid frozen history group range")
    values = {f"entity_{index}": entity for index, entity in enumerate(entities)}
    marks = ",".join(":" + name for name in values)
    values.update(lo=lo, hi=hi, upper=boundary["tables"][HISTORY_EVENTS]["upper"], limit=limit)
    if seed:
        sql = (
            f"SELECT h.* FROM {HISTORY_FENCES} scope JOIN entity_history h ON h.id=("
            "SELECT id FROM entity_history WHERE entity_id=scope.entity_id AND ts<:floor AND id<=:upper "
            "ORDER BY ts DESC,id DESC LIMIT 1) "
            f"WHERE scope.owner=:owner AND scope.entity_id IN ({marks}) AND h.ts BETWEEN :lo AND :hi"
        )
        values.update(floor=floor, owner=boundary["history_window"]["owner"])
    else:
        sql = (f"SELECT * FROM entity_history WHERE entity_id IN ({marks}) "
               "AND ts BETWEEN :lo AND :hi AND id<=:upper")
    if after is not None:
        sql += " AND (ts,id)>(:last_ts,:last_id)"
        values["last_ts"], values["last_id"] = after
    with shared_history_group_snapshot(connection, boundary, entities):
        with closing(connection.execute(sql + " ORDER BY ts,id LIMIT :limit", values)) as cursor:
            yield cursor


@contextmanager
def shared_latest_page(connection, boundary, entities, at):
    """One indexed seek per entity under one group fence and read snapshot."""
    if not entities or at > boundary['end_ts']:
        raise ValueError('Invalid frozen as-of timestamp')
    values = {f'e{i}': entity for i, entity in enumerate(entities)}
    marks = ','.join(':' + key for key in values)
    window = boundary['history_window']
    values.update(owner=window['owner'], upper=boundary['tables'][HISTORY_EVENTS]['upper'],
                  floor=window['start_ts'], at=at)
    # Restrict the search to the frozen window and at most its one seed.
    # An unavailable seed cannot expose a second, older state.
    sql = f"""SELECT h.id,h.entity_id,h.ts,h.received_ts,h.state,h.attributes_json,h.context_user_id,h.source
              FROM {HISTORY_FENCES} scope CROSS JOIN entity_history h
              WHERE scope.owner=:owner AND scope.entity_id IN ({marks})
              AND h.id=COALESCE(
                (SELECT id FROM entity_history WHERE entity_id=scope.entity_id AND id<=:upper
                 AND ts BETWEEN :floor AND :at AND COALESCE(received_ts,ts)<=:at
                 ORDER BY ts DESC,id DESC LIMIT 1),
                (SELECT id FROM entity_history WHERE entity_id=scope.entity_id AND id<=:upper
                 AND ts<:floor ORDER BY ts DESC,id DESC LIMIT 1))
              AND h.ts<=:at AND COALESCE(h.received_ts,h.ts)<=:at"""
    with shared_history_group_snapshot(connection, boundary, entities):
        with closing(connection.execute(sql, values)) as cursor:
            yield cursor


@contextmanager
def shared_causal_history_page(connection, boundary, entities, lo, hi, *, after=None, limit=256, receipt_index=False):
    """Read the generation's global (availability time, event time, ID) order."""
    floor = boundary["history_window"]["start_ts"]
    if not entities or not lo < hi <= boundary["end_ts"]:
        raise ValueError("Invalid frozen causal history range")
    values = {f"entity_{i}": entity for i, entity in enumerate(entities)}
    marks = ",".join(":" + name for name in values)
    values.update(floor=floor, lo=lo, hi=hi, limit=limit,
                  upper=boundary["tables"][HISTORY_EVENTS]["upper"])
    keyset = ""
    if after is not None:
        values["last_available"], values["last_ts"], values["last_id"] = after
        keyset = " WHERE (causal_at,ts,id)>(:last_available,:last_ts,:last_id)"
    causal = "MAX(ts,COALESCE(received_ts,ts))"
    seed = (
        "SELECT h.id FROM entity_history h WHERE h.entity_id=scope.entity_id "
        "AND h.ts<:floor AND h.id<=:upper ORDER BY h.ts DESC,h.id DESC LIMIT 1"
    )
    late = " INDEXED BY idx_entity_history_received_ts" if receipt_index else ""
    sql = (
        f"WITH history_delta AS (SELECT *,{causal} AS causal_at FROM entity_history "
        f"WHERE entity_id IN ({marks}) AND id<=:upper AND ts>=:floor AND ts>:lo "
        "AND ts<=:hi AND COALESCE(received_ts,ts)<=:hi "
        "UNION ALL "
        f"SELECT *,{causal} AS causal_at FROM entity_history{late} WHERE entity_id IN ({marks}) "
        "AND id<=:upper AND ts>=:floor AND ts<=:lo AND received_ts>:lo AND received_ts<=:hi "
        "UNION ALL "
        f"SELECT h.*,{causal} AS causal_at FROM {HISTORY_FENCES} scope "
        f"JOIN entity_history h ON h.id=({seed}) "
        f"WHERE scope.entity_id IN ({marks}) AND scope.owner=:owner "
        f"AND {causal}>:lo AND {causal}<=:hi) "
        f"SELECT * FROM history_delta{keyset} ORDER BY causal_at,ts,id LIMIT :limit"
    )
    values["owner"] = boundary["history_window"]["owner"]
    with shared_history_group_snapshot(connection, boundary, entities):
        with closing(connection.execute(sql, values)) as cursor:
            yield cursor


def frozen_training_history_count(store, shared_archive, start_ts, end_ts, entity_ids):
    result = _frozen_history_aggregate(shared_archive, start_ts, end_ts, entity_ids)
    return store.archive_count(start_ts, end_ts, entity_ids) if result is None else result[0]


def frozen_archive_window_fingerprint(store, shared_archive, entity_ids, start_ts, end_ts):
    """Match the continuation overlap's half-open count and mutation revision."""
    if not entity_ids or end_ts <= start_ts:
        return 0, 0
    result = _frozen_history_aggregate(
        shared_archive, start_ts, math.nextafter(float(end_ts), -math.inf), entity_ids,
        include_revision=True,
    )
    return store.archive_window_fingerprint(entity_ids, start_ts, end_ts) if result is None else result


def _frozen_history_aggregate(shared_archive, start_ts, end_ts, entity_ids, *, include_revision=False):
    """Count captured rows and optionally read their greatest mutation revision."""
    if shared_archive is None:
        return None
    path, boundary, scope = shared_archive
    floor = (boundary.get("history_window") or {}).get("start_ts")
    entities = sorted(set(entity_ids or scope))
    if (floor is None or not entities or not set(entities).issubset(scope)
            or not start_ts <= end_ts <= boundary["end_ts"]):
        return None
    marks = ",".join("?" for _ in entities)
    upper = boundary["tables"][HISTORY_EVENTS]["upper"]
    projection = "COUNT(*), COALESCE(MAX(mutation_revision),0)" if include_revision else "COUNT(*), 0"
    try:
        with closing(open_archive_reader(path)) as reader:
            total = revision = 0
            if start_ts < floor:
                with shared_history_group_snapshot(reader, boundary, entities):
                    total, revision = reader.execute(
                        f"SELECT {projection} FROM {HISTORY_FENCES} scope "
                        "JOIN entity_history seed ON seed.id=(SELECT id FROM entity_history "
                        "WHERE entity_id=scope.entity_id AND ts<? AND id<=? ORDER BY ts DESC,id DESC LIMIT 1) "
                        f"WHERE scope.owner=? AND scope.entity_id IN ({marks}) AND seed.ts BETWEEN ? AND ?",
                        (floor, upper, boundary["history_window"]["owner"], *entities, start_ts, end_ts),
                    ).fetchone()
            lo = max(start_ts, floor)
            while lo <= end_ts:
                hi = min(lo + 21600., end_ts)
                # The next slice owns the exact boundary timestamp.
                op = "<=" if hi == end_ts else "<"
                with shared_history_group_snapshot(reader, boundary, entities):
                    rows, latest = reader.execute(
                        f"SELECT {projection} FROM entity_history WHERE entity_id IN ({marks}) "
                        f"AND id<=? AND ts>=? AND ts{op}?",
                        (*entities, upper, lo, hi),
                    ).fetchone()
                total += rows
                revision = max(revision, latest)
                if hi == end_ts:
                    break
                lo = hi
            return total, revision
    except sqlite3.DatabaseError as exc:
        if not is_sqlite_corruption(exc):
            raise
    return None


def context_checkpoint_before(private, table, at, shared_archive=None, *, source=None):
    """Return one checkpoint visible to the isolated generation before at."""
    column = CONTEXT_CHECKPOINTS[table]
    if shared_archive is not None:
        path, boundary, _ = shared_archive
        legacy_floor = (boundary.get("history_window") or {}).get("start_ts", float("inf"))
        floor = boundary.get("context_checkpoint_floor", legacy_floor)
        earliest = float("-inf") if "context_checkpoint_floor" in boundary else max(0., floor)
        if earliest <= at <= boundary["end_ts"]:
            expected = boundary["tables"].get(table)
            if expected is None:
                return None

            def read(reader):
                with archive_read_snapshot(reader):
                    version = reader.execute(
                        "SELECT epoch,boundary,end_ts FROM __training_prefix_versions WHERE name=?", (table,)
                    ).fetchone()
                    if (version is None or version[0] != expected["epoch"]
                            or version[1] < expected["upper"] or version[2] < boundary["end_ts"]):
                        raise TrainingInputChanged(table, "checkpoint prefix changed")
                    sql = f"SELECT {column} FROM {table} WHERE ts<? AND rowid<=?"
                    values = [at, expected["upper"]]
                    if at < floor:
                        sql += f" AND ts=(SELECT MAX(ts) FROM {table} WHERE ts<? AND rowid<=?)"
                        values.extend((floor, expected["upper"]))
                    return reader.execute(sql + " ORDER BY ts DESC LIMIT 1", values).fetchone()

            try:
                if source is not None:
                    return read(source)
                with closing(open_archive_reader(path)) as reader:
                    return read(reader)
            except sqlite3.DatabaseError as exc:
                if not is_sqlite_corruption(exc):
                    raise
    try:
        return private.execute(f"SELECT {column} FROM {table} WHERE ts<? ORDER BY ts DESC LIMIT 1", (at,)).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" not in str(exc):
            raise
        return None


def validate(connection, boundary):
    if schema_manifest(connection,boundary['schema'])!=boundary['schema']:
        raise RuntimeError('Training source schema/guards changed; previous model retained')
    token=connection.execute('SELECT token FROM __training_source_identity WHERE id=1').fetchone()
    if not token or token[0]!=boundary['token']:
        raise RuntimeError('Training source identity changed; previous model retained')
    current={r[0]:(int(r[1]),int(r[2]),float(r[3])) for r in connection.execute('SELECT name,epoch,boundary,end_ts FROM __training_prefix_versions')}
    scoped = boundary.get('entity_scope',{})
    for table,expected in boundary['tables'].items():
        row = current.get(table)
        if not row or row[1]<expected['upper'] or row[2]<boundary['end_ts']:
            raise RuntimeError('Training input prefix changed: '+table+'; previous model retained')
        kind, fences = WINDOWS.get(table, (None, None))
        window = boundary.get(kind + '_window') if kind else None
        if window is not None:
            floor_filter = ' AND start_ts=?' if table == FEATURE_EVENTS else ''
            floors = (window['start_ts'],) if floor_filter else ()
            rows = connection.execute(
                f'SELECT operation,entity_id FROM {fences} WHERE owner=? AND token=? AND boundary=? '
                f'AND end_ts=?{floor_filter}',
                (window['owner'], window['token'], expected['upper'], boundary['end_ts'], *floors)).fetchall()
            operation = next((row for row in rows if row[0] is not None), None)
            if operation is not None or len(rows) != window['count']:
                reason = f'{operation[0]} inside frozen {kind} window' if operation else 'window superseded'
                if table == HISTORY_EVENTS and operation:
                    reason += '; entity=' + operation[1]
                raise TrainingInputChanged(table, reason)
        elif table in scoped:
            actual = {r[0]:(int(r[1]),int(r[2]),float(r[3])) for r in connection.execute(
                'SELECT entity_id,epoch,boundary,end_ts FROM __training_entity_prefix_versions WHERE table_name=?',(table,))}
            for entity,epoch in scoped[table].items():
                value = actual.get(entity)
                if not value or value[0]!=epoch or value[1]<expected['upper'] or value[2]<boundary['end_ts']:
                    raise TrainingInputChanged(table, 'entity='+entity)
        elif row[0]!=expected['epoch']:
            raise RuntimeError('Training input prefix changed: '+table+'; previous model retained')


def release_training_windows(connection, boundary):
    for kind, fences in WINDOWS.values():
        window = (boundary or {}).get(kind + '_window')
        if window is not None:
            connection.execute(f'DELETE FROM {fences} WHERE owner=? AND token=?',
                               (window['owner'], window['token']))


def boundary_digest(boundary):
    return hashlib.sha256(json.dumps(boundary,sort_keys=True).encode()).hexdigest()
