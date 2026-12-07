"""Public service facade for calibrated RRF+IPS merger and OOD energy rejection."""

from __future__ import annotations

from typing import Any, Iterable, Sequence

from gas_cylinder_recall.cylinder_rrf_merger.contracts import (
    MergedRecallOutcome,
    RrfMergerConfig,
)
from gas_cylinder_recall.cylinder_rrf_merger.rrf_calibrated_merger import (
    compute_expected_calibration_error,
    compute_free_energy,
    fuse_and_calibrate_candidates,
    reference_decimal_softmax,
    stable_log_sum_exp,
    stable_softmax,
)
from gas_cylinder_recall.gas_grade_decoder.contracts import DecodedCylinderRecord, DecodedGasQuery
from gas_cylinder_recall.hazmat_rule_vault.contracts import (
    ConfigHashPropagationEvent,
    HazmatPolicySnapshot,
)
from gas_cylinder_recall.hydrotest_hazmat_gate.contracts import CylinderComplianceVerdict
from gas_cylinder_recall.purity_sparse_recall.contracts import SparseRecallHit
from gas_cylinder_recall.valve_dense_recall.contracts import DenseRecallHit


class CylinderRrfMergerService:
    """Fuses sparse/dense recall lists with IPS debiasing and config_hash cache tracking."""

    def __init__(self, config: RrfMergerConfig | None = None, config_hash: str = "default") -> None:
        self._base_config = config or RrfMergerConfig()
        self._active_config = self._base_config
        self._active_hash = config_hash
        self._active_version = 0
        self._outcome_cache: dict[tuple[str, str], MergedRecallOutcome] = {}

    @classmethod
    def from_config_dict(cls, cfg: dict[str, Any]) -> CylinderRrfMergerService:
        """Construct merger service from JSON defaults dictionary."""
        parsed = RrfMergerConfig(
            rrf_k=int(cfg.get("rrf_k", 60)),
            sparse_weight=float(cfg.get("sparse_weight", 1.0)),
            dense_weight=float(cfg.get("dense_weight", 1.0)),
            ips_eta=float(cfg.get("ips_eta", 0.65)),
            calibration_temperature=float(cfg.get("calibration_temperature", 0.85)),
            ood_energy_threshold=float(cfg.get("ood_energy_threshold", -1.35)),
            top_k=int(cfg.get("top_k", 10)),
        )
        return cls(config=parsed)

    @property
    def active_config_hash(self) -> str:
        """Return currently bound config_hash."""
        return self._active_hash

    @property
    def active_config(self) -> RrfMergerConfig:
        """Return effective merger configuration after policy overrides."""
        return self._active_config

    @property
    def cache_size(self) -> int:
        """Return number of cached fusion outcomes."""
        return len(self._outcome_cache)

    def sync_policy(self, snapshot: HazmatPolicySnapshot) -> str:
        """Apply calibration overrides and invalidate stale fusion cache on config_hash change."""
        if snapshot.config_hash != self._active_hash:
            self._outcome_cache.clear()
            self._active_hash = snapshot.config_hash
            self._active_version = snapshot.version
            ov = snapshot.calibration_override
            self._active_config = RrfMergerConfig(
                rrf_k=int(ov.get("rrf_k", self._base_config.rrf_k)),
                sparse_weight=self._base_config.sparse_weight,
                dense_weight=self._base_config.dense_weight,
                ips_eta=float(ov.get("ips_eta", self._base_config.ips_eta)),
                calibration_temperature=float(
                    ov.get("calibration_temperature", self._base_config.calibration_temperature)
                ),
                ood_energy_threshold=float(
                    ov.get("ood_energy_threshold", self._base_config.ood_energy_threshold)
                ),
                top_k=self._base_config.top_k,
            )
        return self._active_hash

    def on_config_hash_event(self, event: ConfigHashPropagationEvent) -> None:
        """Listener hook subscribed to hazmat_rule_vault config_hash broadcasts."""
        self.sync_policy(event.snapshot)

    def merge(
        self,
        query: DecodedGasQuery,
        sparse_hits: Iterable[SparseRecallHit],
        dense_hits: Iterable[DenseRecallHit],
        catalog: dict[str, DecodedCylinderRecord],
        verdicts: dict[str, CylinderComplianceVerdict],
        use_cache: bool = True,
    ) -> MergedRecallOutcome:
        """Fuse sparse and dense recall hits and separate deliverable vs blocked cylinders."""
        cache_key = (self._active_hash, query.query_id)
        if use_cache and cache_key in self._outcome_cache:
            return self._outcome_cache[cache_key]

        outcome = fuse_and_calibrate_candidates(
            query=query,
            sparse_hits=sparse_hits,
            dense_hits=dense_hits,
            catalog=catalog,
            verdicts=verdicts,
            config=self._active_config,
            config_hash=self._active_hash,
            rule_version=self._active_version,
        )
        if use_cache:
            self._outcome_cache[cache_key] = outcome
        return outcome

    @staticmethod
    def compute_stable_softmax(logits: Sequence[float], temperature: float = 1.0) -> list[float]:
        """Expose max-shifted stable Softmax helper."""
        return stable_softmax(logits, temperature=temperature)

    @staticmethod
    def compute_decimal_softmax(logits: Sequence[float], temperature: float = 1.0) -> list[float]:
        """Expose high-precision Decimal Softmax reference."""
        return reference_decimal_softmax(logits, temperature=temperature)

    @staticmethod
    def compute_log_sum_exp(logits: Sequence[float]) -> float:
        """Expose numerically stable LogSumExp."""
        return stable_log_sum_exp(logits)

    @staticmethod
    def compute_free_energy(logits: Sequence[float], temperature: float = 1.0) -> float:
        """Expose Helmholtz Free-Energy score for OOD detection."""
        return compute_free_energy(logits, temperature=temperature)

    @staticmethod
    def compute_ece(probs: Sequence[float], labels: Sequence[int], num_bins: int = 5) -> float:
        """Expose Expected Calibration Error metric."""
        return compute_expected_calibration_error(probs, labels, num_bins=num_bins)
