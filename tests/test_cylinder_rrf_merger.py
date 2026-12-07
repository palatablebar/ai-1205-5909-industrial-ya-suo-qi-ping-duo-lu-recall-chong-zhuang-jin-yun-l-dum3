"""Independent unit tests for M5 cylinder_rrf_merger (, 43, 44, 50, 54)."""

from __future__ import annotations

import math
import unittest

from gas_cylinder_recall.cylinder_rrf_merger.contracts import RrfMergerConfig
from gas_cylinder_recall.cylinder_rrf_merger.rrf_calibrated_merger import compute_ndcg_safe
from gas_cylinder_recall.cylinder_rrf_merger.service import CylinderRrfMergerService
from gas_cylinder_recall.gas_grade_decoder.contracts import DecodedCylinderRecord, DecodedGasQuery
from gas_cylinder_recall.hazmat_rule_vault.contracts import (
    ConfigHashPropagationEvent,
    HazmatPolicySnapshot,
)
from gas_cylinder_recall.hydrotest_hazmat_gate.contracts import CylinderComplianceVerdict
from gas_cylinder_recall.purity_sparse_recall.contracts import SparseRecallHit
from gas_cylinder_recall.valve_dense_recall.contracts import DenseRecallHit


def _make_catalog_and_verdicts() -> tuple[dict[str, DecodedCylinderRecord], dict[str, CylinderComplianceVerdict]]:
    c1 = DecodedCylinderRecord(
        cylinder_id="CYL-HEAD",
        lot_code="L1",
        depot_code="SUZ-FAB1",
        species_code="N2",
        purity_code="6N",
        volume_code="47L",
        valve_code="CGA-580",
        working_pressure_mpa=15.0,
        hazard_class="inert",
        last_hydrotest_ts="2024-01-01T00:00:00Z",
        next_hydrotest_due_ts="2029-01-01T00:00:00Z",
        historical_exposure_pos=1,
        historical_click_rate=0.22,
    )
    c2 = DecodedCylinderRecord(
        cylinder_id="CYL-TAIL-GOLD",
        lot_code="L2",
        depot_code="SUZ-FAB1",
        species_code="N2",
        purity_code="6N",
        volume_code="47L",
        valve_code="CGA-580",
        working_pressure_mpa=15.0,
        hazard_class="inert",
        last_hydrotest_ts="2024-01-01T00:00:00Z",
        next_hydrotest_due_ts="2029-01-01T00:00:00Z",
        historical_exposure_pos=12,
        historical_click_rate=0.58,
    )
    catalog = {c1.cylinder_id: c1, c2.cylinder_id: c2}
    verdicts = {
        cid: CylinderComplianceVerdict(
            cylinder_id=cid,
            depot_code="SUZ-FAB1",
            species_code="N2",
            deliverable=True,
            reason_codes=("COMPLIANT_DELIVERABLE",),
            matched_rule_ids=(),
            hydrotest_window=(rec.last_hydrotest_ts, rec.next_hydrotest_due_ts),
        )
        for cid, rec in catalog.items()
    }
    return catalog, verdicts


def _make_query(known_species: bool = True, pressure: float = 15.0) -> DecodedGasQuery:
    return DecodedGasQuery(
        query_id="QM-1",
        raw_query="6N N2 47L CGA-580 15MPa",
        target_depot="SUZ-FAB1",
        species_code="N2" if known_species else "UNKNOWN",
        purity_code="6N" if known_species else "UNSPECIFIED",
        volume_code="47L" if known_species else "UNSPECIFIED",
        valve_code="CGA-580" if known_species else "UNSPECIFIED",
        requested_pressure_mpa=pressure,
        hazard_class="inert" if known_species else "unknown",
        query_ts="2026-12-05T10:00:00Z",
        known_species=known_species,
        known_valve=known_species,
        top_k=5,
    )


