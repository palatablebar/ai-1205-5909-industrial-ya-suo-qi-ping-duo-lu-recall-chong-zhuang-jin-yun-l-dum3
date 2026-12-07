"""Half-open interval hydrotest validator and overlapping embargo detector."""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone

from gas_cylinder_recall.gas_grade_decoder.contracts import DecodedCylinderRecord
from gas_cylinder_recall.hazmat_rule_vault.contracts import EmbargoRuleSpec, HazmatPolicySnapshot
from gas_cylinder_recall.hydrotest_hazmat_gate.contracts import (
    CylinderComplianceVerdict,
    RuleOverlapConflict,
)


def parse_utc_timestamp(ts_str: str) -> datetime:
    """Parse ISO-8601 timestamp normalized to UTC."""
    normalized = ts_str.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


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
    """Detect overlapping [effective_from, effective_to) intervals per (depot, species)."""
    grouped: dict[tuple[str, str], list[EmbargoRuleSpec]] = defaultdict(list)
    for rule in rules:
        grouped[(rule.depot_code, rule.species_code)].append(rule)

    conflicts: list[RuleOverlapConflict] = []
    for (depot, species), group in sorted(grouped.items()):
        ordered = sorted(group, key=lambda r: (r.effective_from_ts, r.effective_to_ts, r.rule_id))
        for i in range(len(ordered)):
            r_a = ordered[i]
            start_a = parse_utc_timestamp(r_a.effective_from_ts)
            end_a = parse_utc_timestamp(r_a.effective_to_ts)
            if end_a <= start_a:
                continue
            for j in range(i + 1, len(ordered)):
                r_b = ordered[j]
                start_b = parse_utc_timestamp(r_b.effective_from_ts)
                end_b = parse_utc_timestamp(r_b.effective_to_ts)
                if end_b <= start_b:
                    continue
                # Half-open intervals [start_a, end_a) and [start_b, end_b) overlap iff max(start) < min(end)
                ov_start = max(start_a, start_b)
                ov_end = min(end_a, end_b)
                if ov_start < ov_end:
                    winner = min(
                        (r_a, r_b),
                        key=lambda r: (-r.priority, r.rule_id),
                    )
                    conflicts.append(
                        RuleOverlapConflict(
                            depot_code=depot,
                            species_code=species,
                            rule_id_a=r_a.rule_id,
                            rule_id_b=r_b.rule_id,
                            overlap_start_ts=ov_start.isoformat().replace("+00:00", "Z"),
                            overlap_end_ts=ov_end.isoformat().replace("+00:00", "Z"),
                            winning_rule_id=winner.rule_id,
                        )
                    )
    return tuple(conflicts)


class CompiledCompliancePolicy:
    """Immutable compiled policy cache entry bound to a single config_hash."""

    def __init__(self, snapshot: HazmatPolicySnapshot) -> None:
        self.snapshot = snapshot
        self.config_hash = snapshot.config_hash
        self.rule_version = snapshot.version
        self.overlaps = detect_overlapping_embargo_windows(snapshot.embargo_rules)
        self._rules_by_key: dict[tuple[str, str], list[EmbargoRuleSpec]] = defaultdict(list)
        for rule in snapshot.embargo_rules:
            self._rules_by_key[(rule.depot_code, rule.species_code)].append(rule)
        for key in self._rules_by_key:
            self._rules_by_key[key].sort(key=lambda r: (-r.priority, r.rule_id))

    def evaluate_cylinder(
        self,
        cylinder: DecodedCylinderRecord,
        query_ts: str,
    ) -> CylinderComplianceVerdict:
        """Check hydrotest semi-open interval [last, due) and active embargo windows."""
        q_dt = parse_utc_timestamp(query_ts)
        reasons: list[str] = []
        matched_rules: list[str] = []
        overlap_flags: list[str] = []

        valid_hydro, hydro_diag = in_half_open_interval(
            q_dt,
            cylinder.last_hydrotest_ts,
            cylinder.next_hydrotest_due_ts,
        )
        if not valid_hydro:
            if hydro_diag == "INVALID_INTERVAL":
                reasons.append("HYDROTEST_INVALID_INTERVAL")
            elif hydro_diag == "BEFORE_START":
                reasons.append("HYDROTEST_NOT_YET_EFFECTIVE")
            else:
                reasons.append("HYDROTEST_EXPIRED")

        if self.snapshot.circuit_breaker_open and cylinder.hazard_class != "inert":
            reasons.append("CIRCUIT_BREAKER_HAZMAT_HOLD")

        candidate_rules: list[EmbargoRuleSpec] = []
        for depot_key in (cylinder.depot_code, "*"):
            for species_key in (cylinder.species_code, "*"):
                candidate_rules.extend(self._rules_by_key.get((depot_key, species_key), ()))

        active_rules: list[EmbargoRuleSpec] = []
        for rule in candidate_rules:
            in_win, _ = in_half_open_interval(q_dt, rule.effective_from_ts, rule.effective_to_ts)
            if in_win:
                active_rules.append(rule)

        if active_rules:
            active_rules.sort(key=lambda r: (-r.priority, r.rule_id))
            for rule in active_rules:
                matched_rules.append(rule.rule_id)
                if rule.reason_code not in reasons:
                    reasons.append(rule.reason_code)
            if len(active_rules) > 1:
                overlap_flags.append("RULE_WINDOW_OVERLAP")

        for conflict in self.overlaps:
            if (
                conflict.depot_code == cylinder.depot_code
                and conflict.species_code == cylinder.species_code
                and "RULE_WINDOW_OVERLAP" not in overlap_flags
            ):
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
