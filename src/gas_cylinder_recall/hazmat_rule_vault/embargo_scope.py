"""Embargo rule scope domains, wildcard-aware intersection, and overlap detection.

A rule's applicability domain is the Cartesian product of its depot, species, and
(for lot/valve rules) explicit scope dimension. Two rules conflict only when their
domains can jointly match at least one real cylinder AND their half-open effective
windows intersect. Wildcard ``*`` domains intersect every concrete value.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Iterable

from gas_cylinder_recall.hazmat_rule_vault.contracts import (
    WILDCARD_SCOPE,
    EmbargoRuleSpec,
    EmbargoScopeConflict,
)


def parse_iso_utc(ts_str: str) -> datetime:
    """Parse an ISO-8601 timestamp and normalize it to UTC."""
    normalized = str(ts_str).strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _to_iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def domains_intersect(value_a: str, value_b: str) -> bool:
    """Two scalar scope domains intersect when equal or either side is wildcard."""
    return value_a == value_b or value_a == WILDCARD_SCOPE or value_b == WILDCARD_SCOPE


def _specific_or_wildcard(value_a: str, value_b: str) -> str:
    """Return the concrete domain value for ledger display, preferring non-wildcard."""
    if value_a != WILDCARD_SCOPE:
        return value_a
    if value_b != WILDCARD_SCOPE:
        return value_b
    return WILDCARD_SCOPE


def rules_share_applicability_domain(rule_a: EmbargoRuleSpec, rule_b: EmbargoRuleSpec) -> bool:
    """Return True if some cylinder could be matched by both embargo rules.

    Depot/species narrowing applies to every scope type. Lot and valve are
    orthogonal attributes, so a lot rule and a valve rule always co-apply to
    cylinders inside the shared depot/species domain; same-type scopes must carry
    equal (or wildcard) scope values.
    """
    if not domains_intersect(rule_a.depot_code, rule_b.depot_code):
        return False
    if not domains_intersect(rule_a.species_code, rule_b.species_code):
        return False

    if rule_a.scope_type == "depot_species" or rule_b.scope_type == "depot_species":
        return True
    if rule_a.scope_type != rule_b.scope_type:
        # Cross-dimension (lot vs valve): a cylinder carries both attributes.
        return True
    return domains_intersect(rule_a.scope_value, rule_b.scope_value)


def _scope_key(rule_a: EmbargoRuleSpec, rule_b: EmbargoRuleSpec) -> str:
    depot = _specific_or_wildcard(rule_a.depot_code, rule_b.depot_code)
    species = _specific_or_wildcard(rule_a.species_code, rule_b.species_code)
    lot = WILDCARD_SCOPE
    valve = WILDCARD_SCOPE
    for rule in (rule_a, rule_b):
        if rule.scope_type == "lot":
            lot = _specific_or_wildcard(lot, rule.scope_value)
        elif rule.scope_type == "valve":
            valve = _specific_or_wildcard(valve, rule.scope_value)
    return f"depot={depot}|species={species}|lot={lot}|valve={valve}"


def detect_embargo_conflicts(rules: Iterable[EmbargoRuleSpec]) -> tuple[EmbargoScopeConflict, ...]:
    """Detect every pair of rules whose scope domains and [from, to) windows overlap.

    Output is deterministic: sorted by overlap start and rule ids, independent of
    input ordering. The winner follows ``(-priority, rule_id)`` ascending.
    """
    ordered = sorted(rules, key=lambda r: (r.effective_from_ts, r.effective_to_ts, r.rule_id))
    conflicts: list[EmbargoScopeConflict] = []
    for i, rule_a in enumerate(ordered):
        try:
            start_a = parse_iso_utc(rule_a.effective_from_ts)
            end_a = parse_iso_utc(rule_a.effective_to_ts)
        except ValueError:
            continue
        if end_a <= start_a:
            continue
        for rule_b in ordered[i + 1 :]:
            if not rules_share_applicability_domain(rule_a, rule_b):
                continue
            try:
                start_b = parse_iso_utc(rule_b.effective_from_ts)
                end_b = parse_iso_utc(rule_b.effective_to_ts)
            except ValueError:
                continue
            if end_b <= start_b:
                continue
            overlap_start = max(start_a, start_b)
            overlap_end = min(end_a, end_b)
            if overlap_start >= overlap_end:
                continue
            winner = min((rule_a, rule_b), key=lambda r: (-r.priority, r.rule_id))
            conflicts.append(
                EmbargoScopeConflict(
                    rule_id_a=rule_a.rule_id,
                    rule_id_b=rule_b.rule_id,
                    scope_dimension=f"{rule_a.scope_type}|{rule_b.scope_type}",
                    scope_key=_scope_key(rule_a, rule_b),
                    depot_code=_specific_or_wildcard(rule_a.depot_code, rule_b.depot_code),
                    species_code=_specific_or_wildcard(rule_a.species_code, rule_b.species_code),
                    overlap_start_ts=_to_iso_z(overlap_start),
                    overlap_end_ts=_to_iso_z(overlap_end),
                    winning_rule_id=winner.rule_id,
                )
            )
    conflicts.sort(key=lambda c: (c.overlap_start_ts, c.rule_id_a, c.rule_id_b))
    return tuple(conflicts)
