"""Data contracts for gas grade alias equivalence merging and query decoding."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class AliasCluster:
    """Canonical equivalence class of gas grade, purity, or fitting aliases."""

    representative: str
    members: tuple[str, ...]
    category: str


@dataclass(frozen=True)
class EquivalenceMergeReport:
    """Deterministic summary of merged alias equivalence classes."""

    clusters: tuple[AliasCluster, ...]
    alias_to_canonical: dict[str, str]
    total_aliases: int
    total_clusters: int


@dataclass(frozen=True)
class DecodedGasQuery:
    """Normalized industrial compressed gas procurement query."""

    query_id: str
    raw_query: str
    target_depot: str
    species_code: str
    purity_code: str
    volume_code: str
    valve_code: str
    requested_pressure_mpa: float
    hazard_class: str
    query_ts: str
    canonical_tokens: tuple[str, ...] = field(default_factory=tuple)
    known_species: bool = True
    known_valve: bool = True
    top_k: int = 5


@dataclass(frozen=True)
class DecodedCylinderRecord:
    """Normalized gas cylinder inventory item with canonical codes."""

    cylinder_id: str
    lot_code: str
    depot_code: str
    species_code: str
    purity_code: str
    volume_code: str
    valve_code: str
    working_pressure_mpa: float
    hazard_class: str
    last_hydrotest_ts: str
    next_hydrotest_due_ts: str
    historical_exposure_pos: int
    historical_click_rate: float
    canonical_tokens: tuple[str, ...] = field(default_factory=tuple)
    raw_species_label: str = ""
    raw_valve_label: str = ""

    def to_summary_dict(self) -> dict[str, object]:
        """Serialize core cylinder attributes for downstream reports."""
        return {
            "cylinder_id": self.cylinder_id,
            "lot_code": self.lot_code,
            "depot_code": self.depot_code,
            "species_code": self.species_code,
            "purity_code": self.purity_code,
            "volume_code": self.volume_code,
            "valve_code": self.valve_code,
            "working_pressure_mpa": self.working_pressure_mpa,
            "hazard_class": self.hazard_class,
        }
