"""Command-line entrypoint and 7-module pipeline orchestrator for gas_cylinder_recall."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from gas_cylinder_recall.core.gas_wal_store import StaleRuleVersionError
from gas_cylinder_recall.cylinder_rrf_merger.contracts import MergedRecallOutcome
from gas_cylinder_recall.cylinder_rrf_merger.service import CylinderRrfMergerService
from gas_cylinder_recall.gas_grade_decoder.contracts import DecodedCylinderRecord
from gas_cylinder_recall.gas_grade_decoder.service import GasGradeDecoderService
from gas_cylinder_recall.gas_supply_journal.contracts import SupplyJournalEntry
from gas_cylinder_recall.gas_supply_journal.service import GasSupplyJournalService
from gas_cylinder_recall.hazmat_rule_vault.contracts import RulePublishResult
from gas_cylinder_recall.hazmat_rule_vault.service import HazmatRuleVaultService
from gas_cylinder_recall.hydrotest_hazmat_gate.service import HydrotestHazmatGateService
from gas_cylinder_recall.purity_sparse_recall.service import PuritySparseRecallService
from gas_cylinder_recall.valve_dense_recall.service import ValveDenseRecallService


def resolve_project_root() -> Path:
    """Locate repository root containing configs/ and sample_data/."""
    here = Path(__file__).resolve()
    for parent in (here.parent.parent.parent, Path.cwd()):
        if (parent / "configs").is_dir() and (parent / "sample_data").is_dir():
            return parent
    return Path.cwd()


class GasCylinderPipeline:
    """DAG orchestrator connecting all 7 independent subsystems."""

    def __init__(
        self,
        db_path: str | Path,
        config_dir: Path | None = None,
        data_dir: Path | None = None,
    ) -> None:
        root = resolve_project_root()
        self.config_dir = config_dir or (root / "configs")
        self.data_dir = data_dir or (root / "sample_data")

        defaults = json.loads((self.config_dir / "gas_recall_defaults.json").read_text(encoding="utf-8"))

        self.decoder = GasGradeDecoderService()
        self.sparse_recall = PuritySparseRecallService.from_config_dict(defaults.get("sparse_recall", {}))
        self.dense_recall = ValveDenseRecallService.from_config_dict(defaults.get("dense_recall", {}))
        self.rule_vault = HazmatRuleVaultService(db_path=db_path)
        self.hazmat_gate = HydrotestHazmatGateService()
        self.rrf_merger = CylinderRrfMergerService.from_config_dict(defaults.get("rrf_merger", {}))
        self.supply_journal = GasSupplyJournalService(db_path=db_path)

        # Register  config_hash propagation across >= 3 downstream modules
        self.rule_vault.register_downstream_listener("hydrotest_hazmat_gate", self.hazmat_gate.on_config_hash_event)
        self.rule_vault.register_downstream_listener("cylinder_rrf_merger", self.rrf_merger.on_config_hash_event)
        self.rule_vault.register_downstream_listener("gas_supply_journal", self.supply_journal.on_config_hash_event)

        policy_file = self.config_dir / "hazmat_policies.json"
        if policy_file.exists():
            self.rule_vault.bootstrap_from_file(policy_file)
        else:
            snap = self.rule_vault.get_active_policy()
            self.hazmat_gate.sync_policy(snap)
            self.rrf_merger.sync_policy(snap)
            self.supply_journal.sync_policy(snap)

        self.catalog: dict[str, DecodedCylinderRecord] = {}
        inventory_file = self.data_dir / "cylinder_inventory.json"
        if inventory_file.exists():
            raw_inventory = json.loads(inventory_file.read_text(encoding="utf-8"))
            self.load_inventory(raw_inventory)

    def load_inventory(self, raw_cylinders: list[dict[str, Any]]) -> int:
        """Decode inventory and rebuild sparse + dense recall indexes."""
        decoded = [self.decoder.decode_cylinder(item) for item in raw_cylinders]
        self.catalog = {rec.cylinder_id: rec for rec in decoded}
        self.sparse_recall.build_index(decoded)
        self.dense_recall.build_index(decoded)
        return len(decoded)

    def execute_recall(self, query_payload: dict[str, Any]) -> tuple[MergedRecallOutcome, SupplyJournalEntry]:
        """Run full 7-module recall, compliance gate, RRF+IPS merge, and WAL journal."""
        decoded_query = self.decoder.decode_query(query_payload)
        sparse_hits = self.sparse_recall.recall(decoded_query)
        dense_hits = self.dense_recall.recall(decoded_query)

        candidate_ids = sorted({h.cylinder_id for h in sparse_hits} | {h.cylinder_id for h in dense_hits})
        candidate_records = [self.catalog[cid] for cid in candidate_ids if cid in self.catalog]
        active_hash = self.rule_vault.get_active_policy().config_hash

        batch_compliance = self.hazmat_gate.evaluate_batch(
            candidate_records,
            query_ts=decoded_query.query_ts,
            expected_config_hash=active_hash,
        )
        outcome = self.rrf_merger.merge(
            query=decoded_query,
            sparse_hits=sparse_hits,
            dense_hits=dense_hits,
            catalog=self.catalog,
            verdicts=batch_compliance.verdicts,
            use_cache=False,
        )
        journal_entry = self.supply_journal.record_outcome(outcome, strict_hash_check=True)
        return outcome, journal_entry

    def publish_hazmat_policy(
        self,
        expected_version: int,
        new_policy: dict[str, Any],
        change_note: str,
        actor: str = "cli-operator",
    ) -> RulePublishResult:
        """Publish updated hazmat rules with optimistic locking and hash broadcast."""
        return self.rule_vault.publish_policy(
            expected_version=expected_version,
            new_policy=new_policy,
            change_note=change_note,
            actor=actor,
        )

    def rollback_hazmat_policy(
        self,
        expected_version: int,
        target_version: int,
        actor: str = "cli-operator",
    ) -> RulePublishResult:
        """Roll back hazmat policy version with optimistic lock and hash broadcast."""
        return self.rule_vault.rollback_policy(
            expected_version=expected_version,
            target_version=target_version,
            actor=actor,
        )


def serialize_outcome(outcome: MergedRecallOutcome, entry: SupplyJournalEntry) -> dict[str, Any]:
    """Convert outcome + journal entry to structured JSON dictionary."""
    return {
        "query_id": outcome.query_id,
        "status_code": outcome.status_code,
        "config_hash": outcome.config_hash,
        "rule_version": outcome.rule_version,
        "ood_rejected": outcome.ood_rejected,
        "free_energy": outcome.free_energy,
        "total_candidates_evaluated": outcome.total_candidates_evaluated,
        "deliverable_count": len(outcome.deliverable_pool),
        "blocked_count": len(outcome.blocked_intercepts),
        "ndcg_at_k": outcome.ndcg_at_k,
        "conservation_ok": entry.conservation_ok,
        "journal_entry_id": entry.entry_id,
        "deliverable_pool": [
            {
                "cylinder_id": c.cylinder_id,
                "depot_code": c.depot_code,
                "species_code": c.species_code,
                "purity_code": c.purity_code,
                "volume_code": c.volume_code,
                "valve_code": c.valve_code,
                "sparse_rank": c.sparse_rank,
                "dense_rank": c.dense_rank,
                "rrf_base_score": c.rrf_base_score,
                "ips_debiased_score": c.ips_debiased_score,
                "calibrated_prob": c.calibrated_prob,
                "reason_codes": list(c.reason_codes),
            }
            for c in outcome.deliverable_pool
        ],
        "blocked_intercepts": [
            {
                "cylinder_id": c.cylinder_id,
                "depot_code": c.depot_code,
                "species_code": c.species_code,
                "reason_codes": list(c.reason_codes),
                "overlap_flags": list(c.overlap_flags),
            }
            for c in outcome.blocked_intercepts
        ],
    }


def run_demo_command(db_path: str | None = None) -> dict[str, Any]:
    """Run standard procurement query suite against sample cylinder inventory."""
    root = resolve_project_root()
    queries = json.loads((root / "sample_data" / "gas_procurement_queries.json").read_text(encoding="utf-8"))

    if db_path:
        pipeline = GasCylinderPipeline(db_path=db_path)
        results = [serialize_outcome(*pipeline.execute_recall(q)) for q in queries]
        snap = pipeline.rule_vault.get_active_policy()
        return {
            "mode": "demo",
            "rule_version": snap.version,
            "config_hash": snap.config_hash,
            "wal_mode": pipeline.rule_vault.store.journal_mode(),
            "query_count": len(results),
            "results": results,
        }

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_db = Path(tmpdir) / "demo.db"
        pipeline = GasCylinderPipeline(db_path=tmp_db)
        results = [serialize_outcome(*pipeline.execute_recall(q)) for q in queries]
        snap = pipeline.rule_vault.get_active_policy()
        return {
            "mode": "demo",
            "rule_version": snap.version,
            "config_hash": snap.config_hash,
            "wal_mode": pipeline.rule_vault.store.journal_mode(),
            "query_count": len(results),
            "results": results,
        }


def run_degraded_command(db_path: str | None = None) -> dict[str, Any]:
    """Run dirty/degraded edge cases including boundary expiry, overlap, and OOD queries."""
    root = resolve_project_root()
    dirty = json.loads((root / "sample_data" / "dirty_cylinder_hazmat.json").read_text(encoding="utf-8"))

    def _execute_in_db(target_db: str | Path) -> dict[str, Any]:
        pipeline = GasCylinderPipeline(db_path=target_db)
        # Check alias permutation invariance
        alias_case = dirty["alias_permutation_cases"][0]
        pairs_fwd = [tuple(p) for p in alias_case["pairs_forward"]]
        pairs_rev = list(reversed(pairs_fwd))
        canon_fwd = pipeline.decoder.decode_text_attributes(alias_case["query"])
        from gas_cylinder_recall.gas_grade_decoder.service import GasGradeDecoderService

        dec_rev = GasGradeDecoderService(extra_alias_pairs=pairs_rev)
        canon_rev = dec_rev.decode_text_attributes(alias_case["query"])

        # Publish overlapping embargo rule test ( +  + )
        base_policy = pipeline.rule_vault.get_active_policy()
        merged_rules = [r.to_dict() for r in base_policy.embargo_rules] + list(dirty["overlapping_embargo_rules"])
        pub_res = pipeline.publish_hazmat_policy(
            expected_version=base_policy.version,
            new_policy={
                "circuit_breaker_open": False,
                "default_hydrotest_cycle_years": dict(base_policy.default_hydrotest_cycle_years),
                "embargo_rules": merged_rules,
                "calibration_override": dict(base_policy.calibration_override),
            },
            change_note="inject-overlapping-embargo-check",
            actor="degraded-runner",
        )

        # Boundary hydrotest evaluation
        b_case = dirty["boundary_hydrotest_cases"][0]
        b_cyl = pipeline.catalog[b_case["cylinder_id"]]
        b_verdict = pipeline.hazmat_gate.evaluate_cylinder(
            b_cyl,
            query_ts=b_case["query_ts"],
            expected_config_hash=pub_res.snapshot.config_hash,
        )

        # Degraded OOD / empty / all-blocked queries
        degraded_results = [
            serialize_outcome(*pipeline.execute_recall(dq)) for dq in dirty["degraded_queries"]
        ]
        return {
            "mode": "degraded",
            "rule_version": pub_res.snapshot.version,
            "config_hash": pub_res.snapshot.config_hash,
            "propagated_modules": list(pub_res.propagated_modules),
            "alias_order_invariant": canon_fwd == canon_rev,
            "boundary_hydrotest": {
                "cylinder_id": b_verdict.cylinder_id,
                "deliverable": b_verdict.deliverable,
                "reason_codes": list(b_verdict.reason_codes),
            },
            "degraded_queries": degraded_results,
        }

    if db_path:
        return _execute_in_db(db_path)

    with tempfile.TemporaryDirectory() as tmpdir:
        return _execute_in_db(Path(tmpdir) / "degraded.db")


def build_parser() -> argparse.ArgumentParser:
    """Create CLI argument parser with demo, degraded, search-cylinders, and publish-hazmat."""
    parser = argparse.ArgumentParser(
        prog="gas-cylinder-recall",
        description="Industrial compressed gas cylinder multi-path recall and filling embargo CLI",
    )
    parser.add_argument("--db", default="", help="Optional SQLite WAL database path")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run sample procurement queries and output JSON")
    sub.add_parser("degraded", help="Run dirty/degraded edge cases and output JSON")

    p_search = sub.add_parser("search-cylinders", help="Recall cylinders for a custom query")
    p_search.add_argument("--query", required=True, help="Raw gas procurement specification")
    p_search.add_argument("--depot", default="SUZ-FAB1", help="Target warehouse/depot code")
    p_search.add_argument("--pressure", type=float, default=15.0, help="Requested pressure in MPa")
    p_search.add_argument("--ts", default="2026-12-05T10:00:00Z", help="UTC evaluation timestamp")
    p_search.add_argument("--top-k", type=int, default=5, help="Max deliverable results")

    p_pub = sub.add_parser("publish-hazmat", help="Publish hazmat policy update with optimistic lock")
    p_pub.add_argument("--expected-version", type=int, required=True, help="Expected current rule version")
    p_pub.add_argument("--policy-json", required=True, help="Path to new hazmat policy JSON")
    p_pub.add_argument("--note", default="cli-policy-update", help="Change note")
    p_pub.add_argument("--actor", default="cli-operator", help="Operator identifier")

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI main entrypoint."""
    parser = build_parser()
    args = parser.parse_args(argv)
    db_opt = args.db or os.environ.get("GAS_DB_PATH", "")

    if args.command == "demo":
        print(json.dumps(run_demo_command(args.db or None), indent=2, ensure_ascii=False))
        return 0

    if args.command == "degraded":
        print(json.dumps(run_degraded_command(args.db or None), indent=2, ensure_ascii=False))
        return 0

    target_db = db_opt or str(Path(tempfile.gettempdir()) / "gas_cylinder_cli.db")
    pipeline = GasCylinderPipeline(db_path=target_db)

    if args.command == "search-cylinders":
        outcome, entry = pipeline.execute_recall(
            {
                "query_id": "Q-CLI-001",
                "raw_query": args.query,
                "target_depot": args.depot,
                "requested_pressure_mpa": args.pressure,
                "query_ts": args.ts,
                "top_k": args.top_k,
            }
        )
        print(json.dumps(serialize_outcome(outcome, entry), indent=2, ensure_ascii=False))
        return 0

    if args.command == "publish-hazmat":
        policy_data = json.loads(Path(args.policy_json).read_text(encoding="utf-8"))
        try:
            res = pipeline.publish_hazmat_policy(
                expected_version=args.expected_version,
                new_policy=policy_data,
                change_note=args.note,
                actor=args.actor,
            )
        except StaleRuleVersionError as exc:
            print(json.dumps({"error": "STALE_VERSION", "detail": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        print(
            json.dumps(
                {
                    "status": "published",
                    "version": res.snapshot.version,
                    "config_hash": res.snapshot.config_hash,
                    "propagated_modules": list(res.propagated_modules),
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
