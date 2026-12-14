"""Run with PYTHONPATH=adaptive_ai/src:tests on disposable WAL fixtures."""
from contextlib import closing
import json
from time import perf_counter


from test_training_wal_0158 import TrainingWALTests
from context_engine import ContextEngine
from replay import SQLiteTemporalTracker
from settings import DEFAULT_OPTIONS
from storage import Store


def measure():
    case = TrainingWALTests()
    try:
        case.setUp()
        entities = [f"sensor.delta_{n}" for n in range(32)]
        case.fixture.fixture.entities.extend(entities)
        for eid in entities:
            case.store.archive_batch([
                (eid, float(ts), str(ts), {}, None, "test", float(ts+90 if ts % 300 == 0 else ts))
                for ts in range(1000, 61000, 10)])
        boundary = case.fixture.prepare()["snapshot_lifecycle"]["boundary"]
        store = Store(case.fixture.fixture.destination)
        source = (case.store.path, boundary, set(entities))
        results = {}
        reference = None
        for mode in ("individual", "group", "group_receipt_index"):
            with closing(SQLiteTemporalTracker(store, entities, ContextEngine(DEFAULT_OPTIONS),
                                               900, 77000, shared_archive=source)) as tracker:
                if mode == "individual":
                    tracker._shared_group = lambda *a, **kw: None
                if mode == "group":
                    tracker._shared_receipt_index = False
                started = perf_counter()
                output = []
                for lo in range(55000, 58000, 30):
                    rows = tracker._sqlite_base_interval_rows(entities, lo, lo+30)
                    output.append([dict(row) for row in rows])
                results[mode] = dict(seconds=perf_counter()-started, rows=sum(map(len, output)),
                                     queries=tracker.stats()["sql_queries"])
                if reference is None:
                    reference = output
                elif output != reference:
                    raise AssertionError(mode)
        print(json.dumps(results, indent=2))
    finally:
        case.doCleanups()


if __name__ == "__main__":
    measure()
