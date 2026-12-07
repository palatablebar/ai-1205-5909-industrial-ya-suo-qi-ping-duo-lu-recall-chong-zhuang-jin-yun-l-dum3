"""Independent unit tests for M1 gas_grade_decoder (including )."""

from __future__ import annotations

import random
import unittest

from gas_cylinder_recall.gas_grade_decoder.grade_alias_parser import (
    merge_alias_pairs,
    normalize_surface_token,
    tokenize_gas_text,
)
from gas_cylinder_recall.gas_grade_decoder.service import GasGradeDecoderService


class TestGasGradeDecoder(unittest.TestCase):
    """Contract and invariant tests for gas grade alias equivalence decoding."""

    def setUp(self) -> None:
        self.decoder = GasGradeDecoderService()

    def test_canonicalize_purity_and_valve_aliases(self) -> None:
        """Verify 5N/6N purity grades and CGA/DIN/QF valve fittings map to canonical codes."""
        self.assertEqual(self.decoder.canonicalize_token("99.999%"), "5N")
        self.assertEqual(self.decoder.canonicalize_token("99.9999%"), "6N")
        self.assertEqual(self.decoder.canonicalize_token("99.9995%"), "5N5")
        self.assertEqual(self.decoder.canonicalize_token("CGA580"), "CGA-580")
        self.assertEqual(self.decoder.canonicalize_token("QF2A"), "QF-2A")
        self.assertEqual(self.decoder.canonicalize_token("DIN477"), "DIN-477-6")

    def test_decode_chinese_and_english_queries_consistently(self) -> None:
        """Verify Chinese and English surface forms yield identical canonical attributes."""
        q_cn = self.decoder.decode_query(
            {
                "query_id": "Q-CN",
                "raw_query": "6N 高纯氮气 47升 CGA580 15MPa",
                "target_depot": "SUZ-FAB1",
            }
        )
        q_en = self.decoder.decode_query(
            {
                "query_id": "Q-EN",
                "raw_query": "UHP-N2 99.9999% 47L CGA-580 15MPa",
                "target_depot": "SUZ-FAB1",
            }
        )
        self.assertEqual(q_cn.species_code, "N2")
        self.assertEqual(q_en.species_code, "N2")
        self.assertEqual(q_cn.purity_code, "6N")
        self.assertEqual(q_en.purity_code, "6N")
        self.assertEqual(q_cn.volume_code, "47L")
        self.assertEqual(q_en.volume_code, "47L")
        self.assertEqual(q_cn.valve_code, "CGA-580")
        self.assertEqual(q_en.valve_code, "CGA-580")

    def test_alias_equivalence_shuffle_invariance(self) -> None:
        """Shuffling alias merge order produces identical equivalence classes and representatives."""
        base_pairs = [
            ("N2-ULTRA", "氮气5.0"),
            ("氮气5.0", "UHP-NITROGEN-5N"),
            ("UHP-NITROGEN-5N", "N2"),
            ("QF2A", "QF-2"),
            ("QF-2", "QF-2A"),
            ("5N", "99.999%"),
            ("99.999%", "5.0"),
        ]
        report_forward = merge_alias_pairs(base_pairs)

        rng = random.Random(20261205)
        for _ in range(5):
            shuffled = list(base_pairs)
            rng.shuffle(shuffled)
            flipped = [(b, a) if rng.random() > 0.5 else (a, b) for a, b in shuffled]
            report_perm = merge_alias_pairs(flipped)
            self.assertEqual(report_forward.alias_to_canonical, report_perm.alias_to_canonical)
            self.assertEqual(report_forward.clusters, report_perm.clusters)

        self.assertEqual(report_forward.alias_to_canonical["氮气5.0"], "N2")
        self.assertEqual(report_forward.alias_to_canonical["QF-2"], "QF-2A")

    def test_decode_calibration_gas_mixtures(self) -> None:
        """Verify compound mixtures such as 5% H2/Ar and 100ppm SiH4/N2 parse cleanly."""
        mix_h2 = self.decoder.decode_query({"query_id": "Q-MIX1", "raw_query": "5% H2/Ar 混合标准气 8L CGA-350 12.5MPa"})
        self.assertEqual(mix_h2.species_code, "H2_AR_MIX")
        self.assertEqual(mix_h2.purity_code, "MIX")
        self.assertEqual(mix_h2.volume_code, "8L")
        self.assertEqual(mix_h2.hazard_class, "flammable")

        mix_sih4 = self.decoder.decode_query({"query_id": "Q-MIX2", "raw_query": "100ppm SiH4/N2 标气 8L CGA-350 10MPa"})
        self.assertEqual(mix_sih4.species_code, "SIH4_MIX")
        self.assertEqual(mix_sih4.hazard_class, "toxic")

    def test_unknown_exotic_gas_flagged_unknown_species(self) -> None:
        """Verify unrecognized exotic gas marks known_species=False for downstream OOD handling."""
        decoded = self.decoder.decode_query(
            {
                "query_id": "Q-UNK",
                "raw_query": "XX-999 PLASMA-UNOBTANIUM 888L ISO-9999 999MPa",
                "requested_pressure_mpa": 999.0,
            }
        )
        self.assertEqual(decoded.species_code, "UNKNOWN")
        self.assertFalse(decoded.known_species)
        self.assertFalse(decoded.known_valve)

    def test_nfkc_normalization_and_tokenization(self) -> None:
        """Verify full-width NFKC characters and mixed alphanumeric Chinese tokens normalize."""
        self.assertEqual(normalize_surface_token("　ｃｇａ－５８０ "), "CGA-580")
        tokens = tokenize_gas_text("５Ｎ高纯氮气 40升 QF-2A")
        self.assertIn("5N", tokens)
        self.assertIn("40升", tokens)
        self.assertIn("QF-2A", tokens)


if __name__ == "__main__":
    unittest.main()
