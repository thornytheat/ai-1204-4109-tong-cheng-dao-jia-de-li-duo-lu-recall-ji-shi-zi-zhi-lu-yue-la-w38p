"""纯标准库 ThreadingHTTPServer HTTP API 网关（零第三方依赖）。"""

from __future__ import annotations

import argparse
import json
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from local_service_dispatch import __version__
from local_service_dispatch.cli import resolve_project_paths
from local_service_dispatch.core.dispatch_db import DispatchGatewayError
from local_service_dispatch.dispatch_score_blender.contracts import DispatchRecallRequest
from local_service_dispatch.dispatch_score_blender.service import (
    DispatchScoreBlenderService,
    build_dispatch_gateway,
)
from local_service_dispatch.license_expiry_guard.contracts import EmbargoRule
from local_service_dispatch.technician_identity_resolution.contracts import (
    INVALIDATION_MANUAL,
)
from local_service_dispatch.technician_roster_gate.contracts import (
    BlackoutPeriod,
    ShiftSlot,
)

ROUTE_CATALOG: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "服务健康检查与版本状态"},
    {"method": "GET", "path": "/routes", "summary": "列举全部公开诊断与业务接口路由"},
    {"method": "POST", "path": "/api/recall", "summary": "执行同城到家服务多路召回与履约资质拦截"},
    {
        "method": "POST",
        "path": "/api/appointment/deliverable",
        "summary": "预约交付可约清单幂等入口（身份别名合一 + 范围裁决 + 重试不新增台账）",
    },
    {"method": "POST", "path": "/api/deliverable", "summary": "/api/appointment/deliverable 的简短路由别名"},
    {"method": "POST", "path": "/api/license/revoke", "summary": "写入高优资质禁派/吊销规则并触发缓存失效"},
    {"method": "POST", "path": "/api/roster/update", "summary": "更新技师班次或添加临时履约封禁窗口"},
    {"method": "POST", "path": "/api/identity/aliases", "summary": "登记旧店/新店/迁移前工号到稳定身份的别名事实"},
    {
        "method": "POST",
        "path": "/api/identity/affiliation/update",
        "summary": "上游门店归属更新并同时失效该人全部未履约画像",
    },
    {
        "method": "POST",
        "path": "/api/fulfillment/invalidate",
        "summary": "迟到禁派/人工风控：跨别名封禁并同时失效该人未履约画像",
    },
    {"method": "GET", "path": "/api/identity/persons", "summary": "查询稳定身份、别名归属与活跃未履约画像数"},
    {"method": "GET", "path": "/api/fulfillment/profiles", "summary": "查询未履约画像快照及失效状态"},
    {"method": "GET", "path": "/api/ledger", "summary": "查询预约漏斗折损归因账本与统计分布"},
)


