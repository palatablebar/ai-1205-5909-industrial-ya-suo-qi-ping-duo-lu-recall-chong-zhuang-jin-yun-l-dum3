"""Order-invariant Union-Find alias merging and domain token parser."""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from typing import Iterable

from gas_cylinder_recall.gas_grade_decoder.contracts import AliasCluster, EquivalenceMergeReport

CANONICAL_PRIORITY_CODES: frozenset[str] = frozenset(
    {
        "N2",
        "AR",
        "HE",
        "H2",
        "O2",
        "CO2",
        "NH3",
        "CF4",
        "SIH4_MIX",
        "H2_AR_MIX",
        "4N",
        "5N",
        "5N5",
        "6N",
        "MIX",
        "8L",
        "40L",
        "47L",
        "50L",
        "CGA-580",
        "CGA-350",
        "CGA-540",
        "CGA-590",
        "DIN-477-6",
        "QF-2A",
    }
)

DEFAULT_ALIAS_PAIRS: tuple[tuple[str, str], ...] = (
    ("N2", "氮气"),
    ("N2", "高纯氮"),
    ("N2", "高纯氮气"),
    ("N2", "NITROGEN"),
    ("N2", "UHP-N2"),
    ("N2", "ELECTRONIC-N2"),
    ("AR", "氩气"),
    ("AR", "高纯氩"),
    ("AR", "高纯氩气"),
    ("AR", "ARGON"),
    ("AR", "UHP-AR"),
    ("HE", "氦气"),
    ("HE", "高纯氦"),
    ("HE", "高纯氦气"),
    ("HE", "超纯氦"),
    ("HE", "HELIUM"),
    ("H2", "氢气"),
    ("H2", "高纯氢"),
    ("H2", "高纯氢气"),
    ("H2", "电子级氢气"),
    ("H2", "HYDROGEN"),
    ("O2", "氧气"),
    ("O2", "高纯氧气"),
    ("O2", "OXYGEN"),
    ("CO2", "二氧化碳"),
    ("CO2", "高纯二氧化碳"),
    ("NH3", "氨气"),
    ("NH3", "高纯氨气"),
    ("CF4", "四氟化碳"),
    ("SIH4_MIX", "SIH4/N2"),
    ("SIH4_MIX", "100PPM-SIH4/N2"),
    ("SIH4_MIX", "SIH4"),
    ("H2_AR_MIX", "H2/AR"),
    ("H2_AR_MIX", "5%-H2/AR"),
    ("H2_AR_MIX", "混合标准气"),
    ("4N", "99.99%"),
    ("4N", "4.0"),
    ("5N", "99.999%"),
    ("5N", "5.0"),
    ("5N5", "99.9995%"),
    ("5N5", "5.5"),
    ("6N", "99.9999%"),
    ("6N", "6.0"),
    ("MIX", "混合气"),
    ("MIX", "标气"),
    ("MIX", "CALIBRATION-GAS"),
    ("8L", "8升"),
    ("40L", "40升"),
    ("47L", "47升"),
    ("50L", "50升"),
    ("CGA-580", "CGA580"),
    ("CGA-350", "CGA350"),
    ("CGA-540", "CGA540"),
    ("CGA-590", "CGA590"),
    ("DIN-477-6", "DIN477-6"),
    ("DIN-477-6", "DIN477"),
    ("QF-2A", "QF2A"),
    ("QF-2A", "QF-2"),
)

SPECIES_HAZARD_MAP: dict[str, str] = {
    "N2": "inert",
    "AR": "inert",
    "HE": "inert",
    "CO2": "inert",
    "CF4": "inert",
    "H2": "flammable",
    "H2_AR_MIX": "flammable",
    "O2": "oxidizer",
    "NH3": "corrosive",
    "SIH4_MIX": "toxic",
}


def normalize_surface_token(raw: str) -> str:
    """Normalize NFKC width, whitespace, and casing while preserving domain symbols."""
    cleaned = unicodedata.normalize("NFKC", raw).strip().upper()
    cleaned = re.sub(r"\s+", "-", cleaned)
    return cleaned


def _representative_rank(token: str) -> tuple[int, int, int, str]:
    """Deterministic representative ordering independent of merge sequence."""
    is_canonical = 0 if token in CANONICAL_PRIORITY_CODES else 1
    is_ascii = 0 if token.isascii() else 1
    return (is_canonical, is_ascii, len(token), token)


