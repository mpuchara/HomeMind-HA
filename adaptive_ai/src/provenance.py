"""Durable provenance for HA events, policy decisions and learning experiences.

Contract v1 is additive. Missing provenance is represented as ``unknown``; migrations
never infer a historical user/automation origin from incomplete old rows. This module
also owns the persistent command/context evidence used to recognise HomeMind echoes
across a process restart.
"""
from __future__ import annotations

from sqlite_bulk_rows import insert_bounded_rows

import hashlib
import json
import math
import sqlite3
import threading
import time
import uuid
from collections import OrderedDict

from context import target_value
from control import same_value
from settings import iso_now, now_ts
from storage_budget import StoragePressure, storage_recording_paused
from sqlite_background import is_sqlite_corruption

CONTRACT_VERSION = 1
UNKNOWN = "unknown"


def _json(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, default=str)


def _finite(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def stable_event_id(entity_id, event_time, context_id=None, parent_id=None, state=None):
    """Stable key for an HA state event when HA does not provide an event UUID."""
    payload = [str(entity_id), float(event_time), context_id or "", parent_id or "",
               None if state is None else state.get("state")]
    digest = hashlib.sha256(_json(payload).encode("utf-8")).hexdigest()[:32]
    return "ha:" + digest


class ProvenanceJournal:
    def __init__(self, store, clock=now_ts):
        self.store = store
        self.clock = clock
        self._command_cache_lock = threading.RLock()
        self._command_cache = {}
        self._command_context_cache = {}
        self._event_cache_lock = threading.RLock()
        self._event_cache = OrderedDict()
        self._history_event_cache = OrderedDict()
        self._pending_events = OrderedDict()
        self._event_cache_limit = 8192
        # Soft overload threshold. Reaching it now triggers a synchronous batch flush
        # instead of deleting the oldest uncommitted event. Exact event origin is part of
        # the own-command replay exclusion boundary, so silent loss is not acceptable.
        self._pending_event_limit = 8192
        self._pending_event_overflow_sync = 0
        self._pending_event_overflow_errors = 0
        self._max_pending_events = 0
        # Backwards-compatible diagnostic counter. 0.14.132 never increments it.
        self._dropped_pending_events = 0
        self._event_audit_fault = None
        self._event_audit_gap_count = 0
        self._event_audit_gap_start = None
        self._event_audit_gap_end = None
        self.startup_diagnostics = {}
        started = time.perf_counter()
        self._migrate()
        self.startup_diagnostics['schema_seconds'] = time.perf_counter()-started
        self._ensure_recent_event_index()
        try:
            self._load_recent_event_cache()
        except sqlite3.DatabaseError as exc:
            if not self._latch_event_corruption(exc):
                raise
        started = time.perf_counter()
        self._load_active_command_cache()
        self.startup_diagnostics['active_command_cache_seconds'] = time.perf_counter()-started

    @staticmethod
    def _columns(c, table):
        return {row[1] for row in c.execute(f"PRAGMA table_info({table})").fetchall()}

    def _migrate(self):
        with self.store.lock, self.store.conn() as c:
            c.executescript(
                """
                CREATE TABLE IF NOT EXISTS provenance_events (
                    event_id TEXT PRIMARY KEY,
                    contract_version INTEGER NOT NULL,
                    event_time REAL NOT NULL,
                    received_time REAL NOT NULL,
                    entity_id TEXT NOT NULL,
                    context_id TEXT,
                    context_parent_id TEXT,
                    user_id TEXT,
                    source TEXT NOT NULL,
                    origin TEXT NOT NULL DEFAULT 'unknown',
                    state_json TEXT,
                    processed_time REAL
                );
                CREATE INDEX IF NOT EXISTS idx_provenance_events_entity_time
                    ON provenance_events(entity_id,event_time);
                CREATE INDEX IF NOT EXISTS idx_provenance_events_context
                    ON provenance_events(context_id,context_parent_id);

                CREATE TABLE IF NOT EXISTS provenance_history_links (
                    entity_id TEXT NOT NULL,
                    event_time REAL NOT NULL,
                    event_id TEXT NOT NULL,
                    PRIMARY KEY(entity_id,event_time)
                );
                CREATE INDEX IF NOT EXISTS idx_provenance_history_event
                    ON provenance_history_links(event_id);

                CREATE TABLE IF NOT EXISTS provenance_decisions (
                    decision_id TEXT PRIMARY KEY,
                    contract_version INTEGER NOT NULL,
                    created_time REAL NOT NULL,
                    agent_id TEXT NOT NULL,
                    generation_id TEXT,
                    trigger_event_id TEXT,
                    model_version INTEGER,
                    model_revision TEXT,
                    schema_version INTEGER,
                    schema_revision TEXT,
                    reward_version INTEGER,
                    feature_manifest_json TEXT NOT NULL,
                    allowed_actions_json TEXT NOT NULL,
                    chosen_action REAL,
                    model_desired REAL,
                    teaching_id INTEGER,
                    teaching_desired REAL,
                    experiment_id TEXT,
                    episode_id TEXT,
                    action_probability REAL,
                    dispatch_status TEXT,
                    dispatch_reason TEXT,
                    dispatch_time REAL,
                    dispatch_value REAL,
                    ack_event_id TEXT,
                    ack_time REAL,
                    outcome_reward REAL,
                    outcome_reason TEXT,
                    outcome_time REAL
                );
                CREATE INDEX IF NOT EXISTS idx_provenance_decisions_agent_time
                    ON provenance_decisions(agent_id,created_time);
                CREATE INDEX IF NOT EXISTS idx_provenance_decisions_event
                    ON provenance_decisions(trigger_event_id);

                CREATE TABLE IF NOT EXISTS provenance_commands (
                    command_id TEXT PRIMARY KEY,
                    decision_id TEXT,
                    entity_id TEXT NOT NULL,
                    target_property TEXT NOT NULL,
                    desired_value REAL NOT NULL,
                    deadband REAL NOT NULL,
                    created_time REAL NOT NULL,
                    dispatched_time REAL,
                    expires_time REAL NOT NULL,
                    status TEXT NOT NULL,
                    command_origin TEXT NOT NULL DEFAULT 'own_command'
                );
                CREATE INDEX IF NOT EXISTS idx_provenance_commands_entity
                    ON provenance_commands(entity_id,expires_time);
                CREATE INDEX IF NOT EXISTS idx_provenance_commands_decision
                    ON provenance_commands(decision_id);

                CREATE TABLE IF NOT EXISTS provenance_command_contexts (
                    context_id TEXT PRIMARY KEY,
                    command_id TEXT NOT NULL,
                    expires_time REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_provenance_command_contexts_command
                    ON provenance_command_contexts(command_id);

                CREATE TABLE IF NOT EXISTS provenance_experiences (
                    experience_key TEXT PRIMARY KEY,
                    contract_version INTEGER NOT NULL,
                    created_time REAL NOT NULL,
                    agent_id TEXT NOT NULL,
                    decision_id TEXT,
                    source_event_id TEXT,
                    experiment_id TEXT,
                    episode_id TEXT,
                    source TEXT NOT NULL,
                    origin TEXT NOT NULL DEFAULT 'unknown',
                    action_index INTEGER,
                    action_value REAL,
                    reward REAL,
                    features_json TEXT,
                    metadata_json TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_provenance_experiences_agent_time
                    ON provenance_experiences(agent_id,created_time);
                CREATE INDEX IF NOT EXISTS idx_provenance_experiences_decision
                    ON provenance_experiences(decision_id);
                """
            )
            # Additive forward migration for databases that briefly saw an earlier v1
            # draft. Existing rows stay unknown/own_command; no historical attribution is
            # fabricated from context_user_id or automation heuristics.
            event_cols = self._columns(c, "provenance_events")
            if "processed_time" not in event_cols:
                c.execute("ALTER TABLE provenance_events ADD COLUMN processed_time REAL")
            command_cols = self._columns(c, "provenance_commands")
            if "command_origin" not in command_cols:
                c.execute(
                    "ALTER TABLE provenance_commands ADD COLUMN command_origin TEXT NOT NULL DEFAULT 'own_command'"
                )

    def _remember_event(self, row):
        event_id = str(row["event_id"])
        key = (str(row["entity_id"]), float(row["event_time"]))
        with self._event_cache_lock:
            self._event_cache[event_id] = dict(row)
            self._event_cache.move_to_end(event_id)
            self._history_event_cache[key] = event_id
            self._history_event_cache.move_to_end(key)
            while len(self._event_cache) > self._event_cache_limit:
                old_id, old = self._event_cache.popitem(last=False)
                old_key = (str(old.get("entity_id") or ""), float(old.get("event_time") or 0.0))
                if self._history_event_cache.get(old_key) == old_id:
                    self._history_event_cache.pop(old_key, None)
            while len(self._history_event_cache) > self._event_cache_limit:
                self._history_event_cache.popitem(last=False)

    def _ensure_recent_event_index(self):
        # The restart cache orders by receipt, not event time. Entity/time indexes
        # cannot serve that order; without this index every boot scans/sorts the
        # complete audit table before HA ingestion starts. Retain the original
        # query and its cache/deduplication semantics even if optional DDL is denied.
        started = time.perf_counter()
        self.startup_diagnostics['recent_event_index_error'] = None
        try:
            with self.store.lock, self.store.conn() as c:
                if c.execute("SELECT 1 FROM sqlite_master WHERE type='index' "
                             "AND name='idx_provenance_events_received_219'").fetchone() is None:
                    # DDL otherwise autocommits in sqlite3: a post-statement or
                    # commit admission failure must be able to roll back the index.
                    c.execute('BEGIN IMMEDIATE')
                    c.execute('CREATE INDEX IF NOT EXISTS idx_provenance_events_received_219 '
                              'ON provenance_events(received_time DESC)')
        except StoragePressure as exc:
            self.startup_diagnostics['recent_event_index_error'] = str(exc)
        except sqlite3.OperationalError as exc:
            if not any(word in str(exc).lower() for word in ('locked', 'busy', 'interrupt', 'full')):
                raise
            self.startup_diagnostics['recent_event_index_error'] = str(exc)
        self.startup_diagnostics['recent_event_index_seconds'] = time.perf_counter()-started

    def _load_recent_event_cache(self):
        started = time.perf_counter()
        with self.store.conn() as c:
            rows = c.execute(
                "SELECT * FROM provenance_events ORDER BY received_time DESC LIMIT ?",
                (self._event_cache_limit,),
            ).fetchall()
        for row in reversed(rows):
            self._remember_event(dict(row))
        self.startup_diagnostics.update(recent_event_cache_seconds=time.perf_counter()-started,
                                        recent_event_cache_rows=len(rows))

    def pending_event_count(self):
        with self._event_cache_lock:
            return len(self._pending_events)

    def _latch_event_corruption(self, exc):
        if not is_sqlite_corruption(exc):
            return False
        with self._event_cache_lock:
            if self._event_audit_fault is None:
                self._event_audit_fault = dict(reason='database_corrupt', error=str(exc),
                    sqlite_errorcode=getattr(exc, 'sqlite_errorcode', None),
                    sqlite_errorname=getattr(exc, 'sqlite_errorname', None),
                    detected_ts=float(self.clock()))
        return True

    def event_audit_health(self):
        with self._event_cache_lock:
            return dict(paused=self._event_audit_fault is not None,
                fault=dict(self._event_audit_fault) if self._event_audit_fault else None,
                retained_events=len(self._pending_events), skipped_events=self._event_audit_gap_count,
                gap_start_ts=self._event_audit_gap_start, gap_end_ts=self._event_audit_gap_end,
                recovery='offline_database_check_required' if self._event_audit_fault else None)

    def flush_events_batch(self, limit=512):
        limit = max(1, int(limit))
        with self._event_cache_lock:
            if self._event_audit_fault is not None:
                # Keep the failed batch for recovery. Never repeat a corrupt INSERT
                # from a HA producer or a background writer on every new state.
                exc = sqlite3.DatabaseError(self._event_audit_fault['error'])
                for key in ('sqlite_errorcode', 'sqlite_errorname'):
                    if self._event_audit_fault.get(key) is not None:
                        setattr(exc, key, self._event_audit_fault[key])
                raise exc
            keys = list(self._pending_events.keys())[:limit]
            rows = [dict(self._pending_events.pop(key)) for key in keys]
        if not rows:
            return 0
        packed = [
            (
                row["event_id"], CONTRACT_VERSION, float(row["event_time"]),
                float(row["received_time"]), str(row["entity_id"]),
                row.get("context_id"), row.get("context_parent_id"), row.get("user_id"),
                str(row.get("source") or UNKNOWN), str(row.get("origin") or UNKNOWN),
                row.get("state_json"), row.get("processed_time"),
            )
            for row in rows
        ]
        links = [(str(row["entity_id"]), float(row["event_time"]), str(row["event_id"])) for row in rows]
        try:
            def write(c):
                insert_bounded_rows(c,
                    """INSERT INTO provenance_events
                       (event_id,contract_version,event_time,received_time,entity_id,context_id,
                        context_parent_id,user_id,source,origin,state_json,processed_time)
                    """, packed, 12,
                    """ ON CONFLICT(event_id) DO UPDATE SET
                         received_time=MIN(provenance_events.received_time,excluded.received_time),
                         origin=CASE WHEN provenance_events.origin='unknown' AND excluded.origin!='unknown'
                                     THEN excluded.origin ELSE provenance_events.origin END,
                         state_json=COALESCE(provenance_events.state_json,excluded.state_json),
                         processed_time=COALESCE(provenance_events.processed_time,excluded.processed_time)
                       WHERE excluded.received_time < provenance_events.received_time
                          OR (provenance_events.origin='unknown' AND excluded.origin!='unknown')
                          OR (provenance_events.state_json IS NULL AND excluded.state_json IS NOT NULL)
                          OR (provenance_events.processed_time IS NULL AND excluded.processed_time IS NOT NULL)""",
                )
                insert_bounded_rows(c,
                    "INSERT INTO provenance_history_links(entity_id,event_time,event_id)", links, 3,
                    " ON CONFLICT(entity_id,event_time) DO UPDATE SET event_id=excluded.event_id"
                    " WHERE provenance_history_links.event_id IS NOT excluded.event_id")

            self.store.persist("provenance.flush_events_batch", write, batch=True)
            return len(rows)
        except Exception as exc:
            with self._event_cache_lock:
                for row in reversed(rows):
                    self._pending_events[str(row["event_id"])] = row
                    self._pending_events.move_to_end(str(row["event_id"]), last=False)
                self._latch_event_corruption(exc)
            raise

    def _load_active_command_cache(self):
        """Hydrate restart-surviving command evidence once, outside event hot paths."""
        now = float(self.clock())
        with self.store.conn() as c:
            commands = [dict(row) for row in c.execute(
                """SELECT * FROM provenance_commands
                   WHERE expires_time>? AND status IN ('pending','dispatched')""",
                (now,),
            ).fetchall()]
            contexts = [dict(row) for row in c.execute(
                """SELECT context_id,command_id,expires_time
                   FROM provenance_command_contexts WHERE expires_time>?""",
                (now,),
            ).fetchall()]
        with self._command_cache_lock:
            self._command_cache = {str(row["command_id"]): row for row in commands}
            active = set(self._command_cache)
            self._command_context_cache = {
                str(row["context_id"]): (str(row["command_id"]), float(row["expires_time"]))
                for row in contexts if str(row["command_id"]) in active
            }

    def _purge_command_cache(self, now):
        expired = {
            command_id for command_id, row in self._command_cache.items()
            if float(row.get("expires_time") or 0.0) <= float(now)
            or str(row.get("status") or "") not in {"pending", "dispatched"}
        }
        for command_id in expired:
            self._command_cache.pop(command_id, None)
        for context_id, (command_id, expires) in list(self._command_context_cache.items()):
            if command_id not in self._command_cache or float(expires) <= float(now):
                self._command_context_cache.pop(context_id, None)

    def record_event(self, entity_id, state, *, event_time, received_time=None,
                     source="ha_state_changed", origin=UNKNOWN, event_id=None):
        event_time = float(event_time)
        received_time = float(self.clock() if received_time is None else received_time)
        context = (state or {}).get("context") or {}
        context_id = context.get("id")
        parent_id = context.get("parent_id")
        user_id = context.get("user_id")
        event_id = event_id or stable_event_id(entity_id, event_time, context_id, parent_id, state)
        origin = str(origin or UNKNOWN)
        payload = None if state is None else {
            "state": state.get("state"),
            "last_changed": state.get("last_changed"),
            "last_updated": state.get("last_updated"),
        }
        with self._event_cache_lock:
            existing = self._event_cache.get(str(event_id)) or self._pending_events.get(str(event_id))
            if existing is not None:
                return str(event_id), False
        row = {
            "event_id": str(event_id), "contract_version": CONTRACT_VERSION,
            "event_time": event_time, "received_time": received_time,
            "entity_id": str(entity_id), "context_id": context_id,
            "context_parent_id": parent_id, "user_id": user_id,
            "source": str(source), "origin": origin,
            "state_json": _json(payload) if payload is not None else None,
            "processed_time": None,
        }
        with self._event_cache_lock:
            corrupt = self._event_audit_fault is not None
            if corrupt:
                # Poll and websocket delivery can race on the same stable key.
                # Do not replace an already processed cache row or count it twice.
                if str(event_id) in self._event_cache or str(event_id) in self._pending_events:
                    return str(event_id), False
                # Live deduplication/origin remains RAM-first. Do not enqueue an
                # unbounded stream behind an irrecoverable audit-table failure.
                row['audit_gap_reason'] = 'database_corrupt'
                self._remember_event(row)
                self._event_audit_gap_count += 1
                self._event_audit_gap_start = (received_time if self._event_audit_gap_start is None
                                              else min(self._event_audit_gap_start, received_time))
                self._event_audit_gap_end = (received_time if self._event_audit_gap_end is None
                                            else max(self._event_audit_gap_end, received_time))
                return str(event_id), False
        if storage_recording_paused(self.store):
            # Keep origin in the bounded event cache for live command matching,
            # but suspend raw audit acquisition while disk admission is paused.
            with self._event_cache_lock:
                self._remember_event(row)
                self._dropped_pending_events += 1
            return str(event_id), False
        with self._event_cache_lock:
            overflow = len(self._pending_events) >= self._pending_event_limit
            if overflow:
                self._pending_event_overflow_sync += 1

        if overflow:
            # This path is exceptional (>8k uncommitted events). Prefer bounded
            # backpressure to silently deleting provenance. flush_events_batch restores
            # its own batch on failure; we then keep the new row in RAM as well, so an
            # extended SQLite outage may temporarily exceed the soft limit but never turns
            # a known own_command into UNKNOWN merely because the writer was busy.
            try:
                self.flush_events_batch(
                    min(512, max(1, int(self._pending_event_limit) // 4))
                )
            except Exception:
                with self._event_cache_lock:
                    self._pending_event_overflow_errors += 1

        # Recheck after the overload flush because another thread may have recorded the
        # same stable event id while this thread was outside the cache lock.
        with self._event_cache_lock:
            existing = self._event_cache.get(str(event_id)) or self._pending_events.get(
                str(event_id)
            )
            if existing is not None:
                return str(event_id), False
            if self._event_audit_fault is not None:
                # A concurrent writer may have detected corruption during the
                # overload flush. Re-enter the guarded RAM-only admission above.
                return self.record_event(entity_id, state, event_time=event_time,
                    received_time=received_time, source=source, origin=origin, event_id=event_id)
            self._remember_event(row)
            self._pending_events[str(event_id)] = dict(row)
            self._max_pending_events = max(
                int(self._max_pending_events), len(self._pending_events)
            )
        return str(event_id), True

    def event(self, event_id):
        if not event_id:
            return None
        event_id = str(event_id)
        with self._event_cache_lock:
            cached = self._event_cache.get(event_id)
            if cached is not None:
                self._event_cache.move_to_end(event_id)
                return dict(cached)
            pending = self._pending_events.get(event_id)
            if pending is not None:
                return dict(pending)
        with self.store.conn() as c:
            row = c.execute("SELECT * FROM provenance_events WHERE event_id=?", (event_id,)).fetchone()
        if not row:
            return None
        out = dict(row)
        self._remember_event(out)
        return out

    def event_processed(self, event_id):
        row = self.event(event_id)
        return bool(row and row.get("processed_time") is not None)

    def mark_event_processed(self, event_id, processed_time=None):
        if not event_id:
            return
        event_id = str(event_id)
        processed_time = float(self.clock() if processed_time is None else processed_time)
        with self._event_cache_lock:
            cached = self._event_cache.get(event_id)
            pending = self._pending_events.get(event_id)
            if cached is not None or pending is not None:
                if cached is not None and cached.get("processed_time") is None:
                    cached["processed_time"] = processed_time
                if pending is not None and pending.get("processed_time") is None:
                    pending["processed_time"] = processed_time
                return
        def write(c):
            c.execute(
                "UPDATE provenance_events SET processed_time=COALESCE(processed_time,?) WHERE event_id=? AND processed_time IS NULL",
                (processed_time, event_id),
            )

        self.store.persist("provenance.mark_event_processed", write)

    def history_provenance(self, entity_id, event_time, *, cache_only=False):
        key = (str(entity_id), float(event_time))
        with self._event_cache_lock:
            event_id = self._history_event_cache.get(key)
            if event_id is not None:
                row = self._event_cache.get(event_id) or self._pending_events.get(event_id)
                if row is not None:
                    self._history_event_cache.move_to_end(key)
                    if event_id in self._event_cache:
                        self._event_cache.move_to_end(event_id)
                    return dict(row)
        if cache_only:
            # Poll delivery must not query the historical audit database. The
            # command cache still supplies exact own-command origin in runtime.
            return {"origin": UNKNOWN, "source": UNKNOWN, "event_id": None}
        with self.store.conn() as c:
            row = c.execute(
                """SELECT e.* FROM provenance_history_links l
                   JOIN provenance_events e ON e.event_id=l.event_id
                   WHERE l.entity_id=? AND l.event_time=?""",
                key,
            ).fetchone()
        if not row:
            return {"origin": UNKNOWN, "source": UNKNOWN, "event_id": None}
        out = dict(row)
        self._remember_event(out)
        return out

    def generation_for_agent(self, agent_id):
        with self.store.conn() as c:
            exists = c.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_candidate_generations'"
            ).fetchone()
            if not exists:
                return None
            row = c.execute(
                """SELECT generation_id,generation_number,generation_type,root_agent_id
                   FROM agent_candidate_generations WHERE agent_id=?
                   ORDER BY created_ts DESC LIMIT 1""",
                (str(agent_id),),
            ).fetchone()
        return dict(row) if row else None

    def record_decision(self, *, decision_id, created_time, agent_id, generation_id=None,
                        trigger_event_id=None, model_version=None, model_revision=None,
                        schema_version=None, schema_revision=None, reward_version=None,
                        feature_manifest=None, allowed_actions=None, chosen_action=None,
                        model_desired=None, teaching_id=None, teaching_desired=None,
                        experiment_id=None, episode_id=None, action_probability=None):
        probability = _finite(action_probability)
        if probability is not None and not 0.0 <= probability <= 1.0:
            probability = None
        def write(c):
            c.execute(
                """INSERT OR IGNORE INTO provenance_decisions
                   (decision_id,contract_version,created_time,agent_id,generation_id,trigger_event_id,
                    model_version,model_revision,schema_version,schema_revision,reward_version,
                    feature_manifest_json,allowed_actions_json,chosen_action,model_desired,
                    teaching_id,teaching_desired,experiment_id,episode_id,action_probability)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (str(decision_id), CONTRACT_VERSION, float(created_time), str(agent_id),
                 generation_id, trigger_event_id, model_version, model_revision,
                 schema_version, schema_revision, reward_version,
                 _json(feature_manifest or {}), _json(list(allowed_actions or [])),
                 _finite(chosen_action), _finite(model_desired),
                 int(teaching_id) if teaching_id else None, _finite(teaching_desired),
                 experiment_id, episode_id, probability),
            )

        self.store.persist("provenance.record_decision", write, durable=True)
        return str(decision_id)

    def record_decisions_batch(self, rows):
        """Persist observation-only decisions in one transaction.

        Rows already contain their final dispatch_status/reason, so Shadow provenance
        avoids the old INSERT + UPDATE pair for every inference.
        """
        prepared = []
        for raw in rows or ():
            row = dict(raw or {})
            probability = _finite(row.get("action_probability"))
            if probability is not None and not 0.0 <= probability <= 1.0:
                probability = None
            prepared.append((
                str(row["decision_id"]), CONTRACT_VERSION, float(row["created_time"]),
                str(row["agent_id"]), row.get("generation_id"), row.get("trigger_event_id"),
                row.get("model_version"), row.get("model_revision"),
                row.get("schema_version"), row.get("schema_revision"), row.get("reward_version"),
                _json(row.get("feature_manifest") or {}),
                _json(list(row.get("allowed_actions") or [])),
                _finite(row.get("chosen_action")), _finite(row.get("model_desired")),
                int(row["teaching_id"]) if row.get("teaching_id") else None,
                _finite(row.get("teaching_desired")), row.get("experiment_id"),
                row.get("episode_id"), probability,
                None if row.get("dispatch_status") is None else str(row.get("dispatch_status")),
                None if row.get("dispatch_reason") is None else str(row.get("dispatch_reason")),
            ))
        if not prepared:
            return 0
        def write(c):
            before = c.total_changes
            insert_bounded_rows(c,
                """INSERT OR IGNORE INTO provenance_decisions
                   (decision_id,contract_version,created_time,agent_id,generation_id,trigger_event_id,
                    model_version,model_revision,schema_version,schema_revision,reward_version,
                    feature_manifest_json,allowed_actions_json,chosen_action,model_desired,
                    teaching_id,teaching_desired,experiment_id,episode_id,action_probability,
                    dispatch_status,dispatch_reason)
                   """, prepared, 22,
            )
            return int(c.total_changes - before)

        return self.store.persist("provenance.record_decisions_batch", write, batch=True)

    def decision(self, decision_id):
        flush = getattr(self.store, "_flush_provenance_decisions", None)
        if callable(flush):
            flush()
        flush_acks = getattr(self.store, "_flush_provenance_acks", None)
        if callable(flush_acks):
            flush_acks(str(decision_id))
        with self.store.conn() as c:
            row = c.execute("SELECT * FROM provenance_decisions WHERE decision_id=?", (str(decision_id),)).fetchone()
        if not row:
            return None
        out = dict(row)
        out["feature_manifest"] = json.loads(out.pop("feature_manifest_json") or "{}")
        out["allowed_actions"] = json.loads(out.pop("allowed_actions_json") or "[]")
        return out

    def mark_decision_status(self, decision_id, status, reason=None):
        def write(c):
            c.execute(
                "UPDATE provenance_decisions SET dispatch_status=?,dispatch_reason=? WHERE decision_id=?",
                (str(status), None if reason is None else str(reason), str(decision_id)),
            )

        self.store.persist("provenance.mark_decision_status", write)

    def mark_dispatch(self, decision_id, value, dispatched_time=None, episode_id=None):
        dispatched_time = float(self.clock() if dispatched_time is None else dispatched_time)
        episode_id = episode_id or str(decision_id)
        def write(c):
            c.execute(
                """UPDATE provenance_decisions SET dispatch_status='ACCEPTED',dispatch_time=?,
                   dispatch_value=?,episode_id=COALESCE(episode_id,?) WHERE decision_id=?""",
                (dispatched_time, _finite(value), episode_id, str(decision_id)),
            )

        self.store.persist("provenance.mark_dispatch", write)
        return episode_id

    def mark_ack(self, decision_id, event_id=None, ack_time=None):
        if not decision_id:
            return
        ack_time = float(self.clock() if ack_time is None else ack_time)
        def write(c):
            c.execute(
                """UPDATE provenance_decisions SET ack_event_id=COALESCE(?,ack_event_id),
                    ack_time=COALESCE(ack_time,?) WHERE decision_id=?""",
                (event_id, ack_time, str(decision_id)),
            )

        self.store.persist("provenance.mark_ack", write)

    def mark_acks_batch(self, rows):
        """Persist deferred HA acknowledgement links in one transaction.

        Live websocket ingestion may queue these audit fields in RAM so it never waits
        behind an unrelated SQLite writer. Batch semantics intentionally match repeated
        mark_ack calls: newest non-null event id wins while the first ack_time is kept.
        """
        prepared = []
        for raw in rows or ():
            if not raw:
                continue
            if isinstance(raw, dict):
                decision_id = raw.get("decision_id")
                event_id = raw.get("event_id")
                ack_time = raw.get("ack_time")
            else:
                decision_id, event_id, ack_time = raw
            if not decision_id:
                continue
            prepared.append((
                None if event_id is None else str(event_id),
                float(self.clock() if ack_time is None else ack_time),
                str(decision_id),
            ))
        if not prepared:
            return 0
        def write(c):
            before = c.total_changes
            c.executemany(
                """UPDATE provenance_decisions SET ack_event_id=COALESCE(?,ack_event_id),
                    ack_time=COALESCE(ack_time,?) WHERE decision_id=?""",
                prepared,
            )
            return int(c.total_changes - before)

        return self.store.persist("provenance.mark_acks_batch", write)

    def mark_outcome(self, decision_id, reward, reason, outcome_time=None):
        if not decision_id:
            return
        outcome_time = float(self.clock() if outcome_time is None else outcome_time)
        def write(c):
            c.execute(
                """UPDATE provenance_decisions SET outcome_reward=?,outcome_reason=?,outcome_time=?
                   WHERE decision_id=?""",
                (_finite(reward), None if reason is None else str(reason), outcome_time, str(decision_id)),
            )

        self.store.persist("provenance.mark_outcome", write)

    def reserve_command(self, agent, value, *, decision_id=None, command_id=None,
                        created_time=None, command_origin="own_command"):
        created_time = float(self.clock() if created_time is None else created_time)
        expires = created_time + max(30.0, float(agent.get("ack_timeout") or 0.0) * 2.0, 10.0)
        command_id = str(command_id or decision_id or uuid.uuid4())
        command_origin = str(command_origin or "own_command")
        def write(c):
            c.execute(
                """INSERT INTO provenance_commands
                   (command_id,decision_id,entity_id,target_property,desired_value,deadband,
                    created_time,dispatched_time,expires_time,status,command_origin)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(command_id) DO UPDATE SET
                     decision_id=COALESCE(excluded.decision_id,provenance_commands.decision_id),
                     desired_value=excluded.desired_value,deadband=excluded.deadband,
                     expires_time=MAX(provenance_commands.expires_time,excluded.expires_time),
                     command_origin=CASE
                       WHEN provenance_commands.command_origin='user_intent' THEN provenance_commands.command_origin
                       ELSE excluded.command_origin END,
                     status=CASE WHEN provenance_commands.status='dispatched' THEN provenance_commands.status ELSE excluded.status END""",
                (command_id, decision_id, agent["target_entity"], agent["target_property"],
                 float(value), float(agent.get("deadband") or 0.0), created_time, None, expires,
                 "pending", command_origin),
            )

        self.store.persist("provenance.reserve_command", write, durable=True)
        with self._command_cache_lock:
            self._purge_command_cache(created_time)
            previous = dict(self._command_cache.get(command_id) or {})
            self._command_cache[command_id] = {
                "command_id": command_id,
                "decision_id": decision_id or previous.get("decision_id"),
                "entity_id": previous.get("entity_id") or str(agent["target_entity"]),
                "target_property": previous.get("target_property") or str(agent["target_property"]),
                "desired_value": float(value),
                "deadband": float(agent.get("deadband") or 0.0),
                "created_time": float(previous.get("created_time") or created_time),
                "dispatched_time": previous.get("dispatched_time"),
                "expires_time": max(float(previous.get("expires_time") or 0.0), expires),
                "status": "dispatched" if previous.get("status") == "dispatched" else "pending",
                "command_origin": (
                    "user_intent" if previous.get("command_origin") == "user_intent"
                    else command_origin
                ),
            }
        return command_id

    def dispatch_command(self, command_id, response=None, dispatched_time=None):
        command_id = str(command_id)
        dispatched_time = float(self.clock() if dispatched_time is None else dispatched_time)
        contexts = []
        for state in response if isinstance(response, list) else []:
            if not isinstance(state, dict):
                continue
            context = state.get("context") or {}
            for key in ("id", "parent_id"):
                if context.get(key):
                    contexts.append(str(context[key]))
        with self._command_cache_lock:
            self._purge_command_cache(dispatched_time)
            cached = dict(self._command_cache.get(command_id) or {})
        expires = cached.get("expires_time")
        if expires is None:
            # Compatibility fallback for externally inserted command rows. Normal runtime
            # commands and restart-surviving commands are already memory-cached.
            with self.store.conn() as c:
                row = c.execute(
                    "SELECT * FROM provenance_commands WHERE command_id=?", (command_id,)
                ).fetchone()
            if not row:
                return
            cached = dict(row)
            expires = float(cached["expires_time"])
        def write(c):
            c.execute(
                "UPDATE provenance_commands SET dispatched_time=?,status='dispatched' WHERE command_id=?",
                (dispatched_time, command_id),
            )
            for context_id in set(contexts):
                c.execute(
                    """INSERT INTO provenance_command_contexts(context_id,command_id,expires_time)
                       VALUES(?,?,?) ON CONFLICT(context_id) DO UPDATE SET
                       command_id=excluded.command_id,expires_time=excluded.expires_time""",
                    (context_id, command_id, float(expires)),
                )

        self.store.persist("provenance.dispatch_command", write)
        with self._command_cache_lock:
            cached["dispatched_time"] = dispatched_time
            cached["status"] = "dispatched"
            self._command_cache[command_id] = cached
            for context_id in set(contexts):
                self._command_context_cache[context_id] = (command_id, float(expires))

    def fail_command(self, command_id):
        if not command_id:
            return
        command_id = str(command_id)
        now = float(self.clock())
        def write(c):
            c.execute("UPDATE provenance_commands SET status='failed',expires_time=? WHERE command_id=?",
                      (now, command_id))
            c.execute("DELETE FROM provenance_command_contexts WHERE command_id=?", (command_id,))

        self.store.persist("provenance.fail_command", write)
        with self._command_cache_lock:
            self._command_cache.pop(command_id, None)
            for context_id, (cached_id, _expires) in list(self._command_context_cache.items()):
                if cached_id == command_id:
                    self._command_context_cache.pop(context_id, None)

    def match_command_state(self, state):
        """Match a live HA state against the restart-safe active-command cache."""
        if not state:
            return None
        now = float(self.clock())
        entity_id = str(state.get("entity_id") or "")
        context = state.get("context") or {}
        context_ids = [str(context[k]) for k in ("id", "parent_id") if context.get(k)]
        with self._command_cache_lock:
            self._purge_command_cache(now)
            for context_id in context_ids:
                match = self._command_context_cache.get(context_id)
                if not match:
                    continue
                command_id, expires = match
                row = self._command_cache.get(command_id)
                if row and float(expires) > now:
                    return dict(row)
            rows = sorted(
                (
                    dict(row) for row in self._command_cache.values()
                    if str(row.get("entity_id") or "") == entity_id
                ),
                key=lambda row: float(row.get("created_time") or 0.0),
                reverse=True,
            )[:8]
        for row in rows:
            current = target_value(state, row["target_property"])
            if current is not None and same_value(current, row["desired_value"], row["deadband"]):
                return row
        return None

    def experience_exists(self, experience_key):
        if not experience_key:
            return False
        with self.store.conn() as c:
            return bool(c.execute("SELECT 1 FROM provenance_experiences WHERE experience_key=?",
                                  (str(experience_key),)).fetchone())

    def record_experience(self, *, experience_key, agent_id, source, origin=UNKNOWN,
                          decision_id=None, source_event_id=None, experiment_id=None,
                          episode_id=None, action_index=None, action_value=None, reward=None,
                          features=None, metadata=None, created_time=None):
        created_time = float(self.clock() if created_time is None else created_time)
        def write(c):
            cur = c.execute(
                """INSERT OR IGNORE INTO provenance_experiences
                   (experience_key,contract_version,created_time,agent_id,decision_id,source_event_id,
                    experiment_id,episode_id,source,origin,action_index,action_value,reward,
                    features_json,metadata_json)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (str(experience_key), CONTRACT_VERSION, created_time, str(agent_id), decision_id,
                 source_event_id, experiment_id, episode_id, str(source), str(origin or UNKNOWN),
                 None if action_index is None else int(action_index), _finite(action_value), _finite(reward),
                 _json({str(k): v for k, v in (features or {}).items()}) if features is not None else None,
                 _json(metadata or {}) if metadata is not None else None),
            )
            return bool(cur.rowcount)

        return self.store.persist("provenance.record_experience", write)

    def record_experiences_batch(self, records):
        """Persist a bounded group of provenance facts in one transaction.

        This is the replay counterpart of record_experience().  It preserves the exact
        idempotency-key contract while avoiding one WAL commit per historical dwell.
        """
        records = list(records or [])
        if not records:
            return 0
        packed = []
        default_created = float(self.clock())
        for row in records:
            packed.append((
                str(row["experience_key"]),
                CONTRACT_VERSION,
                float(row.get("created_time") if row.get("created_time") is not None else default_created),
                str(row["agent_id"]),
                row.get("decision_id"),
                row.get("source_event_id"),
                row.get("experiment_id"),
                row.get("episode_id"),
                str(row["source"]),
                str(row.get("origin") or UNKNOWN),
                None if row.get("action_index") is None else int(row["action_index"]),
                _finite(row.get("action_value")),
                _finite(row.get("reward")),
                (_json({str(k): v for k, v in (row.get("features") or {}).items()})
                 if row.get("features") is not None else None),
                (_json(row.get("metadata") or {}) if row.get("metadata") is not None else None),
            ))
        def write(c):
            before = int(c.total_changes)
            c.executemany(
                """INSERT OR IGNORE INTO provenance_experiences
                   (experience_key,contract_version,created_time,agent_id,decision_id,source_event_id,
                    experiment_id,episode_id,source,origin,action_index,action_value,reward,
                    features_json,metadata_json)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                packed,
            )
            return max(0, int(c.total_changes) - before)

        return self.store.persist("provenance.record_experiences_batch", write)

    def commit_feedback_model(self, *, experience_key, agent_id, model, action_index,
                              action_value, reward, reason, features, user_id=None,
                              decision_id=None, source_event_id=None, episode_id=None,
                              experiment_id=None, source="live", origin=UNKNOWN,
                              metadata=None):
        """Atomically persist one learned feedback update and its idempotency key.

        Caller holds ``store.lock`` while checking ``experience_exists``, mutating the
        in-memory policy and entering this method. Store.lock is re-entrant. The model,
        feedback row and experience key commit in one SQLite transaction, so retry after
        restart cannot apply the same update twice.
        """
        model = dict(model)
        def write(c):
            if c.execute("SELECT 1 FROM provenance_experiences WHERE experience_key=?",
                         (str(experience_key),)).fetchone():
                return False
            model["_history_watermark"] = c.execute(
                "SELECT COALESCE(MAX(id),0) FROM active_historical_experiences WHERE agent_id=?",
                (str(agent_id),),
            ).fetchone()[0]
            previous = c.execute("SELECT model_json FROM rl_models WHERE agent_id=?", (str(agent_id),)).fetchone()
            if previous and "_benchmark_counts" not in model:
                try:
                    model["_benchmark_counts"] = json.loads(previous[0]).get("_benchmark_counts", {})
                except (TypeError, ValueError):
                    model["_benchmark_counts"] = {}
            c.execute(
                """INSERT INTO rl_models(agent_id,model_json,updated_at) VALUES(?,?,?)
                   ON CONFLICT(agent_id) DO UPDATE SET model_json=excluded.model_json,updated_at=excluded.updated_at""",
                (str(agent_id), _json(model), iso_now()),
            )
            c.execute(
                """INSERT INTO rl_feedback(agent_id,created_at,action_index,action_value,reward,reason,
                   features_json,user_id,source) VALUES(?,?,?,?,?,?,?,?,?)""",
                (str(agent_id), iso_now(), int(action_index), float(action_value), float(reward), str(reason),
                 _json({str(k): v for k, v in features.items()}), user_id, str(source)),
            )
            c.execute(
                """INSERT INTO provenance_experiences
                   (experience_key,contract_version,created_time,agent_id,decision_id,source_event_id,
                    experiment_id,episode_id,source,origin,action_index,action_value,reward,
                    features_json,metadata_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (str(experience_key), CONTRACT_VERSION, float(self.clock()), str(agent_id), decision_id,
                 source_event_id, experiment_id, episode_id, str(source), str(origin or UNKNOWN),
                 int(action_index), float(action_value), float(reward),
                 _json({str(k): v for k, v in features.items()}), _json(metadata or {})),
            )
            return True

        return self.store.persist("provenance.commit_feedback_model", write, durable=True)

    def list_experiences(self, agent_id=None):
        with self.store.conn() as c:
            if agent_id is None:
                rows = c.execute("SELECT * FROM provenance_experiences ORDER BY created_time,experience_key").fetchall()
            else:
                rows = c.execute("SELECT * FROM provenance_experiences WHERE agent_id=? ORDER BY created_time,experience_key",
                                 (str(agent_id),)).fetchall()
        return [dict(r) for r in rows]
