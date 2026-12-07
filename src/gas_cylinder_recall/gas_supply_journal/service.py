"""Public service facade for supply reconciliation journal and atomic JSON export."""

from __future__ import annotations

from pathlib import Path

from gas_cylinder_recall.core.gas_wal_store import GasWalStore
from gas_cylinder_recall.cylinder_rrf_merger.contracts import MergedRecallOutcome
from gas_cylinder_recall.gas_supply_journal.contracts import (
    JournalExportResult,
    JournalHashMismatchError,
    SupplyJournalEntry,
)
from gas_cylinder_recall.gas_supply_journal.supply_audit import SupplyJournalLedger
from gas_cylinder_recall.hazmat_rule_vault.contracts import (
    ConfigHashPropagationEvent,
    HazmatPolicySnapshot,
)


class GasSupplyJournalService:
    """Records deliverable/blocked recall outcomes bound to active config_hash."""

    def __init__(self, db_path: str | Path, active_config_hash: str = "", active_rule_version: int = 0) -> None:
        self._store = GasWalStore(db_path)
        self._ledger = SupplyJournalLedger(self._store)
        self._active_config_hash = active_config_hash
        self._active_rule_version = active_rule_version
        self._recent_in_memory_cache: list[dict[str, object]] = []

    @property
    def active_config_hash(self) -> str:
        """Return currently bound config_hash."""
        return self._active_config_hash

    @property
    def active_rule_version(self) -> int:
        """Return currently bound rule version."""
        return self._active_rule_version

    @property
    def cache_size(self) -> int:
        """Return number of cached entries (cleared on config_hash broadcast)."""
        return len(self._recent_in_memory_cache)

    def sync_policy(self, snapshot: HazmatPolicySnapshot) -> str:
        """Invalidate in-memory cache when config_hash changes and bind active hash."""
        if snapshot.config_hash != self._active_config_hash:
            self._recent_in_memory_cache.clear()
            self._active_config_hash = snapshot.config_hash
            self._active_rule_version = snapshot.version
        return self._active_config_hash

    def on_config_hash_event(self, event: ConfigHashPropagationEvent) -> None:
        """Listener hook subscribed to hazmat_rule_vault config_hash broadcasts."""
        self.sync_policy(event.snapshot)

    def record_outcome(
        self,
        outcome: MergedRecallOutcome,
        strict_hash_check: bool = True,
    ) -> SupplyJournalEntry:
        """Record MergedRecallOutcome to WAL journal after verifying active config_hash."""
        if strict_hash_check and self._active_config_hash and outcome.config_hash != self._active_config_hash:
            raise JournalHashMismatchError(
                outcome_hash=outcome.config_hash,
                active_hash=self._active_config_hash,
            )
        entry = self._ledger.record(outcome)
        self._recent_in_memory_cache.insert(0, entry.to_dict())
        self._recent_in_memory_cache = self._recent_in_memory_cache[:50]
        return entry

    def get_recent_entries(self, limit: int = 20) -> list[dict[str, object]]:
        """Retrieve recent journal entries from SQLite WAL."""
        return self._ledger.recent_entries(limit=limit)

    def export_snapshot(self, output_path: Path | str, limit: int = 50) -> JournalExportResult:
        """Atomically export recent journal entries to JSON file."""
        entries = self.get_recent_entries(limit=limit)
        return self._ledger.export_atomic_snapshot(
            output_path=output_path,
            entries=entries,
            active_config_hash=self._active_config_hash,
            active_rule_version=self._active_rule_version,
        )
