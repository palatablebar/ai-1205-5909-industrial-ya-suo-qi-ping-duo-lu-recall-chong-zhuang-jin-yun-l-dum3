"""End-to-end adjudication: draft rejection, scoped embargo, ranking, atomic switch."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from gas_cylinder_recall.cli import GasCylinderPipeline, serialize_outcome
from gas_cylinder_recall.hazmat_rule_vault.contracts import PolicyDraftRejectedError
from gas_cylinder_recall.server import create_server


def _http_json(
    url: str,
    method: str = "GET",
    body: dict[str, object] | None = None,
) -> tuple[int, dict[str, object]]:
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


N2_QUERY = {
    "query_id": "Q-SCOPE-E2E",
    "raw_query": "6N 高纯氮气 47L CGA-580 15MPa",
    "target_depot": "SUZ-FAB1",
    "query_ts": "2026-12-05T10:00:00Z",
}


class TestScopedEmbargoEndToEnd(unittest.TestCase):
    """Full pipeline honors the adjudication rules and switches strategy atomically."""

    def test_rejection_lot_hold_ranking_and_atomic_switch(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            pipeline = GasCylinderPipeline(db_path=Path(tmpdir) / "scope_e2e.db")
            snap = pipeline.rule_vault.get_active_policy()

            # 1) A draft with a reversed window is hard-rejected; active version stays.
            bad_payload = snap.to_payload_dict()
            bad_payload["embargo_rules"] = [
                {
                    "rule_id": "EMB-BROKEN",
                    "depot_code": "SUZ-FAB1",
                    "species_code": "N2",
                    "hazard_class": "inert",
                    "effective_from_ts": "2026-12-20T00:00:00Z",
                    "effective_to_ts": "2026-12-01T00:00:00Z",
                    "reason_code": "BROKEN_WINDOW",
                }
            ]
            with self.assertRaises(PolicyDraftRejectedError):
                pipeline.publish_hazmat_policy(snap.version, bad_payload, "broken draft")
            self.assertEqual(pipeline.rule_vault.get_active_policy().version, snap.version)
            self.assertEqual(len(pipeline.rule_vault.list_rejections()), 1)

            # 2) Valid lot-scoped embargo publishes as one atomic versioned revision.
            good_payload = snap.to_payload_dict()
            good_payload["embargo_rules"] = list(good_payload["embargo_rules"]) + [
                {
                    "rule_id": "EMB-LOT-2610A",
                    "depot_code": "SUZ-FAB1",
                    "species_code": "N2",
                    "hazard_class": "inert",
                    "effective_from_ts": "2026-12-01T00:00:00Z",
                    "effective_to_ts": "2026-12-31T00:00:00Z",
                    "reason_code": "LOT_EMBARGO_HOLD",
                    "priority": 110,
                    "scope_type": "lot",
                    "scope_value": "LOT-2610A",
                }
            ]
            published = pipeline.publish_hazmat_policy(snap.version, good_payload, "lot hold publish")
            new_hash = published.snapshot.config_hash
            self.assertEqual(pipeline.hazmat_gate.active_config_hash, new_hash)
            self.assertEqual(pipeline.supply_journal.active_config_hash, new_hash)

            # 3) Recall reflects the lot hold and returns remaining cylinders sorted by IPS score.
            outcome, entry = pipeline.execute_recall(dict(N2_QUERY))
            serialized = serialize_outcome(outcome, entry)
            blocked_cylinders = {b["cylinder_id"] for b in serialized["blocked_intercepts"]}
            deliverable_cylinders = {d["cylinder_id"] for d in serialized["deliverable_pool"]}
            self.assertIn("CYL-SUZ-001", blocked_cylinders)  # lot LOT-2610A
            self.assertNotIn("CYL-SUZ-001", deliverable_cylinders)
            lot_block = next(
                b for b in serialized["blocked_intercepts"] if b["cylinder_id"] == "CYL-SUZ-001"
            )
            self.assertIn("LOT_EMBARGO_HOLD", lot_block["reason_codes"])
            scores = [c["ips_debiased_score"] for c in serialized["deliverable_pool"]]
            self.assertEqual(scores, sorted(scores, reverse=True))
            self.assertEqual(entry.config_hash, new_hash)

            # 4) Rollback switches recall and ledger back in a single hash transition.
            pipeline.rollback_hazmat_policy(
                expected_version=published.snapshot.version, target_version=1
            )
            restored_hash = pipeline.rule_vault.get_active_policy().config_hash
            self.assertEqual(pipeline.hazmat_gate.active_config_hash, restored_hash)
            self.assertEqual(pipeline.supply_journal.active_config_hash, restored_hash)
            outcome_restored, _ = pipeline.execute_recall(dict(N2_QUERY))
            restored_ids = {c.cylinder_id for c in outcome_restored.deliverable_pool}
            self.assertIn("CYL-SUZ-001", restored_ids)

    def test_http_conflict_and_rejection_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            srv = create_server(host="127.0.0.1", port=0, db_path=Path(tmpdir) / "http_scope.db")
            port = srv.server_address[1]
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"
                status, rejection = _http_json(
                    f"{base}/api/v1/gas/hazmat/publish",
                    method="POST",
                    body={
                        "expected_version": 1,
                        "policy": {
                            "default_hydrotest_cycle_years": {"inert": 5},
                            "embargo_rules": [
                                {
                                    "rule_id": "EMB-HTTP-BAD",
                                    "depot_code": "SUZ-FAB1",
                                    "species_code": "N2",
                                    "effective_from_ts": "2026-12-20T00:00:00Z",
                                    "effective_to_ts": "2026-12-01T00:00:00Z",
                                }
                            ],
                        },
                    },
                )
                self.assertEqual(status, 422)
                self.assertEqual(rejection["error"], "POLICY_DRAFT_REJECTED")
                self.assertTrue(rejection["issues"])

                st_rej, rej_list = _http_json(f"{base}/api/v1/gas/hazmat/rejections")
                self.assertEqual(st_rej, 200)
                self.assertEqual(rej_list["count"], 1)

                st_conf, conflicts = _http_json(f"{base}/api/v1/gas/hazmat/conflicts")
                self.assertEqual(st_conf, 200)
                # Seeded config carries one cross-dimension WUX-SPEC NH3 maintenance/valve overlap.
                self.assertGreaterEqual(conflicts["count"], 1)
                self.assertTrue(all(c["conflict_code"] == "RULE_WINDOW_OVERLAP" for c in conflicts["conflicts"]))
                self.assertTrue(all(c["winning_rule_id"] for c in conflicts["conflicts"]))
            finally:
                srv.shutdown()
                srv.server_close()
                thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
