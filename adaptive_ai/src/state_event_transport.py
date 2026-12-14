"""Bounded FIFO between HA receipt and the ordered state consumers."""
from collections import deque
from threading import Condition, Thread
from time import time


class StateEventTransport:
    def __init__(self, consume, report_gap, session, *, records=2048,
                 bytes_limit=16 * 1024 * 1024, worker_name="adaptive-ai-state-consumer"):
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
        self.reporting_gap = False
        self.report_failures = 0
        self.last_gap = None
        self.last_gap_interval = None
        self.closed = False
        self.failed = False
        self.worker = Thread(target=self._run, name=worker_name, daemon=True)

    def offer(self, kind, payload, size, *, received_at=None):
        receipt = time() if received_at is None else float(received_at)
        with self.condition:
            if self.closed:
                return False
            if (self.failed or self.unreported_gap is not None
                    or len(self.pending) + self.inflight >= self.records
                    or self.bytes_pending + size > self.bytes_limit):
                previous = self.unreported_gap
                self.unreported_gap = self._mark_gap(
                    "state_event_queue_overflow", receipt, receipt, 1, previous=previous,
                )
                self.condition.notify_all()
                return False
            self.pending.append((kind, payload, size, receipt))
            self.bytes_pending += size
            self.admitted += 1
            self.condition.notify()
            return True

    def _mark_gap(self, reason, first, last, count, *, previous=None):
        self.gaps += count
        if previous is not None:
            first = min(first, previous["first_received"])
            last = max(last, previous["last_received"])
            count += previous["count"]
        interval = {
            "reason": reason, "first_received": first, "last_received": last,
            "count": count, "lost_total": self.gaps,
        }
        self.last_gap = reason
        self.last_gap_interval = interval
        return interval

    def checkpoint(self):
        with self.condition:
            return self.admitted, self.gaps

    def wait_through(self, sequence, timeout):
        with self.condition:
            ready = self.condition.wait_for(
                lambda: self.failed or (
                    self.completed >= sequence and self.unreported_gap is None
                    and not self.reporting_gap
                ),
                timeout,
            )
            return ready and not self.failed

    def snapshot(self):
        with self.condition:
            return {"records": len(self.pending) + self.inflight,
                    "bytes": self.bytes_pending, "admitted": self.admitted,
                    "completed": self.completed, "lost": self.gaps, "failed": self.failed,
                    "report_failures": self.report_failures, "reporting_gap": self.reporting_gap,
                    "last_gap": self.last_gap,
                    "last_gap_interval": dict(self.last_gap_interval or {}),
                    "record_limit": self.records, "byte_limit": self.bytes_limit}

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()
        self.worker.join(timeout=10)

    def _deliver_gap(self, interval):
        # A failed diagnostic sink must not kill the consumer, acknowledge a
        # missing receipt or turn one lost record into a second session gap.
        with self.condition:
            self.reporting_gap = True
            session_failed = self.failed
        while True:
            try:
                self.report_gap(dict(interval))
            except Exception:
                with self.condition:
                    self.report_failures += 1
                    self.failed = True
                    self.condition.notify_all()
                    if self.condition.wait_for(lambda: self.closed, timeout=.25):
                        self.reporting_gap = False
                        return
                continue
            with self.condition:
                self.failed = session_failed
                self.reporting_gap = False
                self.condition.notify_all()
            return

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
                    self.failed = True
                    abandoned = len(self.pending) + self.inflight
                    receipts = [record[3] for record in self.pending] or [time()]
                    interval = self._mark_gap(reason, min(receipts), max(receipts), max(1, abandoned))
                    self.completed += abandoned
                    self.pending.clear()
                    self.bytes_pending = self.inflight = 0
                    self.condition.notify_all()
                self._deliver_gap(interval)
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
                    kind, payload, size, receipt = self.pending.popleft()
                    self.inflight = 1
                    gap = None
                elif self.unreported_gap is not None:
                    gap = self.unreported_gap
                    self.unreported_gap = None
                    self.reporting_gap = True
                else:
                    return
            if gap is not None:
                self._deliver_gap(gap)
                continue
            try:
                self.consume(kind, payload)
            except Exception as exc:
                reason = f"{type(exc).__name__}: {exc}"
                with self.condition:
                    interval = self._mark_gap(reason, receipt, receipt, 1)
                self._deliver_gap(interval)
            finally:
                with self.condition:
                    self.completed += 1
                    self.bytes_pending -= size
                    self.inflight = 0
                    self.condition.notify_all()
