"""FastAPI HTTP JSON-RPC 2.0 endpoint for the LAB MCP server (``POST /api/v1/mcp``).

Forwards the caller's ``Authorization: Bearer`` token and optional project header
(``X-Project-Id`` or ``X-Lab-Project-Id``) in-process via ``httpx.ASGITransport``
so every tool call enforces the exact same authentication and project access rules.
Never falls back to server environment tokens for HTTP requests, and validates
the ``Origin`` header per the MCP 2025-03-26 Streamable HTTP specification.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Literal, Optional, Union

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

_SERVICES_ROOT = Path(__file__).resolve().parents[2]
_MCP_DIR = _SERVICES_ROOT / "mcp"
if _MCP_DIR.is_dir() and str(_MCP_DIR) not in sys.path:
    sys.path.insert(0, str(_MCP_DIR))

from lab_mcp.client import LabApiClient  # noqa: E402
from lab_mcp.protocol import McpServer, is_allowed_origin  # noqa: E402

router = APIRouter()
MAX_MCP_BODY_BYTES = 32 * 1024 * 1024


class McpRpcRequest(BaseModel):
    jsonrpc: Literal["2.0"] = "2.0"
    id: Optional[Union[str, int]] = None
    method: str = Field(min_length=1, max_length=128)
    params: Optional[dict[str, Any]] = None


class McpRpcErrorDetail(BaseModel):
    code: int
    message: str
    data: Optional[Any] = None


class McpRpcErrorResponse(BaseModel):
    jsonrpc: Literal["2.0"] = "2.0"
    id: Optional[Union[str, int]] = None
    error: McpRpcErrorDetail


class McpRpcResponse(BaseModel):
    jsonrpc: Literal["2.0"] = "2.0"
    id: Optional[Union[str, int]] = None
    result: Optional[dict[str, Any]] = None
    error: Optional[McpRpcErrorDetail] = None


_REQUEST_BODY_SCHEMA = {
    "oneOf": [
        McpRpcRequest.model_json_schema(),
        {"type": "array", "minItems": 1, "maxItems": 50, "items": McpRpcRequest.model_json_schema()},
    ]
}

MCP_POST_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "description": "JSON-RPC 2.0 response object or batch response array.",
        "model": Union[McpRpcResponse, list[McpRpcResponse]],
    },
    202: {"description": "Accepted JSON-RPC notification or notification-only batch."},
    400: {"description": "Malformed JSON or invalid JSON-RPC request.", "model": McpRpcErrorResponse},
    403: {"description": "Disallowed Origin header.", "model": McpRpcErrorResponse},
    413: {"description": "Request payload exceeds 32 MiB limit.", "model": McpRpcErrorResponse},
}

MCP_GET_RESPONSES: dict[int | str, dict[str, Any]] = {
    403: {"description": "Disallowed Origin header.", "model": McpRpcErrorResponse},
    405: {"description": "SSE streaming on GET is not offered; send JSON-RPC POST requests."},
}


def _extract_bearer(header_value: Optional[str]) -> Optional[str]:
    if not header_value:
        return None
    parts = header_value.strip().split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
        return parts[1].strip()
    return None


async def mcp_get_handler(request: Request) -> JSONResponse:
    """Reject GET /api/v1/mcp with 405 per MCP Streamable HTTP when SSE is disabled."""
    if not is_allowed_origin(request.headers.get("origin"), request.headers.get("host")):
        return JSONResponse(
            status_code=403,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32000, "message": "Forbidden Origin"}},
        )
    return JSONResponse(
        status_code=405,
        headers={"Allow": "POST"},
        content={"error": "method_not_allowed", "message": "SSE stream not supported; use POST /api/v1/mcp"},
    )


async def mcp_handler(request: Request) -> Response:
    """Handle an MCP 2025-03-26 JSON-RPC 2.0 request or batch over HTTP."""
    if not is_allowed_origin(request.headers.get("origin"), request.headers.get("host")):
        return JSONResponse(
            status_code=403,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32000, "message": "Forbidden Origin"}},
        )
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
    client = LabApiClient(transport=transport, allow_local_files=False, allow_env_token=False)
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
    responses=MCP_POST_RESPONSES,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": _REQUEST_BODY_SCHEMA}},
        }
    },
)
router.add_api_route(
    "/api/v1/mcp",
    mcp_get_handler,
    methods=["GET"],
    name="mcp_jsonrpc_get_v1",
    summary="MCP SSE capability probe (returns 405 when SSE is disabled)",
    responses=MCP_GET_RESPONSES,
)
