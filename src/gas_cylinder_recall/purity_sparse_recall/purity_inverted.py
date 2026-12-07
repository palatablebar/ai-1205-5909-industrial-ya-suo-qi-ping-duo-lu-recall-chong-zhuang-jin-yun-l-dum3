"""Field-weighted BM25 sparse inverted index engine for gas purity and volume."""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from typing import Iterable

from gas_cylinder_recall.gas_grade_decoder.contracts import DecodedCylinderRecord, DecodedGasQuery
from gas_cylinder_recall.purity_sparse_recall.contracts import (
    SparseIndexStats,
    SparseRecallConfig,
    SparseRecallHit,
)


def _cylinder_field_terms(record: DecodedCylinderRecord) -> dict[str, list[str]]:
    """Build per-field token lists for BM25F-style scoring."""
    return {
        "species": [f"SP:{record.species_code}"],
        "purity": [f"PU:{record.purity_code}"],
        "volume": [f"VO:{record.volume_code}"],
        "valve": [f"VA:{record.valve_code}"],
        "hazard": [f"HZ:{record.hazard_class.upper()}"],
        "tokens": [f"TK:{tok}" for tok in record.canonical_tokens if tok],
    }


def _query_field_terms(query: DecodedGasQuery) -> list[tuple[str, str]]:
    """Extract weighted field-qualified query terms."""
    terms: list[tuple[str, str]] = []
    if query.species_code and query.species_code != "UNKNOWN":
        terms.append(("species", f"SP:{query.species_code}"))
    if query.purity_code and query.purity_code != "UNSPECIFIED":
        terms.append(("purity", f"PU:{query.purity_code}"))
    if query.volume_code and query.volume_code != "UNSPECIFIED":
        terms.append(("volume", f"VO:{query.volume_code}"))
    if query.valve_code and query.valve_code != "UNSPECIFIED":
        terms.append(("valve", f"VA:{query.valve_code}"))
    if query.hazard_class and query.hazard_class != "unknown":
        terms.append(("hazard", f"HZ:{query.hazard_class.upper()}"))
    for tok in query.canonical_tokens:
        terms.append(("tokens", f"TK:{tok}"))
    return terms


class PurityInvertedIndex:
    """In-memory inverted index computing exact BM25 scores across gas attributes."""

    def __init__(self, config: SparseRecallConfig | None = None) -> None:
        self.config = config or SparseRecallConfig()
        self._docs: dict[str, DecodedCylinderRecord] = {}
        self._doc_term_freqs: dict[str, Counter[str]] = {}
        self._doc_field_lens: dict[str, int] = {}
        self._postings: dict[str, set[str]] = defaultdict(set)
        self._avg_len: float = 1.0

    def build(self, records: Iterable[DecodedCylinderRecord]) -> SparseIndexStats:
        """Index decoded cylinder records into inverted posting lists."""
        self._docs.clear()
        self._doc_term_freqs.clear()
        self._doc_field_lens.clear()
        self._postings.clear()

        total_len = 0
        depots: set[str] = set()
        for rec in records:
            self._docs[rec.cylinder_id] = rec
            depots.add(rec.depot_code)
            field_map = _cylinder_field_terms(rec)
            tf: Counter[str] = Counter()
            doc_len = 0
            for _, tokens in field_map.items():
                for term in tokens:
                    tf[term] += 1
                    self._postings[term].add(rec.cylinder_id)
                    doc_len += 1
            self._doc_term_freqs[rec.cylinder_id] = tf
            self._doc_field_lens[rec.cylinder_id] = max(doc_len, 1)
            total_len += max(doc_len, 1)

        n_docs = len(self._docs)
        self._avg_len = (total_len / n_docs) if n_docs > 0 else 1.0
        return SparseIndexStats(
            document_count=n_docs,
            vocabulary_size=len(self._postings),
            avg_field_length=round(self._avg_len, 4),
            depots_indexed=tuple(sorted(depots)),
        )

    def _field_weight(self, field_name: str) -> float:
        weights = {
            "species": self.config.species_weight,
            "purity": self.config.purity_weight,
            "volume": self.config.volume_weight,
            "valve": self.config.valve_weight,
            "hazard": self.config.hazard_weight,
            "tokens": 0.6,
        }
        return weights.get(field_name, 1.0)

    def _idf(self, term: str) -> float:
        n_docs = len(self._docs)
        df = len(self._postings.get(term, ()))
        if n_docs == 0 or df == 0:
            return 0.0
        return math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))

    def search(self, query: DecodedGasQuery, top_k: int | None = None) -> list[SparseRecallHit]:
        """Execute BM25 search over inverted postings with optional depot scoping."""
        if not self._docs:
            return []

        q_terms = _query_field_terms(query)
        if not q_terms:
            return []

        limit = top_k if top_k is not None else self.config.top_k
        k1 = self.config.bm25_k1
        b = self.config.bm25_b

        candidate_ids: set[str] = set()
        for _, term in q_terms:
            candidate_ids.update(self._postings.get(term, ()))

        scored: list[tuple[float, str, list[str], dict[str, float]]] = []
        for cid in candidate_ids:
            doc = self._docs[cid]
            if query.target_depot and query.target_depot != "ALL" and doc.depot_code != query.target_depot:
                continue
            if query.known_species and doc.species_code != query.species_code:
                continue
            tf_map = self._doc_term_freqs[cid]
            doc_len = self._doc_field_lens[cid]
            norm_factor = 1.0 - b + b * (doc_len / self._avg_len)
            total_score = 0.0
            matched: list[str] = []
            contrib: dict[str, float] = {}

            for field_name, term in q_terms:
                tf = tf_map.get(term, 0)
                if tf <= 0:
                    continue
                idf = self._idf(term)
                fw = self._field_weight(field_name)
                part = fw * idf * (tf * (k1 + 1.0)) / (tf + k1 * norm_factor)
                total_score += part
                matched.append(term)
                contrib[field_name] = round(contrib.get(field_name, 0.0) + part, 6)

            # Enforce species alignment when query explicitly identifies a known gas species
            if query.known_species and doc.species_code != query.species_code:
                total_score *= 0.25

            if total_score > 0.0:
                scored.append((total_score, cid, sorted(set(matched)), contrib))

        scored.sort(key=lambda item: (-item[0], item[1]))
        hits: list[SparseRecallHit] = []
        for idx, (score, cid, matched, contrib) in enumerate(scored[:limit], start=1):
            hits.append(
                SparseRecallHit(
                    cylinder_id=cid,
                    depot_code=self._docs[cid].depot_code,
                    bm25_score=round(score, 6),
                    rank=idx,
                    matched_terms=tuple(matched),
                    field_contributions=contrib,
                )
            )
        return hits
