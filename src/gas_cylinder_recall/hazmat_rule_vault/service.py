"""Public service facade for SQLite WAL hazmat rule vault and config_hash propagation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from gas_cylinder_recall.core.gas_wal_store import ConfigBroadcastRecord, GasWalStore
from gas_cylinder_recall.hazmat_rule_vault.contracts import (
    EmbargoScopeConflict,
    HazmatPolicySnapshot,
    PolicyDraftRejectedError,
    PolicyValidationIssue,
    RulePublishResult,
)
from gas_cylinder_recall.hazmat_rule_vault.policy_validator import validate_policy_draft
from gas_cylinder_recall.hazmat_rule_vault.rule_wal_vault import (
    HazmatRuleWalEngine,
    PolicyListener,
)


class HazmatRuleVaultService:
    """Manages versioned filling embargo policies and config_hash broadcasts."""

    PolicyDraftRejectedError = PolicyDraftRejectedError

    def __init__(self, db_path: str | Path) -> None:
        self._store = GasWalStore(db_path)
        self._engine = HazmatRuleWalEngine(self._store)

    @property
    def store(self) -> GasWalStore:
        """Expose underlying GasWalStore for shared WAL database checks."""
        return self._store

    def register_downstream_listener(self, module_name: str, callback: PolicyListener) -> None:
        """Register downstream module listener for  config_hash propagation."""
        self._engine.register_listener(module_name, callback)

    def bootstrap_from_file(self, policy_path: Path | str, actor: str = "system") -> HazmatPolicySnapshot:
        """Load initial policy file into SQLite WAL if unseeded and notify listeners."""
        return self._engine.seed_from_file(policy_path, actor=actor)

    def bootstrap_from_dict(self, raw_policy: dict[str, Any], actor: str = "system") -> HazmatPolicySnapshot:
        """Seed initial policy dictionary into SQLite WAL if unseeded."""
        return self._engine.seed_from_dict(raw_policy, actor=actor)

    def get_active_policy(self) -> HazmatPolicySnapshot:
        """Return currently active hazmat policy snapshot."""
        return self._engine.current_snapshot()

    def get_policy_by_version(self, version: int) -> HazmatPolicySnapshot | None:
        """Return snapshot for a historical version if present."""
        row = self._store.get_revision(version)
        if row is None:
            return None
        from gas_cylinder_recall.hazmat_rule_vault.rule_wal_vault import row_to_snapshot

        return row_to_snapshot(row)

    def publish_policy(
        self,
        expected_version: int,
        new_policy: dict[str, Any],
        change_note: str,
        actor: str = "compliance-officer",
    ) -> RulePublishResult:
        """Atomically publish new hazmat policy version with optimistic locking."""
        return self._engine.publish_with_optimistic_lock(
            expected_version=expected_version,
            new_policy=new_policy,
            change_note=change_note,
            actor=actor,
            event_type="PUBLISH",
        )

    def rollback_policy(
        self,
        expected_version: int,
        target_version: int,
        actor: str = "compliance-officer",
    ) -> RulePublishResult:
        """Atomically roll back active hazmat policy to target_version."""
        return self._engine.rollback_with_optimistic_lock(
            expected_version=expected_version,
            target_version=target_version,
            actor=actor,
        )

    def trip_circuit_breaker(
        self,
        expected_version: int,
        reason: str,
        actor: str = "safety-supervisor",
    ) -> RulePublishResult:
        """Trip hazmat circuit breaker and broadcast new config_hash to all modules."""
        current = self.get_active_policy()
        payload = {
            "circuit_breaker_open": True,
            "default_hydrotest_cycle_years": dict(current.default_hydrotest_cycle_years),
            "embargo_rules": [r.to_dict() for r in current.embargo_rules],
            "calibration_override": dict(current.calibration_override),
            "filling_buffer_days": current.filling_buffer_days,
        }
        return self._engine.publish_with_optimistic_lock(
            expected_version=expected_version,
            new_policy=payload,
            change_note=f"CIRCUIT_BREAK: {reason}",
            actor=actor,
            event_type="CIRCUIT_BREAK",
        )

    def list_broadcast_history(self, limit: int = 20) -> list[ConfigBroadcastRecord]:
        """Return recent config_hash propagation log rows from SQLite WAL."""
        return self._store.list_broadcasts(limit=limit)

    def list_active_conflicts(self) -> tuple[EmbargoScopeConflict, ...]:
        """Return embargo overlap conflicts recorded against the active policy version."""
        return self._engine.list_active_conflicts()

    def list_rejections(self, limit: int = 20) -> list[dict[str, object]]:
        """Return hard-rejected policy drafts with their validation issues."""
        return self._engine.list_rejections(limit=limit)

    @staticmethod
    def validate_draft(raw_policy: dict[str, object]) -> tuple[PolicyValidationIssue, ...]:
        """Run structural pre-publish validation without opening any WAL transaction."""
        return validate_policy_draft(raw_policy)  # type: ignore[arg-type]
