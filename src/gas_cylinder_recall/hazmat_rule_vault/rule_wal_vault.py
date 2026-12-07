"""WAL-backed rule revision engine with optimistic lock and hash broadcast."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from gas_cylinder_recall.core.gas_wal_store import (
    GasWalStore,
    RuleRevisionRow,
    compute_canonical_hash,
)
from gas_cylinder_recall.hazmat_rule_vault.contracts import (
    ConfigHashPropagationEvent,
    EmbargoRuleSpec,
    HazmatPolicySnapshot,
    RulePublishResult,
)

DEFAULT_TARGET_MODULES: tuple[str, ...] = (
    "hydrotest_hazmat_gate",
    "cylinder_rrf_merger",
    "gas_supply_journal",
)

PolicyListener = Callable[[ConfigHashPropagationEvent], None]


def parse_embargo_rule(raw: dict[str, Any]) -> EmbargoRuleSpec:
    """Convert raw rule mapping into validated EmbargoRuleSpec."""
    return EmbargoRuleSpec(
        rule_id=str(raw["rule_id"]),
        depot_code=str(raw["depot_code"]),
        species_code=str(raw["species_code"]),
        hazard_class=str(raw.get("hazard_class", "inert")),
        effective_from_ts=str(raw["effective_from_ts"]),
        effective_to_ts=str(raw["effective_to_ts"]),
        reason_code=str(raw.get("reason_code", "HAZMAT_EMBARGO")),
        priority=int(raw.get("priority", 100)),
    )


def normalize_policy_payload(raw_payload: dict[str, Any]) -> dict[str, Any]:
    """Canonicalize policy payload for deterministic config_hash calculation."""
    cycles = {str(k): int(v) for k, v in raw_payload.get("default_hydrotest_cycle_years", {}).items()}
    rules_raw = raw_payload.get("embargo_rules", [])
    parsed_rules = [parse_embargo_rule(r).to_dict() for r in rules_raw]
    parsed_rules.sort(key=lambda r: (str(r["depot_code"]), str(r["species_code"]), -int(r["priority"]), str(r["rule_id"])))
    cal_raw = raw_payload.get("calibration_override", {})
    calibration = {str(k): float(v) for k, v in sorted(cal_raw.items())}
    return {
        "circuit_breaker_open": bool(raw_payload.get("circuit_breaker_open", False)),
        "default_hydrotest_cycle_years": dict(sorted(cycles.items())),
        "embargo_rules": parsed_rules,
        "calibration_override": calibration,
    }


def row_to_snapshot(row: RuleRevisionRow) -> HazmatPolicySnapshot:
    """Materialize a HazmatPolicySnapshot from a persisted WAL row."""
    payload = json.loads(row.payload_json)
    rules = tuple(parse_embargo_rule(r) for r in payload.get("embargo_rules", []))
    return HazmatPolicySnapshot(
        version=row.version,
        config_hash=row.config_hash,
        circuit_breaker_open=bool(payload.get("circuit_breaker_open", False)),
        default_hydrotest_cycle_years={
            str(k): int(v) for k, v in payload.get("default_hydrotest_cycle_years", {}).items()
        },
        embargo_rules=rules,
        calibration_override={str(k): float(v) for k, v in payload.get("calibration_override", {}).items()},
        change_note=row.change_note,
        actor=row.actor,
        created_at=row.created_at,
    )


class HazmatRuleWalEngine:
    """Manages versioned hazmat policies in SQLite WAL with downstream config_hash listeners."""

    def __init__(self, store: GasWalStore) -> None:
        self._store = store
        self._listeners: dict[str, PolicyListener] = {}

    def register_listener(self, module_name: str, callback: PolicyListener) -> None:
        """Subscribe a downstream module callback to config_hash updates."""
        self._listeners[module_name] = callback

    def seed_from_dict(self, raw_policy: dict[str, Any], actor: str = "system") -> HazmatPolicySnapshot:
        """Initialize version 1 in WAL store if database is empty, then return active snapshot."""
        normalized = normalize_policy_payload(raw_policy)
        self._store.seed_initial_revision(normalized, change_note="initial-policy-seed", actor=actor)
        active = self._store.get_active_revision()
        assert active is not None
        snap = row_to_snapshot(active)
        self._notify_listeners(
            ConfigHashPropagationEvent(
                version=snap.version,
                config_hash=snap.config_hash,
                event_type="BOOTSTRAP",
                target_modules=tuple(sorted(self._listeners.keys())) or DEFAULT_TARGET_MODULES,
                snapshot=snap,
                broadcast_at=snap.created_at,
            )
        )
        return snap

    def seed_from_file(self, policy_path: Path | str, actor: str = "system") -> HazmatPolicySnapshot:
        """Load initial policy JSON from disk and seed WAL store if empty."""
        data = json.loads(Path(policy_path).read_text(encoding="utf-8"))
        return self.seed_from_dict(data, actor=actor)

    def current_snapshot(self) -> HazmatPolicySnapshot:
        """Return currently active HazmatPolicySnapshot."""
        row = self._store.get_active_revision()
        if row is None:
            return self.seed_from_dict(
                {
                    "circuit_breaker_open": False,
                    "default_hydrotest_cycle_years": {"inert": 5, "flammable": 3},
                    "embargo_rules": [],
                    "calibration_override": {"rrf_k": 60, "ips_eta": 0.65, "calibration_temperature": 0.85},
                }
            )
        return row_to_snapshot(row)

    def publish_with_optimistic_lock(
        self,
        expected_version: int,
        new_policy: dict[str, Any],
        change_note: str,
        actor: str,
        event_type: str = "PUBLISH",
    ) -> RulePublishResult:
        """Publish new policy version under BEGIN IMMEDIATE optimistic lock."""
        normalized = normalize_policy_payload(new_policy)
        targets = tuple(sorted(self._listeners.keys())) or DEFAULT_TARGET_MODULES
        rev, bcast = self._store.publish_revision_optimistic(
            expected_version=expected_version,
            payload=normalized,
            change_note=change_note,
            actor=actor,
            target_modules=targets,
            event_type=event_type,
        )
        snap = row_to_snapshot(rev)
        event = ConfigHashPropagationEvent(
            version=snap.version,
            config_hash=snap.config_hash,
            event_type=bcast.event_type,
            target_modules=targets,
            snapshot=snap,
            broadcast_at=bcast.broadcast_at,
        )
        propagated = self._notify_listeners(event)
        return RulePublishResult(snapshot=snap, broadcast=event, propagated_modules=propagated)

    def rollback_with_optimistic_lock(
        self,
        expected_version: int,
        target_version: int,
        actor: str,
    ) -> RulePublishResult:
        """Roll back to an earlier version under optimistic lock and re-broadcast config_hash."""
        targets = tuple(sorted(self._listeners.keys())) or DEFAULT_TARGET_MODULES
        rev, bcast = self._store.rollback_revision_optimistic(
            expected_version=expected_version,
            target_version=target_version,
            actor=actor,
            target_modules=targets,
        )
        snap = row_to_snapshot(rev)
        event = ConfigHashPropagationEvent(
            version=snap.version,
            config_hash=snap.config_hash,
            event_type="ROLLBACK",
            target_modules=targets,
            snapshot=snap,
            broadcast_at=bcast.broadcast_at,
        )
        propagated = self._notify_listeners(event)
        return RulePublishResult(snapshot=snap, broadcast=event, propagated_modules=propagated)

    def compute_payload_hash(self, raw_policy: dict[str, Any]) -> str:
        """Compute canonical SHA-256 config_hash for a policy dictionary."""
        return compute_canonical_hash(normalize_policy_payload(raw_policy))

    def _notify_listeners(self, event: ConfigHashPropagationEvent) -> tuple[str, ...]:
        notified: list[str] = []
        for mod_name in sorted(self._listeners.keys()):
            self._listeners[mod_name](event)
            notified.append(mod_name)
        return tuple(notified)
