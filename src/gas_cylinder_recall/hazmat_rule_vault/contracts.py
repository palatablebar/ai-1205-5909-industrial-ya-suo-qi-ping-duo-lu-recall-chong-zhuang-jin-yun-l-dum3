"""Data contracts for hazmat filling embargo rules and version hash broadcasts."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class EmbargoRuleSpec:
    """Single depot + gas species filling embargo rule with half-open effective window."""

    rule_id: str
    depot_code: str
    species_code: str
    hazard_class: str
    effective_from_ts: str
    effective_to_ts: str
    reason_code: str
    priority: int = 100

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
