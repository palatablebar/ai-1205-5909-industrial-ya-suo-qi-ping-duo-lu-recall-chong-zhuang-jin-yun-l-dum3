"""Standard-library ThreadingHTTPServer exposing gas cylinder recall & hazmat APIs."""

from __future__ import annotations

import argparse
import json
import os
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from gas_cylinder_recall.cli import GasCylinderPipeline, serialize_outcome
from gas_cylinder_recall.core.gas_wal_store import RuleNotFoundError, StaleRuleVersionError
from gas_cylinder_recall.hazmat_rule_vault.contracts import PolicyDraftRejectedError

REGISTERED_ROUTES: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Liveness, WAL mode, and active config_hash"},
    {"method": "GET", "path": "/routes", "summary": "List all registered HTTP JSON endpoints"},
    {"method": "POST", "path": "/api/v1/gas/recall", "summary": "Execute multi-path recall and hazmat gate"},
    {
        "method": "POST",
        "path": "/api/v1/gas/hazmat/publish",
        "summary": "Publish hazmat embargo rules with optimistic lock and draft validation",
    },
    {
        "method": "POST",
        "path": "/api/v1/gas/hazmat/rollback",
        "summary": "Roll back hazmat embargo rules to prior version",
    },
    {"method": "GET", "path": "/api/v1/gas/journal/recent", "summary": "Fetch recent supply audit entries"},
    {
        "method": "GET",
        "path": "/api/v1/gas/hazmat/conflicts",
        "summary": "List wildcard/exact/lot/valve embargo conflicts of the active version",
    },
    {
        "method": "GET",
        "path": "/api/v1/gas/hazmat/rejections",
        "summary": "List hard-rejected policy drafts with structural validation issues",
    },
)


class GasRecallHttpServer(ThreadingHTTPServer):
    """ThreadingHTTPServer carrying shared GasCylinderPipeline and request lock."""

    def __init__(self, server_address: tuple[str, int], pipeline: GasCylinderPipeline) -> None:
        self.pipeline = pipeline
        self.state_lock = threading.RLock()
        super().__init__(server_address, GasRecallRequestHandler)