def _classify_token(rep: str) -> str:
    if rep in {"N2", "AR", "HE", "H2", "O2", "CO2", "NH3", "CF4", "SIH4_MIX", "H2_AR_MIX"}:
        return "species"
    if rep in {"4N", "5N", "5N5", "6N", "MIX"}:
        return "purity"
    if rep in {"8L", "40L", "47L", "50L"}:
        return "volume"
    if rep.startswith(("CGA-", "DIN-", "QF-")):
        return "valve"
    return "attribute"


class AliasEquivalenceUnionFind:
    """Disjoint-set structure with deterministic representative selection."""

    def __init__(self) -> None:
        self._parent: dict[str, str] = {}
        self._rank: dict[str, int] = {}

    def add(self, raw_token: str) -> str:
        """Insert normalized token into disjoint set if not already present."""
        token = normalize_surface_token(raw_token)
        if not token:
            return ""
        if token not in self._parent:
            self._parent[token] = token
            self._rank[token] = 0
        return token

    def find(self, token: str) -> str:
        """Find internal root with path halving."""
        norm = normalize_surface_token(token)
        if norm not in self._parent:
            return norm
        cur = norm
        while self._parent[cur] != cur:
            self._parent[cur] = self._parent[self._parent[cur]]
            cur = self._parent[cur]
        return cur

    def union(self, raw_a: str, raw_b: str) -> None:
        """Merge equivalence classes of two aliases."""
        a = self.add(raw_a)
        b = self.add(raw_b)
        if not a or not b:
            return
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return
        if self._rank[ra] < self._rank[rb]:
            ra, rb = rb, ra
        self._parent[rb] = ra
        if self._rank[ra] == self._rank[rb]:
            self._rank[ra] += 1

    def build_report(self) -> EquivalenceMergeReport:
        """Build order-invariant cluster report and alias->canonical lookup map."""
        groups: dict[str, list[str]] = defaultdict(list)
        for token in self._parent:
            groups[self.find(token)].append(token)

        clusters: list[AliasCluster] = []
        alias_map: dict[str, str] = {}
        for members in groups.values():
            sorted_members = tuple(sorted(members))
            rep = min(sorted_members, key=_representative_rank)
            cat = _classify_token(rep)
            clusters.append(AliasCluster(representative=rep, members=sorted_members, category=cat))
            for member in sorted_members:
                alias_map[member] = rep

        clusters.sort(key=lambda c: (c.category, c.representative))
        return EquivalenceMergeReport(
            clusters=tuple(clusters),
            alias_to_canonical=alias_map,
            total_aliases=len(alias_map),
            total_clusters=len(clusters),
        )


def merge_alias_pairs(pairs: Iterable[tuple[str, str]]) -> EquivalenceMergeReport:
    """Merge arbitrary iterable of alias pairs into deterministic equivalence classes."""
    uf = AliasEquivalenceUnionFind()
    for a, b in pairs:
        uf.union(a, b)
    return uf.build_report()


def tokenize_gas_text(raw_text: str) -> list[str]:
    """Extract normalized gas spec fragments including compound mixtures and valves."""
    norm = unicodedata.normalize("NFKC", raw_text).upper()
    compound_hits: list[str] = []
    if "SIH4/N2" in norm or "SIH4" in norm:
        compound_hits.append("SIH4/N2")
    if "H2/AR" in norm:
        compound_hits.append("H2/AR")

    raw_parts = re.findall(
        r"(?:CGA-?\d+|DIN-?\d+(?:-\d+)?|QF-?\d+[A-Z]?|99\.\d+%|\d+(?:\.\d+)?N\d*|\d+(?:\.\d+)?[升L]|"
        r"\d+(?:\.\d+)?MPA|[A-Z0-9]+(?:/[A-Z0-9]+)?|[\u4e00-\u9fff]+)",
        norm,
    )
    tokens: list[str] = list(compound_hits)
    for part in raw_parts:
        tokens.append(part)
        # Split mixed Chinese + alphanumeric suffixes like 高纯氮气 or 5N氮气
        for sub in re.findall(r"99\.\d+%|\d+N\d*|[A-Z]+\d*|\d+[升L]|[\u4e00-\u9fff]+", part):
            if sub != part:
                tokens.append(sub)
    return tokens
