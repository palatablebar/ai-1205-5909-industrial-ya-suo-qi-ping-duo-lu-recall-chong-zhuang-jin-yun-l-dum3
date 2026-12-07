"""Public service facade for gas grade equivalence decoding and query parsing."""

from __future__ import annotations

import re
from typing import Any, Iterable

from gas_cylinder_recall.gas_grade_decoder.contracts import (
    DecodedCylinderRecord,
    DecodedGasQuery,
    EquivalenceMergeReport,
)
from gas_cylinder_recall.gas_grade_decoder.grade_alias_parser import (
    DEFAULT_ALIAS_PAIRS,
    SPECIES_HAZARD_MAP,
    merge_alias_pairs,
    normalize_surface_token,
    tokenize_gas_text,
)

KNOWN_SPECIES_CODES: frozenset[str] = frozenset(SPECIES_HAZARD_MAP.keys())
KNOWN_PURITY_CODES: frozenset[str] = frozenset({"4N", "5N", "5N5", "6N", "MIX"})
KNOWN_VOLUME_CODES: frozenset[str] = frozenset({"8L", "40L", "47L", "50L"})
KNOWN_VALVE_CODES: frozenset[str] = frozenset(
    {"CGA-580", "CGA-350", "CGA-540", "CGA-590", "DIN-477-6", "QF-2A"}
)


