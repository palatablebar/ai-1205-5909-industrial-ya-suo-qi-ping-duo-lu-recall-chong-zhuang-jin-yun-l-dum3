"""Tests for draft pre-validation, wildcard/lot/valve conflicts, and rejection ledger."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from gas_cylinder_recall.hazmat_rule_vault.contracts import (
    EmbargoRuleSpec,
    PolicyDraftRejectedError,
)
from gas_cylinder_recall.hazmat_rule_vault.embargo_scope import (
    detect_embargo_conflicts,
    rules_share_applicability_domain,
)
from gas_cylinder_recall.hazmat_rule_vault.policy_validator import validate_policy_draft
from gas_cylinder_recall.hazmat_rule_vault.service import HazmatRuleVaultService


def _valid_rule(rule_id: str = "EMB-OK", **overrides: object) -> dict[str, object]:
    rule: dict[str, object] = {
        "rule_id": rule_id,
        "depot_code": "SUZ-FAB1",
        "species_code": "N2",
        "hazard_class": "inert",
        "effective_from_ts": "2026-12-01T00:00:00Z",
        "effective_to_ts": "2026-12-20T00:00:00Z",
        "reason_code": "FAB_SHUTDOWN",
        "priority": 100,
    }
    rule.update(overrides)
    return rule


def _base_policy(rules: list[dict[str, object]] | None = None) -> dict[str, object]:
    return {
        "circuit_breaker_open": False,
        "default_hydrotest_cycle_years": {"inert": 5, "flammable": 3},
        "embargo_rules": rules if rules is not None else [_valid_rule()],
        "calibration_override": {"rrf_k": 60.0},
        "filling_buffer_days": 7,
    }


class TestPolicyDraftValidation(unittest.TestCase):
    """Structural hard-failures reject drafts before any WAL transaction opens."""

    def test_reversed_window_is_hard_rejected(self) -> None:
        issues = validate_policy_draft(
            _base_policy([_valid_rule(rule_id="EMB-BAD", effective_from_ts="2026-12-20T00:00:00Z",
                                      effective_to_ts="2026-12-01T00:00:00Z")])
        )
        codes = {issue.issue_code for issue in issues}
        self.assertIn("EMBARGO_WINDOW_REVERSED", codes)

    def test_unparseable_timestamp_is_hard_rejected(self) -> None:
        issues = validate_policy_draft(
            _base_policy([_valid_rule(rule_id="EMB-TS", effective_to_ts="not-a-timestamp")])
        )
        self.assertIn("EMBARGO_TIMESTAMP_UNPARSEABLE", {i.issue_code for i in issues})

    def test_duplicate_rule_id_and_missing_scope_value_rejected(self) -> None:
        issues = validate_policy_draft(
            _base_policy(
                [
                    _valid_rule(rule_id="EMB-DUP", scope_type="lot", scope_value="LOT-1"),
                    _valid_rule(rule_id="EMB-DUP", scope_type="valve", depot_code="SHA-CHEM"),
                ]
            )
        )
        codes = {issue.issue_code for issue in issues}
        self.assertIn("DUPLICATE_RULE_ID", codes)
        self.assertIn("EMBARGO_SCOPE_VALUE_REQUIRED", codes)

    def test_wildcard_forbidden_on_lot_rule(self) -> None:
        issues = validate_policy_draft(
            _base_policy(
                [_valid_rule(rule_id="EMB-WC", scope_type="lot", scope_value="LOT-9", depot_code="*")]
            )
        )
        self.assertIn("EMBARGO_WILDCARD_SCOPE_CONFLICT", {i.issue_code for i in issues})

    def test_clean_draft_has_no_issues(self) -> None:
        self.assertEqual(validate_policy_draft(_base_policy()), ())


class TestEmbargoScopeConflicts(unittest.TestCase):
    """Wildcard vs exact, lot, and valve scope intersections must be detectable."""

    def _spec(self, rule_id: str, depot: str, species: str, scope: str = "depot_species",
              value: str = "", frm: str = "2026-12-01T00:00:00Z",
              to: str = "2026-12-20T00:00:00Z", priority: int = 100) -> EmbargoRuleSpec:
        return EmbargoRuleSpec(
            rule_id=rule_id,
            depot_code=depot,
            species_code=species,
            hazard_class="inert",
            effective_from_ts=frm,
            effective_to_ts=to,
            reason_code="HOLD",
            priority=priority,
            scope_type=scope,
            scope_value=value,
        )

    def test_wildcard_depot_intersects_exact_rule(self) -> None:
        wildcard = self._spec("EMB-WC", "*", "N2", frm="2026-12-01T00:00:00Z",
                              to="2026-12-15T00:00:00Z", priority=120)
        exact = self._spec("EMB-EX", "SUZ-FAB1", "N2", frm="2026-12-10T00:00:00Z",
                           to="2026-12-25T00:00:00Z", priority=80)
        self.assertTrue(rules_share_applicability_domain(wildcard, exact))
        conflicts = detect_embargo_conflicts((wildcard, exact))
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0].depot_code, "SUZ-FAB1")
        self.assertEqual(conflicts[0].winning_rule_id, "EMB-WC")

    def test_disjoint_depots_do_not_conflict(self) -> None:
        a = self._spec("EMB-A", "SUZ-FAB1", "N2")
        b = self._spec("EMB-B", "SHA-CHEM", "N2")
        self.assertFalse(rules_share_applicability_domain(a, b))
        self.assertEqual(detect_embargo_conflicts((a, b)), ())

    def test_lot_and_valve_scopes_conflict_inside_shared_domain(self) -> None:
        lot_rule = self._spec("EMB-LOT", "SUZ-FAB1", "N2", scope="lot", value="LOT-2610A")
        valve_rule = self._spec("EMB-VALVE", "SUZ-FAB1", "N2", scope="valve", value="CGA-580")
        conflicts = detect_embargo_conflicts((lot_rule, valve_rule))
        self.assertEqual(len(conflicts), 1)
        self.assertIn("lot|valve", conflicts[0].scope_dimension)
        self.assertIn("lot=LOT-2610A", conflicts[0].scope_key)
        self.assertIn("valve=CGA-580", conflicts[0].scope_key)

    def test_same_scope_type_requires_matching_value(self) -> None:
        lot_a = self._spec("EMB-LA", "SUZ-FAB1", "N2", scope="lot", value="LOT-A")
        lot_b = self._spec("EMB-LB", "SUZ-FAB1", "N2", scope="lot", value="LOT-B")
        self.assertFalse(rules_share_applicability_domain(lot_a, lot_b))
        self.assertEqual(detect_embargo_conflicts((lot_a, lot_b)), ())


class TestRuleVaultRejectionAndConflictLedger(unittest.TestCase):
    """Rejected drafts are auditable; conflicts persist atomically with the revision."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.vault = HazmatRuleVaultService(Path(self._tmpdir.name) / "vault_scope.db")
        self.vault.bootstrap_from_dict(_base_policy([]))

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_invalid_publish_leaves_active_version_and_records_rejection(self) -> None:
        before = self.vault.get_active_policy()
        bad_policy = _base_policy(
            [_valid_rule(rule_id="EMB-BAD", effective_to_ts="2026-01-01T00:00:00Z")]
        )
        with self.assertRaises(PolicyDraftRejectedError) as ctx:
            self.vault.publish_policy(
                expected_version=before.version,
                new_policy=bad_policy,
                change_note="broken draft",
                actor="officer-c",
            )
        self.assertIn("EMBARGO_WINDOW_REVERSED", {i.issue_code for i in ctx.exception.issues})
        # Active version untouched: effective embargoes are never delayed by a bad draft.
        self.assertEqual(self.vault.get_active_policy().version, before.version)
        rejections = self.vault.list_rejections()
        self.assertEqual(len(rejections), 1)
        self.assertEqual(rejections[0]["actor"], "officer-c")
        self.assertTrue(rejections[0]["draft_hash"])

    def test_valid_overlapping_publish_persists_conflicts_in_same_version(self) -> None:
        snap = self.vault.get_active_policy()
        overlapping_policy = _base_policy(
            [
                _valid_rule(rule_id="EMB-WC", depot_code="*", species_code="N2",
                            effective_from_ts="2026-12-01T00:00:00Z",
                            effective_to_ts="2026-12-15T00:00:00Z", priority=120),
                _valid_rule(rule_id="EMB-EX", depot_code="SUZ-FAB1", species_code="N2",
                            effective_from_ts="2026-12-10T00:00:00Z",
                            effective_to_ts="2026-12-25T00:00:00Z", priority=80),
            ]
        )
        result = self.vault.publish_policy(
            expected_version=snap.version,
            new_policy=overlapping_policy,
            change_note="wildcard overlap",
            actor="officer-a",
        )
        self.assertEqual(len(result.conflicts), 1)
        ledger = self.vault.list_active_conflicts()
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0].rule_id_a, "EMB-WC")
        self.assertEqual(ledger[0].winning_rule_id, "EMB-WC")

    def test_rollback_restores_conflict_ledger_of_target_version(self) -> None:
        snap = self.vault.get_active_policy()
        overlapping = _base_policy(
            [
                _valid_rule(rule_id="EMB-WC", depot_code="*", species_code="N2",
                            effective_to_ts="2026-12-15T00:00:00Z", priority=120),
                _valid_rule(rule_id="EMB-EX", depot_code="SUZ-FAB1", species_code="N2",
                            effective_from_ts="2026-12-10T00:00:00Z",
                            effective_to_ts="2026-12-25T00:00:00Z"),
            ]
        )
        self.vault.publish_policy(snap.version, overlapping, "v2 overlap")
        self.assertEqual(len(self.vault.list_active_conflicts()), 1)
        self.vault.rollback_policy(expected_version=2, target_version=1, actor="supervisor")
        # v1 had no rules, so its conflict ledger must also be empty after the atomic switch.
        self.assertEqual(self.vault.list_active_conflicts(), ())


if __name__ == "__main__":
    unittest.main()
