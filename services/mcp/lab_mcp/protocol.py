"""MCP 2025-03-26 JSON-RPC 2.0 protocol dispatcher (Tools, Resources, Prompts)."""
from __future__ import annotations

import json
import os
from typing import Any, Optional
from urllib.parse import urlsplit

from .client import LabApiClient, LabApiClientError, redact_secrets, redact_value
from .skills_registry import SkillRegistry
from .tools import ToolCallContext, build_tool_registry

MCP_PROTOCOL_VERSION = "2025-03-26"
MAX_BATCH_SIZE = 50
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
SERVER_INFO = {
    "name": "document-eval-playground-mcp",
    "version": "0.1.0",
}
GOLD_FREE_TOOL_NAMES: frozenset[str] = frozenset({
    "lab_export_questions",
    "lab_get_submission_format",
    "lab_submit_answers",
    "lab_run_baseline",
    "lab_get_skill",
    "lab_list_skills",
    "lab_get_workspace",
    "lab_health_status",
})


def is_allowed_origin(
    origin: Optional[str],
    *,
    extra_origins_env: Optional[str] = None,
) -> bool:
    """Validate HTTP Origin per MCP 2025-03-26 Streamable HTTP transport rules.

    Non-browser callers that omit ``Origin`` are permitted; if ``Origin`` is sent,
    it must be ``http``/``https`` and match either ``LAB_MCP_ALLOWED_ORIGINS``
    (exact ``scheme://host[:port]``) or a loopback host (localhost / 127.0.0.1 / ::1).
    Untrusted ``Host`` headers are never used for authorization.
    """
    if origin is None:
        return True
    raw = origin.strip()
    if not raw or raw.lower() == "null":
        return False
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False

    env_val = extra_origins_env if extra_origins_env is not None else os.environ.get("LAB_MCP_ALLOWED_ORIGINS", "")
    configured = {item.strip().rstrip("/").lower() for item in env_val.split(",") if item.strip()}
    normalized_origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}".rstrip("/")
    if normalized_origin in configured:
        return True
    if parsed.hostname.lower() in LOOPBACK_HOSTS:
        return True
    return False

PROMPTS = [
    {
        "name": "question-generation-workflow",
        "description": "Guided Skills-over-MCP workflow: upload/parse PDF, create benchmark, estimate cost, generate, validate, freeze, and export questions-only.",
        "arguments": [
            {"name": "logical_id", "description": "Benchmark logical ID", "required": False},
            {"name": "question_count", "description": "Target question count", "required": False},
        ],
    },
    {
        "name": "answer-and-score-workflow",
        "description": "Guided Skills-over-MCP workflow: export questions, submit lab-submission-1 JSONL answers, verify quotes, run judge, and review correctness.",
        "arguments": [
            {"name": "logical_id", "description": "Frozen benchmark logical ID", "required": True},
            {"name": "method_name", "description": "Answering method name", "required": False},
        ],
    },
    {
        "name": "workspace-resume-and-diagnostics",
        "description": "Inspect existing project documents, parse jobs, benchmarks, and API/worker readiness.",
        "arguments": [],
    },
]


