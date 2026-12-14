"""Synchronous commit receipts from a bounded, thread-owned SQLite writer."""
from collections import Counter, deque
from concurrent.futures import Future
from contextlib import ExitStack
import sqlite3
from threading import Condition, Thread, current_thread
from time import monotonic


class PersistenceCoordinator:
    """Callbacks own SQL only. Never acquire a caller lock or publish RAM here."""

    def __init__(self, store, capacity=64):
        self.store = store
        self.capacity = capacity
        self.condition = Condition()
        self.normal, self.urgent = deque(), deque()
        self.completed = Counter()
        self.failures = self.inflight = self.max_pending = 0
        self.longest_seconds = self.max_queue_seconds = 0.
        self.committed_changes = self.max_changes = 0
        self.closed = False
        self.worker = Thread(target=self._run, name='adaptive-ai-persistence', daemon=True)
        self.worker.start()

    def submit(self, name, operation, *, durable=False, wait=True, correct_callbacks=None):
        if current_thread() is self.worker:
            raise RuntimeError('Nested persistence callback')
        local = self.store._connection_session
        receipt = Future()
        task = (name, operation, durable, getattr(local, 'busy_timeout_ms', None),
                getattr(local, 'retryable_write', True), receipt, correct_callbacks, monotonic())
        with self.condition:
            if not wait and (self.normal or self.urgent or self.inflight):
                raise sqlite3.OperationalError('database is locked')
            self.condition.wait_for(lambda: self.closed or
                                    len(self.normal) + len(self.urgent) + self.inflight < self.capacity)
            if self.closed:
                raise RuntimeError('Persistence coordinator closed')
            (self.urgent if durable else self.normal).append(task)
            self.max_pending = max(self.max_pending, len(self.normal) + len(self.urgent) + self.inflight)
            self.condition.notify_all()
        return receipt.result()

    def snapshot(self, *, blocking=True):
        if not self.condition.acquire(blocking=blocking):
            return {"busy": True}
        try:
            return dict(pending=len(self.normal) + len(self.urgent), inflight=self.inflight,
                        max_pending=self.max_pending, committed=dict(self.completed),
                        failures=self.failures, longest_seconds=self.longest_seconds,
                        max_queue_seconds=self.max_queue_seconds,
                        committed_changes=self.committed_changes,
                        max_changes_per_operation=self.max_changes)
        finally:
            self.condition.release()

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()
        self.worker.join()

    def _run(self):
        burst = 0
        with ExitStack() as session:
            connected = False
            while True:
                with self.condition:
                    self.condition.wait_for(lambda: self.closed or self.normal or self.urgent)
                    if not self.normal and not self.urgent:
                        return
                    urgent = bool(self.urgent and (not self.normal or burst < 4))
                    burst = burst + 1 if urgent else 0
                    name, operation, durable, timeout, retryable, receipt, correct_callbacks, submitted = (
                        self.urgent if urgent else self.normal).popleft()
                    self.inflight = 1
                started = monotonic()
                error = result = None
                try:
                    if not connected:
                        session.enter_context(self.store.connection_session())
                        connected = True
                    with ExitStack() as scope:
                        if timeout is not None and timeout <= 250:
                            scope.enter_context(self.store.background_sqlite(
                                retryable=retryable, timeout_ms=timeout))
                        if correct_callbacks is not None:
                            # Only this transaction acquires its own bounded Store
                            # barrier. The submitting thread must not hold that lock.
                            connection = scope.enter_context(
                                self.store.correct_label_transaction(after_commit=correct_callbacks))
                        else:
                            connection = scope.enter_context(self.store.conn(durable=durable))
                        before = connection.total_changes
                        result = operation(connection)
                        changes = connection.total_changes - before
                except BaseException as exc:
                    error = exc
                with self.condition:
                    self.inflight = 0
                    self.max_queue_seconds = max(self.max_queue_seconds, started - submitted)
                    self.longest_seconds = max(self.longest_seconds, monotonic() - started)
                    if error is None:
                        self.completed[name] += 1
                        self.committed_changes += changes
                        self.max_changes = max(self.max_changes, changes)
                    else:
                        self.failures += 1
                    self.condition.notify_all()
                if error is not None:
                    receipt.set_exception(error)
                else:
                    receipt.set_result(result)
                del operation, receipt, error, result, correct_callbacks
