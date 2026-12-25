"""HTTP security middleware (Host, Origin, X-Relic, CSP, X-Admin-Token) and bounded body readers."""

from __future__ import annotations

import hmac
import json
import re
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse

MAX_API_JSON_BYTES = 524_288
MAX_WEBHOOK_BYTES = 262_144
MAX_IMPORT_TEXT_BYTES = 10 * 1024 * 1024
MAX_IMPORT_BYTES = 24 * 1024 * 1024
WEB_IMPORT_MAX_PAIRS = 20_000

_WEBHOOK_INGRESS_RE = re.compile(r"^/api/platforms/webhook/[a-zA-Z0-9_-]{1,64}/events$")
_CSP_POLICY = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; "
    "base-uri 'none'; form-action 'none'"
)


def apply_security_headers(resp: Response) -> Response:
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Content-Security-Policy"] = _CSP_POLICY
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


def _sec_json(payload: dict[str, Any], *, status_code: int) -> JSONResponse:
    resp = JSONResponse(payload, status_code=status_code)
    apply_security_headers(resp)
    return resp


def is_webhook_ingress_path(path: str, method: str) -> bool:
    return method == "POST" and bool(_WEBHOOK_INGRESS_RE.fullmatch(path))


async def read_raw_bounded(request: Request, *, max_bytes: int = MAX_API_JSON_BYTES) -> bytes:
    buf = bytearray()
    async for chunk in request.stream():
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise HTTPException(status_code=413, detail="请求体积超出限制")
    return bytes(buf)


async def read_json_bounded(
    request: Request, *, max_bytes: int = MAX_API_JSON_BYTES
) -> dict[str, Any]:
    """Stream-read request body with hard peak-memory cap (handles chunked transfer encoding)."""
    raw = await read_raw_bounded(request, max_bytes=max_bytes)
    if not raw:
        return {}
    try:
        body = json.loads(raw.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="请求必须是 JSON 对象")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求必须是 JSON 对象")
    return body


def install_security_middleware(
    app: FastAPI,
    *,
    origin: str,
    expected_host: str,
    token_required: str = "",
) -> None:
    token_bytes = token_required.encode("utf-8") if token_required else b""

    @app.middleware("http")
    async def security_gate(request: Request, call_next: Any) -> Any:
        host = request.headers.get("host", "")
        if host != expected_host:
            return _sec_json({"error": "Host 不匹配"}, status_code=403)

        path = request.url.path
        webhook_ingress = is_webhook_ingress_path(path, request.method)
        is_large = path.endswith(("/import/preview", "/import/apply", "/sticker/upload"))
        cl = request.headers.get("content-length")
        if cl is not None:
            cl_clean = cl.strip()
            if not cl_clean.isdigit():
                return _sec_json({"error": "Content-Length 格式无效"}, status_code=400)
            limit = (
                MAX_IMPORT_BYTES
                if is_large
                else (MAX_WEBHOOK_BYTES if webhook_ingress else MAX_API_JSON_BYTES)
            )
            if int(cl_clean) > limit:
                return _sec_json({"error": "请求体积超出限制"}, status_code=413)

        if not webhook_ingress:
            if request.method in ("POST", "PUT", "DELETE"):
                req_origin = request.headers.get("origin")
                if req_origin is not None and req_origin != origin:
                    return _sec_json({"error": "Origin 不匹配"}, status_code=403)
                if request.headers.get("x-relic") != "1":
                    return _sec_json({"error": "缺少安全请求头"}, status_code=403)
            if token_bytes and path.startswith("/api/"):
                supplied = request.headers.get("x-admin-token", "").strip()
                if not hmac.compare_digest(supplied.encode("utf-8"), token_bytes):
                    return _sec_json({"error": "未授权，请提供 X-Admin-Token"}, status_code=401)

        resp = await call_next(request)
        return apply_security_headers(resp)

    @app.exception_handler(HTTPException)
    async def http_err_handler(_request: Request, exc: HTTPException) -> JSONResponse:
        return _sec_json({"error": str(exc.detail)}, status_code=exc.status_code)