def _ok(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _err(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err_obj: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err_obj["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err_obj}


class McpServer:
    """Stateless JSON-RPC 2.0 MCP server exposing LAB tools, SKILL.md resources, and prompts."""

    def __init__(
        self,
        client: Optional[LabApiClient] = None,
        skills: Optional[SkillRegistry] = None,
        allowed_tools: Optional[set[str] | frozenset[str]] = None,
    ) -> None:
        self.client = client or LabApiClient()
        self.skills = skills or SkillRegistry()
        all_tools = build_tool_registry()
        if allowed_tools is not None:
            allow = frozenset(allowed_tools)
            self.tools = {name: spec for name, spec in all_tools.items() if name in allow}
        elif os.environ.get("LAB_MCP_TOOL_PROFILE", "").strip().lower() == "gold_free":
            self.tools = {name: spec for name, spec in all_tools.items() if name in GOLD_FREE_TOOL_NAMES}
        else:
            self.tools = all_tools

    def _tool_result(self, payload: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
        return {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
            "structuredContent": payload,
            "isError": is_error,
        }

    async def handle_request(
        self,
        msg: Any,
        *,
        token: Optional[str] = None,
        default_project_id: Optional[str] = None,
    ) -> Optional[dict[str, Any] | list[dict[str, Any]]]:
        if isinstance(msg, list):
            if not msg:
                return _err(None, -32600, "Invalid Request: empty batch")
            if len(msg) > MAX_BATCH_SIZE:
                return _err(None, -32600, f"Invalid Request: batch exceeds {MAX_BATCH_SIZE} items")
            responses: list[dict[str, Any]] = []
            for item in msg:
                res = await self._handle_single(
                    item,
                    token=token,
                    default_project_id=default_project_id,
                )
                if res is not None:
                    responses.append(res)
            return responses if responses else None
        return await self._handle_single(
            msg,
            token=token,
            default_project_id=default_project_id,
        )

    async def _handle_single(
        self,
        msg: Any,
        *,
        token: Optional[str] = None,
        default_project_id: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        if not isinstance(msg, dict):
            return _err(None, -32600, "Invalid Request: expected JSON object")
        has_id = "id" in msg
        req_id = msg.get("id")
        if has_id and req_id is not None and (isinstance(req_id, bool) or not isinstance(req_id, (str, int))):
            return _err(None, -32600, "Invalid Request: id must be string, integer, or null")
        if msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str) or not msg.get("method"):
            return _err(req_id if has_id else None, -32600, "Invalid Request: missing jsonrpc 2.0 or method")

        is_notification = not has_id
        method = msg["method"]
        params = msg.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return None if is_notification else _err(req_id, -32602, "Invalid params: expected object")

        resp = await self._dispatch_method(
            req_id,
            method,
            params,
            token=token,
            default_project_id=default_project_id,
        )
        return None if is_notification else resp

    async def _dispatch_method(
        self,
        req_id: Any,
        method: str,
        params: dict[str, Any],
        *,
        token: Optional[str] = None,
        default_project_id: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        if method == "notifications/initialized" or method.startswith("notifications/"):
            return None
        if method == "ping":
            return _ok(req_id, {})
        if method == "initialize":
            return _ok(
                req_id,
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"subscribe": False, "listChanged": False},
                        "prompts": {"listChanged": False},
                    },
                    "serverInfo": SERVER_INFO,
                    "instructions": (
                        "Use lab://skills and lab://skills/{skill_id} to follow the Skills-over-MCP workflows "
                        "for question generation (doc-eval-question-gen) and answer scoring (doc-eval-answer-score)."
                    ),
                },
            )
        if method == "tools/list":
            return _ok(req_id, {"tools": [spec.to_mcp() for spec in self.tools.values()]})

        if method == "tools/call":
            name = params.get("name")
            raw_arguments = params.get("arguments")
            arguments = {} if raw_arguments is None else raw_arguments
            if not isinstance(name, str) or name not in self.tools:
                return _err(req_id, -32602, f"Unknown tool: {name}")
            if not isinstance(arguments, dict):
                return _err(req_id, -32602, "Tool arguments must be an object")
            ctx = ToolCallContext(
                client=self.client,
                skills=self.skills,
                token=token,
                default_project_id=default_project_id,
            )
            try:
                out = await self.tools[name].handler(ctx, arguments)
                return _ok(req_id, self._tool_result(out, is_error=False))
            except LabApiClientError as exc:
                safe_err = redact_value(exc.to_dict(), token or self.client.default_token)
                return _ok(req_id, self._tool_result({"error": safe_err}, is_error=True))
            except Exception as exc:  # pragma: no cover - defensive boundary
                safe_msg = redact_secrets(str(exc), token or self.client.default_token)
                return _ok(
                    req_id,
                    self._tool_result(
                        {"error": {"status_code": 500, "code": "mcp_tool_error", "message": safe_msg}},
                        is_error=True,
                    ),
                )

        if method == "resources/list":
            resources = [
                {
                    "uri": "lab://skills",
                    "name": "Skills Catalog",
                    "description": "Catalog of available Skills over MCP workflows",
                    "mimeType": "application/json",
                },
                {
                    "uri": "lab://submission-format",
                    "name": "Submission Format (lab-submission-1)",
                    "description": "Live JSONL answer submission format and schema",
                    "mimeType": "application/json",
                },
                {
                    "uri": "lab://workspace",
                    "name": "Project Workspace Snapshot",
                    "description": "Live documents, parse jobs, and benchmarks in the active project",
                    "mimeType": "application/json",
                },
            ]
            for skill in self.skills.list_skills():
                resources.append(
                    {
                        "uri": f"lab://skills/{skill.id}",
                        "name": skill.name,
                        "description": skill.description,
                        "mimeType": "text/markdown",
                    }
                )
            return _ok(req_id, {"resources": resources})

        if method == "resources/templates/list":
            return _ok(
                req_id,
                {
                    "resourceTemplates": [
                        {
                            "uriTemplate": "lab://skills/{skill_id}",
                            "name": "Skill Definition",
                            "description": "Read a specific SKILL.md workflow guide",
                            "mimeType": "text/markdown",
                        }
                    ]
                },
            )

        if method == "resources/read":
            uri = params.get("uri")
            if not isinstance(uri, str) or not uri.strip():
                return _err(req_id, -32602, "Resource uri is required")
            uri = uri.strip()
            if uri == "lab://skills":
                body = json.dumps(
                    {"skills": [s.to_summary() for s in self.skills.list_skills()]},
                    ensure_ascii=False,
                    indent=2,
                )
                return _ok(req_id, {"contents": [{"uri": uri, "mimeType": "application/json", "text": body}]})
            if uri.startswith("lab://skills/"):
                skill_id = uri[len("lab://skills/") :]
                skill = self.skills.get_skill(skill_id)
                if skill is None:
                    return _err(req_id, -32002, f"Skill not found: {skill_id}")
                return _ok(req_id, {"contents": [{"uri": uri, "mimeType": "text/markdown", "text": skill.raw_markdown}]})
            if uri == "lab://submission-format":
                try:
                    _, data = await self.client.request("GET", "/api/v1/submission-format", token=token)
                except LabApiClientError as exc:
                    safe_err = redact_value(exc.to_dict(), token or self.client.default_token)
                    return _err(req_id, -32000, safe_err["message"], safe_err)
                return _ok(
                    req_id,
                    {
                        "contents": [
                            {"uri": uri, "mimeType": "application/json", "text": json.dumps(data, ensure_ascii=False, indent=2)}
                        ]
                    },
                )
            if uri == "lab://workspace":
                try:
                    project_id = self.client.resolve_project_id(default_project_id)
                    _, data = await self.client.request(
                        "GET", "/api/v1/workspace", token=token, params={"project_id": project_id}
                    )
                except LabApiClientError as exc:
                    safe_err = redact_value(exc.to_dict(), token or self.client.default_token)
                    return _err(req_id, -32000, safe_err["message"], safe_err)
                return _ok(
                    req_id,
                    {
                        "contents": [
                            {"uri": uri, "mimeType": "application/json", "text": json.dumps(data, ensure_ascii=False, indent=2)}
                        ]
                    },
                )
            return _err(req_id, -32002, f"Unknown resource uri: {uri}")

        if method == "prompts/list":
            return _ok(req_id, {"prompts": PROMPTS})

        if method == "prompts/get":
            pname = params.get("name")
            raw_pargs = params.get("arguments")
            pargs = {} if raw_pargs is None else raw_pargs
            if not isinstance(pargs, dict):
                return _err(req_id, -32602, "Prompt arguments must be an object")
            skill_map = {
                "question-generation-workflow": "doc-eval-question-gen",
                "answer-and-score-workflow": "doc-eval-answer-score",
                "workspace-resume-and-diagnostics": "doc-eval-workspace",
            }
            if not isinstance(pname, str) or pname not in skill_map:
                return _err(req_id, -32602, f"Unknown prompt: {pname}")
            skill = self.skills.get_skill(skill_map[pname])
            ctx_note = f"Context arguments: {json.dumps(pargs, ensure_ascii=False)}\n\n" if pargs else ""
            text = ctx_note + (skill.raw_markdown if skill else f"Follow skill {skill_map[pname]} via MCP tools.")
            return _ok(
                req_id,
                {
                    "description": next(p["description"] for p in PROMPTS if p["name"] == pname),
                    "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
                },
            )

        return _err(req_id, -32601, f"Method not found: {method}")
