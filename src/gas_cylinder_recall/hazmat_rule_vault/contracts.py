"""Data contracts for hazmat filling embargo rules and version hash broadcasts."""

from __future__ import annotations

from dataclasses import dataclass, field

VALID_SCOPE_TYPES: frozenset[str] = frozenset({"depot_species", "lot", "valve"})
WILDCARD_SCOPE: str = "*"


class PolicyDraftRejectedError(ValueError):
    """Raised when a policy draft fails structural pre-publish validation.

    Hard validation failure means the active policy version is left untouched and
    the rejected draft (with all issues) is recorded in the audit ledger.
    """

    def __init__(self, issues: tuple["PolicyValidationIssue", ...]) -> None:
        self.issues = issues
        codes = ", ".join(sorted({issue.issue_code for issue in issues}))
        super().__init__(f"POLICY_DRAFT_REJECTED: {len(issues)} issue(s) [{codes}]")


@dataclass(frozen=True)
class PolicyValidationIssue:
    """Single structural or semantic problem found in a policy draft before publish."""

    issue_code: str
    detail: str
    rule_id: str = ""

    def to_dict(self) -> dict[str, object]:
        """Serialize validation issue for WAL persistence and HTTP 422 payloads."""
        return {"issue_code": self.issue_code, "detail": self.detail, "rule_id": self.rule_id}


@dataclass(frozen=True)
class EmbargoRuleSpec:
    """Single filling embargo rule with half-open effective window and explicit scope.

    scope_type selects the interception dimension:
      - ``depot_species``: keyed by (depot_code, species_code), wildcard ``*`` allowed;
      - ``lot``:           keyed by scope_value matching cylinder lot_code;
      - ``valve``:         keyed by scope_value matching cylinder valve_code.
    """

    rule_id: str
    depot_code: str
    species_code: str
    hazard_class: str
    effective_from_ts: str
    effective_to_ts: str
    reason_code: str
    priority: int = 100
    scope_type: str = "depot_species"
    scope_value: str = ""

    def to_dict(self) -> dict[str, object]:
        """Serialize embargo rule for canonical hashing and WAL persistence."""
        return {
            "rule_id": self.rule_id,
            "depot_code": self.depot_code,
            "species_code": self.species_code,
            "hazard_class": self.hazard_class,
            "effective_from_ts": self.effective_from_ts,
            "effective_to_ts": self.effective_to_ts,
            "reason_code": self.reason_code,
            "priority": self.priority,
            "scope_type": self.scope_type,
            "scope_value": self.scope_value,
        }


@dataclass(frozen=True)
class HazmatPolicySnapshot:
    """Versioned hazmat compliance and calibration policy snapshot."""

    version: int
    config_hash: str
    circuit_breaker_open: bool
    default_hydrotest_cycle_years: dict[str, int]
    embargo_rules: tuple[EmbargoRuleSpec, ...]
    calibration_override: dict[str, float] = field(default_factory=dict)
    filling_buffer_days: int = 7
    change_note: str = ""
    actor: str = "system"
    created_at: str = ""

    def to_payload_dict(self) -> dict[str, object]:
        """Convert snapshot back to policy payload dictionary."""
        return {
            "circuit_breaker_open": self.circuit_breaker_open,
            "default_hydrotest_cycle_years": dict(self.default_hydrotest_cycle_years),
            "embargo_rules": [r.to_dict() for r in self.embargo_rules],
            "calibration_override": dict(self.calibration_override),
            "filling_buffer_days": self.filling_buffer_days,
        }


@dataclass(frozen=True)
class EmbargoScopeConflict:
    """Persisted overlap between two rules that can jointly match the same cylinder."""

    rule_id_a: str
    rule_id_b: str
    scope_dimension: str
    scope_key: str
    depot_code: str
    species_code: str
    overlap_start_ts: str
    overlap_end_ts: str
    winning_rule_id: str
    conflict_code: str = "RULE_WINDOW_OVERLAP"

    def to_dict(self) -> dict[str, object]:
        """Serialize conflict for the WAL conflict ledger and diagnostics."""
        return {
            "rule_id_a": self.rule_id_a,
            "rule_id_b": self.rule_id_b,
            "scope_dimension": self.scope_dimension,
            "scope_key": self.scope_key,
            "depot_code": self.depot_code,
            "species_code": self.species_code,
            "overlap_start_ts": self.overlap_start_ts,
            "overlap_end_ts": self.overlap_end_ts,
            "winning_rule_id": self.winning_rule_id,
            "conflict_code": self.conflict_code,
        }


@dataclass(frozen=True)
class ConfigHashPropagationEvent:
    """Propagation notification sent to downstream modules when rules change."""

    version: int
    config_hash: str
    event_type: str
    target_modules: tuple[str, ...]
    snapshot: HazmatPolicySnapshot
    broadcast_at: str


@dataclass(frozen=True)
class RulePublishResult:
    """Outcome of an optimistic-lock publish, rollback, or circuit-break update."""

    snapshot: HazmatPolicySnapshot
    broadcast: ConfigHashPropagationEvent
    propagated_modules: tuple[str, ...]
    conflicts: tuple[EmbargoScopeConflict, ...] = ()
