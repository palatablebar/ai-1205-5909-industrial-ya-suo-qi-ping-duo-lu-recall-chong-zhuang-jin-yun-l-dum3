"""Deterministic 24-D valve interface and working pressure embedding retriever."""

from __future__ import annotations

import hashlib
import math
from typing import Iterable

from gas_cylinder_recall.gas_grade_decoder.contracts import DecodedCylinderRecord, DecodedGasQuery
from gas_cylinder_recall.valve_dense_recall.contracts import (
    DenseIndexStats,
    DenseRecallConfig,
    DenseRecallHit,
)

VALVE_SLOTS: dict[str, int] = {
    "CGA-580": 0,
    "CGA-350": 1,
    "CGA-540": 2,
    "CGA-590": 3,
    "DIN-477-6": 4,
    "QF-2A": 5,
}

HAZARD_SLOTS: dict[str, int] = {
    "inert": 6,
    "flammable": 7,
    "oxidizer": 8,
    "corrosive": 9,
    "toxic": 10,
}

PURITY_NUMERIC: dict[str, float] = {
    "4N": 0.40,
    "5N": 0.65,
    "5N5": 0.80,
    "6N": 1.00,
    "MIX": 0.55,
}

VOLUME_NUMERIC: dict[str, float] = {
    "8L": 0.20,
    "40L": 0.75,
    "47L": 0.90,
    "50L": 1.00,
}


def l2_normalize(vec: list[float]) -> list[float]:
    """L2-normalize dense vector with zero-norm safeguard."""
    sq_sum = sum(x * x for x in vec)
    if sq_sum <= 1e-18:
        return [0.0 for _ in vec]
    inv = 1.0 / math.sqrt(sq_sum)
    return [x * inv for x in vec]


def dot_product(a: list[float], b: list[float]) -> float:
    """Compute exact inner product between equal-length vectors."""
    return sum(x * y for x, y in zip(a, b))


def encode_gas_features(
    species_code: str,
    purity_code: str,
    volume_code: str,
    valve_code: str,
    pressure_mpa: float,
    hazard_class: str,
    pressure_scale_mpa: float = 30.0,
    embedding_dim: int = 24,
) -> list[float]:
    """Encode valve thread, pressure, purity, volume, and species into 24-D L2 unit vector."""
    vec = [0.0] * embedding_dim

    # Slots 0..5: Valve thread family
    if valve_code in VALVE_SLOTS:
        vec[VALVE_SLOTS[valve_code]] = 2.2
    elif valve_code != "UNSPECIFIED":
        # Unknown non-standard valve pulls orthogonal energy into tail hash slot
        vec[23] -= 1.5

    # Slots 6..10: Hazard compatibility
    if hazard_class in HAZARD_SLOTS:
        vec[HAZARD_SLOTS[hazard_class]] = 1.2

    # Slot 11: Normalized working pressure (penalize extreme non-physical pressure)
    clamped_p = max(0.0, pressure_mpa)
    if clamped_p > pressure_scale_mpa * 2.0:
        vec[11] = -2.5
        vec[22] = 2.0
    else:
        vec[11] = 1.4 * (clamped_p / max(pressure_scale_mpa, 1.0))

    # Slot 12..13: Purity grade and cylinder volume continuous features
    vec[12] = 1.1 * PURITY_NUMERIC.get(purity_code, 0.1)
    vec[13] = 0.9 * VOLUME_NUMERIC.get(volume_code, 0.1)

    # Slots 14..21: Deterministic hashed species projection
    if species_code and species_code != "UNKNOWN":
        digest = hashlib.sha256(species_code.encode("utf-8")).digest()
        for offset in range(8):
            slot = 14 + offset
            if slot < embedding_dim:
                signed = 1.0 if (digest[offset] & 1) == 0 else -1.0
                mag = 0.6 + (digest[offset + 8] / 255.0) * 0.8
                vec[slot] = signed * mag
    else:
        vec[23] += 2.0

    return l2_normalize(vec)


class ValveDenseVectorStore:
    """In-memory dense vector store for valve interface and working pressure recall."""

    def __init__(self, config: DenseRecallConfig | None = None) -> None:
        self.config = config or DenseRecallConfig()
        self._records: dict[str, DecodedCylinderRecord] = {}
        self._vectors: dict[str, list[float]] = {}

    def build(self, records: Iterable[DecodedCylinderRecord]) -> DenseIndexStats:
        """Encode and store dense vectors for all cylinder records."""
        self._records.clear()
        self._vectors.clear()
        depots: set[str] = set()
        norm_ok = True

        for rec in records:
            self._records[rec.cylinder_id] = rec
            depots.add(rec.depot_code)
            emb = encode_gas_features(
                species_code=rec.species_code,
                purity_code=rec.purity_code,
                volume_code=rec.volume_code,
                valve_code=rec.valve_code,
                pressure_mpa=rec.working_pressure_mpa,
                hazard_class=rec.hazard_class,
                pressure_scale_mpa=self.config.pressure_scale_mpa,
                embedding_dim=self.config.embedding_dim,
            )
            norm = math.sqrt(sum(v * v for v in emb))
            if abs(norm - 1.0) > 1e-6:
                norm_ok = False
            self._vectors[rec.cylinder_id] = emb

        return DenseIndexStats(
            vector_count=len(self._vectors),
            embedding_dim=self.config.embedding_dim,
            norm_check_passed=norm_ok,
            depots_indexed=tuple(sorted(depots)),
        )

    def search(self, query: DecodedGasQuery, top_k: int | None = None) -> list[DenseRecallHit]:
        """Compute cosine similarity against indexed cylinder vectors."""
        if not self._vectors:
            return []

        limit = top_k if top_k is not None else self.config.top_k
        q_vec = encode_gas_features(
            species_code=query.species_code,
            purity_code=query.purity_code,
            volume_code=query.volume_code,
            valve_code=query.valve_code,
            pressure_mpa=query.requested_pressure_mpa,
            hazard_class=query.hazard_class,
            pressure_scale_mpa=self.config.pressure_scale_mpa,
            embedding_dim=self.config.embedding_dim,
        )

        candidates: list[tuple[float, str, float]] = []
        for cid, d_vec in self._vectors.items():
            rec = self._records[cid]
            if query.target_depot and query.target_depot != "ALL" and rec.depot_code != query.target_depot:
                continue
            if query.known_species and rec.species_code != query.species_code:
                continue
            cos_sim = dot_product(q_vec, d_vec)
            p_delta = abs(rec.working_pressure_mpa - query.requested_pressure_mpa)
            # Small pressure proximity adjustment in raw logit space while preserving cosine signal
            pressure_penalty = min(p_delta / max(self.config.pressure_scale_mpa, 1.0), 1.0) * 0.12
            adjusted_sim = cos_sim - pressure_penalty
            if adjusted_sim >= self.config.min_cosine_threshold:
                candidates.append((adjusted_sim, cid, p_delta))

        candidates.sort(key=lambda item: (-item[0], item[1]))
        hits: list[DenseRecallHit] = []
        for idx, (sim, cid, p_delta) in enumerate(candidates[:limit], start=1):
            rec = self._records[cid]
            hits.append(
                DenseRecallHit(
                    cylinder_id=cid,
                    depot_code=rec.depot_code,
                    cosine_similarity=round(sim, 6),
                    rank=idx,
                    valve_code=rec.valve_code,
                    pressure_delta_mpa=round(p_delta, 4),
                    raw_logit=round(sim * 4.5, 6),
                )
            )
        return hits
