"""Independent unit tests for M7 gas_supply_journal (including )."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from gas_cylinder_recall.cylinder_rrf_merger.contracts import (
    MergedCylinderCandidate,
    MergedRecallOutcome,
)
from gas_cylinder_recall.gas_supply_journal.contracts import JournalHashMismatchError
from gas_cylinder_recall.gas_supply_journal.service import GasSupplyJournalService
from gas_cylinder_recall.hazmat_rule_vault.contracts import (
    ConfigHashPropagationEvent,
    HazmatPolicySnapshot,
)


def _make_outcome(query_id: str, config_hash: str, rule_version: int) -> MergedRecallOutcome:
    deliv = MergedCylinderCandidate(
        cylinder_id="CYL-OK-1",
        depot_code="SUZ-FAB1",
        species_code="N2",
        purity_code="6N",
        volume_code="47L",
        valve_code="CGA-580",
        sparse_rank=1,
        dense_rank=1,
        rrf_base_score=0.032787,
        ips_debiased_score=0.035,
        calibrated_prob=0.82,
        match_logit=3.1,
        deliverable=True,
        reason_codes=("COMPLIANT_DELIVERABLE",),
    )
    blk = MergedCylinderCandidate(
        cylinder_id="CYL-EXP-2",
        depot_code="SUZ-FAB1",
        species_code="N2",
        purity_code="5N",
        volume_code="40L",
        valve_code="QF-2A",
        sparse_rank=2,
        dense_rank=2,
        rrf_base_score=0.032258,
        ips_debiased_score=0.032258,
        calibrated_prob=0.18,
        match_logit=1.6,
        deliverable=False,
        reason_codes=("HYDROTEST_EXPIRED",),
    )
    return MergedRecallOutcome(
        query_id=query_id,
        config_hash=config_hash,
        rule_version=rule_version,
        status_code="DELIVERABLE_POOL_READY",
        ood_rejected=False,
        free_energy=-3.2,
        total_candidates_evaluated=2,
        deliverable_pool=(deliv,),
        blocked_intercepts=(blk,),
        ndcg_at_k=1.0,
    )


class TestGasSupplyJournal(unittest.TestCase):
    """Contract, conservation, and atomic snapshot export tests for gas_supply_journal."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "journal.db"
        self.journal = GasSupplyJournalService(
            db_path=self.db_path,
            active_config_hash="hash-v1",
            active_rule_version=1,
        )

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_record_outcome_persists_to_wal_with_conservation(self) -> None:
        """Verify supply outcome is recorded with deliverable + blocked == total conservation."""
        outcome = _make_outcome("Q-J1", "hash-v1", 1)
        entry = self.journal.record_outcome(outcome)
        self.assertTrue(entry.conservation_ok)
        self.assertEqual(entry.deliverable_count, 1)
        self.assertEqual(entry.blocked_count, 1)

        recent = self.journal.get_recent_entries(limit=10)
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0]["query_id"], "Q-J1")

    def test_journal_rejects_stale_config_hash_and_syncs(self) -> None:
        """Journal rejects stale config_hash outcomes and clears cache upon broadcast."""
        self.journal.record_outcome(_make_outcome("Q-J1", "hash-v1", 1))
        self.assertEqual(self.journal.cache_size, 1)

        snap_v2 = HazmatPolicySnapshot(
            version=2,
            config_hash="hash-v2",
            circuit_breaker_open=False,
            default_hydrotest_cycle_years={"inert": 5},
            embargo_rules=(),
        )
        self.journal.on_config_hash_event(
            ConfigHashPropagationEvent(
                version=2,
                config_hash="hash-v2",
                event_type="PUBLISH",
                target_modules=("gas_supply_journal",),
                snapshot=snap_v2,
                broadcast_at="2026-12-05T10:00:00Z",
            )
        )
        self.assertEqual(self.journal.active_config_hash, "hash-v2")
        self.assertEqual(self.journal.cache_size, 0)

        with self.assertRaises(JournalHashMismatchError):
            self.journal.record_outcome(_make_outcome("Q-STALE", "hash-v1", 1), strict_hash_check=True)

        entry_v2 = self.journal.record_outcome(_make_outcome("Q-J2", "hash-v2", 2), strict_hash_check=True)
        self.assertEqual(entry_v2.rule_version, 2)

    def test_atomic_json_snapshot_export_and_sha256(self) -> None:
        """Verify atomic JSON export writes clean file with accurate summary totals and SHA-256."""
        self.journal.record_outcome(_make_outcome("Q-EXP-1", "hash-v1", 1))
        self.journal.record_outcome(_make_outcome("Q-EXP-2", "hash-v1", 1))
        out_path = Path(self._tmpdir.name) / "exports" / "supply_ledger.json"
        res = self.journal.export_snapshot(out_path, limit=10)

        self.assertTrue(out_path.exists())
        self.assertEqual(res.entry_count, 2)
        self.assertEqual(res.summary_stats["total_deliverable"], 2)
        self.assertEqual(res.summary_stats["total_blocked"], 2)
        self.assertEqual(len(res.export_sha256), 64)

        loaded = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual(loaded["active_config_hash"], "hash-v1")
        self.assertEqual(len(loaded["entries"]), 2)

    def test_recent_entries_ordering_newest_first(self) -> None:
        """Verify recent journal query returns newest entries first respecting limit."""
        for idx in range(4):
            self.journal.record_outcome(_make_outcome(f"Q-ORD-{idx}", "hash-v1", 1))
        recent = self.journal.get_recent_entries(limit=2)
        self.assertEqual(len(recent), 2)
        self.assertEqual(recent[0]["query_id"], "Q-ORD-3")

    def test_non_strict_mode_allows_historical_backfill(self) -> None:
        """Verify strict_hash_check=False permits backfilling outcomes from prior hash."""
        entry = self.journal.record_outcome(_make_outcome("Q-BACKFILL", "hash-old", 0), strict_hash_check=False)
        self.assertEqual(entry.config_hash, "hash-old")

    def test_empty_export_produces_valid_zero_summary(self) -> None:
        """Verify exporting an empty journal writes valid schema with zero counts."""
        out_path = Path(self._tmpdir.name) / "empty.json"
        res = self.journal.export_snapshot(out_path)
        self.assertEqual(res.entry_count, 0)
        loaded = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual(loaded["summary"]["total_deliverable"], 0)
        self.assertEqual(loaded["entries"], [])


if __name__ == "__main__":
    unittest.main()
