"""Data contracts for hydrostatic retest semi-open intervals and embargo compliance."""

from __future__ import annotations

from dataclasses import dataclass, field


class ConfigHashMismatchError(RuntimeError):
    """Raised when compliance gate receives a stale config_hash."""

    def __init__(self, expected_hash: str, active_hash: str) -> None:
        self.expected_hash = expected_hash
        self.active_hash = active_hash
        super().__init__(
            f"CONFIG_HASH_MISMATCH: caller hash {expected_hash[:12]} != active {active_hash[:12]}"
        )


@dataclass(frozen=True)
class RuleOverlapConflict:
    """Diagnostic describing overlapping effective intervals between two embargo rules."""

    depot_code: str
    species_code: str
    rule_id_a: str
    rule_id_b: str
    overlap_start_ts: str
    overlap_end_ts: str
    winning_rule_id: str
    conflict_code: str = "RULE_WINDOW_OVERLAP"
    scope_dimension: str = "depot_species|depot_species"
    scope_key: str = ""


@dataclass(frozen=True)
class CylinderComplianceVerdict:
    """Compliance adjudication for a single cylinder against hydrotest and embargo rules."""

    cylinder_id: str
    depot_code: str
    species_code: str
    deliverable: bool
    reason_codes: tuple[str, ...]
    matched_rule_ids: tuple[str, ...]
    hydrotest_window: tuple[str, str]
    overlap_flags: tuple[str, ...] = field(default_factory=tuple)
    config_hash: str = ""
    rule_version: int = 0

    def to_dict(self) -> dict[str, object]:
        """Serialize compliance verdict to dictionary."""
        return {
            "cylinder_id": self.cylinder_id,
            "depot_code": self.depot_code,
            "species_code": self.species_code,
            "deliverable": self.deliverable,
            "reason_codes": list(self.reason_codes),
            "matched_rule_ids": list(self.matched_rule_ids),
            "hydrotest_window": list(self.hydrotest_window),
            "overlap_flags": list(self.overlap_flags),
            "config_hash": self.config_hash,
            "rule_version": self.rule_version,
        }


@dataclass(frozen=True)
class ComplianceBatchResult:
    """Batch compliance summary preserving evaluation conservation counts."""

    config_hash: str
    rule_version: int
    total_evaluated: int
    deliverable_count: int
    blocked_count: int
    verdicts: dict[str, CylinderComplianceVerdict]
    overlap_conflicts: tuple[RuleOverlapConflict, ...]

    def conservation_valid(self) -> bool:
        """Verify evaluated count equals deliverable plus blocked."""
        return self.total_evaluated == (self.deliverable_count + self.blocked_count)
