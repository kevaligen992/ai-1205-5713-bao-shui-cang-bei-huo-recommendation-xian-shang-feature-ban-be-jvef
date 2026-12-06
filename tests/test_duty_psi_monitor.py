"""Unit tests for duty_psi_monitor (zero-positive safety, ECE calibration, OOD rejection)."""

from __future__ import annotations

import math
import unittest

from customs_bond_feats.duty_psi_monitor import DutyPSIMonitorService


class TestDutyPSIMonitor(unittest.TestCase):
    def test_zero_sample_drift_returns_structured_status(self) -> None:
        """empty sample returns ERR_EMPTY_SAMPLE without ZeroDivisionError."""
        svc = DutyPSIMonitorService()
        res = svc.evaluate_drift([], [], "duty_rate", "hash_v2")
        self.assertEqual(res.status_code, "ERR_EMPTY_SAMPLE")
        self.assertEqual(res.coverage_rate, 0.0)
        self.assertEqual(res.alert_level, "CRITICAL")

    def test_zero_positive_bucket_safe_metrics(self) -> None:
        """all-negative labels emit WARN_ZERO_POSITIVE and pr_auc=None instead of 0/0 crash."""
        svc = DutyPSIMonitorService()
        res = svc.evaluate_drift(
            reference_values=[0.09, 0.11, 0.12, 0.18, 0.23],
            serving_values=[0.09, 0.11, 0.12, 0.18, 0.23],
            feature_name="duty_rate",
            schema_hash="hash_v2",
            labels=[0, 0, 0, 0, 0],
            scores=[0.1, 0.2, 0.3, 0.15, 0.05],
        )
        self.assertEqual(res.status_code, "WARN_ZERO_POSITIVE")
        self.assertEqual(res.positive_count, 0)
        self.assertEqual(res.positive_rate, 0.0)
        self.assertIsNone(res.pr_auc)
        self.assertEqual(res.alert_level, "WARN")

    def test_temperature_scaling_reduces_ece_on_overconfident_logits(self) -> None:
        """temperature scaling lowers ECE compared to uncalibrated logits."""
        svc = DutyPSIMonitorService()
        # Deliberately overconfident logits vs empirical frequencies
        logits = [4.5, 4.0, 3.2, 2.8, 2.5, -2.5, -2.8, -3.2, -4.0, -4.5, 3.0, -3.0]
        labels = [1, 0, 1, 0, 1, 0, 1, 0, 0, 0, 0, 1]
        cal = svc.calibrate_temperature(logits, labels)
        self.assertEqual(cal.status_code, "OK")
        self.assertGreater(cal.temperature, 1.0)
        self.assertLess(cal.ece_after, cal.ece_before)

    def test_ood_high_confidence_noise_rejected(self) -> None:
        """synthetic OOD sample with extreme logit is explicitly rejected for fallback."""
        svc = DutyPSIMonitorService(dist_threshold=3.5)
        svc.calibrate_temperature([2.0, 1.0, -1.0, -2.0], [1, 1, 0, 0])
        svc.fit_in_distribution_profile(
            [
                [0.119, 220.0, 9.5, 25.0],
                [0.091, 240.0, 11.0, 30.0],
                [0.231, 350.0, 8.5, 40.0],
                [0.165, 280.0, 12.0, 22.0],
            ]
        )
        in_dist = svc.score_ood("SKU-IN", [0.12, 250.0, 10.0, 28.0], raw_logit=1.5)
        self.assertFalse(in_dist.is_ood)
        self.assertEqual(in_dist.reason_code, "IN_DISTRIBUTION")

        ood = svc.score_ood("SKU-OOD", [0.49, 2500.0, 140.0, 5000.0], raw_logit=5.5)
        self.assertTrue(ood.is_ood)
        self.assertTrue(ood.fallback_triggered)
        self.assertEqual(ood.reason_code, "OOD_DISTANCE_REJECT")
        self.assertLessEqual(ood.calibrated_confidence, 0.5)

    def test_non_finite_ood_and_extreme_logit_stability(self) -> None:
        svc = DutyPSIMonitorService()
        svc.fit_in_distribution_profile([[0.1, 200.0], [0.2, 300.0]])
        nan_res = svc.score_ood("SKU-NAN", [float("nan"), 200.0], raw_logit=500.0)
        self.assertTrue(nan_res.is_ood)
        self.assertEqual(nan_res.reason_code, "OOD_NON_FINITE_INPUT")
        self.assertTrue(math.isfinite(nan_res.energy_score))

    def test_psi_detects_shifted_distribution(self) -> None:
        svc = DutyPSIMonitorService(psi_warn=0.1, psi_critical=0.25)
        ref = [0.05 + 0.01 * (i % 6) for i in range(40)]
        shifted = [0.35 + 0.02 * (i % 5) for i in range(40)]
        res = svc.evaluate_drift(
            reference_values=ref,
            serving_values=shifted,
            feature_name="duty_rate",
            schema_hash="hash_v2",
            labels=[1 if i % 2 == 0 else 0 for i in range(40)],
            scores=[0.8 if i % 2 == 0 else 0.2 for i in range(40)],
        )
        self.assertGreater(res.psi, 0.25)
        self.assertEqual(res.alert_level, "CRITICAL")
        self.assertIsNotNone(res.pr_auc)


if __name__ == "__main__":
    unittest.main()
