from concurrent.futures import ThreadPoolExecutor
from threading import get_ident, Event
import sqlite3

import pytest
import support
from storage import Store


@pytest.fixture
def store(tmp_path):
    instance = Store(tmp_path / 'writer.db')
    assert instance.start_persistence()
    try:
        yield instance
    finally:
        instance.stop_persistence()


def test_runtime_batches_commit_on_one_owner_and_reload(store):
    aid = store.create_agent(support.agent(target_entity='switch.lamp'))['id']
    def write(n):
        store.archive_batch([('switch.lamp', n + 1., 'on', {}, None, 'test')])
        store.meta_set(f'k{n}', n)
        return store.persist('thread', lambda c: get_ident())
    with ThreadPoolExecutor(max_workers=4) as clients:
        futures = [clients.submit(write, n) for n in range(10)]
        assert {f.result(timeout=10) for f in futures} == {store._persistence.worker.ident}
    store.add_historical_experience(aid, 1, 0, 0., 1., 30., {0: 1.})
    store.save_model(aid, {'version': 11, 'schema': {'version': 12}, 'marker': 123})
    store.set_training_state(aid, 'qualified')
    from context_engine import ContextEngine
    from settings import DEFAULT_OPTIONS
    ContextEngine(DEFAULT_OPTIONS, store=store)
    store.save_adaptive_presence_checkpoint('presence', '{}', 100., 1.)
    store.flush_events()
    committed = store._persistence.snapshot()['committed']
    assert committed['archive_packed_batch'] == committed['meta_set_many'] == 10
    assert committed['save_models_batch'] == 1
    assert committed['save_adaptive_presence_checkpoint'] == 1
    store.stop_persistence()
    reopened = Store(store.path)
    assert reopened.archive_count() == 10
    assert reopened.get_model(aid)['marker'] == 123
    assert reopened.meta_get('k9') == '9'
    assert reopened.get_agent_config(aid)['mode'] == 'shadow'


def test_rollback_does_not_publish_or_poison_next_commit(store):
    store.meta_set('key', 'before')
    with store.conn() as c:
        c.execute("CREATE TRIGGER reject_update BEFORE UPDATE ON app_meta BEGIN SELECT RAISE(ABORT,'reject'); END")
    with pytest.raises(sqlite3.IntegrityError, match='reject'):
        store.meta_set_many({'new': 'wrong', 'key': 'wrong'})
    assert store.meta_get('key') == 'before'
    assert store.meta_get('new') is None
    with store.conn() as c:
        assert c.execute("SELECT value FROM app_meta WHERE key='new'").fetchone() is None
        c.execute('DROP TRIGGER reject_update')
    assert store.meta_set('key', 'after')
    assert store._persistence.snapshot()['failures'] == 1
    with pytest.raises(ValueError):
        with store.correct_label_transaction():
            store.meta_set('key', 'nested')
            raise ValueError('cancel')
    assert store.meta_get('key') == 'after'


def test_uncommitted_receipt_and_background_timeout(store):
    entered, release = Event(), Event()
    def operation(c):
        c.execute("INSERT INTO app_meta VALUES('pending','yes')")
        entered.set()
        assert release.wait(5)
        return c.execute('PRAGMA busy_timeout').fetchone()[0]
    def caller():
        with store.background_sqlite(timeout_ms=27):
            return store.persist('pending', operation)
    with ThreadPoolExecutor(max_workers=1) as clients:
        future = clients.submit(caller)
        try:
            assert entered.wait(5)
            assert store._persistence.snapshot()['inflight'] == 1
            assert not future.done()
            with store.conn() as c:
                assert not c.execute("SELECT value FROM app_meta WHERE key='pending'").fetchone()
        finally:
            release.set()
        assert future.result(timeout=5) == 27
    assert store.persist('normal', lambda c: c.execute('PRAGMA busy_timeout').fetchone()[0]) == 30000


def test_nonblocking_status_and_committed_changes(store):
    store.meta_set_many({"one": "a", "two": "b"})
    owner = store._persistence
    stats = owner.snapshot(blocking=False)
    assert stats["committed_changes"] >= 2
    assert stats["max_changes_per_operation"] >= 2
    with ThreadPoolExecutor(max_workers=1) as pool:
        with owner.condition:
            assert pool.submit(owner.snapshot, blocking=False).result(timeout=1) == {"busy": True}
    def abort(c):
        c.execute("DELETE FROM app_meta")
        raise ValueError("abort")
    with pytest.raises(ValueError):
        store.persist("abort", abort)
    assert owner.snapshot()["committed_changes"] == stats["committed_changes"]


def test_direct_write_audit_distinguishes_writer_without_recording_values(store):
    store.persist_statement("owned", "INSERT INTO app_meta VALUES(?,?)", ("k", "fixture-private"))
    assert not store._persistence.snapshot()["external_write_attempts"]
    with store.conn() as connection:
        connection.execute("UPDATE app_meta SET value=? WHERE key='k'", ("fixture-private",))
    sites = store._persistence.snapshot()["external_write_attempts"]
    assert sum(sites.values()) == 1
    assert "test_direct_write_audit" in next(iter(sites))
    assert "fixture-private" not in repr(sites)


def test_retention_uses_writer_and_releases_maintenance_scope(store):
    from storage_retention import StorageRetention
    def scope(c):
        return (getattr(store.storage_budget.local, "maintenance", False),
                getattr(store.storage_budget.local, "update_tables", frozenset()))
    with store.storage_budget.maintenance(update_tables={"agents"}):
        assert store.persist("scope", scope) == (True, {"agents"})
    assert store.persist("scope", scope) == (False, set())
    StorageRetention(store).run_once()
    metrics = store._persistence.snapshot()
    assert metrics["committed"]["retention.first_batch"] > 0
    assert not metrics["external_write_attempts"]
