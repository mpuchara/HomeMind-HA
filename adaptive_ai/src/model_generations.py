"""Experience generations used by training publication."""
from contextlib import closing
import time

from archive_reads import bounded_archive_batch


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
    columns = ", ".join(f"h.{name}" for name in ("id", *EXPERIENCE_COLUMNS))
    connection.execute(
        f"CREATE VIEW IF NOT EXISTS active_historical_experiences AS SELECT {columns} "
        "FROM agents a CROSS JOIN historical_experiences h "
        "WHERE h.agent_id=a.id AND h.generation_id=a.training_experience_generation "
        f"UNION ALL SELECT {columns} FROM historical_experiences h "
        "WHERE h.generation_id='' AND NOT EXISTS (SELECT 1 FROM agents WHERE id=h.agent_id)"
    )


def active_experience_generation(connection, agent_id):
    row = connection.execute(
        "SELECT training_experience_generation FROM agents WHERE id=?", (agent_id,),
    ).fetchone()
    return row[0] if row is not None else ""


def stage_experiences(store, trained, agent_id, generation_id, job_id, base_generation,
                      model_json, lifecycle_json, neural_json, publication_json, *, cancelled):
    """Commit a complete isolated experience set in bounded, restartable transactions."""
    from history_recovery import RecoveryUnavailable
    from storage import ARCHIVE_REPLAY_PAGE_BYTES

    identity = (agent_id, job_id, base_generation, model_json, lifecycle_json, neural_json, publication_json)
    if cancelled():
        raise InterruptedError("Training generation staging cancelled")
    with store.lock, store.conn() as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """INSERT OR IGNORE INTO training_model_generations(
                generation_id,agent_id,job_id,base_generation,model_json,lifecycle_json,neural_json,
                publication_json,status,created_at)
                VALUES(?,?,?,?,?,?,?,?,'staging',?)""",
            (generation_id, *identity, time.time()),
        )
        stored = connection.execute(
            """SELECT agent_id,job_id,base_generation,model_json,lifecycle_json,neural_json,publication_json,
                      source_cursor,status
               FROM training_model_generations WHERE generation_id=?""", (generation_id,),
        ).fetchone()
        if tuple(stored)[:-2] != identity:
            raise RecoveryUnavailable("Training generation identity changed")
        source_cursor = stored["source_cursor"]
        if stored["status"] == "ready":
            return
    while True:
        if cancelled():
            raise InterruptedError("Training generation staging cancelled")
        with closing(trained.execute(
            f"SELECT id,{EXPERIENCE_NAMES} FROM active_historical_experiences "
            "WHERE agent_id=? AND id>? ORDER BY id LIMIT 129", (agent_id, source_cursor),
        )) as cursor:
            rows, has_more = bounded_archive_batch(cursor, ARCHIVE_REPLAY_PAGE_BYTES, max_rows=128)
        with store.lock, store.conn() as connection:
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
                source_cursor = state["source_cursor"]
                continue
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
                source_cursor = rows[-1]["id"]
            if not has_more:
                connection.execute(
                    "UPDATE training_model_generations SET status='ready' WHERE generation_id=?", (generation_id,),
                )
                return
