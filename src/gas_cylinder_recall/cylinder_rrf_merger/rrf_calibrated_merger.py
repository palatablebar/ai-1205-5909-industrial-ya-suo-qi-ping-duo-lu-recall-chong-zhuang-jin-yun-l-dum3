"""Calibrated RRF+IPS merger, stable Softmax, empty-pool guard, and Free-Energy OOD gate."""

from __future__ import annotations

import math
from decimal import Decimal, getcontext
from typing import Iterable, Sequence

from gas_cylinder_recall.cylinder_rrf_merger.contracts import (
    MergedCylinderCandidate,
    MergedRecallOutcome,
    RrfMergerConfig,
)
from gas_cylinder_recall.gas_grade_decoder.contracts import DecodedCylinderRecord, DecodedGasQuery
from gas_cylinder_recall.hydrotest_hazmat_gate.contracts import CylinderComplianceVerdict
from gas_cylinder_recall.purity_sparse_recall.contracts import SparseRecallHit
from gas_cylinder_recall.valve_dense_recall.contracts import DenseRecallHit


def stable_log_sum_exp(logits: Sequence[float]) -> float:
    """Compute numerically stable log(sum(exp(x))) with max-shift."""
    if not logits:
        return 0.0
    max_val = max(logits)
    if math.isinf(max_val) and max_val < 0:
        return float("-inf")
    acc = sum(math.exp(x - max_val) for x in logits)
    return max_val + math.log(acc)


def stable_softmax(logits: Sequence[float], temperature: float = 1.0) -> list[float]:
    """Compute max-shifted Softmax probabilities safe under +-500 logits."""
    if not logits:
        return []
    temp = max(temperature, 1e-6)
    scaled = [x / temp for x in logits]
    max_val = max(scaled)
    exps = [math.exp(z - max_val) for z in scaled]
    denom = sum(exps)
    if denom <= 0.0:
        uniform = 1.0 / len(logits)
        return [uniform for _ in logits]
    return [val / denom for val in exps]


def reference_decimal_softmax(logits: Sequence[float], temperature: float = 1.0) -> list[float]:
    """High-precision Decimal Softmax reference for  numerical parity verification."""
    if not logits:
        return []
    getcontext().prec = 80
    temp = Decimal(str(max(temperature, 1e-6)))
    d_scaled = [Decimal(str(x)) / temp for x in logits]
    max_d = max(d_scaled)
    d_exps = [(z - max_d).exp() for z in d_scaled]
    d_sum = sum(d_exps)
    return [float(val / d_sum) for val in d_exps]


def compute_free_energy(logits: Sequence[float], temperature: float = 1.0) -> float:
    """Compute Helmholtz Free Energy E(x) = -T * LogSumExp(logits / T)."""
    if not logits:
        return 0.0
    temp = max(temperature, 1e-6)
    scaled = [x / temp for x in logits]
    return -temp * stable_log_sum_exp(scaled)


def compute_expected_calibration_error(
    probs: Sequence[float],
    labels: Sequence[int],
    num_bins: int = 5,
) -> float:
    """Compute ECE with empty-bucket zero-division guard."""
    if not probs or len(probs) != len(labels):
        return 0.0
    n = len(probs)
    ece = 0.0
    for b in range(num_bins):
        low = b / num_bins
        high = (b + 1) / num_bins
        indices = [
            i
            for i, p in enumerate(probs)
            if (low <= p < high) or (b == num_bins - 1 and p == 1.0)
        ]
        if not indices:
            continue
        avg_conf = sum(probs[i] for i in indices) / len(indices)
        avg_acc = sum(labels[i] for i in indices) / len(indices)
        ece += (len(indices) / n) * abs(avg_acc - avg_conf)
    return round(ece, 6)


