"""Bounded, read-only source salvage into a disposable training generation.

No repair SQL is ever run on the source. SQLite's read transaction includes WAL.
Missing physical keys are mapped to time ONLY using a separately readable covering
index; physical row order is never interpreted as chronological order.
"""
import json
import hashlib
import math
import uuid
from contextlib import closing
from pathlib import Path

from archive_reads import archive_read_snapshot, open_archive_reader
from model_generations import (active_experience_generation, inherited_experience_prefix,
                               resume_experience_ranges, shared_resume_prefix, stage_experiences)

CONTRACT = "training-history-generation-v2"
CORRECT_TABLES = ('rl_feedback', 'teaching_labels', 'teaching_rl_labels',
    'manual_context_feedback', 'manual_feedback_journal', 'manual_feedback_effects',
    'agent_correct_operations', 'tiny_mlp_correct_batches', 'tiny_mlp_correct_samples')


def correct_predicate(conn, table, agent_ids):
    if not agent_ids:
        return '', ()
    columns = {r[1] for r in conn.execute(f'PRAGMA table_info({quote(table)})')}
    marks = ','.join('?' for _ in agent_ids)
    relations = [c for c in ('agent_id','root_agent_id','parent_agent_id') if c in columns]
    if relations:
        return '('+' OR '.join(c+f' IN ({marks})' for c in relations)+')',tuple(agent_ids)*len(relations)
    if table=='manual_feedback_effects':
        return f'feedback_id IN (SELECT feedback_id FROM manual_feedback_journal WHERE agent_id IN ({marks}) OR root_agent_id IN ({marks}))',tuple(agent_ids)*2
    if table=='tiny_mlp_correct_samples':
        nested, params = correct_predicate(conn,'tiny_mlp_correct_batches',agent_ids)
        return 'batch_id IN (SELECT batch_id FROM tiny_mlp_correct_batches WHERE '+nested+')',params
    raise RecoveryUnavailable(f'Unknown Correct dependency layout: {table}')


def correct_fingerprint(conn, agent_ids=None, on_row=None):
    digest = hashlib.sha256()
    for table in CORRECT_TABLES:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name=? AND type='table'", (table,)).fetchone():
            digest.update(table.encode())
            predicate, params = correct_predicate(conn,table,agent_ids)
            where = ' WHERE '+predicate if predicate else ''
            for row in conn.execute(f'SELECT * FROM {quote(table)}'+where+' ORDER BY rowid', params):
                if on_row is not None:
                    on_row(table)
                digest.update(json.dumps(tuple(row), sort_keys=True, default=str).encode())
    return digest.hexdigest()


class RecoveryUnavailable(RuntimeError):
    preserve_training_state = True


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def prepare_generation(*args, **kwargs):
    from training_generation import prepare_generation as prepare
    return prepare(*args, **kwargs)


def safe_segments(report, start, end):
    """Global trust boundaries: conservative across all selected context entities."""
    gaps = sorted((max(start, g['start_ts']), min(end, g['end_ts'])) for g in report['gaps']
                  if g['start_ts'] <= end and g['end_ts'] >= start)
    segments, cursor = [], start
    for lo, hi in gaps:
        if lo > cursor:
            segments.append((cursor, math.nextafter(lo, -math.inf)))
        cursor = max(cursor, math.nextafter(hi, math.inf))
    if cursor < end:
        segments.append((cursor, end))
    return segments


def trusted_segment_start(connection, entities, lo, hi, *, cancelled=lambda: False):
    """Find the first causal observation per entity in short timestamp-ordered pages."""
    page_size = 512
    common = None
    for entity in entities:
        after = (lo, 0)
        first = None
        while True:
            if cancelled():
                raise InterruptedError('Training segment synchronization cancelled')
            with closing(connection.execute(
                'SELECT ts,id,received_ts FROM recovery_rows WHERE entity_id=? '
                'AND (ts,id)>(?,?) AND ts<=? ORDER BY ts,id LIMIT ?',
                (entity, *after, hi if first is None else first, page_size),
            )) as cursor:
                page = cursor.fetchall()
            if not page:
                break
            for stamp, _, received in page:
                available = max(stamp, received) if received is not None else stamp
                if available <= hi and (first is None or available < first):
                    first = available
            after = tuple(page[-1][:2])
            if len(page) < page_size or (first is not None and after[0] >= first):
                break
        if first is None:
            return None
        common = first if common is None else max(common, first)
    return common


LIFECYCLE_COLUMNS = ('training_state', 'mode', 'benchmark_score', 'benchmark_samples',
    'benchmark_source', 'benchmark_detail_json', 'benchmark_updated_at',
    'training_window_start_ts', 'training_cursor_ts', 'training_window_end_ts',
    'training_progress', 'training_updated_at')


