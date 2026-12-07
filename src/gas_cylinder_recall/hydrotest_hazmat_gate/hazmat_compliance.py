"""Half-open interval hydrotest validator and wildcard-aware embargo adjudication."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from gas_cylinder_recall.gas_grade_decoder.contracts import DecodedCylinderRecord
from gas_cylinder_recall.hazmat_rule_vault.contracts import (
    WILDCARD_SCOPE,
    EmbargoRuleSpec,
    HazmatPolicySnapshot,
)
from gas_cylinder_recall.hazmat_rule_vault.embargo_scope import (
    detect_embargo_conflicts,
    domains_intersect,
    parse_iso_utc,
)
from gas_cylinder_recall.hydrotest_hazmat_gate.contracts import (
    CylinderComplianceVerdict,
    RuleOverlapConflict,
)

LOT_SCOPE_REASON = "LOT_EMBARGO_HOLD"
VALVE_SCOPE_REASON = "VALVE_EMBARGO_HOLD"


def parse_utc_timestamp(ts_str: str) -> datetime:
    """Parse ISO-8601 timestamp normalized to UTC."""
    return parse_iso_utc(ts_str)


def try_parse_utc_timestamp(ts_str: str) -> datetime | None:
    """Return parsed UTC datetime or None when the archive timestamp is malformed."""
    try:
        return parse_iso_utc(ts_str)
    except (ValueError, TypeError):
        return None


def in_half_open_interval(query_dt: datetime, start_ts: str, end_ts: str) -> tuple[bool, str]:
    """Validate membership in half-open interval [start, end)."""
    start_dt = parse_utc_timestamp(start_ts)
    end_dt = parse_utc_timestamp(end_ts)
    if end_dt <= start_dt:
        return False, "INVALID_INTERVAL"
    if query_dt < start_dt:
        return False, "BEFORE_START"
    if query_dt >= end_dt:
        return False, "AT_OR_AFTER_END"
    return True, "IN_WINDOW"


def detect_overlapping_embargo_windows(
    rules: tuple[EmbargoRuleSpec, ...],
) -> tuple[RuleOverlapConflict, ...]:
    """Detect scope-domain intersections (wildcard/exact, lot, valve) with overlap windows."""
    vault_conflicts = detect_embargo_conflicts(rules)
    return tuple(
        RuleOverlapConflict(
            depot_code=conflict.depot_code,
            species_code=conflict.species_code,
            rule_id_a=conflict.rule_id_a,
            rule_id_b=conflict.rule_id_b,
            overlap_start_ts=conflict.overlap_start_ts,
            overlap_end_ts=conflict.overlap_end_ts,
            winning_rule_id=conflict.winning_rule_id,
            scope_dimension=conflict.scope_dimension,
            scope_key=conflict.scope_key,
        )
        for conflict in vault_conflicts
    )


class CompiledCompliancePolicy:
    """Immutable compiled policy cache entry bound to a single config_hash."""

    def __init__(self, snapshot: HazmatPolicySnapshot) -> None:
        self.snapshot = snapshot
        self.config_hash = snapshot.config_hash
        self.rule_version = snapshot.version
        self.filling_buffer_days = max(int(snapshot.filling_buffer_days), 0)
        self.cycle_limits_years = dict(snapshot.default_hydrotest_cycle_years)
        self.overlaps = detect_overlapping_embargo_windows(snapshot.embargo_rules)
        self._depot_species_rules: dict[tuple[str, str], list[EmbargoRuleSpec]] = {}
        self._lot_rules: dict[str, list[EmbargoRuleSpec]] = {}
        self._valve_rules: dict[str, list[EmbargoRuleSpec]] = {}
        for rule in snapshot.embargo_rules:
            if rule.scope_type == "lot":
                self._lot_rules.setdefault(rule.scope_value, []).append(rule)
            elif rule.scope_type == "valve":
                self._valve_rules.setdefault(rule.scope_value, []).append(rule)
            else:
                self._depot_species_rules.setdefault(
                    (rule.depot_code, rule.species_code), []
                ).append(rule)
        for bucket in (self._depot_species_rules, self._lot_rules, self._valve_rules):
            for key in bucket:
                bucket[key].sort(key=lambda r: (-r.priority, r.rule_id))

    def _candidate_depot_species_rules(self, cylinder: DecodedCylinderRecord) -> list[EmbargoRuleSpec]:
        candidates: list[EmbargoRuleSpec] = []
        for depot_key in (cylinder.depot_code, WILDCARD_SCOPE):
            for species_key in (cylinder.species_code, WILDCARD_SCOPE):
                candidates.extend(self._depot_species_rules.get((depot_key, species_key), ()))
        return candidates

    def _candidate_scoped_rules(self, cylinder: DecodedCylinderRecord) -> list[EmbargoRuleSpec]:
        """Lot and valve embargoes intercept only cylinders inside their explicit scope."""
        scoped: list[EmbargoRuleSpec] = []
        for rule in self._lot_rules.get(cylinder.lot_code, ()):
            if (
                domains_intersect(rule.depot_code, cylinder.depot_code)
                and domains_intersect(rule.species_code, cylinder.species_code)
            ):
                scoped.append(rule)
        for rule in self._valve_rules.get(cylinder.valve_code, ()):
            if (
                domains_intersect(rule.depot_code, cylinder.depot_code)
                and domains_intersect(rule.species_code, cylinder.species_code)
            ):
                scoped.append(rule)
        return scoped

    def _evaluate_hydrotest(
        self,
        cylinder: DecodedCylinderRecord,
        q_dt: datetime,
        reasons: list[str],
    ) -> None:
        """Apply archive-date validity, cycle-limit cap, buffer, and half-open window checks."""
        last_dt = try_parse_utc_timestamp(cylinder.last_hydrotest_ts)
        due_dt = try_parse_utc_timestamp(cylinder.next_hydrotest_due_ts)
        if last_dt is None or due_dt is None:
            reasons.append("HYDROTEST_ARCHIVE_DATE_INVALID")
            return

        if due_dt <= last_dt:
            reasons.append("HYDROTEST_INVALID_INTERVAL")
            return

        # Strategy cycle cap: archive retest span must not exceed hazard-class policy limit.
        cycle_years = self.cycle_limits_years.get(cylinder.hazard_class)
        if cycle_years is not None:
            capped_due = self._add_years(last_dt, cycle_years)
            if due_dt > capped_due:
                reasons.append("HYDROTEST_CYCLE_LIMIT_EXCEEDED")

        if q_dt < last_dt:
            reasons.append("HYDROTEST_NOT_YET_EFFECTIVE")
            return
        if q_dt >= due_dt:
            reasons.append("HYDROTEST_EXPIRED")
            return

        # Filling buffer: cylinders inside the pre-due safety buffer cannot be selected.
        if self.filling_buffer_days > 0:
            buffer_deadline = due_dt - timedelta(days=self.filling_buffer_days)
            if q_dt >= buffer_deadline:
                reasons.append("FILLING_BUFFER_HOLD")

    @staticmethod
    def _add_years(base_dt: datetime, years: int) -> datetime:
        """Add calendar years with a Feb-29 fallback to Feb-28."""
        candidate_year = base_dt.year + years
        try:
            return base_dt.replace(year=candidate_year)
        except ValueError:
            return base_dt.replace(year=candidate_year, day=28)

    def evaluate_cylinder(
        self,
        cylinder: DecodedCylinderRecord,
        query_ts: str,
    ) -> CylinderComplianceVerdict:
        """Check hydrotest constraints and all in-scope active embargo windows."""
        q_dt = parse_utc_timestamp(query_ts)
        reasons: list[str] = []
        matched_rules: list[str] = []
        overlap_flags: list[str] = []

        self._evaluate_hydrotest(cylinder, q_dt, reasons)

        if self.snapshot.circuit_breaker_open and cylinder.hazard_class != "inert":
            reasons.append("CIRCUIT_BREAKER_HAZMAT_HOLD")

        candidate_rules = self._candidate_depot_species_rules(cylinder)
        candidate_rules.extend(self._candidate_scoped_rules(cylinder))

        active_rules: list[EmbargoRuleSpec] = []
        for rule in candidate_rules:
            try:
                in_win, _ = in_half_open_interval(q_dt, rule.effective_from_ts, rule.effective_to_ts)
            except ValueError:
                # Defensive: malformed windows are hard-rejected at publish time.
                continue
            if in_win:
                active_rules.append(rule)

        if active_rules:
            active_rules.sort(key=lambda r: (-r.priority, r.rule_id))
            for rule in active_rules:
                matched_rules.append(rule.rule_id)
                reason = rule.reason_code
                if rule.scope_type == "lot" and reason == "HAZMAT_EMBARGO":
                    reason = LOT_SCOPE_REASON
                elif rule.scope_type == "valve" and reason == "HAZMAT_EMBARGO":
                    reason = VALVE_SCOPE_REASON
                if reason not in reasons:
                    reasons.append(reason)
            if len(active_rules) > 1:
                overlap_flags.append("RULE_WINDOW_OVERLAP")

        for conflict in self.overlaps:
            if self._conflict_applies(conflict, cylinder) and "RULE_WINDOW_OVERLAP" not in overlap_flags:
                ov_in, _ = in_half_open_interval(q_dt, conflict.overlap_start_ts, conflict.overlap_end_ts)
                if ov_in:
                    overlap_flags.append("RULE_WINDOW_OVERLAP")

        if not reasons:
            reasons.append("COMPLIANT_DELIVERABLE")
            deliverable = True
        else:
            deliverable = False

        return CylinderComplianceVerdict(
            cylinder_id=cylinder.cylinder_id,
            depot_code=cylinder.depot_code,
            species_code=cylinder.species_code,
            deliverable=deliverable,
            reason_codes=tuple(reasons),
            matched_rule_ids=tuple(matched_rules),
            hydrotest_window=(cylinder.last_hydrotest_ts, cylinder.next_hydrotest_due_ts),
            overlap_flags=tuple(overlap_flags),
            config_hash=self.config_hash,
            rule_version=self.rule_version,
        )

    @staticmethod
    def _conflict_applies(conflict: RuleOverlapConflict, cylinder: DecodedCylinderRecord) -> bool:
        """Return True if a persisted conflict's scope can cover the given cylinder."""
        depot_ok = conflict.depot_code in ("", WILDCARD_SCOPE) or conflict.depot_code == cylinder.depot_code
        species_ok = (
            conflict.species_code in ("", WILDCARD_SCOPE) or conflict.species_code == cylinder.species_code
        )
        if not depot_ok or not species_ok:
            return False
        scope_key = conflict.scope_key or ""
        segments = dict(
            segment.split("=", 1) for segment in scope_key.split("|") if "=" in segment
        )
        lot_value = segments.get("lot", WILDCARD_SCOPE)
        valve_value = segments.get("valve", WILDCARD_SCOPE)
        lot_ok = lot_value in (WILDCARD_SCOPE, "") or lot_value == cylinder.lot_code
        valve_ok = valve_value in (WILDCARD_SCOPE, "") or valve_value == cylinder.valve_code
        return lot_ok and valve_ok