def compute_ndcg_safe(relevance_list: Sequence[float], k: int) -> float:
    """Compute NDCG@k with empty-positive 0/0 guard."""
    if not relevance_list or k <= 0:
        return 0.0
    top_rel = list(relevance_list[:k])
    dcg = sum(rel / math.log2(idx + 2) for idx, rel in enumerate(top_rel))
    ideal = sorted(relevance_list, reverse=True)[:k]
    idcg = sum(rel / math.log2(idx + 2) for idx, rel in enumerate(ideal))
    if idcg <= 0.0:
        return 0.0
    return round(dcg / idcg, 6)


def _compute_ips_multiplier(exposure_pos: int, click_rate: float, ips_eta: float) -> float:
    """Compute bounded IPS debiasing multiplier for buried tail quality items."""
    pos = max(exposure_pos, 1)
    propensity = 1.0 / (pos ** max(ips_eta, 0.0))
    inv_propensity = min(1.0 / max(propensity, 1e-4), 4.5)
    # Apply positive uplift only proportionally to empirical quality / click signal
    quality_gate = max(0.0, min(click_rate, 1.0))
    return 1.0 + 0.18 * quality_gate * (inv_propensity - 1.0)


def fuse_and_calibrate_candidates(
    query: DecodedGasQuery,
    sparse_hits: Iterable[SparseRecallHit],
    dense_hits: Iterable[DenseRecallHit],
    catalog: dict[str, DecodedCylinderRecord],
    verdicts: dict[str, CylinderComplianceVerdict],
    config: RrfMergerConfig,
    config_hash: str,
    rule_version: int,
) -> MergedRecallOutcome:
    """Run rank-based RRF + IPS debiasing, gate split, stable Softmax, and OOD check."""
    sparse_by_id = {h.cylinder_id: h for h in sparse_hits}
    dense_by_id = {h.cylinder_id: h for h in dense_hits}
    all_ids = sorted(set(sparse_by_id.keys()) | set(dense_by_id.keys()))

    #  + Empty recall handling
    if not all_ids:
        is_ood = (not query.known_species) or (query.requested_pressure_mpa > 100.0)
        status = "OOD_QUERY_REJECTED" if is_ood else "EMPTY_CANDIDATE_POOL"
        return MergedRecallOutcome(
            query_id=query.query_id,
            config_hash=config_hash,
            rule_version=rule_version,
            status_code=status,
            ood_rejected=is_ood,
            free_energy=0.0,
            total_candidates_evaluated=0,
            deliverable_pool=(),
            blocked_intercepts=(),
            ndcg_at_k=0.0,
            diagnostics={"empty_reason": status, "sparse_hits": 0, "dense_hits": 0},
        )

    scored_rows: list[dict[str, object]] = []
    match_logits: list[float] = []

    for cid in all_ids:
        s_hit = sparse_by_id.get(cid)
        d_hit = dense_by_id.get(cid)
        rec = catalog[cid]
        verdict = verdicts[cid]

        # Pure rank-based RRF (invariant to constant scaling of raw sparse/dense scores)
        rrf_base = 0.0
        if s_hit is not None:
            rrf_base += config.sparse_weight / (config.rrf_k + s_hit.rank)
        if d_hit is not None:
            rrf_base += config.dense_weight / (config.rrf_k + d_hit.rank)

        ips_mult = _compute_ips_multiplier(
            exposure_pos=rec.historical_exposure_pos,
            click_rate=rec.historical_click_rate,
            ips_eta=config.ips_eta,
        )
        rrf_debiased = rrf_base * ips_mult

        # Calibrated logit combines rank-margin signal + bounded dense alignment (independent of sparse raw scale)
        dense_align = d_hit.cosine_similarity if d_hit is not None else 0.0
        species_bonus = 1.6 if (query.known_species and rec.species_code == query.species_code) else -0.8
        purity_bonus = 0.7 if (query.purity_code != "UNSPECIFIED" and rec.purity_code == query.purity_code) else 0.0
        valve_bonus = 0.6 if (query.valve_code != "UNSPECIFIED" and rec.valve_code == query.valve_code) else 0.0
        match_logit = (rrf_debiased * 45.0) + (dense_align * 1.8) + species_bonus + purity_bonus + valve_bonus
        if not query.known_species or query.requested_pressure_mpa > 100.0:
            match_logit -= 2.5

        match_logits.append(match_logit)
        scored_rows.append(
            {
                "cylinder_id": cid,
                "rec": rec,
                "verdict": verdict,
                "sparse_rank": s_hit.rank if s_hit is not None else None,
                "dense_rank": d_hit.rank if d_hit is not None else None,
                "rrf_base": rrf_base,
                "rrf_debiased": rrf_debiased,
                "match_logit": match_logit,
            }
        )

    # Stable Softmax over match logits with calibration temperature
    probs = stable_softmax(match_logits, temperature=config.calibration_temperature)
    free_energy = round(compute_free_energy(match_logits, temperature=config.calibration_temperature), 6)
    ood_rejected = (
        free_energy > config.ood_energy_threshold
        or (not query.known_species)
        or (query.requested_pressure_mpa > 100.0)
    )

    candidates: list[MergedCylinderCandidate] = []
    for row, prob in zip(scored_rows, probs):
        rec = row["rec"]  # type: ignore[assignment]
        verdict = row["verdict"]  # type: ignore[assignment]
        assert isinstance(rec, DecodedCylinderRecord)
        assert isinstance(verdict, CylinderComplianceVerdict)
        candidates.append(
            MergedCylinderCandidate(
                cylinder_id=rec.cylinder_id,
                depot_code=rec.depot_code,
                species_code=rec.species_code,
                purity_code=rec.purity_code,
                volume_code=rec.volume_code,
                valve_code=rec.valve_code,
                sparse_rank=row["sparse_rank"],  # type: ignore[arg-type]
                dense_rank=row["dense_rank"],  # type: ignore[arg-type]
                rrf_base_score=round(float(row["rrf_base"]), 6),  # type: ignore[arg-type]
                ips_debiased_score=round(float(row["rrf_debiased"]), 6),  # type: ignore[arg-type]
                calibrated_prob=round(prob, 6),
                match_logit=round(float(row["match_logit"]), 6),  # type: ignore[arg-type]
                deliverable=verdict.deliverable and (not ood_rejected),
                reason_codes=(("OOD_QUERY_REJECTED",) + verdict.reason_codes) if ood_rejected else verdict.reason_codes,
                overlap_flags=verdict.overlap_flags,
            )
        )

    candidates.sort(key=lambda c: (-c.ips_debiased_score, c.cylinder_id))
    deliverable = tuple(c for c in candidates if c.deliverable)[: config.top_k]
    blocked = tuple(c for c in candidates if not c.deliverable)

    if ood_rejected:
        status_code = "OOD_QUERY_REJECTED"
    elif not deliverable and blocked:
        status_code = "ALL_BLOCKED_BY_HAZMAT"
    elif deliverable:
        status_code = "DELIVERABLE_POOL_READY"
    else:
        status_code = "EMPTY_CANDIDATE_POOL"

    rel_scores = [1.0 if c.species_code == query.species_code else 0.0 for c in deliverable]
    ndcg = compute_ndcg_safe(rel_scores, k=query.top_k)

    return MergedRecallOutcome(
        query_id=query.query_id,
        config_hash=config_hash,
        rule_version=rule_version,
        status_code=status_code,
        ood_rejected=ood_rejected,
        free_energy=free_energy,
        total_candidates_evaluated=len(candidates),
        deliverable_pool=deliverable,
        blocked_intercepts=blocked,
        ndcg_at_k=ndcg,
        diagnostics={
            "sparse_count": len(sparse_by_id),
            "dense_count": len(dense_by_id),
            "calibration_temperature": config.calibration_temperature,
            "ood_energy_threshold": config.ood_energy_threshold,
            "rrf_k": config.rrf_k,
        },
    )