class GasRecallRequestHandler(BaseHTTPRequestHandler):
    """JSON HTTP request handler for gas_cylinder_recall."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        """Suppress noisy stderr request logs during embedded test runs."""
        return

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        server: GasRecallHttpServer = self.server  # type: ignore[assignment]

        if parsed.path == "/healthz":
            with server.state_lock:
                snap = server.pipeline.rule_vault.get_active_policy()
                wal_mode = server.pipeline.rule_vault.store.journal_mode()
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "service": "gas-cylinder-recall",
                    "rule_version": snap.version,
                    "config_hash": snap.config_hash,
                    "wal_mode": wal_mode,
                    "inventory_size": len(server.pipeline.catalog),
                },
            )
            return

        if parsed.path == "/routes":
            self._send_json(HTTPStatus.OK, {"routes": list(REGISTERED_ROUTES)})
            return

        if parsed.path == "/api/v1/gas/journal/recent":
            qs = parse_qs(parsed.query)
            limit = int(qs.get("limit", ["20"])[0])
            with server.state_lock:
                entries = server.pipeline.supply_journal.get_recent_entries(limit=limit)
                snap = server.pipeline.rule_vault.get_active_policy()
            self._send_json(
                HTTPStatus.OK,
                {
                    "rule_version": snap.version,
                    "config_hash": snap.config_hash,
                    "count": len(entries),
                    "entries": entries,
                },
            )
            return

        if parsed.path == "/api/v1/gas/hazmat/conflicts":
            with server.state_lock:
                snap = server.pipeline.rule_vault.get_active_policy()
                conflicts = [c.to_dict() for c in server.pipeline.rule_vault.list_active_conflicts()]
            self._send_json(
                HTTPStatus.OK,
                {
                    "rule_version": snap.version,
                    "config_hash": snap.config_hash,
                    "count": len(conflicts),
                    "conflicts": conflicts,
                },
            )
            return

        if parsed.path == "/api/v1/gas/hazmat/rejections":
            qs = parse_qs(parsed.query)
            limit = int(qs.get("limit", ["20"])[0])
            with server.state_lock:
                rejections = server.pipeline.rule_vault.list_rejections(limit=limit)
            self._send_json(
                HTTPStatus.OK,
                {"count": len(rejections), "rejections": rejections},
            )
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND", "path": parsed.path})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        server: GasRecallHttpServer = self.server  # type: ignore[assignment]

        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "INVALID_JSON", "detail": str(exc)})
            return

        if parsed.path == "/api/v1/gas/recall":
            try:
                with server.state_lock:
                    outcome, entry = server.pipeline.execute_recall(body)
                self._send_json(HTTPStatus.OK, serialize_outcome(outcome, entry))
            except Exception as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "RECALL_FAILED", "detail": str(exc)})
            return

        if parsed.path == "/api/v1/gas/hazmat/publish":
            try:
                expected_version = int(body["expected_version"])
                policy_payload = body["policy"]
                change_note = str(body.get("change_note", "api-publish"))
                actor = str(body.get("actor", "api-operator"))
                with server.state_lock:
                    res = server.pipeline.publish_hazmat_policy(
                        expected_version=expected_version,
                        new_policy=policy_payload,
                        change_note=change_note,
                        actor=actor,
                    )
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "published",
                        "version": res.snapshot.version,
                        "config_hash": res.snapshot.config_hash,
                        "propagated_modules": list(res.propagated_modules),
                    },
                )
            except StaleRuleVersionError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": "STALE_VERSION", "detail": str(exc)})
            except PolicyDraftRejectedError as exc:
                self._send_json(
                    HTTPStatus.UNPROCESSABLE_ENTITY,
                    {
                        "error": "POLICY_DRAFT_REJECTED",
                        "detail": str(exc),
                        "issues": [issue.to_dict() for issue in exc.issues],
                    },
                )
            except KeyError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "MISSING_FIELD", "detail": str(exc)})
            return

        if parsed.path == "/api/v1/gas/hazmat/rollback":
            try:
                expected_version = int(body["expected_version"])
                target_version = int(body["target_version"])
                actor = str(body.get("actor", "api-operator"))
                with server.state_lock:
                    res = server.pipeline.rollback_hazmat_policy(
                        expected_version=expected_version,
                        target_version=target_version,
                        actor=actor,
                    )
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "rolled_back",
                        "version": res.snapshot.version,
                        "config_hash": res.snapshot.config_hash,
                        "propagated_modules": list(res.propagated_modules),
                    },
                )
            except StaleRuleVersionError as exc:
                self._send_json(HTTPStatus.CONFLICT, {"error": "STALE_VERSION", "detail": str(exc)})
            except RuleNotFoundError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "RULE_NOT_FOUND", "detail": str(exc)})
            except KeyError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "MISSING_FIELD", "detail": str(exc)})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "NOT_FOUND", "path": parsed.path})


def create_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    db_path: str | Path | None = None,
    config_dir: Path | None = None,
    data_dir: Path | None = None,
) -> GasRecallHttpServer:
    """Create configured GasRecallHttpServer bound to host:port."""
    resolved_db = db_path or os.environ.get("GAS_DB_PATH") or "/tmp/gas_cylinder.db"
    pipeline = GasCylinderPipeline(db_path=resolved_db, config_dir=config_dir, data_dir=data_dir)
    return GasRecallHttpServer((host, port), pipeline)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint to launch the standard-library HTTP API server."""
    parser = argparse.ArgumentParser(description="Gas cylinder recall HTTP API server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--db", default="")
    args = parser.parse_args(argv)

    server = create_server(host=args.host, port=args.port, db_path=args.db or None)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