def generation_already_published(store, agent_id, job_id):
    if not job_id:
        return False
    with store.conn() as conn:
        return _publication_receipt(conn, agent_id, job_id)


def _publication_receipt(conn, agent_id, job_id):
    if not job_id:
        return False
    return bool(
        conn.execute("""SELECT 1 FROM training_model_generations
                     WHERE agent_id=? AND job_id=? AND status IN ('active','previous') LIMIT 1""",
                     (agent_id, job_id)).fetchone()
        or (conn.execute("SELECT 1 FROM sqlite_master WHERE name='__training_published_jobs'").fetchone()
            and conn.execute('SELECT 1 FROM __training_published_jobs WHERE agent_id=? AND job_id=?',
                             (agent_id, job_id)).fetchone())
    )


def _validate_publication(store, conn, manifest, agent_id, expected_fingerprint, fingerprint):
    current_row = conn.execute('SELECT * FROM agents WHERE id=?', (agent_id,)).fetchone()
    current = store._agent_dict(current_row) if current_row is not None else None
    if current is None or fingerprint(current) != expected_fingerprint:
        raise RecoveryUnavailable("Agent changed before atomic publication")
    if manifest.get("agent_id") not in (None, agent_id):
        raise RecoveryUnavailable("Training generation belongs to a different agent")
    boundary = (manifest.get('snapshot_lifecycle') or {}).get('boundary')
    if boundary:
        from training_snapshot import validate

        validate(conn, boundary)
    if correct_fingerprint(conn, manifest.get('correct_agent_ids')) != manifest.get('correct_fingerprint'):
        raise RecoveryUnavailable('Correct changed during training; previous model retained, retry with new labels')
    previous_model = conn.execute('SELECT model_json FROM rl_models WHERE agent_id=?', (agent_id,)).fetchone()
    current_digest = hashlib.sha256(previous_model[0].encode()).hexdigest() if previous_model else None
    if manifest.get('agent_id') and current_digest != manifest.get('model_fingerprint'):
        raise RecoveryUnavailable('Live model changed during training; previous state retained, retry required')
    shared_resume = manifest.get('shared_resume_experiences')
    if shared_resume is not None:
        base = active_experience_generation(conn, agent_id)
        watermark = int(json.loads(previous_model[0]).get('_history_watermark') or 0) if previous_model else 0
        experience_fence = (boundary or {}).get('tables', {}).get('historical_experiences')
        if (watermark <= 0 or not experience_fence
                or shared_resume != resume_experience_ranges(conn, base, watermark, experience_fence['upper'])):
            raise RecoveryUnavailable('Frozen Resume experience ranges changed; previous model retained')
    previous_neural = conn.execute('SELECT * FROM tiny_mlp_shadow_models WHERE agent_id=?', (agent_id,)).fetchone()
    if 'neural_fingerprint' in manifest:
        digest = hashlib.sha256(json.dumps(tuple(previous_neural), default=str).encode()).hexdigest() if previous_neural else None
        if digest != manifest['neural_fingerprint']:
            raise RecoveryUnavailable('Live neural model changed during training; previous state retained')
    return current, previous_model, previous_neural


def _result_generation_id(agent_id, job_id, token):
    return hashlib.sha256(json.dumps([agent_id, job_id, token]).encode()).hexdigest()


def _staged_digest(model, lifecycle, neural, segments):
    """Cover activation metadata without rereading the experience payload."""
    digest = hashlib.sha256()
    for value in (model, lifecycle, neural, sorted(segments)):
        digest.update(json.dumps(value, separators=(',', ':')).encode())
        digest.update(b'\0')
    return digest.hexdigest()


def staged_generation_matches(store, agent_id, job_id, token, model):
    if not job_id or not token or not isinstance(model, dict):
        return False
    with store.conn() as conn:
        row = conn.execute(
            """SELECT model_json FROM training_model_generations
               WHERE generation_id=? AND agent_id=? AND job_id=? AND status='ready'""",
            (_result_generation_id(agent_id, job_id, token), agent_id, job_id),
        ).fetchone()
    return row is not None and json.loads(row[0]) == model


