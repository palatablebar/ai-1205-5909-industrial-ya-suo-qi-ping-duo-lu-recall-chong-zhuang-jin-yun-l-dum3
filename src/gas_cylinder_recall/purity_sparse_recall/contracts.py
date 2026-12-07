"""Data contracts for purity and cylinder volume sparse inverted recall."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class SparseRecallConfig:
    """BM25 field-weighted sparse retrieval hyperparameters."""

    bm25_k1: float = 1.4
    bm25_b: float = 0.72
    top_k: int = 15
    species_weight: float = 3.0
    purity_weight: float = 2.4
    volume_weight: float = 1.8
    valve_weight: float = 1.5
    hazard_weight: float = 1.2

    def validate(self) -> None:
        """Verify positive BM25 hyperparameters."""
        if self.bm25_k1 <= 0.0:
            raise ValueError("bm25_k1 must be positive")
        if not (0.0 <= self.bm25_b <= 1.0):
            raise ValueError("bm25_b must lie in [0, 1]")
        if self.top_k <= 0:
            raise ValueError("top_k must be positive")


@dataclass(frozen=True)
class SparseRecallHit:
    """Single cylinder candidate hit from the sparse BM25 inverted index."""

    cylinder_id: str
    depot_code: str
    bm25_score: float
    rank: int
    matched_terms: tuple[str, ...]
    field_contributions: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        """Serialize hit record to JSON-compatible dictionary."""
        return {
            "cylinder_id": self.cylinder_id,
            "depot_code": self.depot_code,
            "bm25_score": self.bm25_score,
            "rank": self.rank,
            "matched_terms": list(self.matched_terms),
            "field_contributions": dict(self.field_contributions),
        }


@dataclass(frozen=True)
class SparseIndexStats:
    """Summary statistics for the built sparse inverted index."""

    document_count: int
    vocabulary_size: int
    avg_field_length: float
    depots_indexed: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        """Serialize index statistics to dictionary."""
        return {
            "document_count": self.document_count,
            "vocabulary_size": self.vocabulary_size,
            "avg_field_length": self.avg_field_length,
            "depots_indexed": list(self.depots_indexed),
        }
