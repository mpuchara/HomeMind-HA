"""Experience generations used by training publication."""
from contextlib import closing
from pathlib import Path
import time

from archive_reads import archive_read_snapshot, bounded_archive_batch


EXPERIENCE_COLUMNS = (
    "agent_id", "target_history_id", "created_at", "action_index", "action_value",
    "reward", "dwell_seconds", "features_json", "user_id",
)
EXPERIENCE_NAMES = ", ".join(EXPERIENCE_COLUMNS)
ACTIVE_EXPERIENCE = (
    "COALESCE((SELECT training_experience_generation FROM agents "
    "WHERE agents.id=historical_experiences.agent_id), '')"
)
EXPERIENCE_TABLE = """CREATE TABLE historical_experiences (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT NOT NULL, target_history_id INTEGER NOT NULL, created_at TEXT NOT NULL,
    action_index INTEGER NOT NULL, action_value REAL NOT NULL, reward REAL NOT NULL,
    dwell_seconds REAL NOT NULL, features_json TEXT NOT NULL, user_id TEXT,
    generation_id TEXT NOT NULL DEFAULT '',
    UNIQUE(agent_id, generation_id, target_history_id))"""
INSERT_ACTIVE_EXPERIENCE = f"""
    INSERT OR IGNORE INTO historical_experiences({EXPERIENCE_NAMES},generation_id)
    SELECT ?,?,?,?,?,?,?,?,?,COALESCE((SELECT training_experience_generation FROM agents WHERE id=?),'')
    WHERE NOT EXISTS (SELECT 1 FROM active_historical_experiences
                      WHERE agent_id=? AND target_history_id=?)
"""
INHERITED_EXPERIENCE = """EXISTS (SELECT 1 FROM training_experience_segments s
    WHERE s.generation_id=? AND s.source_generation=historical_experiences.generation_id
      AND historical_experiences.id<=s.through_id)"""


def install_experience_generations(connection):
    """Keep row IDs and AUTOINCREMENT watermarks when opening a pre-generation database."""
    columns = {row[1] for row in connection.execute("PRAGMA table_info(historical_experiences)")}
    if not columns:
        connection.execute(EXPERIENCE_TABLE)
    elif "generation_id" not in columns:
        old_sequence = connection.execute(
            "SELECT seq FROM sqlite_sequence WHERE name='historical_experiences'"
        ).fetchone()
        connection.execute("ALTER TABLE historical_experiences RENAME TO pre_generation_experiences")
        connection.execute(EXPERIENCE_TABLE)
        connection.execute(
            f"INSERT INTO historical_experiences(id,{EXPERIENCE_NAMES}) "
            f"SELECT id,{EXPERIENCE_NAMES} FROM pre_generation_experiences ORDER BY id"
        )
        connection.execute("DROP TABLE pre_generation_experiences")
        if old_sequence is not None:
            connection.execute(
                "INSERT INTO sqlite_sequence(name,seq) "
                "SELECT 'historical_experiences',? WHERE NOT EXISTS "
                "(SELECT 1 FROM sqlite_sequence WHERE name='historical_experiences')", (old_sequence[0],),
            )
            connection.execute(
                "UPDATE sqlite_sequence SET seq=MAX(seq,?) WHERE name='historical_experiences'", (old_sequence[0],),
            )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_hist_exp_generation "
        "ON historical_experiences(generation_id,agent_id,id)"
    )
    connection.execute("CREATE INDEX IF NOT EXISTS idx_hist_exp_agent ON historical_experiences(agent_id,id)")
    connection.execute("""CREATE TABLE IF NOT EXISTS training_model_generations (
        generation_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, job_id TEXT, base_generation TEXT NOT NULL,
        status TEXT NOT NULL, source_cursor INTEGER NOT NULL DEFAULT 0,
        experience_count INTEGER NOT NULL DEFAULT 0, watermark INTEGER NOT NULL DEFAULT 0,
        model_json TEXT NOT NULL, lifecycle_json TEXT NOT NULL, neural_json TEXT, publication_json TEXT NOT NULL,
        created_at REAL NOT NULL
    )""")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_training_generation_agent_status "
        "ON training_model_generations(agent_id,status)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_training_generation_job ON training_model_generations(agent_id,job_id)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS idx_training_generation_retention ON training_model_generations(status,created_at)"
    )
    install_active_experience_view(connection)


