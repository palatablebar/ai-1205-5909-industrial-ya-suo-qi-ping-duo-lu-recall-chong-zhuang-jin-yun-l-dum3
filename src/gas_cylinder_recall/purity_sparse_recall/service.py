"""Public service facade for purity and cylinder volume sparse recall."""

from __future__ import annotations

from typing import Any, Iterable

from gas_cylinder_recall.gas_grade_decoder.contracts import DecodedCylinderRecord, DecodedGasQuery
from gas_cylinder_recall.purity_sparse_recall.contracts import (
    SparseIndexStats,
    SparseRecallConfig,
    SparseRecallHit,
)
from gas_cylinder_recall.purity_sparse_recall.purity_inverted import PurityInvertedIndex


class PuritySparseRecallService:
    """Manages the BM25 sparse inverted index for gas cylinder procurement recall."""

    def __init__(self, config: SparseRecallConfig | None = None) -> None:
        self._config = config or SparseRecallConfig()
        self._index = PurityInvertedIndex(self._config)
        self._stats: SparseIndexStats | None = None

    @classmethod
    def from_config_dict(cls, cfg: dict[str, Any]) -> PuritySparseRecallService:
        """Construct sparse recall service from JSON config dictionary."""
        fw = cfg.get("field_weights", {})
        parsed = SparseRecallConfig(
            bm25_k1=float(cfg.get("bm25_k1", 1.4)),
            bm25_b=float(cfg.get("bm25_b", 0.72)),
            top_k=int(cfg.get("top_k", 15)),
            species_weight=float(fw.get("species", 3.0)),
            purity_weight=float(fw.get("purity", 2.4)),
            volume_weight=float(fw.get("volume", 1.8)),
            valve_weight=float(fw.get("valve", 1.5)),
            hazard_weight=float(fw.get("hazard_class", 1.2)),
        )
        return cls(config=parsed)

    @property
    def stats(self) -> SparseIndexStats | None:
        """Return latest index statistics."""
        return self._stats

    def build_index(self, records: Iterable[DecodedCylinderRecord]) -> SparseIndexStats:
        """Build or rebuild sparse inverted index from decoded cylinder records."""
        self._stats = self._index.build(records)
        return self._stats

    def recall(self, query: DecodedGasQuery, top_k: int | None = None) -> list[SparseRecallHit]:
        """Run sparse BM25 recall for a decoded gas procurement query."""
        return self._index.search(query, top_k=top_k)

    def scale_hit_scores(self, hits: list[SparseRecallHit], factor: float) -> list[SparseRecallHit]:
        """Return a copy of sparse hits with scores scaled by a positive factor."""
        if factor <= 0.0:
            raise ValueError("Scale factor must be strictly positive")
        return [
            SparseRecallHit(
                cylinder_id=h.cylinder_id,
                depot_code=h.depot_code,
                bm25_score=round(h.bm25_score * factor, 6),
                rank=h.rank,
                matched_terms=h.matched_terms,
                field_contributions={k: round(v * factor, 6) for k, v in h.field_contributions.items()},
            )
            for h in hits
        ]
