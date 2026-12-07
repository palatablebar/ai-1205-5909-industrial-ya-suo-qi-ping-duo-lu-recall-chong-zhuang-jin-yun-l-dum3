"""Structural pre-publish validation for hazmat policy drafts.

Hard validation failures reject the whole draft before any WAL transaction opens,
so the active version stays effective and every rejected revision is fully auditable
in the rejection ledger. Window overlap between otherwise-valid rules is intentionally
NOT a hard error: it is deterministically adjudicated by priority and persisted in the
embargo conflict ledger inside the publish transaction.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from gas_cylinder_recall.hazmat_rule_vault.contracts import (
    VALID_SCOPE_TYPES,
    WILDCARD_SCOPE,
    PolicyValidationIssue,
)


def _parseable_utc(raw_ts: Any) -> bool:
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        return False
    normalized = raw_ts.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        datetime.fromisoformat(normalized)
    except ValueError:
        return False
    return True


def validate_policy_draft(raw_payload: dict[str, Any]) -> tuple[PolicyValidationIssue, ...]:
    """Validate a raw policy draft and return every structural issue found."""
    issues: list[PolicyValidationIssue] = []
    if not isinstance(raw_payload, dict):
        return (
            PolicyValidationIssue(
                issue_code="POLICY_PAYLOAD_NOT_OBJECT",
                detail="policy payload must be a JSON object",
            ),
        )

    cycles = raw_payload.get("default_hydrotest_cycle_years", {})
    if not isinstance(cycles, dict) or not cycles:
        issues.append(
            PolicyValidationIssue(
                issue_code="HYDROTEST_CYCLE_TABLE_EMPTY",
                detail="default_hydrotest_cycle_years must define at least one hazard class",
            )
        )
    else:
        for hazard, years in cycles.items():
            if not isinstance(years, int) or isinstance(years, bool) or years <= 0:
                issues.append(
                    PolicyValidationIssue(
                        issue_code="HYDROTEST_CYCLE_LIMIT_INVALID",
                        detail=f"cycle limit for {hazard!r} must be a positive integer, got {years!r}",
                    )
                )

    buffer_days = raw_payload.get("filling_buffer_days", 7)
    if not isinstance(buffer_days, int) or isinstance(buffer_days, bool) or buffer_days < 0:
        issues.append(
            PolicyValidationIssue(
                issue_code="FILLING_BUFFER_INVALID",
                detail=f"filling_buffer_days must be a non-negative integer, got {buffer_days!r}",
            )
        )

    raw_rules = raw_payload.get("embargo_rules", [])
    if not isinstance(raw_rules, list):
        issues.append(
            PolicyValidationIssue(
                issue_code="EMBARGO_RULES_NOT_LIST",
                detail="embargo_rules must be a list",
            )
        )
        return tuple(issues)

    seen_rule_ids: set[str] = set()
    for index, raw_rule in enumerate(raw_rules):
        rule_label = str(raw_rule.get("rule_id", f"#{index}")) if isinstance(raw_rule, dict) else f"#{index}"
        if not isinstance(raw_rule, dict):
            issues.append(
                PolicyValidationIssue(
                    issue_code="EMBARGO_RULE_NOT_OBJECT",
                    detail=f"rule at index {index} must be an object",
                    rule_id=rule_label,
                )
            )
            continue

        for required_field in (
            "rule_id",
            "depot_code",
            "species_code",
            "effective_from_ts",
            "effective_to_ts",
        ):
            value = raw_rule.get(required_field)
            if not isinstance(value, str) or not value.strip():
                issues.append(
                    PolicyValidationIssue(
                        issue_code="EMBARGO_REQUIRED_FIELD_MISSING",
                        detail=f"rule {rule_label!r} missing non-empty field {required_field!r}",
                        rule_id=rule_label,
                    )
                )

        rule_id = str(raw_rule.get("rule_id", "")).strip()
        if rule_id:
            if rule_id in seen_rule_ids:
                issues.append(
                    PolicyValidationIssue(
                        issue_code="DUPLICATE_RULE_ID",
                        detail=f"rule_id {rule_id!r} appears more than once in the draft",
                        rule_id=rule_id,
                    )
                )
            seen_rule_ids.add(rule_id)

        scope_type = str(raw_rule.get("scope_type", "depot_species"))
        if scope_type not in VALID_SCOPE_TYPES:
            issues.append(
                PolicyValidationIssue(
                    issue_code="EMBARGO_SCOPE_TYPE_UNKNOWN",
                    detail=(
                        f"rule {rule_label!r} scope_type {scope_type!r} not in "
                        f"{sorted(VALID_SCOPE_TYPES)}"
                    ),
                    rule_id=rule_label,
                )
            )

        scope_value = str(raw_rule.get("scope_value", "")).strip()
        if scope_type in {"lot", "valve"} and not scope_value:
            issues.append(
                PolicyValidationIssue(
                    issue_code="EMBARGO_SCOPE_VALUE_REQUIRED",
                    detail=f"{scope_type} rule {rule_label!r} requires a non-empty scope_value",
                    rule_id=rule_label,
                )
            )
        if scope_type == "depot_species" and scope_value:
            issues.append(
                PolicyValidationIssue(
                    issue_code="EMBARGO_SCOPE_VALUE_SUPERFLUOUS",
                    detail=f"depot_species rule {rule_label!r} must not carry scope_value",
                    rule_id=rule_label,
                )
            )

        from_ts = raw_rule.get("effective_from_ts")
        to_ts = raw_rule.get("effective_to_ts")
        from_ok = _parseable_utc(from_ts)
        to_ok = _parseable_utc(to_ts)
        if not from_ok:
            issues.append(
                PolicyValidationIssue(
                    issue_code="EMBARGO_TIMESTAMP_UNPARSEABLE",
                    detail=f"rule {rule_label!r} effective_from_ts {from_ts!r} is not valid ISO-8601 UTC",
                    rule_id=rule_label,
                )
            )
        if not to_ok:
            issues.append(
                PolicyValidationIssue(
                    issue_code="EMBARGO_TIMESTAMP_UNPARSEABLE",
                    detail=f"rule {rule_label!r} effective_to_ts {to_ts!r} is not valid ISO-8601 UTC",
                    rule_id=rule_label,
                )
            )
        if from_ok and to_ok:
            normalized_from = str(from_ts).strip()
            normalized_to = str(to_ts).strip()
            if normalized_from.endswith("Z"):
                normalized_from = normalized_from[:-1] + "+00:00"
            if normalized_to.endswith("Z"):
                normalized_to = normalized_to[:-1] + "+00:00"
            start_dt = datetime.fromisoformat(normalized_from)
            end_dt = datetime.fromisoformat(normalized_to)
            if end_dt <= start_dt:
                issues.append(
                    PolicyValidationIssue(
                        issue_code="EMBARGO_WINDOW_REVERSED",
                        detail=(
                            f"rule {rule_label!r} half-open window [from, to) is invalid: "
                            f"effective_to_ts must be strictly after effective_from_ts"
                        ),
                        rule_id=rule_label,
                    )
                )

        priority = raw_rule.get("priority", 100)
        if not isinstance(priority, int) or isinstance(priority, bool):
            issues.append(
                PolicyValidationIssue(
                    issue_code="EMBARGO_PRIORITY_INVALID",
                    detail=f"rule {rule_label!r} priority must be an integer, got {priority!r}",
                    rule_id=rule_label,
                )
            )

        depot_code = str(raw_rule.get("depot_code", ""))
        species_code = str(raw_rule.get("species_code", ""))
        if scope_type == "depot_species" and (not depot_code or not species_code):
            issues.append(
                PolicyValidationIssue(
                    issue_code="EMBARGO_DEPOT_SPECIES_REQUIRED",
                    detail=f"depot_species rule {rule_label!r} requires depot_code and species_code",
                    rule_id=rule_label,
                )
            )
        if WILDCARD_SCOPE in (depot_code, species_code) and scope_type != "depot_species":
            issues.append(
                PolicyValidationIssue(
                    issue_code="EMBARGO_WILDCARD_SCOPE_CONFLICT",
                    detail=(
                        f"{scope_type} rule {rule_label!r} must pin depot_code/species_code; "
                        "wildcards are only valid for depot_species rules"
                    ),
                    rule_id=rule_label,
                )
            )

    return tuple(issues)
