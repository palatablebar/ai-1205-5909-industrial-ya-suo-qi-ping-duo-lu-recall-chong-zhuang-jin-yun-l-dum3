"""Independent unit tests for M2 purity_sparse_recall."""

from __future__ import annotations

import unittest

from gas_cylinder_recall.gas_grade_decoder.contracts import DecodedCylinderRecord, DecodedGasQuery
from gas_cylinder_recall.purity_sparse_recall.contracts import SparseRecallConfig
from gas_cylinder_recall.purity_sparse_recall.service import PuritySparseRecallService


def _make_sample_records() -> list[DecodedCylinderRecord]:
    return [
        DecodedCylinderRecord(
            cylinder_id="CYL-01",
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
            canonical_tokens=("N2", "6N", "47L", "CGA-580", "INERT"),
        ),
        DecodedCylinderRecord(
            cylinder_id="CYL-02",
            lot_code="L2",
            depot_code="SUZ-FAB1",
            species_code="N2",
            purity_code="5N",
            volume_code="40L",
            valve_code="QF-2A",
            working_pressure_mpa=15.0,
            hazard_class="inert",
            last_hydrotest_ts="2024-01-01T00:00:00Z",
            next_hydrotest_due_ts="2029-01-01T00:00:00Z",
            historical_exposure_pos=3,
            historical_click_rate=0.35,
            canonical_tokens=("N2", "5N", "40L", "QF-2A", "INERT"),
        ),
        DecodedCylinderRecord(
            cylinder_id="CYL-03",
            lot_code="L3",
            depot_code="WUX-SPEC",
            species_code="AR",
            purity_code="6N",
            volume_code="47L",
            valve_code="CGA-580",
            working_pressure_mpa=20.0,
            hazard_class="inert",
            last_hydrotest_ts="2024-01-01T00:00:00Z",
            next_hydrotest_due_ts="2029-01-01T00:00:00Z",
            historical_exposure_pos=5,
            historical_click_rate=0.45,
            canonical_tokens=("AR", "6N", "47L", "CGA-580", "INERT"),
        ),
    ]


class TestPuritySparseRecall(unittest.TestCase):
    """Contract and BM25 ranking tests for purity & volume sparse inverted index."""

    def setUp(self) -> None:
        self.service = PuritySparseRecallService()
        self.records = _make_sample_records()
        self.stats = self.service.build_index(self.records)

    def test_build_index_stats(self) -> None:
        """Verify inverted index statistics reflect indexed documents and depots."""
        self.assertEqual(self.stats.document_count, 3)
        self.assertGreater(self.stats.vocabulary_size, 5)
        self.assertEqual(self.stats.depots_indexed, ("SUZ-FAB1", "WUX-SPEC"))

    def test_exact_purity_and_volume_ranks_first(self) -> None:
        """Verify 6N + 47L query ranks exact 6N 47L cylinder above 5N 40L cylinder."""
        q = DecodedGasQuery(
            query_id="Q1",
            raw_query="6N N2 47L CGA-580",
            target_depot="SUZ-FAB1",
            species_code="N2",
            purity_code="6N",
            volume_code="47L",
            valve_code="CGA-580",
            requested_pressure_mpa=15.0,
            hazard_class="inert",
            query_ts="2026-12-05T10:00:00Z",
            canonical_tokens=("N2", "6N", "47L", "CGA-580"),
        )
        hits = self.service.recall(q)
        self.assertEqual(len(hits), 2)
        self.assertEqual(hits[0].cylinder_id, "CYL-01")
        self.assertGreater(hits[0].bm25_score, hits[1].bm25_score)
        self.assertIn("PU:6N", hits[0].matched_terms)
        self.assertIn("VO:47L", hits[0].matched_terms)

    def test_depot_scoping_excludes_other_warehouses(self) -> None:
        """Verify target_depot strictly isolates warehouse inventory."""
        q = DecodedGasQuery(
            query_id="Q2",
            raw_query="6N AR 47L",
            target_depot="SUZ-FAB1",
            species_code="AR",
            purity_code="6N",
            volume_code="47L",
            valve_code="CGA-580",
            requested_pressure_mpa=20.0,
            hazard_class="inert",
            query_ts="2026-12-05T10:00:00Z",
            canonical_tokens=("AR", "6N", "47L"),
        )
        hits = self.service.recall(q)
        for hit in hits:
            self.assertEqual(hit.depot_code, "SUZ-FAB1")

    def test_unknown_depot_returns_empty_hits(self) -> None:
        """Verify querying non-existent warehouse yields empty sparse list without error."""
        q = DecodedGasQuery(
            query_id="Q3",
            raw_query="6N N2 47L",
            target_depot="NO-SUCH-DEPOT",
            species_code="N2",
            purity_code="6N",
            volume_code="47L",
            valve_code="CGA-580",
            requested_pressure_mpa=15.0,
            hazard_class="inert",
            query_ts="2026-12-05T10:00:00Z",
            canonical_tokens=("N2", "6N", "47L"),
        )
        self.assertEqual(self.service.recall(q), [])

    def test_scale_hit_scores_preserves_ranks(self) -> None:
        """Verify positive scalar multiplication preserves hit rank ordering."""
        q = DecodedGasQuery(
            query_id="Q4",
            raw_query="N2 6N",
            target_depot="ALL",
            species_code="N2",
            purity_code="6N",
            volume_code="UNSPECIFIED",
            valve_code="UNSPECIFIED",
            requested_pressure_mpa=15.0,
            hazard_class="inert",
            query_ts="2026-12-05T10:00:00Z",
            canonical_tokens=("N2", "6N"),
        )
        hits = self.service.recall(q)
        scaled = self.service.scale_hit_scores(hits, 500.0)
        self.assertEqual([h.cylinder_id for h in hits], [h.cylinder_id for h in scaled])
        self.assertAlmostEqual(scaled[0].bm25_score, hits[0].bm25_score * 500.0, places=3)

    def test_config_validation_rejects_invalid_bm25_params(self) -> None:
        """Verify invalid BM25 parameters raise ValueError."""
        with self.assertRaises(ValueError):
            SparseRecallConfig(bm25_k1=0.0).validate()
        with self.assertRaises(ValueError):
            SparseRecallConfig(bm25_b=1.5).validate()
        with self.assertRaises(ValueError):
            self.service.scale_hit_scores([], -2.0)


if __name__ == "__main__":
    unittest.main()
