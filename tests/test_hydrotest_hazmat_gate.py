"""Independent unit tests for M4 hydrotest_hazmat_gate."""

from __future__ import annotations

import unittest

from gas_cylinder_recall.gas_grade_decoder.contracts import DecodedCylinderRecord
from gas_cylinder_recall.hazmat_rule_vault.contracts import (
    ConfigHashPropagationEvent,
    EmbargoRuleSpec,
    HazmatPolicySnapshot,
)
from gas_cylinder_recall.hydrotest_hazmat_gate.contracts import ConfigHashMismatchError
from gas_cylinder_recall.hydrotest_hazmat_gate.service import HydrotestHazmatGateService


def _make_snapshot(
    version: int,
    config_hash: str,
    rules: tuple[EmbargoRuleSpec, ...],
    circuit_breaker_open: bool = False,
    filling_buffer_days: int = 0,
) -> HazmatPolicySnapshot:
    return HazmatPolicySnapshot(
        version=version,
        config_hash=config_hash,
        circuit_breaker_open=circuit_breaker_open,
        default_hydrotest_cycle_years={"inert": 5, "flammable": 3},
        embargo_rules=rules,
        calibration_override={"rrf_k": 60.0},
        filling_buffer_days=filling_buffer_days,
    )


def _make_cylinder(
    cid: str = "CYL-T1",
    depot: str = "WUX-SPEC",
    species: str = "AR",
    hazard: str = "inert",
    last_ts: str = "2025-12-01T00:00:00Z",
    due_ts: str = "2026-12-01T00:00:00Z",
    lot_code: str = "LOT-1",
    valve_code: str = "CGA-580",
) -> DecodedCylinderRecord:
    return DecodedCylinderRecord(
        cylinder_id=cid,
        lot_code=lot_code,
        depot_code=depot,
        species_code=species,
        purity_code="5N",
        volume_code="40L",
        valve_code=valve_code,
        working_pressure_mpa=15.0,
        hazard_class=hazard,
        last_hydrotest_ts=last_ts,
        next_hydrotest_due_ts=due_ts,
        historical_exposure_pos=1,
        historical_click_rate=0.4,
    )