def install_active_experience_view(connection):
    if not connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='training_experience_segments'"
    ).fetchone():
        connection.execute("""CREATE TABLE training_experience_segments(
            generation_id TEXT NOT NULL, source_generation TEXT NOT NULL, through_id INTEGER NOT NULL,
            PRIMARY KEY(generation_id,source_generation)) WITHOUT ROWID""")
        connection.execute("DROP VIEW IF EXISTS active_historical_experiences")
    columns = ", ".join(f"h.{name}" for name in ("id", *EXPERIENCE_COLUMNS))
    connection.execute(
        f"CREATE VIEW IF NOT EXISTS active_historical_experiences AS SELECT {columns} "
        "FROM agents a CROSS JOIN historical_experiences h "
        "WHERE h.agent_id=a.id AND h.generation_id=a.training_experience_generation "
        f"UNION ALL SELECT {columns} FROM agents a CROSS JOIN training_experience_segments s "
        "CROSS JOIN historical_experiences h WHERE s.generation_id=a.training_experience_generation "
        "AND h.agent_id=a.id AND h.generation_id=s.source_generation AND h.id<=s.through_id "
        f"UNION ALL SELECT {columns} FROM historical_experiences h "
        "WHERE h.generation_id='' AND NOT EXISTS (SELECT 1 FROM agents WHERE id=h.agent_id)"
    )


def active_experience_generation(connection, agent_id):
    row = connection.execute(
        "SELECT training_experience_generation FROM agents WHERE id=?", (agent_id,),
    ).fetchone()
    return row[0] if row is not None else ""


def delete_experience_generations(connection, agent_id=None):
    where, params = (" WHERE agent_id=?", (agent_id,)) if agent_id is not None else ("", ())
    connection.execute(
        "DELETE FROM training_experience_segments WHERE generation_id IN "
        f"(SELECT generation_id FROM training_model_generations{where})", params,
    )
    connection.execute(f"DELETE FROM training_model_generations{where}", params)


def resume_experience_ranges(connection, base_generation, watermark, frozen_upper):
    upper = min(watermark, frozen_upper)
    segments = connection.execute(
        """SELECT source_generation,MIN(through_id,?) FROM training_experience_segments
           WHERE generation_id=? ORDER BY source_generation""", (upper, base_generation),
    )
    return dict(base_generation=base_generation, watermark=watermark,
                segments=[[base_generation, upper], *[list(row) for row in segments]])


def install_shared_resume_experiences(connection, path, agent_id, ranges):
    """Expose the frozen source prefix alongside this worker's own experience rows."""
    connection.execute("ATTACH DATABASE ? AS resume_source", (Path(path).resolve().as_uri() + '?mode=ro',))
    # Split the existing Store connection's cache allowance across both databases.
    connection.execute("PRAGMA main.cache_size=-12288")
    connection.execute("PRAGMA resume_source.cache_size=-4096")
    connection.execute("CREATE TEMP TABLE resume_ranges(agent_id, generation_id PRIMARY KEY, through_id) WITHOUT ROWID")
    connection.executemany("INSERT INTO resume_ranges VALUES(?,?,?)",
                           [(agent_id, generation, upper) for generation, upper in ranges['segments']])
    columns = ", ".join(f"h.{name}" for name in ("id", *EXPERIENCE_COLUMNS))
    connection.execute(f"""CREATE TEMP VIEW active_historical_experiences AS
        SELECT * FROM main.active_historical_experiences
        UNION ALL SELECT {columns} FROM temp.resume_ranges r CROSS JOIN resume_source.historical_experiences h
        WHERE h.agent_id=r.agent_id AND h.generation_id=r.generation_id AND h.id<=r.through_id""")
    # executemany opened a transaction on the TEMP database only.
    connection.commit()


def shared_resume_prefix(connection, agent_id, ranges, *, cancelled):
    """Measure the existing prefix without transferring experience payloads."""
    count = last = 0
    segments = []
    for generation, upper in ranges['segments']:
        after = 0
        while after < upper:
            if cancelled():
                raise InterruptedError("Training generation staging cancelled")
            with archive_read_snapshot(connection):
                if active_experience_generation(connection, agent_id) != ranges['base_generation']:
                    raise ValueError("Active experience generation changed while measuring the Resume prefix")
                rows, newest = connection.execute(
                    """SELECT COUNT(*),MAX(id) FROM (
                           SELECT id FROM historical_experiences
                           WHERE generation_id=? AND agent_id=? AND id>? AND id<=? ORDER BY id LIMIT 4096
                       )""", (generation, agent_id, after, upper),
                ).fetchone()
            if not rows:
                break
            count += rows
            after = newest
            if rows < 4096:
                break
        if after:
            last = max(last, after)
            segments.append((generation, after))
    return count, last, segments