def publish_generation(store, path, agent_id, expected_fingerprint, fingerprint, *, job_id=None,
                       publication_token=None, cancelled=lambda: False, before_activation=None):
    """Stage historical experiences in short transactions, then switch the active model atomically."""
    from tiny_mlp_shadow import ensure_tables

    if generation_already_published(store, agent_id, job_id):
        return
    ensure_tables(store)
    def ensure_publication_tables(conn):
        conn.execute('CREATE TABLE IF NOT EXISTS training_generation_backup(agent_id TEXT PRIMARY KEY,agent_json TEXT,model_json TEXT,neural_json TEXT)')
        if job_id:
            conn.execute('CREATE TABLE IF NOT EXISTS __training_published_jobs ('
                         'agent_id TEXT PRIMARY KEY, job_id TEXT NOT NULL)')
    store.persist("publication_schema", ensure_publication_tables)
    if not Path(path).is_file() and job_id and publication_token:
        if before_activation is not None:
            before_activation()
        return _activate_generation(
            store, agent_id, expected_fingerprint, fingerprint,
            _result_generation_id(agent_id, job_id, publication_token), job_id, cancelled,
        )
    with closing(open_archive_reader(path)) as trained, archive_read_snapshot(trained):
        manifest = json.loads(trained.execute("SELECT payload FROM recovery_manifest").fetchone()[0])
        if manifest['status'] != 'TRAINED':
            raise RecoveryUnavailable("Incomplete training generation")
        if publication_token and manifest.get("publication_token") != publication_token:
            raise RecoveryUnavailable("Worker result and generation identity differ")
        with store.conn() as conn, archive_read_snapshot(conn):
            if _publication_receipt(conn, agent_id, job_id):
                return
            _, previous_model, _ = _validate_publication(store, conn, manifest, agent_id, expected_fingerprint, fingerprint)
            base_generation = active_experience_generation(conn, agent_id)
        prefix_limit = 0
        inherited_count, inherited_last_id, segments = 0, 0, []
        boundary = (manifest.get("snapshot_lifecycle") or {}).get("boundary") or {}
        shared_resume = manifest.get("shared_resume_experiences")
        if shared_resume is not None:
            if manifest.get('rebuild') is not False or manifest.get('history_payload_mode') != 'shared_verified':
                raise RecoveryUnavailable('Shared Resume ranges in an incompatible training generation')
            prefix_limit = shared_resume['watermark']
            with store.conn() as conn:
                try:
                    inherited_count, inherited_last_id, segments = shared_resume_prefix(
                        conn, agent_id, shared_resume, cancelled=cancelled,
                    )
                except ValueError as exc:
                    raise RecoveryUnavailable(str(exc)) from exc
        elif (manifest.get("rebuild") is False and previous_model is not None and base_generation
                and "historical_experiences" in boundary.get("tables", {})):
            prefix_limit = int(json.loads(previous_model[0]).get("_history_watermark") or 0)
            with store.conn() as conn:
                try:
                    inherited_count, inherited_last_id, segments = inherited_experience_prefix(
                        conn, trained, agent_id, base_generation, prefix_limit, cancelled=cancelled,
                    )
                except ValueError as exc:
                    raise RecoveryUnavailable(str(exc)) from exc

        model_row = trained.execute(
            "SELECT model_json,updated_at FROM rl_models WHERE agent_id=?", (agent_id,),
        ).fetchone()
        lifecycle = trained.execute(
            'SELECT '+','.join(LIFECYCLE_COLUMNS)+' FROM agents WHERE id=?', (agent_id,),
        ).fetchone()
        if model_row is None or lifecycle is None:
            raise RecoveryUnavailable("No saved trained model or lifecycle; previous model retained")
        model = json.loads(model_row["model_json"])
        expected_count, source_watermark, min_id = trained.execute(
            "SELECT COUNT(*),COALESCE(MAX(id),0),MIN(id) FROM active_historical_experiences WHERE agent_id=?", (agent_id,),
        ).fetchone()
        if shared_resume is not None:
            if min_id is not None and min_id <= prefix_limit:
                raise RecoveryUnavailable('Resume worker overlaps the frozen experience prefix')
            expected_count += inherited_count
            source_watermark = max(source_watermark, inherited_last_id)
            if (manifest.get('quality') or {}).get('experiences') != expected_count:
                raise RecoveryUnavailable('Resume worker and source disagree on the experience count')
        if (shared_resume is not None or '_history_watermark' in model) and model.get('_history_watermark') != source_watermark:
            raise RecoveryUnavailable("Trained model does not cover the staged experiences")
        neural = None
        neural_available = trained.execute(
            "SELECT 1 FROM sqlite_master WHERE name='tiny_mlp_shadow_models' AND type='table'"
        ).fetchone() is not None
        if neural_available:
            neural = trained.execute("SELECT * FROM tiny_mlp_shadow_models WHERE agent_id=?", (agent_id,)).fetchone()
        neural_json = json.dumps(dict(neural)) if neural is not None else None
        token = manifest.get("publication_token") or uuid.uuid4().hex
        generation_id = _result_generation_id(agent_id, job_id, token)
        lifecycle_json = json.dumps(tuple(lifecycle))
        publication = dict(
            staged_digest=_staged_digest(model_row["model_json"], lifecycle_json, neural_json, segments),
            manifest={key: manifest[key] for key in ("agent_id", "snapshot_lifecycle", "correct_agent_ids",
                       "correct_fingerprint", "model_fingerprint", "neural_fingerprint",
                       "shared_resume_experiences") if key in manifest},
            expected_fingerprint=expected_fingerprint, expected_count=expected_count,
            source_watermark=source_watermark, updated_at=model_row["updated_at"],
            neural_available=neural_available,
        )
        if inherited_count:
            publication.update(inherited_count=inherited_count, prefix_limit=prefix_limit)
        try:
            stage_experiences(store, trained, agent_id, generation_id, job_id, base_generation,
                              model_row["model_json"], lifecycle_json, neural_json,
                              json.dumps(publication),
                              inherited_watermark=prefix_limit if segments else 0,
                              inherited_count=inherited_count, inherited_last_id=inherited_last_id,
                              segments=segments,
                              cancelled=cancelled)
        except RecoveryUnavailable:
            if generation_already_published(store, agent_id, job_id):
                return
            raise

    if before_activation is not None:
        before_activation()
    _activate_generation(store, agent_id, expected_fingerprint, fingerprint, generation_id, job_id, cancelled)


