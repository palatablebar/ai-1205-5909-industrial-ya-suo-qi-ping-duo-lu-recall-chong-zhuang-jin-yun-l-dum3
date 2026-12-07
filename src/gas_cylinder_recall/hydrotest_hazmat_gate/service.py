"""Public service facade for hydrostatic retest and hazmat embargo compliance gate."""

from __future__ import annotations

from typing import Iterable

from gas_cylinder_recall.gas_grade_decoder.contracts import DecodedCylinderRecord
from gas_cylinder_recall.hazmat_rule_vault.contracts import (
    ConfigHashPropagationEvent,
    HazmatPolicySnapshot,
)
from gas_cylinder_recall.hydrotest_hazmat_gate.contracts import (
    ComplianceBatchResult,
    ConfigHashMismatchError,
    CylinderComplianceVerdict,
)
from gas_cylinder_recall.hydrotest_hazmat_gate.hazmat_compliance import CompiledCompliancePolicy


class HydrotestHazmatGateService:
    """Enforces half-open hydrotest intervals, embargo rules, and config_hash consistency."""

    def __init__(self, initial_snapshot: HazmatPolicySnapshot | None = None) -> None:
        self._cache: dict[str, CompiledCompliancePolicy] = {}
        self._active_hash: str = ""
        if initial_snapshot is not None:
            self.sync_policy(initial_snapshot)

    @property
    def active_config_hash(self) -> str:
        """Return currently bound config_hash."""
        return self._active_hash

    @property
    def active_rule_version(self) -> int:
        """Return currently bound policy version."""
        if self._active_hash not in self._cache:
            return 0
        return self._cache[self._active_hash].rule_version

    @property
    def cache_size(self) -> int:
        """Return number of cached compiled rule sets (cleared on hash update)."""
        return len(self._cache)

    def sync_policy(self, snapshot: HazmatPolicySnapshot) -> str:
        """Invalidate stale compiled cache when config_hash changes and bind new snapshot."""
        if snapshot.config_hash != self._active_hash:
            self._cache.clear()
            self._cache[snapshot.config_hash] = CompiledCompliancePolicy(snapshot)
            self._active_hash = snapshot.config_hash
        return self._active_hash

    def on_config_hash_event(self, event: ConfigHashPropagationEvent) -> None:
        """Listener hook subscribed to hazmat_rule_vault config_hash broadcasts."""
        self.sync_policy(event.snapshot)

    def evaluate_cylinder(
        self,
        cylinder: DecodedCylinderRecord,
        query_ts: str,
        expected_config_hash: str | None = None,
    ) -> CylinderComplianceVerdict:
        """Evaluate a single cylinder against active hydrotest and embargo policies."""
        policy = self._resolve_policy(expected_config_hash)
        return policy.evaluate_cylinder(cylinder, query_ts)

    def evaluate_batch(
        self,
        cylinders: Iterable[DecodedCylinderRecord],
        query_ts: str,
        expected_config_hash: str | None = None,
    ) -> ComplianceBatchResult:
        """Evaluate a batch of cylinders and return deliverable vs blocked counts."""
        policy = self._resolve_policy(expected_config_hash)
        verdicts: dict[str, CylinderComplianceVerdict] = {}
        deliverable_count = 0
        blocked_count = 0
        for cyl in cylinders:
            verdict = policy.evaluate_cylinder(cyl, query_ts)
            verdicts[cyl.cylinder_id] = verdict
            if verdict.deliverable:
                deliverable_count += 1
            else:
                blocked_count += 1

        return ComplianceBatchResult(
            config_hash=policy.config_hash,
            rule_version=policy.rule_version,
            total_evaluated=len(verdicts),
            deliverable_count=deliverable_count,
            blocked_count=blocked_count,
            verdicts=verdicts,
            overlap_conflicts=policy.overlaps,
        )

    def _resolve_policy(self, expected_config_hash: str | None) -> CompiledCompliancePolicy:
        if not self._active_hash or self._active_hash not in self._cache:
            raise RuntimeError("HydrotestHazmatGateService has no active synced HazmatPolicySnapshot")
        if expected_config_hash is not None and expected_config_hash != self._active_hash:
            raise ConfigHashMismatchError(expected_hash=expected_config_hash, active_hash=self._active_hash)
        return self._cache[self._active_hash]