def route_http(
    gateway: DispatchScoreBlenderService,
    method: str,
    raw_target: str,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    """无副作用路由分发核心，可直接用于单元测试或由 ThreadingHTTPServer 调用。"""
    parsed = urlparse(raw_target)
    path = parsed.path.rstrip("/") or "/"
    query = parse_qs(parsed.query)
    verb = method.upper()
    payload = body or {}

    try:
        if verb == "GET" and path == "/healthz":
            roster_state = gateway.roster_service.get_version_state()
            license_state = gateway.license_service.get_version_state()
            identity_state = gateway.identity_service.get_version_state()
            return HTTPStatus.OK.value, {
                "status": "ok",
                "service": "local_service_dispatch",
                "version": __version__,
                "roster_version": roster_state.roster_version,
                "license_version": license_state.license_version,
                "identity_version": identity_state.identity_version,
                "policy_fingerprint": gateway.radius_service.get_active_fingerprint(),
            }

        if verb == "GET" and path == "/routes":
            return HTTPStatus.OK.value, {
                "service": "local_service_dispatch",
                "routes": list(ROUTE_CATALOG),
            }

        if verb == "POST" and path == "/api/recall":
            req = DispatchRecallRequest.from_dict(payload)
            if req.idempotency_key:
                result = gateway.execute_deliverable_recall(req, idempotency_key=req.idempotency_key)
            else:
                result = gateway.execute_recall(req)
            return HTTPStatus.OK.value, result.to_dict()

        if verb == "POST" and path == "/api/appointment/deliverable":
            req = DispatchRecallRequest.from_dict(payload)
            key = payload.get("idempotency_key") or req.idempotency_key or None
            result = gateway.execute_deliverable_recall(req, idempotency_key=key)
            return HTTPStatus.OK.value, result.to_dict()

        if verb == "POST" and path == "/api/deliverable":
            # 简短路由别名，行为与 /api/appointment/deliverable 完全一致。
            req = DispatchRecallRequest.from_dict(payload)
            key = payload.get("idempotency_key") or req.idempotency_key or None
            result = gateway.execute_deliverable_recall(req, idempotency_key=key)
            return HTTPStatus.OK.value, result.to_dict()

        if verb == "POST" and path == "/api/identity/aliases":
            return HTTPStatus.OK.value, gateway.register_identity_aliases(payload)

        if verb == "POST" and path == "/api/identity/affiliation/update":
            return HTTPStatus.OK.value, gateway.apply_store_affiliation_update(payload)

        if verb == "POST" and path == "/api/fulfillment/invalidate":
            result = gateway.apply_fulfillment_invalidation(
                person_id=payload.get("person_id"),
                tech_id=payload.get("tech_id"),
                event_kind=str(payload.get("event_kind", INVALIDATION_MANUAL)),
                reason=str(payload.get("reason", "fulfillment_invalidation")),
                source_ref=str(payload.get("source_ref", "")),
                event_id=payload.get("event_id"),
                start_at=payload.get("start_at"),
                end_at=payload.get("end_at"),
                blackout_reason=payload.get("blackout_reason"),
                write_roster_blackout=(
                    None
                    if payload.get("write_roster_blackout") is None
                    else bool(payload.get("write_roster_blackout"))
                ),
            )
            return HTTPStatus.OK.value, result

        if verb == "GET" and path == "/api/identity/persons":
            state = gateway.identity_service.get_version_state()
            return HTTPStatus.OK.value, {
                "state": state.to_dict(),
                "persons": gateway.identity_service.list_person_summaries(),
            }

        if verb == "GET" and path == "/api/fulfillment/profiles":
            person_id = query.get("person_id", [None])[0]
            status = query.get("status", [None])[0]
            request_id = query.get("request_id", [None])[0]
            limit = int(query.get("limit", ["100"])[0])
            profiles = gateway.identity_service.list_profiles(
                person_id=person_id, status=status, request_id=request_id, limit=limit
            )
            return HTTPStatus.OK.value, {
                "count": len(profiles),
                "profiles": [item.to_dict() for item in profiles],
            }

        if verb == "POST" and path == "/api/license/revoke":
            rule = EmbargoRule.from_dict(payload)
            mutation = gateway.license_service.apply_embargo(rule)
            return HTTPStatus.OK.value, {
                "mutation": mutation.to_dict(),
                "policy_fingerprint": gateway.radius_service.get_active_fingerprint(),
                "cache_telemetry": gateway.radius_service.get_cache_telemetry().to_dict(),
            }

        if verb == "POST" and path == "/api/roster/update":
            kind = str(payload.get("kind", "blackout")).lower()
            if kind == "shift":
                shift = ShiftSlot.from_dict(payload)
                mutation = gateway.roster_service.register_shift(shift)
            elif kind == "blackout":
                blk = BlackoutPeriod.from_dict(payload)
                mutation = gateway.roster_service.add_blackout(blk)
            elif kind == "lift_blackout":
                blackout_id = str(payload["blackout_id"])
                mutation = gateway.roster_service.lift_blackout(blackout_id)
            else:
                return HTTPStatus.BAD_REQUEST.value, {
                    "error": "invalid_roster_action",
                    "message": f"Unsupported roster update kind: {kind}",
                }
            return HTTPStatus.OK.value, {
                "mutation": mutation.to_dict(),
                "policy_fingerprint": gateway.radius_service.get_active_fingerprint(),
                "cache_telemetry": gateway.radius_service.get_cache_telemetry().to_dict(),
            }

        if verb == "GET" and path == "/api/ledger":
            limit = int(query.get("limit", ["20"])[0])
            city_list = query.get("city")
            city_code = city_list[0] if city_list else None
            runs = gateway.ledger_service.list_recent_runs(limit=limit, city_code=city_code)
            summary = gateway.ledger_service.summarize_attribution(city_code=city_code)
            return HTTPStatus.OK.value, {
                "summary": summary.to_dict(),
                "runs": [item.to_dict() for item in runs],
            }

        return HTTPStatus.NOT_FOUND.value, {
            "error": "route_not_found",
            "message": f"No handler for {verb} {path}",
        }
    except DispatchGatewayError as exc:
        return HTTPStatus.BAD_REQUEST.value, {"error": exc.code, "message": str(exc)}
    except (KeyError, TypeError, ValueError) as exc:
        return HTTPStatus.BAD_REQUEST.value, {
            "error": "invalid_request_payload",
            "message": str(exc),
        }


def create_http_server(
    gateway: DispatchScoreBlenderService,
    host: str = "0.0.0.0",
    port: int = 8000,
) -> ThreadingHTTPServer:
    """构建绑定指定网关实例的 ThreadingHTTPServer。"""

    class DispatchHTTPRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
            encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def _read_json_body(self) -> tuple[dict[str, Any] | None, str | None]:
            length_raw = self.headers.get("Content-Length", "0")
            try:
                content_len = int(length_raw)
            except ValueError:
                return None, "Invalid Content-Length header"
            if content_len <= 0:
                return {}, None
            raw_bytes = self.rfile.read(content_len)
            try:
                parsed = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                return None, f"Malformed JSON body: {exc}"
            if not isinstance(parsed, dict):
                return None, "Request body must be a JSON object"
            return parsed, None

        def do_GET(self) -> None:
            status_code, payload = route_http(gateway, "GET", self.path, None)
            self._send_json(status_code, payload)

        def do_POST(self) -> None:
            body, err = self._read_json_body()
            if err is not None:
                self._send_json(
                    HTTPStatus.BAD_REQUEST.value,
                    {"error": "malformed_json", "message": err},
                )
                return
            status_code, payload = route_http(gateway, "POST", self.path, body)
            self._send_json(status_code, payload)

        def log_message(self, format: str, *args: Any) -> None:
            return

    return ThreadingHTTPServer((host, port), DispatchHTTPRequestHandler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="同城到家服务派单召回 HTTP API 服务")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--db-path",
        default=os.environ.get("DISPATCH_DB_PATH", "/tmp/local_service_dispatch.sqlite3"),
    )
    parser.add_argument("--config", default=None)
    parser.add_argument("--data-dir", default=None)
    args = parser.parse_args(argv)

    config_path, data_dir = resolve_project_paths(args.config, args.data_dir)
    fleet_path = data_dir / "technician_fleet.json"
    gateway, storage = build_dispatch_gateway(
        db_path=args.db_path,
        config_path=config_path,
        fleet_path=fleet_path,
        seed_database=True,
    )
    server = create_http_server(gateway, host=args.host, port=args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        storage.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
