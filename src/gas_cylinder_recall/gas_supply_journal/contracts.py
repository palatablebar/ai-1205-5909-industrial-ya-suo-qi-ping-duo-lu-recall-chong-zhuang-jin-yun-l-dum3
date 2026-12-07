"""Data contracts for supply reconciliation journal and atomic snapshot exports."""

from __future__ import annotations

from dataclasses import dataclass, field


class JournalHashMismatchError(RuntimeError):
    """Raised when attempting to log a supply outcome from a stale config_hash."""

    def __init__(self, outcome_hash: str, active_hash: str) -> None:
        self.outcome_hash = outcome_hash
        self.active_hash = active_hash
        super().__init__(
            f"JOURNAL_CONFIG_HASH_MISMATCH: outcome {outcome_hash[:12]} != active {active_hash[:12]}"
        )


@dataclass(frozen=True)
class SupplyJournalEntry:
    """Persisted audit record for one multi-path recall and compliance run."""

    entry_id: str
    query_id: str
    config_hash: str
    rule_version: int
    status_code: str
    total_evaluated: int
    deliverable_count: int
    blocked_count: int
    ood_rejected: bool
    free_energy: float
    ndcg_at_k: float
    deliverable_cylinders: tuple[dict[str, object], ...]
    blocked_cylinders: tuple[dict[str, object], ...]
    conservation_ok: bool
    recorded_at: str

    def to_dict(self) -> dict[str, object]:
        """Serialize entry to JSON-safe dictionary."""
        return {
            "entry_id": self.entry_id,
            "query_id": self.query_id,
            "config_hash": self.config_hash,
            "rule_version": self.rule_version,
            "status_code": self.status_code,
            "total_evaluated": self.total_evaluated,
            "deliverable_count": self.deliverable_count,
            "blocked_count": self.blocked_count,
            "ood_rejected": self.ood_rejected,
            "free_energy": self.free_energy,
            "ndcg_at_k": self.ndcg_at_k,
            "deliverable_cylinders": list(self.deliverable_cylinders),
            "blocked_cylinders": list(self.blocked_cylinders),
            "conservation_ok": self.conservation_ok,
            "recorded_at": self.recorded_at,
        }


@dataclass(frozen=True)
class JournalExportResult:
    """Result metadata for atomic JSON ledger export."""

    output_path: str
    entry_count: int
    active_config_hash: str
    active_rule_version: int
    export_sha256: str
    summary_stats: dict[str, int] = field(default_factory=dict)
