"""Profile isolated synthetic training children, including sequential publications."""
import argparse
import json
from pathlib import Path
import pstats
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

import psutil

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'adaptive_ai/src'), str(ROOT / 'tests')]
from test_release_080_training_process import ActualWorkerSmoke
from replay_columns import parent_environment


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--samples', type=int, default=480)
    parser.add_argument('--agents', type=int, choices=(1, 3), default=3)
    args = parser.parse_args()
    if args.samples <= 24:
        parser.error('profiling requires more than 24 samples')
    original = subprocess.Popen
    reports = []

    class ProfileChild(original):
        def __init__(self, command, *pos, **kw):
            self.trace_worker = isinstance(command, list) and '--worker' in command
            if self.trace_worker:
                kw["env"].update(parent_environment())
                command = command.copy()
                self.profile = str(Path(directory) / f'{len(reports)}.prof')
                setup = (f'import cProfile,atexit;p=cProfile.Profile();'
                         f'atexit.register(p.dump_stats,{self.profile!r});p.enable(); ')
                if command[1] == '-c':
                    command[2] = setup + command[2]
                else:
                    command[1:1] = ['-c', setup + 'import sys,runpy;sys.argv.pop(0);'
                                    f'sys.path.insert(0,{str(ROOT / "adaptive_ai/src")!r});'
                                    'runpy.run_path(sys.argv[0],run_name="__main__")']
                self.result = Path(json.loads(Path(command[-1]).read_text())['result_path'])
                self.started = time.perf_counter()
            super().__init__(command, *pos, **kw)
            if self.trace_worker:
                self.done = threading.Event()
                self.monitor = threading.Thread(target=self.sample)
                self.monitor.start()

        def sample(self):
            self.metrics = dict(samples=0, rss_sum=0, peak_rss=0)
            m = self.metrics
            try:
                child = psutil.Process(self.pid)
                while not self.done.wait(.05):
                    rss = child.memory_info().rss
                    cpu = child.cpu_times()
                    io = child.io_counters()
                    m.update(samples=m['samples'] + 1, rss_sum=m['rss_sum'] + rss,
                             peak_rss=max(m['peak_rss'], rss), cpu_s=cpu.user + cpu.system,
                             read_bytes=io.read_bytes, write_bytes=io.write_bytes)
            except psutil.Error:
                pass

        def __exit__(self, *exc):
            try:
                super().__exit__(*exc)
            finally:
                if self.trace_worker:
                    self.done.set()
                    self.monitor.join()
            if not self.trace_worker or self.returncode:
                return
            wall = time.perf_counter() - self.started
            result = json.loads(self.result.read_text(encoding='utf-8'))
            phases = result['training_phase_timings']
            phases['ram_index'] = result.get('training_ram_replay_index')
            steps = phases['replay_driver_rows_processed']
            stats = pstats.Stats(self.profile).strip_dirs().stats
            sql = [v for k, v in stats.items() if 'sqlite3.' in k[2] and "'execute'" in k[2]]
            count = sum(v[1] for v in sql)
            m = self.metrics
            m['avg_rss'] = m.pop('rss_sum') / max(1, m['samples'])
            reports.append(dict(wall_s=wall, driver_rows=steps, rows_per_wall_s=steps/wall,
                                execute_calls=count, execute_per_1000_driver_rows=count*1000/steps,
                                execute_self_s=sum(v[2] for v in sql), sampled=m, phases=phases,
                                cumulative_s={str(k): v[3] for k, v in stats.items() if v[3] >= .05}))

    with tempfile.TemporaryDirectory() as directory, patch.object(subprocess, 'Popen', ProfileChild):
        result = ActualWorkerSmoke().run_worker_fixture(
            samples=args.samples, corruption_recovery=True, qualify=True, inherit_storage_budget=True,
            automatic_screening=args.agents == 1, context_payload=args.agents == 1,
            prior_agent_count=args.agents - 1)
    if len(reports) != args.agents:
        raise RuntimeError('Missing worker profile')
    print(json.dumps(dict(workers=reports, learning_hash=result['learning_hash'],
                          reloaded=result.get('shared_models_reloaded'))))


if __name__ == '__main__':
    main()
