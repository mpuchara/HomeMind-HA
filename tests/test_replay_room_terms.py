"""Compare replay-only source reuse with uncached Room Belief calculations."""
import unittest

import support
from context_engine import ContextEngine
from replay import HistoricalHomeView
from settings import DEFAULT_OPTIONS


class ReplayRoomTerms(unittest.TestCase):
    def test_receipt_confirmation_and_trust_invalidate_same_timestamp_terms(self):
        context = ContextEngine(DEFAULT_OPTIONS)
        cached, reference = (HistoricalHomeView(context, {}) for _ in range(2))
        del reference.home.replay_terms
        del reference.home.replay_adaptive_rows
        for n in range(30):
            eid = f"sensor.aux{n}"
            for view in (cached, reference):
                view.home.observe(eid, "hall", .7, 100., learn=False,
                                  evidence={"role": "auxiliary"})
                view.observe_adaptive("hall", 100.)
            self.assertEqual(cached.adaptive_cache, reference.adaptive_cache)
        self.assertEqual(len(cached.home.replay_terms), 30)
        for stamp in (101., 101., 102., 900., 100.):
            for view in (cached, reference):
                view.home.observe("sensor.aux0", "hall", .7, stamp, learn=False,
                                  event_ts=100., received_ts=stamp, evidence={"role": "auxiliary"})
                view.observe_adaptive("hall", stamp)
                view.home.sources["sensor.aux1"]["semantic_reliability"] = .25
            self.assertEqual(cached.home._fuse_room("hall", stamp, include_evidence=False),
                             reference.home._fuse_room("hall", stamp, include_evidence=False))
            self.assertEqual(context._adaptive_sources(cached.home, "hall", stamp),
                             context._adaptive_sources(reference.home, "hall", stamp))
            self.assertEqual(cached.adaptive_cache, reference.adaptive_cache)
        cached.reset()
        self.assertFalse(cached.home.replay_terms)
        self.assertFalse(cached.home.replay_adaptive_rows)
