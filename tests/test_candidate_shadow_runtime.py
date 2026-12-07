import tempfile
import time
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import storage
from agent_candidates import AgentCandidateManager, ensure_tables, install_store_overlay
from agent_candidate_conservative_correct import install as install_conservative_correct
from agent_candidate_lineage import install as install_lineage
import agent_candidate_shadow_runtime as shadow_runtime_module
from agent_candidate_shadow_runtime import ensure_shadow_tables, install as install_shadow_runtime


class FakeTeaching:
    def teach(self, engine, agent, desired=None, sample_ts=None):
        return {"ok": True}

    def undo(self, engine, agent):
        return {"ok": True}


class FakeRLTeaching:
    def add_label(self, agent, desired, sample_ts):
        return {"ok": True}

    def undo(self, agent):
        return {"ok": True}

    def labels(self, agent_id):
        return []

    def status(self, agent_id):
        return {"state": "idle"}


class FakeExecutor:
    def __init__(self):
        self.release_control = Mock()
        self.service = Mock(side_effect=AssertionError("Candidate Shadow must never dispatch HA service"))

    @contextmanager
    def target_lock(self, entity_id):
        yield


class FakeHandler:
    def do_GET(self):
        return None

    def do_POST(self):
        return None

    def do_DELETE(self):
        return None


class FakeQueue:
    def status_for(self, agent_id):
        return None

    def cancel(self, agent_id):
        return False

    def enqueue(self, *args, **kwargs):
        return {"state": "queued"}


class DummyPolicy:
    def __init__(self, store, agent):
        self.store = store
        self.agent = agent
        self.model = store.get_model(agent["id"]) or {}
        self.actions = [0.0, 1.0]
        self.horizons = [1.0]
        self.model_revision = self.model.get("model_revision")
        self.selection_meta = dict(self.model.get("selection_meta") or {})
        self.schema = SimpleNamespace(version=(self.model.get("schema") or {}).get("version"))

    def features(self, state_map, history, at_ts=None):
        state = (state_map or {}).get("binary_sensor.presence") or {}
        present = 1.0 if str(state.get("state")) == "on" else 0.0
        return {0: 1.0, 1: present}, {}, {"at_ts": at_ts}

    def predict(self, features):
        return {"value": float(self.model.get("prediction", 0.0))}, float(self.model.get("confidence", .9)), [], 1.0, 1.0, 0.0

    def serialize(self):
        return dict(self.model)


class CandidateShadowRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Path(self.temp.name) / "candidate-shadow.db"
        self.store = storage.Store(self.db)
        install_store_overlay(self.store)
        ensure_tables(self.store)
        self.root = self.store.create_agent({
            "name": "Shadow light",
            "target_entity": "light.shadow",
            "target_property": "power",
            "min_value": 0,
            "max_value": 1,
            "deadband": .5,
            "action_interval": .25,
            "exploration_step": 1,
            "input_entities": ["binary_sensor.presence"],
        })
        self.root_model = {
            "version": 10,
            "model_revision": "g0-rev",
            "schema": {"version": 11, "entities": ["binary_sensor.presence"]},
            "selection_meta": {"schema_revision": 10},
            "prediction": 0.0,
            "confidence": .82,
        }
        self.store.save_model(self.root["id"], self.root_model)
        self.store.set_training_state(self.root["id"], "qualified", score=.95, samples=100, source="test", detail={})
        self.root = self.store.get_agent(self.root["id"])
        self.executor = FakeExecutor()
        self.engine = SimpleNamespace(
            teaching=FakeTeaching(), rl_teaching=FakeRLTeaching(), models={}, runtime={},
            executor=self.executor, temporal_history=None,
            process_agent=lambda *args, **kwargs: None,
            own_command_echo=lambda *args, **kwargs: False,
            wake_event=SimpleNamespace(set=lambda: None),
            lock=threading.RLock(), state_revision=0, state_map=self._states(),
            all_agent_configs={str(self.root["id"]): dict(self.root)},
            _inference_tls=threading.local(),
            context=SimpleNamespace(
                area_for=lambda _entity: None,
                home=SimpleNamespace(area_sources={}),
            ),
        )
        def on_state_changed(data):
            entity_id = data.get("entity_id")
            if not entity_id:
                return None
            with self.engine.lock:
                self.engine.state_revision += 1
                new_state = data.get("new_state")
                if new_state is None:
                    self.engine.state_map.pop(entity_id, None)
                else:
                    self.engine.state_map[entity_id] = new_state
            return None
        self.engine.on_state_changed = on_state_changed
        self.engine.policy = lambda agent: DummyPolicy(self.store, agent)
        self.core = SimpleNamespace(
            STORE=self.store, ENGINE=self.engine, Handler=FakeHandler,
            TRAINING_QUEUE=FakeQueue(), HISTORY=None,
        )
        base = AgentCandidateManager(self.core, start_worker=False)
        self.manager = install_shadow_runtime(install_lineage(install_conservative_correct(base)))

    def tearDown(self):
        self.manager.stop()
        self.temp.cleanup()

    @staticmethod
    def _states(light="off", presence="on", user_id=None, parent_id=None):
        context = {}
        if user_id is not None:
            context["user_id"] = user_id
        if parent_id is not None:
            context["parent_id"] = parent_id
        return {
            "light.shadow": {"entity_id": "light.shadow", "state": light, "attributes": {}, "context": context},
            "binary_sensor.presence": {"entity_id": "binary_sensor.presence", "state": presence, "attributes": {}},
        }

    def _mark_trained(self, parent_agent_id, candidate_id, generation_id):
        with self.store.lock, self.store.conn() as c:
            c.execute(
                """UPDATE agent_candidates SET state='comparing',dirty=0,build_revision=feedback_revision,
                   offline_gate_json=?,comparison_json='{}',comparison_started_ts=?,updated_ts=?
                   WHERE parent_agent_id=? AND candidate_id=?""",
                ('{"passed":true,"status":"passed"}', time.time(), time.time(), str(parent_agent_id), str(candidate_id)),
            )
            c.execute(
                """UPDATE agent_candidate_generations SET lifecycle_state='comparing',updated_ts=?
                   WHERE generation_id=?""",
                (time.time(), str(generation_id)),
            )

    def _g1(self, prediction=1.0, confidence=.91):
        status = self.manager.enqueue(self.root["id"], "teach")
        gid = status["generation_id"]
        model = self.store.get_model(status["candidate_id"])
        model["prediction"] = float(prediction)
        model["confidence"] = float(confidence)
        model["model_revision"] = "g1-rev"
        self.store.save_model(status["candidate_id"], model)
        self.engine.models.pop(status["candidate_id"], None)
        self._mark_trained(self.root["id"], status["candidate_id"], gid)
        return status, self.manager.lineage_status(gid)

    def _run_shadow(self, states=None):
        states = states or self._states()
        self.engine.runtime[self.root["id"]] = {"last_prediction": 0.0, "last_confidence": .82}
        return self.manager.after_live_process(self.root, states)

    def test_pair_evidence_migration_is_additive_and_legacy_rows_are_not_promoted_to_calibration(self):
        other = Path(self.temp.name) / "legacy-pairs.db"
        store = storage.Store(other)
        with store.lock, store.conn() as db:
            db.execute(
                """CREATE TABLE candidate_generation_pairs (
                   root_agent_id TEXT NOT NULL, parent_generation_id TEXT NOT NULL,
                   child_generation_id TEXT NOT NULL, prediction_event_id TEXT NOT NULL,
                   prediction_ts REAL NOT NULL, outcome_ts REAL NOT NULL, outcome REAL NOT NULL,
                   parent_prediction REAL NOT NULL, child_prediction REAL NOT NULL,
                   parent_confidence REAL, child_confidence REAL,
                   parent_correct INTEGER NOT NULL, child_correct INTEGER NOT NULL,
                   paired_result TEXT NOT NULL, parent_lead_seconds REAL,
                   child_lead_seconds REAL, lead_gain_seconds REAL,
                   PRIMARY KEY(parent_generation_id,child_generation_id,outcome_ts))"""
            )
            db.execute(
                """INSERT INTO candidate_generation_pairs
                   (root_agent_id,parent_generation_id,child_generation_id,prediction_event_id,
                    prediction_ts,outcome_ts,outcome,parent_prediction,child_prediction,
                    parent_confidence,child_confidence,parent_correct,child_correct,paired_result)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("a","g0","g1","ev",1,2,1,0,1,.8,.9,0,1,"child_win"),
            )
        ensure_shadow_tables(store)
        with store.conn() as db:
            row = dict(db.execute("SELECT * FROM candidate_generation_pairs").fetchone())
            columns = {x["name"] for x in db.execute("PRAGMA table_info(candidate_generation_pairs)").fetchall()}
        self.assertIn("evidence_kind", columns)
        self.assertIn("calibration_eligible", columns)
        self.assertIn("dependency_cluster", columns)
        self.assertIn("calibration_outcome", columns)
        self.assertIn("calibration_parent_correct", columns)
        self.assertIn("calibration_child_correct", columns)
        self.assertIn("calibration_source_id", columns)
        self.assertEqual(row["paired_result"], "child_win")
        self.assertEqual(row["evidence_kind"], "legacy_unclassified")
        self.assertEqual(row["calibration_eligible"], 0)
        self.assertIsNone(row["dependency_cluster"])
        self.assertIsNone(row["calibration_outcome"])
        self.assertIsNone(row["calibration_source_id"])

    def test_no_candidate_means_no_candidate_shadow_bundle_or_decision_write(self):
        bundle = self._run_shadow()
        self.assertIsNone(bundle)
        with self.store.conn() as c:
            count = c.execute("SELECT COUNT(*) FROM candidate_generation_decisions").fetchone()[0]
        self.assertEqual(count, 0)

    def test_active_candidate_parent_index_tracks_create_and_discard(self):
        self.assertFalse(self.manager.candidate_hot_active(self.root["id"]))
        queued = self.manager.enqueue(self.root["id"], "teach")
        self.assertIsNotNone(queued.get("candidate_id"))
        self.assertTrue(self.manager.candidate_hot_active(self.root["id"]))
        self.manager.discard(self.root["id"])
        self.assertFalse(self.manager.candidate_hot_active(self.root["id"]))

    def test_no_candidate_generation_cache_is_event_invalidated_not_polled(self):
        original = shadow_runtime_module._shadow_generations
        calls = []
        def counted(store, root_id):
            calls.append(str(root_id))
            return original(store, root_id)
        shadow_runtime_module._shadow_generations = counted
        try:
            self.assertIsNone(self._run_shadow())
            self.assertIsNone(self._run_shadow())
            self.assertEqual(calls, [str(self.root["id"])])
            self.manager.invalidate_candidate_shadow_cache()
            self.assertIsNone(self._run_shadow())
            self.assertEqual(calls, [str(self.root["id"]), str(self.root["id"])])
        finally:
            shadow_runtime_module._shadow_generations = original

    def test_direct_correct_build_invalidates_prebuild_empty_generation_cache(self):
        status = self.manager.enqueue(self.root["id"], "teach")
        generation_id = status["generation_id"]

        # Reproduce the production race: the 1 s Candidate-live poll sees the generation
        # while it is queued, so _cached_generations intentionally stores an empty list.
        self.assertEqual(self.manager.candidate_live_runtime_snapshots(), [])

        row = self.manager._candidate_row(self.root["id"])

        # Exercise the Shadow runtime's _start_build lifecycle wrapper with a deterministic
        # synchronous completion. Conservative Correct's own contract (covered separately)
        # is that this exact hook can finish the generation without _finish_build_if_ready.
        def direct_finish(build_row):
            self._mark_trained(
                build_row["parent_agent_id"], build_row["candidate_id"], generation_id
            )
            return True

        self.assertTrue(self.manager._start_build(row, __original=direct_finish))
        state = self.manager.lineage_status(generation_id)["state"]
        self.assertEqual(state, "comparing")

        # A relevant HA event after the synchronous Correct build must immediately reach
        # Candidate Shadow without restart or another lineage mutation.
        new_state = {
            "entity_id": "binary_sensor.presence", "state": "off", "attributes": {},
            "last_updated": "2026-09-21T13:00:00+00:00",
        }
        self.engine.on_state_changed({
            "entity_id": "binary_sensor.presence", "new_state": new_state
        })
        observed = self.manager.drain_candidate_shadow_events(force=True, max_roots=8)
        self.assertEqual(observed, 1)
        hot = self.manager.candidate_latest_runtime(generation_id)
        self.assertIsNotNone(hot)
        self.assertEqual(hot["generation_id"], generation_id)
        self.executor.service.assert_not_called()

    def test_candidate_shadow_inference_runs_after_training_and_exposes_card_values(self):
        status, generation = self._g1(prediction=1.0, confidence=.93)
        bundle = self._run_shadow()
        self.assertIsNotNone(bundle)
        self.assertIn(generation["generation_id"], bundle["results"])
        card = self.manager.status(self.root["id"])
        self.assertTrue(card["shadow_active"])
        self.assertEqual(card["shadow_current"], 0.0)
        self.assertEqual(card["candidate_desired"], 1.0)
        self.assertAlmostEqual(card["candidate_confidence"], .93)
        self.assertEqual(card["shadow_model_revision"], "g1-rev")
        self.assertEqual(card["shadow_schema_revision"], "10")

    def test_candidate_live_tiles_are_served_from_ram_after_inference(self):
        _, generation = self._g1(prediction=1.0, confidence=.93)
        bundle = self._run_shadow()
        self.assertIsNotNone(bundle)
        snapshots = self.manager.candidate_live_runtime_snapshots()
        row = next(x for x in snapshots if x["generation_id"] == generation["generation_id"])
        self.assertEqual(row["read_source"], "ram_candidate_runtime")
        self.assertEqual(row["shadow_current"], 0.0)
        self.assertEqual(row["parent_desired"], 0.0)
        self.assertEqual(row["candidate_desired"], 1.0)
        self.assertAlmostEqual(row["candidate_confidence"], .93)

        # Once the generation/root caches are warm, the 1 s Candidate tile path is RAM-only.
        original_conn = self.store.conn
        self.store.conn = lambda: (_ for _ in ()).throw(
            AssertionError("Candidate live tile refresh touched SQLite")
        )
        try:
            hot = self.manager.candidate_live_runtime_snapshots()
            self.assertEqual(hot[0]["read_source"], "ram_candidate_runtime")
        finally:
            self.store.conn = original_conn

    def test_card_keeps_last_parent_and_candidate_decisions_after_freshness_expires(self):
        _, generation = self._g1(prediction=1.0, confidence=.93)
        bundle = self._run_shadow()
        self.assertIsNotNone(bundle)
        future = float(bundle["ts"]) + shadow_runtime_module.DECISION_STALE_SECONDS + 10.0
        with patch.object(shadow_runtime_module.time, "time", return_value=future):
            snapshots = self.manager.candidate_live_runtime_snapshots()
            row = next(x for x in snapshots if x["generation_id"] == generation["generation_id"])
            self.assertEqual(row["parent_desired"], 0.0)
            self.assertEqual(row["candidate_desired"], 1.0)
            self.assertAlmostEqual(row["candidate_confidence"], .93)
            self.assertFalse(row["parent_decision_fresh"])
            self.assertFalse(row["candidate_decision_fresh"])

            card = self.manager.status(self.root["id"])
            self.assertFalse(card["shadow_active"])
            self.assertFalse(card["candidate_decision_fresh"])
            self.assertEqual(card["candidate_desired"], 1.0)
            self.assertAlmostEqual(card["candidate_confidence"], .93)

    def test_passive_candidate_refresh_does_not_blank_fresh_parent_card_decision(self):
        _, generation = self._g1(prediction=1.0, confidence=.93)
        shared = self._run_shadow()
        self.assertIsNotNone(shared)

        before = self.manager.candidate_live_runtime_snapshots()
        row = next(x for x in before if x["generation_id"] == generation["generation_id"])
        self.assertEqual(row["parent_desired"], 0.0)
        self.assertEqual(row["candidate_desired"], 1.0)
        self.assertTrue(row["parent_decision_paired"])

        # Candidate fallback runs independently on a later HA revision. This refreshes
        # Candidate Desired, but must not make the still-fresh Parent Desired disappear.
        new_state = {
            "entity_id": "binary_sensor.presence", "state": "on", "attributes": {},
            "last_updated": "2026-09-20T12:00:00+00:00",
        }
        self.engine.on_state_changed({
            "entity_id": "binary_sensor.presence", "new_state": new_state
        })
        observed = self.manager.drain_candidate_shadow_events(force=True, max_roots=8)
        self.assertEqual(observed, 1)

        after = self.manager.candidate_live_runtime_snapshots()
        row = next(x for x in after if x["generation_id"] == generation["generation_id"])
        self.assertEqual(row["parent_desired"], 0.0)
        self.assertEqual(row["candidate_desired"], 1.0)
        self.assertFalse(row["parent_decision_paired"])
        self.assertIsNotNone(row["parent_shadow_timestamp"])
        self.executor.service.assert_not_called()
        self.executor.release_control.assert_not_called()

    def test_passive_state_changed_observer_keeps_candidate_shadow_alive_when_parent_is_paused(self):
        _, generation = self._g1(prediction=1.0, confidence=.93)
        # Root remains mode=paused, so ordinary live inference is intentionally not a
        # prerequisite for persistent Candidate Shadow observation.
        self.store.update_agent(self.root["id"], {"mode": "paused"})
        root = self.store.get_agent_config(self.root["id"])
        self.assertEqual(root.get("mode"), "paused")

        new_state = {
            "entity_id": "light.shadow", "state": "on", "attributes": {},
            "context": {}, "last_updated": "2026-09-19T20:00:00+00:00",
        }
        self.engine.on_state_changed({"entity_id": "light.shadow", "new_state": new_state})
        observed = self.manager.drain_candidate_shadow_events(force=True, max_roots=8)
        self.assertEqual(observed, 1)

        with self.store.conn() as db:
            child = dict(db.execute(
                """SELECT * FROM candidate_generation_decisions
                   WHERE generation_id=? ORDER BY ts DESC LIMIT 1""",
                (generation["generation_id"],),
            ).fetchone())
            parent_count = db.execute(
                """SELECT COUNT(*) FROM candidate_generation_decisions
                   WHERE event_id=? AND generation_id=?""",
                (child["event_id"], f"root:{self.root['id']}"),
            ).fetchone()[0]
        self.assertTrue(str(child["event_id"]).startswith("candidate-passive:"))
        self.assertEqual(child["current"], 1.0)
        self.assertEqual(child["desired"], 1.0)
        self.assertEqual(parent_count, 0)
        card = self.manager.status(self.root["id"])
        self.assertTrue(card["shadow_active"])
        self.assertEqual(card["candidate_desired"], 1.0)
        self.executor.service.assert_not_called()
        self.executor.release_control.assert_not_called()

    def test_passive_state_admission_never_waits_for_candidate_lifecycle_lock(self):
        _, generation = self._g1(prediction=1.0)
        accepted = threading.Event()
        changes = [
            {"entity_id": "light.shadow", "state": state, "attributes": {}, "context": {}}
            for state in ("off", "on")
        ]

        def receive():
            for new_state in changes:
                self.engine.on_state_changed({"entity_id": "light.shadow", "new_state": new_state})
            accepted.set()

        thread = threading.Thread(target=receive)
        with self.manager.lock:
            thread.start()
            ready = accepted.wait(3)
        thread.join(timeout=3)
        self.assertTrue(ready, "Candidate lifecycle lock blocked the state event consumer")
        self.assertFalse(thread.is_alive())
        self.assertEqual(self.manager.drain_candidate_shadow_events(force=True), 1)
        self.assertEqual(self.manager.candidate_latest_runtime(generation["generation_id"])["current"], 1.0)

    def test_passive_candidate_publishes_inference_and_event_reaction_latency(self):
        _, generation = self._g1(prediction=1.0, confidence=.93)
        self.store.update_agent(self.root["id"], {"mode": "paused"})
        telemetry = Mock()
        telemetry.observe = Mock()

        # Engine.on_state_changed records perf_counter in production. The test engine is
        # deliberately minimal, so seed the same receipt timestamp before the wrapped
        # Candidate state observer queues its passive decision.
        self.engine.last_event_received = time.perf_counter() - 0.010
        new_state = {
            "entity_id": "light.shadow", "state": "on", "attributes": {},
            "context": {}, "last_updated": "2026-09-19T20:00:00+00:00",
        }
        with patch.object(shadow_runtime_module, "TELEMETRY", telemetry):
            self.engine.on_state_changed({
                "entity_id": "light.shadow", "new_state": new_state
            })
            observed = self.manager.drain_candidate_shadow_events(
                force=True, max_roots=8
            )

        self.assertEqual(observed, 1)
        names = [call.args[0] for call in telemetry.observe.call_args_list]
        self.assertIn("candidate_inference", names)
        self.assertIn("candidate_event_to_decision", names)
        for call in telemetry.observe.call_args_list:
            if call.args[0] in ("candidate_inference", "candidate_event_to_decision"):
                self.assertGreaterEqual(float(call.args[1]), 0.0)
        hot = self.manager.candidate_latest_runtime(generation["generation_id"])
        self.assertIsNotNone(hot)
        self.executor.service.assert_not_called()

    def test_passive_heartbeat_reobserves_same_revision_after_30_seconds(self):
        _, generation = self._g1(prediction=1.0, confidence=.93)
        self._run_shadow()
        revision = self.engine.state_revision
        with self.store.conn() as db:
            before = db.execute(
                "SELECT COUNT(*) FROM candidate_generation_decisions WHERE generation_id=?",
                (generation["generation_id"],),
            ).fetchone()[0]

        # A quiet home keeps the same state_revision. The 30 s heartbeat must still run
        # Candidate inference again; revision dedupe is only for duplicate state_changed.
        base = shadow_runtime_module.time.monotonic()
        with patch.object(
            shadow_runtime_module.time, "monotonic",
            return_value=base + shadow_runtime_module.DECISION_HEARTBEAT_SECONDS + 1.0,
        ):
            observed = self.manager.drain_candidate_shadow_events(max_roots=8)
            immediate = self.manager.drain_candidate_shadow_events(max_roots=8)

        self.assertEqual(observed, 1)
        self.assertEqual(immediate, 0)
        self.assertEqual(self.engine.state_revision, revision)
        with self.store.conn() as db:
            rows = [dict(row) for row in db.execute(
                """SELECT * FROM candidate_generation_decisions
                   WHERE generation_id=? ORDER BY ts""",
                (generation["generation_id"],),
            ).fetchall()]
        self.assertEqual(len(rows), before + 1)
        self.assertTrue(str(rows[-1]["event_id"]).startswith("candidate-passive:"))
        self.executor.service.assert_not_called()
        self.executor.release_control.assert_not_called()

    def test_gen3_passive_events_route_through_live_root(self):
        g1_status, g1 = self._g1(prediction=0.0, confidence=.8)
        g2 = self.manager.spawn_child(g1["generation_id"], "candidate_correct")
        g2_model = self.store.get_model(g2["agent_id"])
        g2_model["prediction"] = 1.0
        g2_model["confidence"] = .9
        g2_model["model_revision"] = "g2-rev"
        self.store.save_model(g2["agent_id"], g2_model)
        self.engine.models.pop(g2["agent_id"], None)
        self._mark_trained(g1_status["candidate_id"], g2["agent_id"], g2["generation_id"])

        g3 = self.manager.spawn_child(g2["generation_id"], "candidate_correct")
        g3_model = self.store.get_model(g3["agent_id"])
        g3_model["prediction"] = 1.0
        g3_model["confidence"] = .95
        g3_model["model_revision"] = "g3-rev"
        self.store.save_model(g3["agent_id"], g3_model)
        self.engine.models.pop(g3["agent_id"], None)
        self._mark_trained(g2["agent_id"], g3["agent_id"], g3["generation_id"])
        self.manager.invalidate_candidate_shadow_cache()

        self.assertTrue(self.manager.candidate_hot_active(self.root["id"]))
        self.assertFalse(self.manager.candidate_hot_active(g2["agent_id"]))

        new_state = {
            "entity_id": "light.shadow", "state": "on", "attributes": {},
            "context": {}, "last_updated": "2026-09-20T09:00:00+00:00",
        }
        self.engine.on_state_changed({"entity_id": "light.shadow", "new_state": new_state})
        observed = self.manager.drain_candidate_shadow_events(force=True, max_roots=8)
        self.assertEqual(observed, 1)
        hot = self.manager.candidate_latest_runtime(g3["generation_id"])
        self.assertIsNotNone(hot)
        self.assertEqual(hot["current"], 1.0)
        self.assertEqual(hot["desired"], 1.0)
        self.executor.service.assert_not_called()

    def test_candidate_does_not_use_state_from_before_reconciliation(self):
        _, child = self._g1(prediction=1.0)
        self.engine.state_event_transport = SimpleNamespace(checkpoint=lambda: (3, 0))
        self.engine.state_resync_urgent = True
        self.engine.state_resync_stats = {"urgent_requested": 1}

        self.assertEqual(self._run_shadow(), {
            "observation_gap": True, "reason": "ha_state_evidence_gap",
        })
        self.assertIsNone(self.manager.candidate_latest_runtime(child["generation_id"]))

        self.engine.state_resync_urgent = False
        self.manager.candidate_shadow_current_job = lambda: {"state_evidence_epoch": (0, 0)}
        self.assertEqual(self._run_shadow(), {
            "observation_gap": True, "reason": "ha_state_evidence_gap",
        })
        self.assertIsNone(self.manager.candidate_latest_runtime(child["generation_id"]))

        self.manager.candidate_shadow_current_job = lambda: None
        self.assertIn(child["generation_id"], self._run_shadow()["results"])

    def test_candidate_shadow_never_dispatches_home_assistant_service(self):
        self._g1(prediction=1.0)
        self._run_shadow()
        self.executor.service.assert_not_called()
        self.executor.release_control.assert_not_called()

    def test_parent_and_child_receive_the_exact_same_shadow_event(self):
        g1_status, g1 = self._g1(prediction=0.0, confidence=.8)
        g2 = self.manager.spawn_child(g1["generation_id"], "candidate_correct")
        g2_model = self.store.get_model(g2["agent_id"])
        g2_model["prediction"] = 1.0
        g2_model["confidence"] = .95
        g2_model["model_revision"] = "g2-rev"
        self.store.save_model(g2["agent_id"], g2_model)
        self.engine.models.pop(g2["agent_id"], None)
        self._mark_trained(g1_status["candidate_id"], g2["agent_id"], g2["generation_id"])

        bundle = self._run_shadow()
        self.assertIn(g1["generation_id"], bundle["results"])
        self.assertIn(g2["generation_id"], bundle["results"])
        with self.store.conn() as c:
            parent = dict(c.execute(
                "SELECT * FROM candidate_generation_decisions WHERE generation_id=? ORDER BY ts DESC LIMIT 1",
                (g1["generation_id"],),
            ).fetchone())
            child = dict(c.execute(
                "SELECT * FROM candidate_generation_decisions WHERE generation_id=? ORDER BY ts DESC LIMIT 1",
                (g2["generation_id"],),
            ).fetchone())
        self.assertEqual(parent["event_id"], child["event_id"])
        self.assertEqual(parent["ts"], child["ts"])
        self.assertEqual(parent["current"], child["current"])

    def test_generation_history_is_separate_and_never_replays_a_new_policy(self):
        g1_status, g1 = self._g1(prediction=1.0)
        bundle = self._run_shadow()
        ts = bundle["ts"]
        root_gid = f"root:{self.root['id']}"
        root_history = self.manager.generation_history(root_gid, ts - 1, ts + 1)
        g1_history = self.manager.generation_history(g1["generation_id"], ts - 1, ts + 1)
        self.assertEqual(root_history["points"][0]["desired"], 0.0)
        self.assertEqual(g1_history["points"][0]["desired"], 1.0)
        self.assertNotEqual(root_history["points"][0]["generation_id"], g1_history["points"][0]["generation_id"])

        # Mutating today's model cannot rewrite yesterday's observed Desired.
        model = self.store.get_model(g1_status["candidate_id"])
        model["prediction"] = 0.0
        model["model_revision"] = "g1-new-policy"
        self.store.save_model(g1_status["candidate_id"], model)
        historical = self.manager.generation_history(g1["generation_id"], ts - 1, ts + 1)
        self.assertEqual(historical["points"][0]["desired"], 1.0)
        self.assertFalse(historical["policy_replay_used"])

    def test_busy_ha_cannot_starve_passive_candidate_past_freshness_budget(self):
        _, generation = self._g1(prediction=1.0, confidence=.93)
        self.store.update_agent(self.root["id"], {"mode": "paused"})

        base = 1000.0
        self.engine.last_event_monotonic = base
        with patch.object(shadow_runtime_module.time, "monotonic", return_value=base):
            self.assertEqual(
                self.manager.drain_candidate_shadow_events(force=True, max_roots=8), 1
            )

        # Ordinary realtime traffic still wins while Candidate freshness is healthy.
        with patch.object(shadow_runtime_module.time, "monotonic", return_value=base + 31.0):
            self.engine.last_event_monotonic = base + 31.0
            self.assertEqual(
                self.manager.drain_candidate_shadow_events(force=False, max_roots=8), 0
            )

        # Continuous unrelated HA traffic must not starve Candidate Shadow beyond the
        # bounded freshness budget. Once overdue, the worker heartbeat runs anyway.
        with patch.object(shadow_runtime_module.time, "monotonic", return_value=base + 61.0):
            self.engine.last_event_monotonic = base + 61.0
            self.assertEqual(
                self.manager.drain_candidate_shadow_events(force=False, max_roots=8), 1
            )

        history = self.manager.generation_history(
            generation["generation_id"], time.time() - 10.0, time.time() + 10.0
        )
        self.assertGreaterEqual(len(history["points"]), 2)
        self.assertLess(
            shadow_runtime_module.DECISION_HEARTBEAT_MAX_DEFER_SECONDS,
            shadow_runtime_module.DECISION_STALE_SECONDS,
        )

    def test_generation_downtime_remains_a_gap(self):
        _, g1 = self._g1(prediction=1.0)
        bundle = self._run_shadow()
        future = bundle["ts"] + 300.0
        self.assertIsNone(self.manager.generation_decision_at(g1["generation_id"], future))
        history = self.manager.generation_history(g1["generation_id"], future, future + 120.0)
        self.assertEqual(history["points"], [])
        self.assertEqual(history["gaps"][0]["reason"], "generation_not_observed")

    def test_paired_ab_scoring_uses_one_shared_future_outcome(self):
        _, g1 = self._g1(prediction=1.0, confidence=.94)
        bundle = self._run_shadow(self._states(light="off"))
        self.assertEqual(bundle["current"], 0.0)

        # The one future ON transition is evaluated against both predictions from the same
        # stored prediction event. Root G0 predicted OFF, G1 predicted ON.
        original_rebuild = shadow_runtime_module._rebuild_summary
        shadow_runtime_module._rebuild_summary = lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("live paired outcomes must update summary incrementally")
        )
        try:
            self.manager.before_live_process(self.root, self._states(light="on"))
        finally:
            shadow_runtime_module._rebuild_summary = original_rebuild
        comparison = self.manager.generation_comparison(g1["generation_id"])
        self.assertEqual(comparison["pairs"], 1)
        self.assertEqual(comparison["summary"]["child_wins"], 1)
        with self.store.conn() as c:
            pair = dict(c.execute("SELECT * FROM candidate_generation_pairs").fetchone())
        self.assertEqual(pair["prediction_event_id"], bundle["event_id"])
        self.assertEqual(pair["outcome"], 1.0)
        self.assertEqual(pair["parent_prediction"], 0.0)
        self.assertEqual(pair["child_prediction"], 1.0)
        self.assertEqual(pair["parent_correct"], 0)
        self.assertEqual(pair["child_correct"], 1)
        self.assertEqual(pair["paired_result"], "child_win")
        self.assertEqual(pair["evidence_kind"], "external_target_transition")
        self.assertEqual(pair["calibration_eligible"], 0)
        self.assertIsNone(pair["dependency_cluster"])
        self.assertIsNone(pair["calibration_outcome"])
        self.assertIsNone(pair["calibration_source_id"])
        self.assertIsNotNone(pair["child_lead_seconds"])

    def test_direct_user_transition_is_independent_calibration_evidence(self):
        _, g1 = self._g1(prediction=1.0, confidence=.94)
        self._run_shadow(self._states(light="off"))
        self.manager.before_live_process(
            self.root, self._states(light="on", user_id="user-123")
        )
        with self.store.conn() as db:
            row = dict(db.execute(
                "SELECT * FROM candidate_generation_pairs ORDER BY outcome_ts DESC LIMIT 1"
            ).fetchone())
        self.assertEqual(row["evidence_kind"], "manual_user_target_change")
        self.assertEqual(row["calibration_eligible"], 1)
        self.assertEqual(row["calibration_outcome"], 1.0)
        self.assertEqual(row["calibration_parent_correct"], row["parent_correct"])
        self.assertEqual(row["calibration_child_correct"], row["child_correct"])
        self.assertEqual(row["calibration_source_id"], row["prediction_event_id"])
        self.assertIn("manual:user-123:light.shadow:", row["dependency_cluster"])
        self.assertEqual(
            self.manager.generation_comparison(g1["generation_id"])["pairs"], 1
        )

    def test_user_context_with_parent_is_not_independent_calibration(self):
        self._g1(prediction=1.0, confidence=.94)
        self._run_shadow(self._states(light="off"))
        self.manager.before_live_process(
            self.root,
            self._states(light="on", user_id="user-123", parent_id="automation-parent"),
        )
        with self.store.conn() as db:
            row = dict(db.execute(
                "SELECT * FROM candidate_generation_pairs ORDER BY outcome_ts DESC LIMIT 1"
            ).fetchone())
        self.assertEqual(row["evidence_kind"], "external_target_transition")
        self.assertEqual(row["calibration_eligible"], 0)

    def test_restart_preserves_generation_history_and_paired_comparison(self):
        _, g1 = self._g1(prediction=1.0)
        bundle = self._run_shadow(self._states(light="off"))
        self.manager.before_live_process(self.root, self._states(light="on"))
        before_history = self.manager.generation_history(g1["generation_id"], bundle["ts"] - 1, bundle["ts"] + 1)
        before_comparison = self.manager.generation_comparison(g1["generation_id"])
        self.manager.stop()

        class RestartHandler:
            def do_GET(self):
                return None
            def do_POST(self):
                return None
            def do_DELETE(self):
                return None

        store2 = storage.Store(self.db)
        executor2 = FakeExecutor()
        engine2 = SimpleNamespace(
            teaching=FakeTeaching(), rl_teaching=FakeRLTeaching(), models={}, runtime={}, executor=executor2,
            temporal_history=None, process_agent=lambda *args, **kwargs: None,
            own_command_echo=lambda *args, **kwargs: False, wake_event=SimpleNamespace(set=lambda: None),
        )
        engine2.policy = lambda agent: DummyPolicy(store2, agent)
        core2 = SimpleNamespace(STORE=store2, ENGINE=engine2, Handler=RestartHandler, TRAINING_QUEUE=FakeQueue(), HISTORY=None)
        manager2 = install_shadow_runtime(install_lineage(install_conservative_correct(AgentCandidateManager(core2, start_worker=False))))
        try:
            after_history = manager2.generation_history(g1["generation_id"], bundle["ts"] - 1, bundle["ts"] + 1)
            after_comparison = manager2.generation_comparison(g1["generation_id"])
            self.assertEqual(after_history["points"], before_history["points"])
            self.assertEqual(after_comparison["pairs"], before_comparison["pairs"])
            self.assertEqual(after_comparison["summary"]["child_wins"], before_comparison["summary"]["child_wins"])
            executor2.service.assert_not_called()
        finally:
            manager2.stop()


if __name__ == "__main__":
    unittest.main()
