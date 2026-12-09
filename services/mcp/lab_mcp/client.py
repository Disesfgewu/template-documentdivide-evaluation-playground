"""HTTP/ASGI client for calling the LAB API safely from MCP tools."""
from __future__ import annotations

import json
import os
import re
import uuid
from typing import Any, Optional

import httpx


DEFAULT_TIMEOUT_S = 60.0
DEFAULT_UPLOAD_TIMEOUT_S = 120.0
TOKEN_SHAPE_RE = re.compile(r"lab_act_[0-9a-fA-F-]+_[0-9a-fA-F]+")


def redact_secrets(text: str, token: Optional[str] = None) -> str:
    """Scrub bearer tokens from any returned or logged error string."""
    if not text:
        return text
    cleaned = TOKEN_SHAPE_RE.sub("[REDACTED]", text)
    if token and token.strip():
        cleaned = cleaned.replace(token.strip(), "[REDACTED]")
    return cleaned


def redact_value(value: Any, token: Optional[str] = None) -> Any:
    """Recursively scrub bearer tokens from nested dicts, lists, and strings."""
    if isinstance(value, str):
        return redact_secrets(value, token)
    if isinstance(value, list):
        return [redact_value(item, token) for item in value]
    if isinstance(value, tuple):
        return [redact_value(item, token) for item in value]
    if isinstance(value, dict):
        return {redact_value(k, token): redact_value(v, token) for k, v in value.items()}
    return value


class LabApiClientError(Exception):
    """Sanitized error from calling the LAB API."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: Any = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "status_code": self.status_code,
            "code": self.code,
            "message": self.message,
        }
        if self.details is not None:
            out["details"] = self.details
        return out


class LabApiClient:
    """Calls the LAB API either over HTTP or directly against an ASGI FastAPI app."""

    def __init__(
        self,
        *,
        base_url: Optional[str] = None,
        token: Optional[str] = None,
        default_project_id: Optional[str] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        timeout: float = DEFAULT_TIMEOUT_S,
        allow_local_files: bool = False,
        allow_env_token: bool = True,
    ) -> None:
        resolved_url = (base_url or os.environ.get("LAB_API_URL") or "http://127.0.0.1:8000").rstrip("/")
        self.base_url = resolved_url
        self.allow_env_token = allow_env_token
        env_token = os.environ.get("LAB_API_TOKEN", "") if allow_env_token else ""
        self.default_token = (token if token is not None else env_token).strip() or None
        raw_proj = (
            default_project_id
            if default_project_id is not None
            else (os.environ.get("LAB_PROJECT_ID", "") if allow_env_token else "")
        ).strip()
        self.default_project_id = raw_proj or None
        self.transport = transport
        self.timeout = timeout
        self.allow_local_files = allow_local_files

    def resolve_project_id(self, provided: Optional[str]) -> str:
        candidate = (provided or self.default_project_id or "").strip()
        if not candidate:
            raise LabApiClientError(
                400,
                "missing_project_id",
                "project_id is required (pass project_id argument, X-Project-Id header, or LAB_PROJECT_ID env)",
            )
        try:
            return str(uuid.UUID(candidate))
        except ValueError:
            raise LabApiClientError(400, "bad_request", "project_id must be a valid UUID") from None

    async def request(
        self,
        method: str,
        path: str,
        *,
        token: Optional[str] = None,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
        content: Optional[bytes] = None,
        headers: Optional[dict[str, str]] = None,
        timeout: Optional[float] = None,
        require_auth: bool = True,
    ) -> tuple[int, Any]:
        effective_token = (token or self.default_token or "").strip() or None
        if require_auth and not effective_token:
            raise LabApiClientError(
                401,
                "unauthorized",
                "Bearer token is required (pass Authorization header or LAB_API_TOKEN env)",
            )

        req_headers = dict(headers or {})
        if effective_token:
            req_headers["Authorization"] = f"Bearer {effective_token}"

        clean_params = {k: v for k, v in (params or {}).items() if v is not None}
        client_kwargs: dict[str, Any] = {
            "timeout": timeout or self.timeout,
            "follow_redirects": False,
        }
        if self.transport is not None:
            client_kwargs["transport"] = self.transport
            client_kwargs["base_url"] = "http://lab-api.internal"
        else:
            client_kwargs["base_url"] = self.base_url

        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                resp = await client.request(
                    method.upper(),
                    path,
                    params=clean_params or None,
                    json=json_body,
                    content=content,
                    headers=req_headers,
                )
        except httpx.TimeoutException:
            raise LabApiClientError(504, "timeout", f"LAB API request timed out for {method.upper()} {path}") from None
        except httpx.HTTPError as exc:
            msg = redact_secrets(str(exc), effective_token)
            raise LabApiClientError(502, "upstream_connection_error", f"LAB API connection failed: {msg}") from None

        raw_text = resp.text
        parsed: Any = None
        if raw_text.strip():
            try:
                parsed = json.loads(raw_text)
            except ValueError:
                parsed = raw_text

        if resp.status_code >= 400:
            code = f"http_{resp.status_code}"
            message = f"LAB API returned HTTP {resp.status_code}"
            details = None
            if isinstance(parsed, dict):
                err = parsed.get("error")
                if isinstance(err, dict):
                    code = str(err.get("code") or code)
                    message = str(err.get("message") or message)
                    details = err.get("details")
                elif isinstance(parsed.get("detail"), str):
                    message = parsed["detail"]
                elif isinstance(parsed.get("message"), str):
                    message = parsed["message"]
            elif isinstance(parsed, str) and parsed.strip():
                message = parsed.strip()[:400]
            raise LabApiClientError(
                resp.status_code,
                redact_secrets(code, effective_token),
                redact_secrets(message, effective_token),
                details=redact_value(details, effective_token),
            )

        return resp.status_code, parsed
