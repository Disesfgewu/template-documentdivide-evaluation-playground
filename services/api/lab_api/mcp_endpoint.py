"""FastAPI HTTP JSON-RPC 2.0 endpoint for the LAB MCP server (``POST /api/v1/mcp``).

Forwards the caller's ``Authorization: Bearer`` token and optional project header
(``X-Project-Id`` or ``X-Lab-Project-Id``) in-process via ``httpx.ASGITransport``
so every tool call enforces the exact same authentication and project access rules.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Optional

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

_SERVICES_ROOT = Path(__file__).resolve().parents[2]
_MCP_DIR = _SERVICES_ROOT / "mcp"
if _MCP_DIR.is_dir() and str(_MCP_DIR) not in sys.path:
    sys.path.insert(0, str(_MCP_DIR))

from lab_mcp.client import LabApiClient  # noqa: E402
from lab_mcp.protocol import McpServer  # noqa: E402

router = APIRouter()
MAX_MCP_BODY_BYTES = 32 * 1024 * 1024


def _extract_bearer(header_value: Optional[str]) -> Optional[str]:
    if not header_value:
        return None
    parts = header_value.strip().split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
        return parts[1].strip()
    return None


async def mcp_handler(request: Request) -> Response:
    """Handle an MCP 2025-03-26 JSON-RPC 2.0 request over HTTP."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_MCP_BODY_BYTES:
        return JSONResponse(
            status_code=413,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Request body too large"}},
        )
    raw = await request.body()
    if len(raw) > MAX_MCP_BODY_BYTES:
        return JSONResponse(
            status_code=413,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Request body too large"}},
        )
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return JSONResponse(
            status_code=400,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
        )

    token = _extract_bearer(request.headers.get("authorization"))
    project_id = (
        request.headers.get("x-lab-project-id")
        or request.headers.get("x-project-id")
        or request.query_params.get("project_id")
        or ""
    ).strip() or None

    transport = httpx.ASGITransport(app=request.app)
    client = LabApiClient(transport=transport, allow_local_files=False)
    server = McpServer(client=client)
    result = await server.handle_request(payload, token=token, default_project_id=project_id)
    if result is None:
        return Response(status_code=202)
    return JSONResponse(status_code=200, content=result)


router.add_api_route(
    "/api/v1/mcp",
    mcp_handler,
    methods=["POST"],
    name="mcp_jsonrpc_v1",
    summary="MCP JSON-RPC 2.0 endpoint",
)
