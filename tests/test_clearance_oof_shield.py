"""Unit tests for clearance_oof_shield (point-in-time OOF leakage guard)."""

from __future__ import annotations

import unittest

from customs_bond_feats.clearance_oof_shield import (
    ClearanceEvent,
    ClearanceOOFShieldService,
)


def _sample_events() -> list[ClearanceEvent]:
    return [
        ClearanceEvent("E1", "S1", "HGH_BOND", "cosmetics", "2026-02-01T01:00:00Z", "2026-02-01T09:00:00Z", 8.0, False, 0, "train"),
        ClearanceEvent("E2", "S1", "HGH_BOND", "cosmetics", "2026-02-02T01:00:00Z", "2026-02-02T11:00:00Z", 10.0, False, 1, "train"),
        ClearanceEvent("E3", "S1", "HGH_BOND", "cosmetics", "2026-02-02T05:00:00Z", "2026-02-04T05:00:00Z", 48.0, True, 2, "train"),
        ClearanceEvent("E4", "S1", "HGH_BOND", "cosmetics", "2026-02-03T01:00:00Z", "2026-02-03T13:00:00Z", 12.0, False, 0, "train"),
        ClearanceEvent("E5", "S1", "HGH_BOND", "cosmetics", "2026-02-05T01:00:00Z", "2026-02-05T15:00:00Z", 14.0, True, 3, "test"),
    ]


class TestClearanceOOFShield(unittest.TestCase):
    def test_future_release_blocked_even_when_declared_earlier(self) -> None:
        """E3 declared Feb-02 05:00 but released Feb-04 05:00 must NOT leak into E4 declared Feb-03."""
        svc = ClearanceOOFShieldService(prior_weight=2.0)
        rows, audit = svc.encode_events(_sample_events())
        self.assertTrue(audit.invariant_passed)
        e4 = next(r for r in rows if r.event_id == "E4")
        # E4 (fold 0) only sees E2 (fold 1, released Feb-02 11:00 < Feb-03 01:00); E1 is same fold 0, E3 releases in future Feb-04.
        self.assertEqual(e4.history_count, 1)
        self.assertGreaterEqual(e4.blocked_future_releases, 1)
        self.assertAlmostEqual(e4.oof_port_cat_mean_hours, 10.0, places=6)

    def test_mutating_test_or_future_events_leaves_train_features_identical(self) -> None:
        """anti-naive invariance—mutating future/test clearance outcomes never alters earlier train features."""
        svc = ClearanceOOFShieldService(prior_weight=4.0)
        base_events = _sample_events()
        base_rows, _ = svc.encode_events(base_events)

        mutated_events = list(base_events)
        mutated_events[2] = ClearanceEvent("E3", "S1", "HGH_BOND", "cosmetics", "2026-02-02T05:00:00Z", "2026-02-10T05:00:00Z", 192.0, True, 2, "train")
        mutated_events[4] = ClearanceEvent("E5", "S1", "HGH_BOND", "cosmetics", "2026-02-05T01:00:00Z", "2026-02-05T15:00:00Z", 999.0, True, 3, "test")
        mutated_rows, _ = svc.encode_events(mutated_events)

        for eid in ("E1", "E2", "E4"):
            r1 = next(r for r in base_rows if r.event_id == eid)
            r2 = next(r for r in mutated_rows if r.event_id == eid)
            self.assertEqual(r1.oof_port_cat_mean_hours, r2.oof_port_cat_mean_hours)
            self.assertEqual(r1.oof_seller_inspect_rate, r2.oof_seller_inspect_rate)

    def test_same_fold_isolation_enforced(self) -> None:
        svc = ClearanceOOFShieldService(prior_weight=1.0)
        events = [
            ClearanceEvent("A1", "S1", "NGB_BOND", "supplements", "2026-02-01T00:00:00Z", "2026-02-01T06:00:00Z", 6.0, False, 0, "train"),
            ClearanceEvent("A2", "S1", "NGB_BOND", "supplements", "2026-02-02T00:00:00Z", "2026-02-02T08:00:00Z", 8.0, False, 0, "train"),
        ]
        rows, audit = svc.encode_events(events)
        self.assertTrue(audit.invariant_passed)
        a2 = next(r for r in rows if r.event_id == "A2")
        self.assertEqual(a2.history_count, 0)
        self.assertEqual(a2.blocked_same_fold, 1)
        self.assertTrue(a2.fallback_used)

    def test_unreleased_and_exact_boundary_timestamp_excluded(self) -> None:
        svc = ClearanceOOFShieldService()
        events = [
            ClearanceEvent("U1", "S1", "CGO_BOND", "cosmetics", "2026-02-01T00:00:00Z", None, None, False, 0, "train"),
            ClearanceEvent("B1", "S1", "CGO_BOND", "cosmetics", "2026-02-01T00:00:00Z", "2026-02-02T00:00:00Z", 24.0, False, 1, "train"),
            ClearanceEvent("T1", "S1", "CGO_BOND", "cosmetics", "2026-02-02T00:00:00Z", "2026-02-02T10:00:00Z", 10.0, False, 2, "train"),
        ]
        rows, _ = svc.encode_events(events)
        t1 = next(r for r in rows if r.event_id == "T1")
        self.assertEqual(t1.history_count, 0)
        self.assertEqual(t1.blocked_future_releases, 1)

    def test_timezone_offset_equivalence_in_point_in_time_filter(self) -> None:
        svc = ClearanceOOFShieldService(prior_weight=0.0)
        events = [
            ClearanceEvent("Z1", "S1", "CAN_BOND", "maternal_care", "2026-02-01T00:00:00Z", "2026-02-01T09:00:00+08:00", 7.0, False, 0, "train"),
            ClearanceEvent("Z2", "S1", "CAN_BOND", "maternal_care", "2026-02-01T02:00:00Z", "2026-02-01T08:00:00Z", 6.0, False, 1, "train"),
        ]
        rows, _ = svc.encode_events(events)
        z2 = next(r for r in rows if r.event_id == "Z2")
        # 09:00+08:00 == 01:00Z < 02:00Z, so Z1 is eligible history for Z2
        self.assertEqual(z2.history_count, 1)
        self.assertAlmostEqual(z2.oof_port_cat_mean_hours, 7.0, places=6)

    def test_summarize_port_category_oof_and_cold_start(self) -> None:
        svc = ClearanceOOFShieldService()
        summary = svc.summarize_port_category_oof(_sample_events(), split_filter="test")
        self.assertIn(("HGH_BOND", "cosmetics"), summary)
        rows, audit = svc.encode_events([])
        self.assertEqual(rows, [])
        self.assertTrue(audit.invariant_passed)


if __name__ == "__main__":
    unittest.main()
