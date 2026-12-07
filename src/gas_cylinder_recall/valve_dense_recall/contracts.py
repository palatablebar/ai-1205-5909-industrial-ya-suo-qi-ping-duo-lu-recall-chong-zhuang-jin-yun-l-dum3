"""Data contracts for dense valve interface and working pressure vector recall."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class DenseRecallConfig:
    """Hyperparameters for deterministic valve-pressure dense embedding recall."""

    embedding_dim: int = 24
    top_k: int = 15
    min_cosine_threshold: float = 0.15
    pressure_scale_mpa: float = 30.0

    def validate(self) -> None:
        """Verify embedding dimension and pressure scale bounds."""
        if self.embedding_dim < 16:
            raise ValueError("embedding_dim must be at least 16")
        if self.pressure_scale_mpa <= 0.0:
            raise ValueError("pressure_scale_mpa must be positive")
        if self.top_k <= 0:
            raise ValueError("top_k must be positive")


@dataclass(frozen=True)
class DenseRecallHit:
    """Single cylinder candidate hit from dense valve-pressure cosine similarity."""

    cylinder_id: str
    depot_code: str
    cosine_similarity: float
    rank: int
    valve_code: str
    pressure_delta_mpa: float
    raw_logit: float

    def to_dict(self) -> dict[str, object]:
        """Serialize dense recall hit to dictionary."""
        return {
            "cylinder_id": self.cylinder_id,
            "depot_code": self.depot_code,
            "cosine_similarity": self.cosine_similarity,
            "rank": self.rank,
            "valve_code": self.valve_code,
            "pressure_delta_mpa": self.pressure_delta_mpa,
            "raw_logit": self.raw_logit,
        }


@dataclass(frozen=True)
class DenseIndexStats:
    """Summary statistics for built dense cylinder vector store."""

    vector_count: int
    embedding_dim: int
    norm_check_passed: bool
    depots_indexed: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        """Serialize dense index stats to dictionary."""
        return {
            "vector_count": self.vector_count,
            "embedding_dim": self.embedding_dim,
            "norm_check_passed": self.norm_check_passed,
            "depots_indexed": list(self.depots_indexed),
        }