def _activate_generation(store, agent_id, expected_fingerprint, fingerprint, generation_id, job_id, cancelled):
    from training_snapshot import release_training_windows

    def activate(conn):
        conn.execute("BEGIN IMMEDIATE")
        if _publication_receipt(conn, agent_id, job_id):
            return
        if cancelled():
            raise InterruptedError("Training generation activation cancelled")
        staged = conn.execute(
            "SELECT * FROM training_model_generations WHERE generation_id=? AND agent_id=?",
            (generation_id, agent_id),
        ).fetchone()
        if staged is None or staged["status"] != "ready" or staged["job_id"] != job_id:
            raise RecoveryUnavailable("Incomplete staged experiences; previous model retained")
        publication = json.loads(staged["publication_json"])
        segments = [tuple(row) for row in conn.execute(
            "SELECT source_generation,through_id FROM training_experience_segments WHERE generation_id=?",
            (generation_id,),
        )]
        if publication.get("staged_digest") != _staged_digest(
                staged["model_json"], staged["lifecycle_json"], staged["neural_json"], segments):
            raise RecoveryUnavailable("Staged model or inherited segments changed before activation")
        if (publication["expected_fingerprint"] != expected_fingerprint
                or publication["expected_count"] != staged["experience_count"]
                or max(publication["source_watermark"], publication.get("prefix_limit", 0)) != staged["source_cursor"]):
            raise RecoveryUnavailable("Staged experience evidence does not match the worker result")
        if active_experience_generation(conn, agent_id) != staged["base_generation"]:
            raise RecoveryUnavailable("Active experience generation changed before publication")
        manifest = publication["manifest"]
        current, previous_model, previous_neural = _validate_publication(
            store, conn, manifest, agent_id, expected_fingerprint, fingerprint,
        )
        conn.execute('INSERT OR REPLACE INTO training_generation_backup VALUES(?,?,?,?)', (
            agent_id, json.dumps(current), previous_model[0] if previous_model else None,
            json.dumps(dict(previous_neural)) if previous_neural else None,
        ))
        model = json.loads(staged["model_json"])
        model['_history_watermark'] = staged["watermark"]
        encoded = json.dumps(model)
        conn.execute("INSERT OR REPLACE INTO rl_models(agent_id,model_json,updated_at) VALUES(?,?,?)",
                     (agent_id, encoded, publication["updated_at"]))
        values = json.loads(staged["lifecycle_json"])
        conn.execute('UPDATE agents SET training_experience_generation=?,'
                     + ','.join(column+'=?' for column in LIFECYCLE_COLUMNS)+' WHERE id=?',
                     (generation_id, *values, agent_id))
        if publication["neural_available"]:
            conn.execute("DELETE FROM tiny_mlp_shadow_models WHERE agent_id=?", (agent_id,))
            if staged["neural_json"] is not None:
                neural_payload = json.loads(staged["neural_json"])
                names = ",".join(map(quote, neural_payload))
                placeholders = ",".join("?" for _ in neural_payload)
                conn.execute(f"INSERT INTO tiny_mlp_shadow_models ({names}) VALUES ({placeholders})",
                             tuple(neural_payload.values()))
        conn.execute("UPDATE training_model_generations SET status='previous' WHERE generation_id=? AND agent_id=?",
                     (staged["base_generation"], agent_id))
        conn.execute("UPDATE training_model_generations SET status='active', model_json=? WHERE generation_id=?",
                     (encoded, generation_id))
        release_training_windows(conn, (manifest.get('snapshot_lifecycle') or {}).get('boundary'))
        if job_id:
            conn.execute('INSERT OR REPLACE INTO __training_published_jobs VALUES(?,?)', (agent_id, job_id))
    store.persist("generation_activate", activate, durable=True)
    store.touch_agent_index()