class TestHydrotestHazmatGate(unittest.TestCase):
    """Contract and boundary tests for semi-open hydrotest intervals and embargo rules."""

    def test_half_open_hydrotest_interval_exact_boundary(self) -> None:
        """Hydrotest window [last, due) is valid at start and expired at exact due_ts."""
        snap = _make_snapshot(1, "hash-v1", ())
        gate = HydrotestHazmatGateService(snap)
        cyl = _make_cylinder(last_ts="2021-12-01T00:00:00Z", due_ts="2026-12-01T00:00:00Z")

        # 1 second before due -> deliverable
        v_before = gate.evaluate_cylinder(cyl, query_ts="2026-11-30T23:59:59Z")
        self.assertTrue(v_before.deliverable)
        self.assertIn("COMPLIANT_DELIVERABLE", v_before.reason_codes)

        # Exactly at start -> deliverable
        v_start = gate.evaluate_cylinder(cyl, query_ts="2021-12-01T00:00:00Z")
        self.assertTrue(v_start.deliverable)

        # Exactly at due -> expired because [start, end) excludes end!
        v_exact_due = gate.evaluate_cylinder(cyl, query_ts="2026-12-01T00:00:00Z")
        self.assertFalse(v_exact_due.deliverable)
        self.assertIn("HYDROTEST_EXPIRED", v_exact_due.reason_codes)

    def test_overlapping_embargo_windows_detected_and_deterministic(self) -> None:
        """Overlapping embargo intervals produce RULE_WINDOW_OVERLAP regardless of rule order."""
        rule_a = EmbargoRuleSpec(
            rule_id="EMB-A",
            depot_code="SUZ-FAB1",
            species_code="N2",
            hazard_class="inert",
            effective_from_ts="2026-12-01T00:00:00Z",
            effective_to_ts="2026-12-15T00:00:00Z",
            reason_code="SHUTDOWN_HOLD",
            priority=80,
        )
        rule_b = EmbargoRuleSpec(
            rule_id="EMB-B",
            depot_code="SUZ-FAB1",
            species_code="N2",
            hazard_class="inert",
            effective_from_ts="2026-12-10T00:00:00Z",
            effective_to_ts="2026-12-25T00:00:00Z",
            reason_code="VALVE_RECALL_HOLD",
            priority=110,
        )
        gate_ab = HydrotestHazmatGateService(_make_snapshot(1, "h-ab", (rule_a, rule_b)))
        gate_ba = HydrotestHazmatGateService(_make_snapshot(1, "h-ba", (rule_b, rule_a)))
        cyl = _make_cylinder(depot="SUZ-FAB1", species="N2", due_ts="2030-01-01T00:00:00Z")

        batch_ab = gate_ab.evaluate_batch([cyl], query_ts="2026-12-12T00:00:00Z")
        batch_ba = gate_ba.evaluate_batch([cyl], query_ts="2026-12-12T00:00:00Z")

        self.assertEqual(len(batch_ab.overlap_conflicts), 1)
        self.assertEqual(batch_ab.overlap_conflicts[0].winning_rule_id, "EMB-B")
        self.assertIn("RULE_WINDOW_OVERLAP", batch_ab.verdicts[cyl.cylinder_id].overlap_flags)
        self.assertEqual(
            batch_ab.verdicts[cyl.cylinder_id].matched_rule_ids,
            batch_ba.verdicts[cyl.cylinder_id].matched_rule_ids,
        )
        self.assertEqual(
            batch_ab.verdicts[cyl.cylinder_id].reason_codes,
            batch_ba.verdicts[cyl.cylinder_id].reason_codes,
        )

    def test_embargo_half_open_end_boundary_releases_cylinder(self) -> None:
        """Verify embargo window [from, to) releases cylinder exactly at effective_to_ts."""
        rule = EmbargoRuleSpec(
            rule_id="EMB-H2",
            depot_code="SHA-CHEM",
            species_code="H2",
            hazard_class="flammable",
            effective_from_ts="2026-10-01T00:00:00Z",
            effective_to_ts="2026-12-05T12:00:00Z",
            reason_code="FLAMMABLE_EMBARGO",
            priority=100,
        )
        gate = HydrotestHazmatGateService(_make_snapshot(1, "h1", (rule,)))
        cyl = _make_cylinder(
            depot="SHA-CHEM",
            species="H2",
            hazard="flammable",
            last_ts="2026-06-01T00:00:00Z",
            due_ts="2029-01-01T00:00:00Z",
        )

        blocked = gate.evaluate_cylinder(cyl, query_ts="2026-12-05T11:59:59Z")
        released = gate.evaluate_cylinder(cyl, query_ts="2026-12-05T12:00:00Z")
        self.assertFalse(blocked.deliverable)
        self.assertTrue(released.deliverable)

    def test_config_hash_invalidation_and_mismatch_rejection(self) -> None:
        """Syncing a new config_hash clears stale policy cache and rejects stale hash calls."""
        snap_v1 = _make_snapshot(1, "hash-v1", ())
        snap_v2 = _make_snapshot(
            2,
            "hash-v2",
            (
                EmbargoRuleSpec(
                    rule_id="EMB-NEW",
                    depot_code="SUZ-FAB1",
                    species_code="N2",
                    hazard_class="inert",
                    effective_from_ts="2026-01-01T00:00:00Z",
                    effective_to_ts="2027-01-01T00:00:00Z",
                    reason_code="NEW_EMBARGO_V2",
                ),
            ),
        )
        gate = HydrotestHazmatGateService(snap_v1)
        cyl = _make_cylinder(depot="SUZ-FAB1", species="N2", due_ts="2030-01-01T00:00:00Z")
        self.assertTrue(gate.evaluate_cylinder(cyl, "2026-12-05T00:00:00Z", expected_config_hash="hash-v1").deliverable)

        gate.on_config_hash_event(
            ConfigHashPropagationEvent(
                version=2,
                config_hash="hash-v2",
                event_type="PUBLISH",
                target_modules=("hydrotest_hazmat_gate",),
                snapshot=snap_v2,
                broadcast_at="2026-12-05T10:00:00Z",
            )
        )
        self.assertEqual(gate.active_config_hash, "hash-v2")
        self.assertEqual(gate.cache_size, 1)

        with self.assertRaises(ConfigHashMismatchError):
            gate.evaluate_cylinder(cyl, "2026-12-05T00:00:00Z", expected_config_hash="hash-v1")

        v2_verdict = gate.evaluate_cylinder(cyl, "2026-12-05T00:00:00Z", expected_config_hash="hash-v2")
        self.assertFalse(v2_verdict.deliverable)
        self.assertIn("NEW_EMBARGO_V2", v2_verdict.reason_codes)

    def test_circuit_breaker_blocks_non_inert_hazmat(self) -> None:
        """Verify open circuit breaker holds flammable/toxic cylinders while allowing inert."""
        snap = _make_snapshot(3, "hash-cb", (), circuit_breaker_open=True)
        gate = HydrotestHazmatGateService(snap)
        inert_cyl = _make_cylinder(cid="C-N2", species="N2", hazard="inert", due_ts="2030-01-01T00:00:00Z")
        flam_cyl = _make_cylinder(cid="C-H2", species="H2", hazard="flammable", due_ts="2030-01-01T00:00:00Z")
        batch = gate.evaluate_batch([inert_cyl, flam_cyl], query_ts="2026-12-05T00:00:00Z")
        self.assertTrue(batch.conservation_valid())
        self.assertEqual(batch.deliverable_count, 1)
        self.assertEqual(batch.blocked_count, 1)
        self.assertIn("CIRCUIT_BREAKER_HAZMAT_HOLD", batch.verdicts["C-H2"].reason_codes)

    def test_invalid_reversed_hydrotest_interval_blocked(self) -> None:
        """Verify inverted hydrotest window [2028, 2024) is flagged HYDROTEST_INVALID_INTERVAL."""
        gate = HydrotestHazmatGateService(_make_snapshot(1, "h1", ()))
        bad_cyl = _make_cylinder(last_ts="2028-01-01T00:00:00Z", due_ts="2024-01-01T00:00:00Z")
        verdict = gate.evaluate_cylinder(bad_cyl, query_ts="2026-12-05T00:00:00Z")
        self.assertFalse(verdict.deliverable)
        self.assertIn("HYDROTEST_INVALID_INTERVAL", verdict.reason_codes)


if __name__ == "__main__":
    unittest.main()
