import threading
import time
import unittest

from support import *
from telemetry import HEAVY_JOBS
from training_queue import TrainingQueue


class FakeStore:
    def __init__(self):
        self.agents = {
            'a': agent(id='a', name='A', mode='shadow', training_state='paused'),
            'b': agent(id='b', name='B', mode='shadow', training_state='paused'),
        }
        self.events = []
        self.meta = {}

    def get_agent(self, agent_id):
        row = self.agents.get(agent_id)
        return dict(row) if row else None

    def get_agent_config(self, agent_id):
        return self.get_agent(agent_id)

    def set_training_state(self, agent_id, state, score=None, samples=0, source=None, detail=None):
        self.agents[agent_id]['training_state'] = state
        self.agents[agent_id]['benchmark_score'] = score
        self.agents[agent_id]['benchmark_samples'] = samples
        self.agents[agent_id]['benchmark_source'] = source
        self.agents[agent_id]['benchmark_detail'] = detail or {}

    def event(self, agent_id, level, code, message, detail=None):
        self.events.append((agent_id, level, code, message, detail))

    def meta_set(self, key, value):
        self.meta[str(key)] = str(value)


class FakeExecutor:
    def __init__(self):
        self.released = []

    def release_control(self, agent, reason='training'):
        self.released.append((agent['id'], reason))


class FakeRLTeaching:
    def __init__(self, trace):
        self.trace = trace
        self.selection_needed = True
        self.aborted = []

    def needs_context_selection(self, agent_id):
        return self.selection_needed

    def prepare_context_selection(self, agent):
        self.trace.append(('prepare_context', agent['id']))
        self.selection_needed = False
        return {'selected': ['binary_sensor.test']}

    def mark_training(self, agent_id):
        self.trace.append(('mark_training', agent_id))

    def finalize_retrain(self, agent_id):
        self.trace.append(('finalize', agent_id))
        return {'labels_applied': 1}

    def abort_retrain(self, agent_id, reason, state='failed'):
        self.aborted.append((agent_id, state, str(reason)))
        self.trace.append(('abort', agent_id, state))


class FakeEngine:
    def __init__(self, trace):
        self.executor = FakeExecutor()
        self.rl_teaching = FakeRLTeaching(trace)


class FakeHistory:
    def __init__(self, store, trace):
        self.store = store
        self.trace = trace
        self.agent_jobs = set()
        self.agent_jobs_lock = threading.RLock()
        self.blocked = False
        self.started = []
        self.fetch_calls = 0
        self.status_updates = []
        self.job_cancel_event = None

    def _fetch_history_resilient(self, *args, **kwargs):
        self.fetch_calls += 1
        self.trace.append(('discovery_fetch', self.fetch_calls))
        return 1

    def _manual_lightweight_cycle(self, current, controllable, end_ts):
        self.trace.append(('discovery_cycle', tuple(controllable)))
        return self._fetch_history_resilient(controllable, 0, end_ts)

    def set_status(self, *args, **kwargs):
        self.status_updates.append((args, kwargs))

    def _start(self, agent_id, rebuild):
        with self.agent_jobs_lock:
            if self.blocked or self.agent_jobs:
                return False
            self.agent_jobs.add(agent_id)
        self.store.agents[agent_id]['training_state'] = 'training'
        self.started.append((agent_id, rebuild))
        self.trace.append(('history_start', agent_id, rebuild))
        return True

    def request_agent_resume(self, agent_id):
        return self._start(agent_id, False)

    def request_agent_rebuild(self, agent_id):
        return self._start(agent_id, True)

    def complete(self, agent_id, state='qualified', progress=1.0):
        with self.agent_jobs_lock:
            self.store.agents[agent_id]['training_state'] = state
            self.store.agents[agent_id]['training_progress'] = progress
            self.agent_jobs.discard(agent_id)


