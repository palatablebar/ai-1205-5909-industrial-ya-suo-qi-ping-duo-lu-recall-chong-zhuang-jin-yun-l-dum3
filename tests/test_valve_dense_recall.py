"""Independent unit tests for M3 valve_dense_recall."""

from __future__ import annotations

import math
import unittest

from gas_cylinder_recall.gas_grade_decoder.contracts import DecodedCylinderRecord, DecodedGasQuery
from gas_cylinder_recall.valve_dense_recall.contracts import DenseRecallConfig
from gas_cylinder_recall.valve_dense_recall.service import ValveDenseRecallService


def _make_valve_records() -> list[DecodedCylinderRecord]:
    return [
        DecodedCylinderRecord(
            cylinder_id="CYL-V1",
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
            historical_click_rate=0.4,
        ),
        DecodedCylinderRecord(
            cylinder_id="CYL-V2",
            lot_code="L2",
            depot_code="SUZ-FAB1",
            species_code="N2",
            purity_code="6N",
            volume_code="47L",
            valve_code="QF-2A",
            working_pressure_mpa=15.0,
            hazard_class="inert",
            last_hydrotest_ts="2024-01-01T00:00:00Z",
            next_hydrotest_due_ts="2029-01-01T00:00:00Z",
            historical_exposure_pos=2,
            historical_click_rate=0.35,
        ),
        DecodedCylinderRecord(
            cylinder_id="CYL-V3",
            lot_code="L3",
            depot_code="SUZ-FAB1",
            species_code="N2",
            purity_code="6N",
            volume_code="47L",
            valve_code="CGA-580",
            working_pressure_mpa=20.0,
            hazard_class="inert",
            last_hydrotest_ts="2024-01-01T00:00:00Z",
            next_hydrotest_due_ts="2029-01-01T00:00:00Z",
            historical_exposure_pos=3,
            historical_click_rate=0.38,
        ),
    ]


class TestValveDenseRecall(unittest.TestCase):
    """Contract and cosine geometry tests for valve interface & pressure dense recall."""

    def setUp(self) -> None:
        self.service = ValveDenseRecallService()
        self.stats = self.service.build_index(_make_valve_records())

    def test_unit_norm_embeddings_and_stats(self) -> None:
        """Verify indexed vectors have exact L2 unit norm and dimension 24."""
        self.assertEqual(self.stats.vector_count, 3)
        self.assertEqual(self.stats.embedding_dim, 24)
        self.assertTrue(self.stats.norm_check_passed)

        q = DecodedGasQuery(
            query_id="QV0",
            raw_query="N2 6N 47L CGA-580 15MPa",
            target_depot="SUZ-FAB1",
            species_code="N2",
            purity_code="6N",
            volume_code="47L",
            valve_code="CGA-580",
            requested_pressure_mpa=15.0,
            hazard_class="inert",
            query_ts="2026-12-05T10:00:00Z",
        )
        vec = self.service.encode_query_vector(q)
        self.assertEqual(len(vec), 24)
        self.assertAlmostEqual(math.sqrt(sum(x * x for x in vec)), 1.0, places=6)

    def test_exact_valve_and_pressure_ranks_highest(self) -> None:
        """Verify CGA-580 @ 15MPa ranks CYL-V1 first with zero pressure delta."""
        q = DecodedGasQuery(
            query_id="QV1",
            raw_query="N2 6N 47L CGA-580 15MPa",
            target_depot="SUZ-FAB1",
            species_code="N2",
            purity_code="6N",
            volume_code="47L",
            valve_code="CGA-580",
            requested_pressure_mpa=15.0,
            hazard_class="inert",
            query_ts="2026-12-05T10:00:00Z",
        )
        hits = self.service.recall(q)
        self.assertEqual(hits[0].cylinder_id, "CYL-V1")
        self.assertEqual(hits[0].pressure_delta_mpa, 0.0)
        self.assertGreater(hits[0].cosine_similarity, hits[1].cosine_similarity)

    def test_qf2a_valve_prefers_qf2a_over_cga580(self) -> None:
        """Verify changing valve interface to QF-2A flips top dense hit to CYL-V2."""
        q = DecodedGasQuery(
            query_id="QV2",
            raw_query="N2 6N 47L QF-2A 15MPa",
            target_depot="SUZ-FAB1",
            species_code="N2",
            purity_code="6N",
            volume_code="47L",
            valve_code="QF-2A",
            requested_pressure_mpa=15.0,
            hazard_class="inert",
            query_ts="2026-12-05T10:00:00Z",
        )
        hits = self.service.recall(q)
        self.assertEqual(hits[0].cylinder_id, "CYL-V2")
        self.assertEqual(hits[0].valve_code, "QF-2A")

    def test_extreme_ood_pressure_yields_low_or_empty_cosine(self) -> None:
        """Verify extreme non-physical 999 MPa unknown species query falls below cosine threshold."""
        q = DecodedGasQuery(
            query_id="QV3",
            raw_query="XX-999 999MPa",
            target_depot="SUZ-FAB1",
            species_code="UNKNOWN",
            purity_code="UNSPECIFIED",
            volume_code="UNSPECIFIED",
            valve_code="UNSPECIFIED",
            requested_pressure_mpa=999.0,
            hazard_class="unknown",
            query_ts="2026-12-05T10:00:00Z",
            known_species=False,
            known_valve=False,
        )
        hits = self.service.recall(q)
        self.assertEqual(hits, [])

    def test_empty_vector_store_returns_empty_hits(self) -> None:
        """Verify recall on unbuilt dense vector store returns empty list safely."""
        empty_svc = ValveDenseRecallService()
        q = DecodedGasQuery(
            query_id="QV4",
            raw_query="N2 6N",
            target_depot="SUZ-FAB1",
            species_code="N2",
            purity_code="6N",
            volume_code="47L",
            valve_code="CGA-580",
            requested_pressure_mpa=15.0,
            hazard_class="inert",
            query_ts="2026-12-05T10:00:00Z",
        )
        self.assertEqual(empty_svc.recall(q), [])

    def test_config_validation_and_logit_scaling(self) -> None:
        """Verify DenseRecallConfig validation and positive logit scaling helper."""
        with self.assertRaises(ValueError):
            DenseRecallConfig(embedding_dim=8).validate()
        with self.assertRaises(ValueError):
            DenseRecallConfig(pressure_scale_mpa=-10.0).validate()
        q = DecodedGasQuery(
            query_id="QV5",
            raw_query="N2 6N",
            target_depot="SUZ-FAB1",
            species_code="N2",
            purity_code="6N",
            volume_code="47L",
            valve_code="CGA-580",
            requested_pressure_mpa=15.0,
            hazard_class="inert",
            query_ts="2026-12-05T10:00:00Z",
        )
        hits = self.service.recall(q)
        scaled = self.service.scale_hit_logits(hits, 10.0)
        self.assertEqual([h.cylinder_id for h in hits], [h.cylinder_id for h in scaled])
        self.assertAlmostEqual(scaled[0].raw_logit, hits[0].raw_logit * 10.0, places=3)


if __name__ == "__main__":
    unittest.main()
