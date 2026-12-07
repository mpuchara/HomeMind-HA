"""Bounded FIFO between HA receipt and the ordered state consumers."""
from collections import deque
from threading import Condition, Thread


class StateEventTransport:
    def __init__(self, consume, report_gap, session, *, records=2048, bytes_limit=16 * 1024 * 1024):
        self.consume = consume
        self.report_gap = report_gap
        self.session = session
        self.records = records
        self.bytes_limit = bytes_limit
        self.condition = Condition()
        self.pending = deque()
        self.inflight = 0
        self.bytes_pending = 0
        self.admitted = 0
        self.completed = 0
        self.gaps = 0
        self.unreported_gap = None
        self.last_gap = None
        self.closed = False
        self.failed = False
        self.worker = Thread(target=self._run, name="adaptive-ai-state-consumer", daemon=True)

    def offer(self, kind, payload, size):
        with self.condition:
            if self.closed:
                return False
            if (self.failed or self.unreported_gap is not None
                    or len(self.pending) + self.inflight >= self.records
                    or self.bytes_pending + size > self.bytes_limit):
                self._mark_gap("state_event_queue_overflow")
                return False
            self.pending.append((kind, payload, size))
            self.bytes_pending += size
            self.admitted += 1
            self.condition.notify()
            return True

    def _mark_gap(self, reason):
        self.gaps += 1
        self.unreported_gap = reason
        self.last_gap = reason
        self.condition.notify_all()

    def checkpoint(self):
        with self.condition:
            return self.admitted, self.gaps

    def wait_through(self, sequence, timeout):
        with self.condition:
            ready = self.condition.wait_for(
                lambda: self.failed or (
                    self.completed >= sequence and self.unreported_gap is None
                ),
                timeout,
            )
            return ready and not self.failed

    def snapshot(self):
        with self.condition:
            return {"records": len(self.pending) + self.inflight,
                    "bytes": self.bytes_pending, "admitted": self.admitted,
                    "completed": self.completed, "lost": self.gaps, "failed": self.failed,
                    "last_gap": self.last_gap,
                    "record_limit": self.records, "byte_limit": self.bytes_limit}

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()
        self.worker.join(timeout=10)

    def _run(self):
        while True:
            try:
                with self.session():
                    with self.condition:
                        self.failed = False
                        self.condition.notify_all()
                    self._drain()
                return
            except Exception as exc:
                reason = f"state event consumer unavailable: {type(exc).__name__}: {exc}"
                with self.condition:
                    self.last_gap = reason
                    self.failed = True
                    abandoned = len(self.pending) + self.inflight
                    self.gaps += max(1, abandoned)
                    self.completed += abandoned
                    self.pending.clear()
                    self.bytes_pending = self.inflight = 0
                    self.condition.notify_all()
                self.report_gap(reason)
                with self.condition:
                    if self.condition.wait_for(lambda: self.closed, timeout=2):
                        return

    def _drain(self):
        while True:
            with self.condition:
                self.condition.wait_for(
                    lambda: self.pending or self.unreported_gap is not None or self.closed
                )
                if self.pending:
                    kind, payload, size = self.pending.popleft()
                    self.inflight = 1
                    gap = None
                elif self.unreported_gap is not None:
                    gap = self.unreported_gap
                    reported = self.gaps
                else:
                    return
            if gap is not None:
                self.report_gap(gap)
                with self.condition:
                    if self.gaps == reported:
                        self.unreported_gap = None
                    self.condition.notify_all()
                continue
            try:
                self.consume(kind, payload)
            except Exception as exc:
                reason = f"{type(exc).__name__}: {exc}"
                with self.condition:
                    self.gaps += 1
                    self.last_gap = reason
                self.report_gap(reason)
            finally:
                with self.condition:
                    self.completed += 1
                    self.bytes_pending -= size
                    self.inflight = 0
                    self.condition.notify_all()