class TrainingQueueTests(unittest.TestCase):
    def setUp(self):
        # A failed prior test must never leave the process-wide heavy slot occupied.
        for owner in ('bootstrap-test', 'discovery', 'home_bootstrap'):
            HEAVY_JOBS.release(owner)
        self.trace = []
        self.store = FakeStore()
        self.history = FakeHistory(self.store, self.trace)
        self.engine = FakeEngine(self.trace)
        self.queue = TrainingQueue(self.history, self.store, self.engine, poll_seconds=.02)
        self.queue.start()

    def tearDown(self):
        for owner in ('bootstrap-test', 'discovery', 'home_bootstrap'):
            HEAVY_JOBS.release(owner)
        self.queue.stop()
        self.queue.join(timeout=1)

    def wait_for(self, predicate, timeout=1.5):
        end = time.time() + timeout
        while time.time() < end:
            if predicate():
                return True
            time.sleep(.01)
        return False

    def test_jobs_run_fifo_in_single_heavy_slot(self):
        self.queue.enqueue('a', rebuild=False)
        self.queue.enqueue('b', rebuild=True)
        self.assertTrue(self.wait_for(lambda: self.history.started == [('a', False)]))
        b = self.queue.status_for('b')
        self.assertEqual(b['state'], 'queued')
        self.assertEqual(b['position'], 1)
        self.assertEqual(b['ahead'], 1)
        self.history.complete('a')
        self.assertTrue(self.wait_for(lambda: self.history.started == [('a', False), ('b', True)]))
        self.assertEqual(self.queue.status_for('b')['state'], 'active')

    def test_incomplete_paused_job_is_reported_as_interrupted_not_finished(self):
        self.queue.enqueue('a', rebuild=True, reason='training')
        self.assertTrue(self.wait_for(lambda: self.history.started == [('a', True)]))
        self.store.agents['a']['benchmark_detail'] = {'reason': 'database is locked'}
        self.history.complete('a', state='paused', progress=.32)
        self.assertTrue(self.wait_for(lambda: self.queue.status_for('a') is None))
        interrupted = [event for event in self.store.events if event[2] == 'training_queue_interrupted']
        self.assertEqual(len(interrupted), 1, self.store.events)
        self.assertIn('32%', interrupted[0][3])
        self.assertEqual(interrupted[0][4]['failure_reason'], 'database is locked')
        self.assertFalse(any(event[2] == 'training_queue_finished' for event in self.store.events))

    def test_exhausted_sqlite_retry_releases_slot_without_reenqueuing(self):
        self.queue.enqueue('a', rebuild=True)
        self.queue.enqueue('b', rebuild=True)
        self.assertTrue(self.wait_for(lambda: self.history.started == [('a', True)]))
        self.store.agents['a']['benchmark_detail'] = {
            'storage_pressure': True, 'storage_reason': 'sqlite_busy_exhausted'}
        self.history.complete('a', state='paused', progress=None)
        self.assertTrue(self.wait_for(lambda: self.history.started == [('a', True), ('b', True)]))
        self.assertIsNone(self.queue.status_for('a'))
        self.assertTrue(any(event[2] == 'training_queue_interrupted' and event[0] == 'a'
                            for event in self.store.events))

    def test_history_quality_rejection_releases_slot_without_storage_retry(self):
        self.queue.enqueue('a', rebuild=True)
        self.queue.enqueue('b', rebuild=True)
        self.assertTrue(self.wait_for(lambda: self.history.started == [('a', True)]))
        self.store.agents['a']['benchmark_detail'] = {'storage_pressure': True}
        self.history.recent_training_profiles = {'a': {'completed': False, 'training_process': {
            'error_type': 'RecoveryUnavailable', 'failure_reason': 'History quality insufficient',
        }}}
        self.history.complete('a', state='paused', progress=0.)
        self.assertTrue(self.wait_for(lambda: self.history.started == [('a', True), ('b', True)]))
        rejected = [event for event in self.store.events if event[2] == 'training_queue_history_rejected']
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0][4]['failure_reason'], 'History quality insufficient')
        self.assertIsNone(self.queue.status_for('a'))

    def test_shadow_model_with_all_replay_done_can_still_be_paused_for_control(self):
        self.queue.enqueue('a')
        self.assertTrue(self.wait_for(lambda: self.history.started == [('a', False)]))
        self.history.complete('a', state='paused', progress=1.)
        self.assertTrue(self.wait_for(lambda: any(event[2] == 'training_queue_finished'
                                                 for event in self.store.events)))

    def test_nonterminal_storage_failure_is_automatically_requeued_at_most_once(self):
        self.queue.enqueue('a')
        self.assertTrue(self.wait_for(lambda: len(self.history.started) == 1))
        for attempt in (1, 2):
            self.store.agents['a']['benchmark_detail'] = {
                'storage_pressure': True, 'storage_reason': 'generation_capacity'}
            self.history.complete('a', state='paused', progress=0.)
            self.assertTrue(self.wait_for(lambda: sum(event[2] == 'training_queue_interrupted'
                            for event in self.store.events) == attempt))
            if attempt == 1:
                self.assertTrue(self.wait_for(lambda: len(self.history.started) == 2))
        self.assertIsNone(self.queue.status_for('a'))

    def test_busy_slot_queues_instead_of_rejecting(self):
        self.history.blocked = True
        result = self.queue.enqueue('a', rebuild=False)
        self.assertEqual(result['state'], 'queued')
        time.sleep(.08)
        self.assertEqual(self.history.started, [])
        self.history.blocked = False
        self.assertTrue(self.wait_for(lambda: self.history.started == [('a', False)]))

    def test_fresh_train_preempts_background_discovery_and_rebuilds(self):
        self.assertTrue(HEAVY_JOBS.acquire('discovery'))
        result = self.queue.enqueue('a', rebuild=True, reason='training')
        self.assertEqual(result['state'], 'queued')
        self.assertEqual(result['blocked_by'], 'discovery')
        # The entire discovery pass exits at its next Recorder boundary; it does not
        # walk all remaining chunks or pay their inter-chunk background delays.
        self.assertIsNone(self.history._manual_lightweight_cycle({}, ['light.a'], 1))
        self.assertEqual(self.history.fetch_calls, 0)
        self.assertTrue(any(e[2] == 'discovery_yielded_to_training' for e in self.store.events))
        HEAVY_JOBS.release('discovery')
        self.assertTrue(self.wait_for(lambda: self.history.started == [('a', True)]))
        self.assertEqual(self.queue.status_for('a')['state'], 'active')
        self.history.complete('a')
        self.assertTrue(self.wait_for(lambda: self.queue.status_for('a') is None))
        self.assertEqual(self.store.meta.get('manual_discovery_refresh'), '')
        self.assertTrue(any(e[2] == 'discovery_rescheduled_after_training' for e in self.store.events))

    def test_explicit_home_bootstrap_is_not_preempted_by_train(self):
        self.assertTrue(HEAVY_JOBS.acquire('home_bootstrap'))
        self.queue.enqueue('a', rebuild=True)
        self.assertEqual(self.history._fetch_history_resilient(['light.a'], 0, 1), 1)
        self.assertEqual(self.history.fetch_calls, 1)
        time.sleep(.05)
        self.assertEqual(self.history.started, [])
        HEAVY_JOBS.release('home_bootstrap')
        self.assertTrue(self.wait_for(lambda: self.history.started == [('a', True)]))

    def test_duplicate_request_is_deduplicated_and_can_upgrade_to_rebuild(self):
        self.history.blocked = True
        first = self.queue.enqueue('a', rebuild=False)
        second = self.queue.enqueue('a', rebuild=True)
        self.assertEqual(first['position'], 1)
        self.assertEqual(second['position'], 1)
        snapshot = self.queue.snapshot()
        self.assertEqual(snapshot['queued_count'], 1)
        self.assertTrue(snapshot['queued'][0]['rebuild'])

    def test_control_is_released_and_waiting_state_blocks_reacquire(self):
        self.history.blocked = True
        self.store.agents['a']['mode'] = 'control'
        self.store.agents['a']['training_state'] = 'qualified'
        self.queue.enqueue('a', rebuild=True, reason='full_rebuild')
        self.assertEqual(self.engine.executor.released, [('a', 'full_rebuild')])
        self.assertEqual(self.store.agents['a']['training_state'], 'waiting')

    def test_pending_job_can_be_cancelled(self):
        self.history.blocked = True
        self.queue.enqueue('a')
        self.assertTrue(self.queue.cancel('a'))
        self.assertIsNone(self.queue.status_for('a'))
        self.assertEqual(self.queue.snapshot()['queued_count'], 0)

    def test_active_teach_rl_can_be_cancelled_without_finalizing(self):
        self.queue.enqueue('a', rebuild=True, reason='teach_rl')
        self.assertTrue(self.wait_for(lambda: self.history.started == [('a', True)]))
        self.assertEqual(self.queue.status_for('a')['state'], 'active')
        self.assertTrue(self.queue.cancel_active('a', reason='candidate_discard'))
        self.assertTrue(self.history.job_cancel_event.is_set())
        self.assertTrue(self.queue.status_for('a')['cancel_requested'])

        # The real isolated worker exits when job_cancel_event is observed. FakeHistory
        # models that boundary explicitly so the queue can finish its cancellation path.
        self.history.complete('a', state='paused', progress=.25)
        self.assertTrue(self.wait_for(lambda: self.queue.status_for('a') is None))
        self.assertTrue(any(x[:2] == ('a', 'cancelled') for x in self.engine.rl_teaching.aborted))
        self.assertNotIn(('finalize', 'a'), self.trace)
        self.assertIsNone(self.history.job_cancel_event)
        self.assertTrue(any(e[2] == 'training_queue_active_cancelled' for e in self.store.events))

    def test_teach_rl_prepares_context_before_rebuild_and_finalizes_after(self):
        self.queue.enqueue('a', rebuild=True, reason='teach_rl')
        self.assertTrue(self.wait_for(lambda: self.history.started == [('a', True)]))
        self.assertIn(('prepare_context', 'a'), self.trace)
        self.assertIn(('mark_training', 'a'), self.trace)
        self.assertLess(self.trace.index(('prepare_context', 'a')),
                        self.trace.index(('history_start', 'a', True)))
        self.assertLess(self.trace.index(('history_start', 'a', True)),
                        self.trace.index(('mark_training', 'a')))
        self.history.complete('a')
        self.assertTrue(self.wait_for(lambda: ('finalize', 'a') in self.trace))

    def test_teach_rl_context_preflight_waits_for_shared_heavy_gate(self):
        self.assertTrue(HEAVY_JOBS.acquire('bootstrap-test'))
        self.queue.enqueue('a', rebuild=True, reason='teach_rl')
        time.sleep(.08)
        self.assertNotIn(('prepare_context', 'a'), self.trace)
        self.assertEqual(self.history.started, [])
        HEAVY_JOBS.release('bootstrap-test')
        self.assertTrue(self.wait_for(lambda: self.history.started == [('a', True)]))
        self.assertIn(('prepare_context', 'a'), self.trace)

    def test_cancelled_teach_rl_job_aborts_teach_preparation(self):
        self.history.blocked = True
        self.queue.enqueue('a', rebuild=True, reason='teach_rl')
        self.assertTrue(self.queue.cancel('a'))
        self.assertEqual(self.engine.rl_teaching.aborted[0][:2], ('a', 'cancelled'))


    def test_interactive_teach_rl_jumps_ahead_of_automatic_initial_training(self):
        self.history.blocked = True
        automatic = self.queue.enqueue('a', rebuild=True, reason='initial_training')
        interactive = self.queue.enqueue('b', rebuild=True, reason='teach_rl')
        self.assertEqual(automatic['priority_class'], 'automatic')
        self.assertEqual(interactive['priority_class'], 'interactive')
        snapshot = self.queue.snapshot()
        self.assertEqual([row['agent_id'] for row in snapshot['queued']], ['b', 'a'])
        self.assertEqual(snapshot['queued'][0]['priority_class'], 'interactive')
        self.assertEqual(snapshot['queued'][1]['priority_class'], 'automatic')

    def test_same_priority_remains_fifo(self):
        self.history.blocked = True
        self.queue.enqueue('a', rebuild=True, reason='initial_training')
        self.queue.enqueue('b', rebuild=True, reason='initial_training')
        snapshot = self.queue.snapshot()
        self.assertEqual([row['agent_id'] for row in snapshot['queued']], ['a', 'b'])

    def test_pending_automatic_job_is_reprioritized_when_user_requests_training(self):
        self.history.blocked = True
        first = self.queue.enqueue('a', rebuild=True, reason='initial_training')
        second = self.queue.enqueue('a', rebuild=True, reason='training')
        self.assertEqual(first['priority_class'], 'automatic')
        self.assertEqual(second['priority_class'], 'user')
        self.assertEqual(self.queue.snapshot()['queued_count'], 1)
        self.assertEqual(self.queue.snapshot()['queued'][0]['reason'], 'training')


if __name__ == '__main__':
    unittest.main()
