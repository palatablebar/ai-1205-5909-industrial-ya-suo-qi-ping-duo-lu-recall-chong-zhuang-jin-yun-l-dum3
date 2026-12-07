"""Public service facade for valve interface and working pressure dense recall."""

from __future__ import annotations

from typing import Any, Iterable

from gas_cylinder_recall.gas_grade_decoder.contracts import DecodedCylinderRecord, DecodedGasQuery
from gas_cylinder_recall.valve_dense_recall.contracts import (
    DenseIndexStats,
    DenseRecallConfig,
    DenseRecallHit,
)
from gas_cylinder_recall.valve_dense_recall.valve_embed_recall import (
    ValveDenseVectorStore,
    encode_gas_features,
)


class ValveDenseRecallService:
    """Manages dense vector encoding and cosine recall over cylinder valves and pressure."""

    def __init__(self, config: DenseRecallConfig | None = None) -> None:
        self._config = config or DenseRecallConfig()
        self._store = ValveDenseVectorStore(self._config)
        self._stats: DenseIndexStats | None = None

    @classmethod
    def from_config_dict(cls, cfg: dict[str, Any]) -> ValveDenseRecallService:
        """Construct dense recall service from JSON config dictionary."""
        parsed = DenseRecallConfig(
            embedding_dim=int(cfg.get("embedding_dim", 24)),
            top_k=int(cfg.get("top_k", 15)),
            min_cosine_threshold=float(cfg.get("min_cosine_threshold", 0.15)),
            pressure_scale_mpa=float(cfg.get("pressure_scale_mpa", 30.0)),
        )
        return cls(config=parsed)

    @property
    def stats(self) -> DenseIndexStats | None:
        """Return latest dense vector store statistics."""
        return self._stats

    def build_index(self, records: Iterable[DecodedCylinderRecord]) -> DenseIndexStats:
        """Encode cylinder records into L2-normalized dense embeddings."""
        self._stats = self._store.build(records)
        return self._stats

    def recall(self, query: DecodedGasQuery, top_k: int | None = None) -> list[DenseRecallHit]:
        """Run dense cosine recall for a decoded gas procurement query."""
        return self._store.search(query, top_k=top_k)

    def encode_query_vector(self, query: DecodedGasQuery) -> list[float]:
        """Return L2-normalized dense embedding for diagnostic inspection."""
        return encode_gas_features(
            species_code=query.species_code,
            purity_code=query.purity_code,
            volume_code=query.volume_code,
            valve_code=query.valve_code,
            pressure_mpa=query.requested_pressure_mpa,
            hazard_class=query.hazard_class,
            pressure_scale_mpa=self._config.pressure_scale_mpa,
            embedding_dim=self._config.embedding_dim,
        )

    def scale_hit_logits(self, hits: list[DenseRecallHit], factor: float) -> list[DenseRecallHit]:
        """Return a copy of dense hits with raw_logit scaled by a positive factor."""
        if factor <= 0.0:
            raise ValueError("Scale factor must be strictly positive")
        return [
            DenseRecallHit(
                cylinder_id=h.cylinder_id,
                depot_code=h.depot_code,
                cosine_similarity=h.cosine_similarity,
                rank=h.rank,
                valve_code=h.valve_code,
                pressure_delta_mpa=h.pressure_delta_mpa,
                raw_logit=round(h.raw_logit * factor, 6),
            )
            for h in hits
        ]
