"""Gate tests for lot/valve embargoes, buffer, cycle cap, archive dates, wildcard conflicts."""

from __future__ import annotations

import unittest

from gas_cylinder_recall.gas_grade_decoder.contracts import DecodedCylinderRecord
from gas_cylinder_recall.hazmat_rule_vault.contracts import EmbargoRuleSpec, HazmatPolicySnapshot
from gas_cylinder_recall.hydrotest_hazmat_gate.service import HydrotestHazmatGateService


def _snapshot(
    rules: tuple[EmbargoRuleSpec, ...],
    version: int = 1,
    config_hash: str = "h-test",
    buffer_days: int = 0,
    cycle_years: dict[str, int] | None = None,
) -> HazmatPolicySnapshot:
    return HazmatPolicySnapshot(
        version=version,
        config_hash=config_hash,
        circuit_breaker_open=False,
        default_hydrotest_cycle_years=cycle_years or {"inert": 5, "flammable": 3, "toxic": 2},
        embargo_rules=rules,
        calibration_override={"rrf_k": 60.0},
        filling_buffer_days=buffer_days,
    )


def _cylinder(
    cid: str = "CYL-G1",
    depot: str = "SUZ-FAB1",
    species: str = "N2",
    hazard: str = "inert",
    last_ts: str = "2025-12-01T00:00:00Z",
    due_ts: str = "2027-12-01T00:00:00Z",
    lot: str = "LOT-2610A",
    valve: str = "CGA-580",
) -> DecodedCylinderRecord:
    return DecodedCylinderRecord(
        cylinder_id=cid,
        lot_code=lot,
        depot_code=depot,
        species_code=species,
        purity_code="5N",
        volume_code="40L",
        valve_code=valve,
        working_pressure_mpa=15.0,
        hazard_class=hazard,
        last_hydrotest_ts=last_ts,
        next_hydrotest_due_ts=due_ts,
        historical_exposure_pos=1,
        historical_click_rate=0.4,
    )


class TestScopedEmbargoInterception(unittest.TestCase):
    """Lot and valve embargoes intercept only cylinders inside their explicit scope."""

    def test_lot_embargo_blocks_matching_lot_only(self) -> None:
        rule = EmbargoRuleSpec(
            rule_id="EMB-LOT-1",
            depot_code="SUZ-FAB1",
            species_code="N2",
            hazard_class="inert",
            effective_from_ts="2026-12-01T00:00:00Z",
            effective_to_ts="2026-12-31T00:00:00Z",
            reason_code="LOT_EMBARGO_HOLD",
            priority=100,
            scope_type="lot",
            scope_value="LOT-2610A",
        )
        gate = HydrotestHazmatGateService(_snapshot((rule,)))
        blocked = gate.evaluate_cylinder(_cylinder(cid="C-MATCH", lot="LOT-2610A"), "2026-12-05T00:00:00Z")
        clear = gate.evaluate_cylinder(_cylinder(cid="C-OTHER", lot="LOT-9999Z"), "2026-12-05T00:00:00Z")
        self.assertFalse(blocked.deliverable)
        self.assertIn("LOT_EMBARGO_HOLD", blocked.reason_codes)
        self.assertEqual(blocked.matched_rule_ids, ("EMB-LOT-1",))
        self.assertTrue(clear.deliverable)

    def test_valve_embargo_blocks_matching_valve_with_default_reason(self) -> None:
        rule = EmbargoRuleSpec(
            rule_id="EMB-VALVE-1",
            depot_code="SUZ-FAB1",
            species_code="N2",
            hazard_class="inert",
            effective_from_ts="2026-12-01T00:00:00Z",
            effective_to_ts="2026-12-31T00:00:00Z",
            reason_code="HAZMAT_EMBARGO",
            scope_type="valve",
            scope_value="CGA-580",
        )
        gate = HydrotestHazmatGateService(_snapshot((rule,)))
        blocked = gate.evaluate_cylinder(_cylinder(valve="CGA-580"), "2026-12-05T00:00:00Z")
        clear = gate.evaluate_cylinder(_cylinder(cid="C-QF", valve="QF-2A"), "2026-12-05T00:00:00Z")
        self.assertFalse(blocked.deliverable)
        self.assertIn("VALVE_EMBARGO_HOLD", blocked.reason_codes)
        self.assertTrue(clear.deliverable)

    def test_wildcard_depot_rule_flags_overlap_with_exact_rule(self) -> None:
        wildcard = EmbargoRuleSpec(
            rule_id="EMB-WC",
            depot_code="*",
            species_code="N2",
            hazard_class="inert",
            effective_from_ts="2026-12-01T00:00:00Z",
            effective_to_ts="2026-12-15T00:00:00Z",
            reason_code="REGIONAL_HOLD",
            priority=120,
        )
        exact = EmbargoRuleSpec(
            rule_id="EMB-EX",
            depot_code="SUZ-FAB1",
            species_code="N2",
            hazard_class="inert",
            effective_from_ts="2026-12-10T00:00:00Z",
            effective_to_ts="2026-12-25T00:00:00Z",
            reason_code="LOCAL_HOLD",
            priority=80,
        )
        gate = HydrotestHazmatGateService(_snapshot((wildcard, exact)))
        verdict = gate.evaluate_cylinder(_cylinder(), "2026-12-12T00:00:00Z")
        self.assertFalse(verdict.deliverable)
        self.assertIn("RULE_WINDOW_OVERLAP", verdict.overlap_flags)
        self.assertEqual(verdict.matched_rule_ids, ("EMB-WC", "EMB-EX"))
        self.assertEqual(len(gate.evaluate_batch([_cylinder()], "2026-12-12T00:00:00Z").overlap_conflicts), 1)


