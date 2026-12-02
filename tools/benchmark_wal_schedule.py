"""Paired checkpoint scheduling benchmark using real, disposable SQLite files."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
from types import ModuleType


ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "adaptive_ai/src")]
import support
from storage import Store
from wal_checkpoint import WALCheckpointWorker


def wait_for(predicate, timeout=5.0):
    stop = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= stop:
            raise RuntimeError("Checkpoint progress timed out")
        time.sleep(0.01)


def measure(worker_class, seconds):
    class TunedWorker(worker_class):
        POLL_SECONDS = 0.05
        MAX_IDLE_SECONDS = 0.4
        THRESHOLD_PAGES = 1

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "paired.db"
        store = Store(path)
        store.start_wal_keeper()
        worker = TunedWorker(store)
        store._wal_checkpoint_worker = worker
        try:
            worker.start()
            with store.conn() as writer:
                writer.executemany("INSERT INTO app_meta VALUES (?,?)",
                                   [(f"fixture_{row}", str(row)) for row in range(780)])
            wait_for(lambda: worker.snapshot()["runs"] >= 1)
            before = worker.snapshot()
            time.sleep(seconds)
            after = worker.snapshot()
            with closing(sqlite3.connect(path)) as writer, writer:
                writer.execute("INSERT INTO app_meta VALUES ('external','eligible')")
            wait_for(lambda: worker.snapshot()["runs"] > after["runs"])
            with closing(sqlite3.connect(path.as_uri() + "?immutable=1", uri=True)) as witness:
                rows = witness.execute(
                    "SELECT COUNT(*) FROM app_meta WHERE key GLOB 'fixture_*' OR key='external'"
                ).fetchone()[0]
                integrity = witness.execute("PRAGMA quick_check").fetchone()[0]
                assert rows == 781
                assert integrity == "ok"
            return dict(
                idle_passive_calls=after["runs"] - before["runs"],
                idle_frame_probes=after.get("frame_probes", 0) - before.get("frame_probes", 0),
                retained_wal_bytes=after["wal_bytes"],
                copied_rows=rows, quick_check=integrity,
            )
        finally:
            worker.stop()
            store.stop_wal_keeper()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-ref", default="f16bc60e")
    parser.add_argument("--baseline-source", type=Path)
    parser.add_argument("--idle-seconds", type=float, default=6.2)
    args = parser.parse_args()
    if args.idle_seconds < 2:
        parser.error("--idle-seconds requires at least two seconds")
    source = (args.baseline_source.read_bytes() if args.baseline_source else
              subprocess.check_output(["git", "show",
                                       f"{args.baseline_ref}:adaptive_ai/src/wal_checkpoint.py"], cwd=ROOT))
    baseline = ModuleType("baseline_wal_checkpoint")
    exec(compile(source, "baseline_wal_checkpoint.py", "exec"), baseline.__dict__)
    print(json.dumps(dict(
        sqlite_version=sqlite3.sqlite_version,
        idle_seconds=args.idle_seconds, baseline_ref=args.baseline_ref,
        baseline=measure(baseline.WALCheckpointWorker, args.idle_seconds),
        candidate=measure(WALCheckpointWorker, args.idle_seconds),
    ), indent=2))


if __name__ == "__main__":
    main()
