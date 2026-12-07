"""Data contracts for heterogeneous RRF fusion, IPS debiasing, and OOD rejection."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class RrfMergerConfig:
    """Configuration for two-path RRF fusion, IPS debiasing, and OOD energy gate."""

    rrf_k: int = 60
    sparse_weight: float = 1.0
    dense_weight: float = 1.0
    ips_eta: float = 0.65
    calibration_temperature: float = 0.85
    ood_energy_threshold: float = -1.35
    top_k: int = 10


@dataclass(frozen=True)
class MergedCylinderCandidate:
    """Single fused cylinder candidate after RRF, IPS debiasing, and compliance check."""

    cylinder_id: str
    depot_code: str
    species_code: str
    purity_code: str
    volume_code: str
    valve_code: str
    sparse_rank: int | None
    dense_rank: int | None
    rrf_base_score: float
    ips_debiased_score: float
    calibrated_prob: float
    match_logit: float
    deliverable: bool
    reason_codes: tuple[str, ...]
    overlap_flags: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class MergedRecallOutcome:
    """Complete fusion output splitting deliverable pool and blocked hazmat intercepts."""

    query_id: str
    config_hash: str
    rule_version: int
    status_code: str
    ood_rejected: bool
    free_energy: float
    total_candidates_evaluated: int
    deliverable_pool: tuple[MergedCylinderCandidate, ...]
    blocked_intercepts: tuple[MergedCylinderCandidate, ...]
    ndcg_at_k: float
    diagnostics: dict[str, object] = field(default_factory=dict)

    def conservation_valid(self) -> bool:
        """Check total evaluated candidates equals deliverable plus blocked."""
        return self.total_candidates_evaluated == (
            len(self.deliverable_pool) + len(self.blocked_intercepts)
        )

    def summary_counts(self) -> dict[str, int]:
        """Return compact candidate split counts."""
        return {
            "total_evaluated": self.total_candidates_evaluated,
            "deliverable": len(self.deliverable_pool),
            "blocked": len(self.blocked_intercepts),
        }
