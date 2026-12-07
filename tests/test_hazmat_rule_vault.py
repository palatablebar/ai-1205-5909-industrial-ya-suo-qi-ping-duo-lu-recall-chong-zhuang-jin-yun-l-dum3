"""Independent unit tests for M6 hazmat_rule_vault."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from gas_cylinder_recall.core.gas_wal_store import RuleNotFoundError, StaleRuleVersionError
from gas_cylinder_recall.hazmat_rule_vault.contracts import ConfigHashPropagationEvent
from gas_cylinder_recall.hazmat_rule_vault.service import HazmatRuleVaultService


def _base_policy(extra_rule_id: str | None = None) -> dict[str, object]:
    rules = [
        {
            "rule_id": "EMB-SHA-H2",
            "depot_code": "SHA-CHEM",
            "species_code": "H2",
            "hazard_class": "flammable",
            "effective_from_ts": "2026-10-01T00:00:00Z",
            "effective_to_ts": "2026-12-31T23:59:59Z",
            "reason_code": "FLAMMABLE_HOLD",
            "priority": 100,
        }
    ]
    if extra_rule_id:
        rules.append(
            {
                "rule_id": extra_rule_id,
                "depot_code": "SUZ-FAB1",
                "species_code": "N2",
                "hazard_class": "inert",
                "effective_from_ts": "2026-12-01T00:00:00Z",
                "effective_to_ts": "2026-12-20T00:00:00Z",
                "reason_code": "FAB_SHUTDOWN",
                "priority": 90,
            }
        )
    return {
        "circuit_breaker_open": False,
        "default_hydrotest_cycle_years": {"inert": 5, "flammable": 3},
        "embargo_rules": rules,
        "calibration_override": {"rrf_k": 60, "calibration_temperature": 0.85},
    }


class TestHazmatRuleVault(unittest.TestCase):
    """SQLite WAL optimistic locking and config_hash propagation tests."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "vault_test.db"
        self.vault = HazmatRuleVaultService(self.db_path)
        self.init_snap = self.vault.bootstrap_from_dict(_base_policy())

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_wal_journal_mode_enabled(self) -> None:
        """Verify SQLite store activates WAL journal mode on initialization."""
        self.assertEqual(self.vault.store.journal_mode(), "wal")
        self.assertEqual(self.init_snap.version, 1)

    def test_optimistic_lock_rejects_stale_version(self) -> None:
        """Stale expected_version publish is rejected without overwriting newer revision."""
        res_v2 = self.vault.publish_policy(
            expected_version=1,
            new_policy=_base_policy("EMB-V2"),
            change_note="add suz embargo",
            actor="officer-a",
        )
        self.assertEqual(res_v2.snapshot.version, 2)

        with self.assertRaises(StaleRuleVersionError) as ctx:
            self.vault.publish_policy(
                expected_version=1,
                new_policy=_base_policy("EMB-STALE"),
                change_note="stale write",
                actor="officer-b",
            )
        self.assertEqual(ctx.exception.expected_version, 1)
        self.assertEqual(ctx.exception.actual_version, 2)
        self.assertEqual(self.vault.get_active_policy().version, 2)

    def test_publish_broadcasts_config_hash_to_subscribers(self) -> None:
        """Publishing new policy broadcasts new config_hash to >=3 downstream listeners."""
        received: dict[str, list[ConfigHashPropagationEvent]] = {
            "hydrotest_hazmat_gate": [],
            "cylinder_rrf_merger": [],
            "gas_supply_journal": [],
        }
        for mod_name in received:
            self.vault.register_downstream_listener(
                mod_name,
                lambda ev, name=mod_name: received[name].append(ev),
            )

        res = self.vault.publish_policy(
            expected_version=1,
            new_policy=_base_policy("EMB-HASH-CHECK"),
            change_note="broadcast test",
            actor="officer-a",
        )
        self.assertNotEqual(res.snapshot.config_hash, self.init_snap.config_hash)
        self.assertEqual(len(res.propagated_modules), 3)
        for mod_name, events in received.items():
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].config_hash, res.snapshot.config_hash)
            self.assertEqual(events[0].version, 2)

        history = self.vault.list_broadcast_history()
        self.assertGreaterEqual(len(history), 1)
        self.assertEqual(history[0].config_hash, res.snapshot.config_hash)

    def test_rollback_restores_prior_config_hash_and_broadcasts(self) -> None:
        """Verify rollback restores target version hash and notifies downstream listeners."""
        events: list[ConfigHashPropagationEvent] = []
        self.vault.register_downstream_listener("hydrotest_hazmat_gate", events.append)
        self.vault.publish_policy(1, _base_policy("EMB-TEMP"), "temp rule")
        rb = self.vault.rollback_policy(expected_version=2, target_version=1, actor="supervisor")

        self.assertEqual(rb.snapshot.version, 1)
        self.assertEqual(rb.snapshot.config_hash, self.init_snap.config_hash)
        self.assertEqual(events[-1].event_type, "ROLLBACK")
        self.assertEqual(events[-1].config_hash, self.init_snap.config_hash)

    def test_circuit_breaker_creates_new_version_and_hash(self) -> None:
        """Verify tripping circuit breaker increments version and changes config_hash."""
        events: list[ConfigHashPropagationEvent] = []
        self.vault.register_downstream_listener("cylinder_rrf_merger", events.append)
        cb = self.vault.trip_circuit_breaker(expected_version=1, reason="depot leak alert")
        self.assertTrue(cb.snapshot.circuit_breaker_open)
        self.assertEqual(cb.snapshot.version, 2)
        self.assertNotEqual(cb.snapshot.config_hash, self.init_snap.config_hash)
        self.assertEqual(events[-1].event_type, "CIRCUIT_BREAK")

    def test_rollback_missing_version_raises_not_found(self) -> None:
        """Verify rolling back to non-existent version raises RuleNotFoundError."""
        with self.assertRaises(RuleNotFoundError):
            self.vault.rollback_policy(expected_version=1, target_version=99, actor="supervisor")


if __name__ == "__main__":
    unittest.main()