class TestHydrotestConstraints(unittest.TestCase):
    """Archive date validity, strategy cycle cap, and filling buffer gate selection."""

    def test_invalid_archive_date_hard_blocks_selection(self) -> None:
        gate = HydrotestHazmatGateService(_snapshot(()))
        bad = _cylinder(last_ts="not-a-real-date", due_ts="2027-12-01T00:00:00Z")
        verdict = gate.evaluate_cylinder(bad, "2026-12-05T00:00:00Z")
        self.assertFalse(verdict.deliverable)
        self.assertIn("HYDROTEST_ARCHIVE_DATE_INVALID", verdict.reason_codes)

    def test_cycle_limit_exceeded_blocks_overlong_archive_span(self) -> None:
        gate = HydrotestHazmatGateService(_snapshot((), cycle_years={"inert": 5}))
        # 2021 -> 2029 is an 8-year archive span, exceeding the 5-year inert policy cap.
        overspan = _cylinder(last_ts="2021-12-01T00:00:00Z", due_ts="2029-12-01T00:00:00Z")
        verdict = gate.evaluate_cylinder(overspan, "2026-12-05T00:00:00Z")
        self.assertFalse(verdict.deliverable)
        self.assertIn("HYDROTEST_CYCLE_LIMIT_EXCEEDED", verdict.reason_codes)

    def test_filling_buffer_hold_inside_pre_due_window(self) -> None:
        gate = HydrotestHazmatGateService(_snapshot((), buffer_days=7))
        cyl = _cylinder(last_ts="2025-12-01T00:00:00Z", due_ts="2026-12-10T00:00:00Z")
        # 2026-12-05 is within 7 days of the due date -> buffer hold.
        buffered = gate.evaluate_cylinder(cyl, "2026-12-05T00:00:00Z")
        # 2026-11-25 is outside the buffer and still inside [last, due) -> deliverable.
        clear = gate.evaluate_cylinder(cyl, "2026-11-25T00:00:00Z")
        self.assertFalse(buffered.deliverable)
        self.assertIn("FILLING_BUFFER_HOLD", buffered.reason_codes)
        self.assertTrue(clear.deliverable)

    def test_buffer_boundary_is_half_open(self) -> None:
        gate = HydrotestHazmatGateService(_snapshot((), buffer_days=7))
        cyl = _cylinder(last_ts="2025-12-01T00:00:00Z", due_ts="2026-12-10T00:00:00Z")
        # Buffer deadline = due - 7 days = 2026-12-03T00:00:00Z. Exactly at deadline -> hold.
        at_deadline = gate.evaluate_cylinder(cyl, "2026-12-03T00:00:00Z")
        # One second before deadline -> still deliverable.
        before_deadline = gate.evaluate_cylinder(cyl, "2026-12-02T23:59:59Z")
        self.assertIn("FILLING_BUFFER_HOLD", at_deadline.reason_codes)
        self.assertTrue(before_deadline.deliverable)


if __name__ == "__main__":
    unittest.main()