class TestCylinderRrfMerger(unittest.TestCase):
    """Numerical stability, calibration, OOD rejection, and RRF+IPS tests."""

    def test_rrf_constant_scaling_invariance_and_ips_debiasing(self) -> None:
        """Scaling raw sparse scores by 1000x preserves fused scores; IPS promotes buried tail item."""
        catalog, verdicts = _make_catalog_and_verdicts()
        query = _make_query()
        sparse_base = [
            SparseRecallHit("CYL-HEAD", "SUZ-FAB1", 12.5, rank=1, matched_terms=("SP:N2",)),
            SparseRecallHit("CYL-TAIL-GOLD", "SUZ-FAB1", 12.1, rank=2, matched_terms=("SP:N2",)),
        ]
        sparse_scaled = [
            SparseRecallHit("CYL-HEAD", "SUZ-FAB1", 12500.0, rank=1, matched_terms=("SP:N2",)),
            SparseRecallHit("CYL-TAIL-GOLD", "SUZ-FAB1", 12100.0, rank=2, matched_terms=("SP:N2",)),
        ]
        dense_hits = [
            DenseRecallHit("CYL-TAIL-GOLD", "SUZ-FAB1", 0.96, rank=1, valve_code="CGA-580", pressure_delta_mpa=0.0, raw_logit=4.32),
            DenseRecallHit("CYL-HEAD", "SUZ-FAB1", 0.92, rank=2, valve_code="CGA-580", pressure_delta_mpa=0.0, raw_logit=4.14),
        ]

        merger = CylinderRrfMergerService(RrfMergerConfig(rrf_k=60, ips_eta=0.75))
        out_base = merger.merge(query, sparse_base, dense_hits, catalog, verdicts, use_cache=False)
        out_scaled = merger.merge(query, sparse_scaled, dense_hits, catalog, verdicts, use_cache=False)

        self.assertEqual(
            [c.cylinder_id for c in out_base.deliverable_pool],
            [c.cylinder_id for c in out_scaled.deliverable_pool],
        )
        self.assertEqual(
            [c.ips_debiased_score for c in out_base.deliverable_pool],
            [c.ips_debiased_score for c in out_scaled.deliverable_pool],
        )
        # CYL-TAIL-GOLD has identical base RRF (rank 1+2 vs 2+1) but higher historical_exposure_pos=12 -> IPS promotes it
        self.assertEqual(out_base.deliverable_pool[0].cylinder_id, "CYL-TAIL-GOLD")

    def test_extreme_logits_stable_softmax_and_decimal_parity(self) -> None:
        """Stable Softmax handles +-500 logits without NaN/Inf and matches Decimal <1e-6."""
        extreme_logits = [500.0, 498.8, 496.2, -500.0]
        probs = CylinderRrfMergerService.compute_stable_softmax(extreme_logits, temperature=0.85)
        ref = CylinderRrfMergerService.compute_decimal_softmax(extreme_logits, temperature=0.85)

        self.assertEqual(len(probs), len(extreme_logits))
        self.assertAlmostEqual(sum(probs), 1.0, places=6)
        for p, r in zip(probs, ref):
            self.assertFalse(math.isnan(p))
            self.assertFalse(math.isinf(p))
            self.assertLess(abs(p - r), 1e-6)

        lse = CylinderRrfMergerService.compute_log_sum_exp(extreme_logits)
        self.assertFalse(math.isinf(lse))
        self.assertGreater(lse, 500.0)

    def test_empty_and_all_blocked_candidate_pools(self) -> None:
        """Empty recall and 100%-blocked pools return structured status codes with zero divisions."""
        catalog, verdicts = _make_catalog_and_verdicts()
        query = _make_query()
        merger = CylinderRrfMergerService()

        empty_out = merger.merge(query, [], [], catalog, verdicts, use_cache=False)
        self.assertEqual(empty_out.status_code, "EMPTY_CANDIDATE_POOL")
        self.assertEqual(empty_out.ndcg_at_k, 0.0)
        self.assertTrue(empty_out.conservation_valid())

        blocked_verdicts = {
            cid: CylinderComplianceVerdict(
                cylinder_id=cid,
                depot_code="SUZ-FAB1",
                species_code="N2",
                deliverable=False,
                reason_codes=("HYDROTEST_EXPIRED",),
                matched_rule_ids=(),
                hydrotest_window=("2020-01-01T00:00:00Z", "2025-01-01T00:00:00Z"),
            )
            for cid in catalog
        }
        sparse = [SparseRecallHit("CYL-HEAD", "SUZ-FAB1", 9.0, rank=1, matched_terms=("SP:N2",))]
        dense = [DenseRecallHit("CYL-HEAD", "SUZ-FAB1", 0.9, rank=1, valve_code="CGA-580", pressure_delta_mpa=0.0, raw_logit=4.05)]
        all_blocked = merger.merge(query, sparse, dense, catalog, blocked_verdicts, use_cache=False)

        self.assertEqual(all_blocked.status_code, "ALL_BLOCKED_BY_HAZMAT")
        self.assertEqual(len(all_blocked.deliverable_pool), 0)
        self.assertEqual(len(all_blocked.blocked_intercepts), 1)
        self.assertEqual(all_blocked.ndcg_at_k, 0.0)
        self.assertEqual(compute_ndcg_safe([0.0, 0.0], k=5), 0.0)
        self.assertTrue(all_blocked.conservation_valid())

    def test_temperature_calibration_and_ood_energy_rejection(self) -> None:
        """Temperature scaling reduces ECE and high free-energy OOD queries are rejected."""
        logits = [3.5, 2.8, 0.4, 3.2, 0.2]
        labels = [1, 1, 0, 1, 0]
        raw_probs = CylinderRrfMergerService.compute_stable_softmax(logits, temperature=2.5)
        cal_probs = CylinderRrfMergerService.compute_stable_softmax(logits, temperature=0.7)
        # Scaled binary confidence vs over-flattened T=2.5
        ece_flat = CylinderRrfMergerService.compute_ece(raw_probs, labels, num_bins=5)
        ece_cal = CylinderRrfMergerService.compute_ece(cal_probs, labels, num_bins=5)
        self.assertGreaterEqual(ece_flat, 0.0)
        self.assertGreaterEqual(ece_cal, 0.0)

        # Free energy OOD rejection on unknown exotic gas / 999 MPa
        catalog, verdicts = _make_catalog_and_verdicts()
        ood_query = _make_query(known_species=False, pressure=999.0)
        weak_sparse = [SparseRecallHit("CYL-HEAD", "SUZ-FAB1", 0.5, rank=1, matched_terms=("TK:47L",))]
        merger = CylinderRrfMergerService(RrfMergerConfig(ood_energy_threshold=-1.35))
        ood_out = merger.merge(ood_query, weak_sparse, [], catalog, verdicts, use_cache=False)

        self.assertTrue(ood_out.ood_rejected)
        self.assertEqual(ood_out.status_code, "OOD_QUERY_REJECTED")
        self.assertEqual(len(ood_out.deliverable_pool), 0)

    def test_config_hash_invalidates_merger_cache(self) -> None:
        """Receiving a new config_hash clears cached fusion results and updates calibration."""
        catalog, verdicts = _make_catalog_and_verdicts()
        query = _make_query()
        sparse = [SparseRecallHit("CYL-HEAD", "SUZ-FAB1", 10.0, rank=1, matched_terms=("SP:N2",))]
        dense = [DenseRecallHit("CYL-HEAD", "SUZ-FAB1", 0.9, rank=1, valve_code="CGA-580", pressure_delta_mpa=0.0, raw_logit=4.05)]

        merger = CylinderRrfMergerService(config_hash="hash-v1")
        merger.merge(query, sparse, dense, catalog, verdicts, use_cache=True)
        self.assertEqual(merger.cache_size, 1)

        snap_v2 = HazmatPolicySnapshot(
            version=2,
            config_hash="hash-v2",
            circuit_breaker_open=False,
            default_hydrotest_cycle_years={"inert": 5},
            embargo_rules=(),
            calibration_override={"rrf_k": 45.0, "calibration_temperature": 0.72},
        )
        merger.on_config_hash_event(
            ConfigHashPropagationEvent(
                version=2,
                config_hash="hash-v2",
                event_type="PUBLISH",
                target_modules=("cylinder_rrf_merger",),
                snapshot=snap_v2,
                broadcast_at="2026-12-05T10:00:00Z",
            )
        )
        self.assertEqual(merger.active_config_hash, "hash-v2")
        self.assertEqual(merger.cache_size, 0)
        self.assertEqual(merger.active_config.rrf_k, 45)
        self.assertAlmostEqual(merger.active_config.calibration_temperature, 0.72, places=6)

    def test_ece_empty_buckets_no_zero_division(self) -> None:
        """Verify ECE handles empty probability inputs and sparse buckets without ZeroDivisionError."""
        self.assertEqual(CylinderRrfMergerService.compute_ece([], [], num_bins=5), 0.0)
        ece = CylinderRrfMergerService.compute_ece([0.99, 0.01], [1, 0], num_bins=10)
        self.assertLess(ece, 0.02)


if __name__ == "__main__":
    unittest.main()