class GasGradeDecoderService:
    """Decodes gas species, purity grades, cylinder volumes, and valve interfaces."""

    def __init__(self, extra_alias_pairs: Iterable[tuple[str, str]] = ()) -> None:
        all_pairs = list(DEFAULT_ALIAS_PAIRS) + list(extra_alias_pairs)
        self._report: EquivalenceMergeReport = merge_alias_pairs(all_pairs)

    @property
    def equivalence_report(self) -> EquivalenceMergeReport:
        """Return merged alias equivalence class report."""
        return self._report

    def register_alias_pairs(self, pairs: Iterable[tuple[str, str]]) -> EquivalenceMergeReport:
        """Rebuild equivalence classes deterministically with additional alias pairs."""
        existing_pairs: list[tuple[str, str]] = []
        for cluster in self._report.clusters:
            for member in cluster.members:
                existing_pairs.append((cluster.representative, member))
        existing_pairs.extend(pairs)
        self._report = merge_alias_pairs(existing_pairs)
        return self._report

    def canonicalize_token(self, raw_token: str) -> str:
        """Map a surface alias token to its canonical equivalence-class representative."""
        norm = normalize_surface_token(raw_token)
        if norm in self._report.alias_to_canonical:
            return self._report.alias_to_canonical[norm]
        # Fallback regex rules for numeric grades such as 5.0 / 6.0 / 99.999%
        if re.fullmatch(r"99\.9999%", norm):
            return "6N"
        if re.fullmatch(r"99\.9995%", norm):
            return "5N5"
        if re.fullmatch(r"99\.999%", norm):
            return "5N"
        if re.fullmatch(r"99\.99%", norm):
            return "4N"
        return norm

    def decode_text_attributes(self, raw_text: str) -> dict[str, Any]:
        """Extract canonical species, purity, volume, valve, and token set from raw text."""
        tokens = tokenize_gas_text(raw_text)
        mapped = [self.canonicalize_token(tok) for tok in tokens]
        dedup_tokens: list[str] = []
        seen: set[str] = set()
        for tok in mapped:
            if tok and tok not in seen:
                seen.add(tok)
                dedup_tokens.append(tok)

        species = next((t for t in dedup_tokens if t in KNOWN_SPECIES_CODES), "")
        purity = next((t for t in dedup_tokens if t in KNOWN_PURITY_CODES), "")
        volume = next((t for t in dedup_tokens if t in KNOWN_VOLUME_CODES), "")
        valve = next((t for t in dedup_tokens if t in KNOWN_VALVE_CODES), "")

        if not species and dedup_tokens:
            # Capture unrecognized exotic gas name if explicitly formatted
            species = "UNKNOWN"
        if not purity and species in {"SIH4_MIX", "H2_AR_MIX"}:
            purity = "MIX"

        pressure_match = re.search(r"(\d+(?:\.\d+)?)\s*MPA", raw_text.upper())
        parsed_pressure = float(pressure_match.group(1)) if pressure_match else 0.0

        return {
            "species_code": species or "UNKNOWN",
            "purity_code": purity or "UNSPECIFIED",
            "volume_code": volume or "UNSPECIFIED",
            "valve_code": valve or "UNSPECIFIED",
            "parsed_pressure_mpa": parsed_pressure,
            "canonical_tokens": tuple(sorted(dedup_tokens)),
            "known_species": species in KNOWN_SPECIES_CODES,
            "known_valve": valve in KNOWN_VALVE_CODES,
        }

    def decode_query(self, raw_query_payload: dict[str, Any]) -> DecodedGasQuery:
        """Decode a procurement query dictionary into canonical DecodedGasQuery."""
        raw_query = str(raw_query_payload.get("raw_query", ""))
        attrs = self.decode_text_attributes(raw_query)
        species_code = attrs["species_code"]
        hazard = SPECIES_HAZARD_MAP.get(species_code, str(raw_query_payload.get("hazard_class", "unknown")))
        req_pressure = float(raw_query_payload.get("requested_pressure_mpa") or attrs["parsed_pressure_mpa"] or 15.0)
        return DecodedGasQuery(
            query_id=str(raw_query_payload.get("query_id", "Q-ANON")),
            raw_query=raw_query,
            target_depot=str(raw_query_payload.get("target_depot", "ALL")),
            species_code=species_code,
            purity_code=attrs["purity_code"],
            volume_code=attrs["volume_code"],
            valve_code=attrs["valve_code"],
            requested_pressure_mpa=req_pressure,
            hazard_class=hazard,
            query_ts=str(raw_query_payload.get("query_ts", "2026-12-05T00:00:00Z")),
            canonical_tokens=attrs["canonical_tokens"],
            known_species=attrs["known_species"],
            known_valve=attrs["known_valve"],
            top_k=int(raw_query_payload.get("top_k", 5)),
        )

    def decode_cylinder(self, item: dict[str, Any]) -> DecodedCylinderRecord:
        """Decode a raw inventory cylinder record into canonical DecodedCylinderRecord."""
        combined_text = " ".join(
            [
                str(item.get("species_label", "")),
                str(item.get("purity_label", "")),
                str(item.get("volume_label", "")),
                str(item.get("valve_label", "")),
            ]
        )
        attrs = self.decode_text_attributes(combined_text)
        species_code = attrs["species_code"]
        purity_code = self.canonicalize_token(str(item.get("purity_label", "")))
        if purity_code not in KNOWN_PURITY_CODES:
            purity_code = attrs["purity_code"]
        volume_code = self.canonicalize_token(str(item.get("volume_label", "")))
        if volume_code not in KNOWN_VOLUME_CODES:
            volume_code = attrs["volume_code"]
        valve_code = self.canonicalize_token(str(item.get("valve_label", "")))
        if valve_code not in KNOWN_VALVE_CODES:
            valve_code = attrs["valve_code"]

        hazard = str(item.get("hazard_class") or SPECIES_HAZARD_MAP.get(species_code, "inert"))
        canonical_tokens = tuple(
            sorted({species_code, purity_code, volume_code, valve_code, hazard.upper(), *attrs["canonical_tokens"]})
        )
        return DecodedCylinderRecord(
            cylinder_id=str(item["cylinder_id"]),
            lot_code=str(item.get("lot_code", "")),
            depot_code=str(item.get("depot_code", "")),
            species_code=species_code,
            purity_code=purity_code,
            volume_code=volume_code,
            valve_code=valve_code,
            working_pressure_mpa=float(item.get("working_pressure_mpa", 15.0)),
            hazard_class=hazard,
            last_hydrotest_ts=str(item["last_hydrotest_ts"]),
            next_hydrotest_due_ts=str(item["next_hydrotest_due_ts"]),
            historical_exposure_pos=int(item.get("historical_exposure_pos", 1)),
            historical_click_rate=float(item.get("historical_click_rate", 0.3)),
            canonical_tokens=canonical_tokens,
            raw_species_label=str(item.get("species_label", "")),
            raw_valve_label=str(item.get("valve_label", "")),
        )