def inherited_experience_prefix(connection, trained, agent_id, base_generation, watermark, *, cancelled):
    """Compare the stored rows and IDs before referencing the existing experiences."""
    from storage import ARCHIVE_REPLAY_PAGE_BYTES

    if not base_generation or watermark <= 0:
        return 0, 0, []
    sql = (f"SELECT id,{EXPERIENCE_NAMES} FROM active_historical_experiences "
           "WHERE agent_id=? AND id>? AND id<=? ORDER BY id LIMIT 129")

    def page(reader, after):
        with closing(reader.execute(sql, (agent_id, after, watermark))) as cursor:
            return bounded_archive_batch(cursor, ARCHIVE_REPLAY_PAGE_BYTES, max_rows=128)

    count = last = 0
    while True:
        if cancelled():
            raise InterruptedError("Training generation staging cancelled")
        with archive_read_snapshot(connection):
            if active_experience_generation(connection, agent_id) != base_generation:
                raise ValueError("Active experience generation changed while comparing the Resume prefix")
            live = page(connection, last)
        worker = page(trained, last)
        if live != worker:
            raise ValueError("Resume changed or lost an existing experience")
        rows, has_more = live
        if rows:
            count += len(rows)
            last = rows[-1]["id"]
        if not has_more:
            break
    if not count:
        return 0, 0, []
    segments = [tuple(row) for row in connection.execute(
        """WITH candidates(source_generation,through_id) AS (
               SELECT ?,? UNION ALL
               SELECT source_generation,MIN(through_id,?) FROM training_experience_segments WHERE generation_id=?
           ), present AS (
               SELECT source_generation,(SELECT MAX(id) FROM historical_experiences h
                   WHERE h.generation_id=candidates.source_generation AND h.agent_id=?
                     AND h.id<=candidates.through_id) AS through_id FROM candidates
           )
           SELECT source_generation,through_id FROM present WHERE through_id IS NOT NULL ORDER BY source_generation""",
        (base_generation, watermark, watermark, base_generation, agent_id),
    )]
    return count, last, segments


def stage_experiences(store, trained, agent_id, generation_id, job_id, base_generation,
                      model_json, lifecycle_json, neural_json, publication_json, *,
                      inherited_watermark=0, inherited_count=0, inherited_last_id=0, segments=(), cancelled):
    """Commit a complete isolated experience set in bounded, restartable transactions."""
    from history_recovery import RecoveryUnavailable
    from storage import ARCHIVE_REPLAY_PAGE_BYTES

    identity = (agent_id, job_id, base_generation, model_json, lifecycle_json, neural_json, publication_json)
    if cancelled():
        raise InterruptedError("Training generation staging cancelled")
    def register(connection):
        connection.execute("BEGIN IMMEDIATE")
        inserted = connection.execute(
            """INSERT OR IGNORE INTO training_model_generations(
                generation_id,agent_id,job_id,base_generation,model_json,lifecycle_json,neural_json,
                publication_json,status,created_at,source_cursor,experience_count,watermark)
                VALUES(?,?,?,?,?,?,?,?,'staging',?,?,?,?)""",
            (generation_id, *identity, time.time(), inherited_watermark, inherited_count, inherited_last_id),
        )
        if inserted.rowcount:
            connection.executemany(
                "INSERT INTO training_experience_segments VALUES(?,?,?)",
                [(generation_id, source, through_id) for source, through_id in segments],
            )
        stored = connection.execute(
            """SELECT agent_id,job_id,base_generation,model_json,lifecycle_json,neural_json,publication_json,
                      source_cursor,status
               FROM training_model_generations WHERE generation_id=?""", (generation_id,),
        ).fetchone()
        if tuple(stored)[:-2] != identity:
            raise RecoveryUnavailable("Training generation identity changed")
        return None if stored["status"] == "ready" else stored["source_cursor"]

    source_cursor = store.persist("generation_register", register)
    while source_cursor is not None:
        if cancelled():
            raise InterruptedError("Training generation staging cancelled")
        with closing(trained.execute(
            f"SELECT id,{EXPERIENCE_NAMES} FROM active_historical_experiences "
            "WHERE agent_id=? AND id>? ORDER BY id LIMIT 129", (agent_id, source_cursor),
        )) as cursor:
            rows, has_more = bounded_archive_batch(cursor, ARCHIVE_REPLAY_PAGE_BYTES, max_rows=128)
        def append_page(connection):
            connection.execute("BEGIN IMMEDIATE")
            state = connection.execute(
                "SELECT status,source_cursor FROM training_model_generations WHERE generation_id=?", (generation_id,),
            ).fetchone()
            if state is None or active_experience_generation(connection, agent_id) != base_generation:
                raise RecoveryUnavailable("Active experience generation changed while staging")
            if state["status"] == "ready":
                return
            if state["status"] != "staging":
                raise RecoveryUnavailable("Training generation is no longer available for staging")
            if source_cursor != state["source_cursor"]:
                return state["source_cursor"]
            if rows:
                connection.executemany(
                    f"INSERT INTO historical_experiences({EXPERIENCE_NAMES},generation_id) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    [(*[row[name] for name in EXPERIENCE_COLUMNS], generation_id) for row in rows],
                )
                watermark = connection.execute("SELECT last_insert_rowid()").fetchone()[0]
                connection.execute(
                    """UPDATE training_model_generations SET source_cursor=?, watermark=?,
                            experience_count=experience_count+? WHERE generation_id=?""",
                    (rows[-1]["id"], watermark, len(rows), generation_id),
                )
            if not has_more:
                connection.execute(
                    "UPDATE training_model_generations SET status='ready' WHERE generation_id=?", (generation_id,),
                )
                return
            return rows[-1]["id"]

        source_cursor = store.persist("generation_page", append_page)
