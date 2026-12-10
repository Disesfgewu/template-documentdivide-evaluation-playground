"""Typed MCP Tool definitions and handlers mapping to the LAB API and Skills registry."""
from __future__ import annotations

import base64
import binascii
import json
import re
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from .client import DEFAULT_UPLOAD_TIMEOUT_S, LabApiClient, LabApiClientError
from .skills_registry import SkillRegistry

LOGICAL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
MAX_LOCAL_UPLOAD_BYTES = 50 * 1024 * 1024


@dataclass(frozen=True)
class ToolCallContext:
    client: LabApiClient
    skills: SkillRegistry
    token: Optional[str] = None
    default_project_id: Optional[str] = None

    def project_id(self, args: dict[str, Any]) -> str:
        raw = args.get("project_id")
        if raw is not None and not isinstance(raw, str):
            raise LabApiClientError(400, "bad_request", "project_id must be a string UUID")
        return self.client.resolve_project_id(raw or self.default_project_id)


ToolHandler = Callable[[ToolCallContext, dict[str, Any]], Awaitable[dict[str, Any]]]


_RO: dict[str, Any] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
_WRITE: dict[str, Any] = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": False,
}
_DESTRUCTIVE: dict[str, Any] = {
    "readOnlyHint": False,
    "destructiveHint": True,
    "idempotentHint": False,
    "openWorldHint": False,
}


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: ToolHandler
    annotations: dict[str, Any] = None  # type: ignore[assignment]

    def to_mcp(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "inputSchema": self.input_schema,
            "annotations": self.annotations if self.annotations is not None else dict(_WRITE),
        }


def _req_uuid(args: dict[str, Any], key: str) -> str:
    val = args.get(key)
    if not isinstance(val, str) or not val.strip():
        raise LabApiClientError(400, "bad_request", f"{key} is required and must be a UUID")
    try:
        return str(uuid.UUID(val.strip()))
    except ValueError:
        raise LabApiClientError(400, "bad_request", f"{key} must be a valid UUID") from None


def _opt_uuid(args: dict[str, Any], key: str) -> Optional[str]:
    val = args.get(key)
    if val is None or val == "":
        return None
    if not isinstance(val, str):
        raise LabApiClientError(400, "bad_request", f"{key} must be a UUID string")
    try:
        return str(uuid.UUID(val.strip()))
    except ValueError:
        raise LabApiClientError(400, "bad_request", f"{key} must be a valid UUID") from None


def _req_logical_id(args: dict[str, Any], key: str = "logical_id") -> str:
    val = args.get(key)
    if not isinstance(val, str) or not LOGICAL_ID_RE.fullmatch(val.strip()):
        raise LabApiClientError(
            400,
            "bad_request",
            f"{key} must match {LOGICAL_ID_RE.pattern}",
        )
    return val.strip()


def _req_int(args: dict[str, Any], key: str, default: Optional[int] = None, minimum: int = 1, maximum: Optional[int] = None) -> int:
    val = args.get(key, default)
    if isinstance(val, bool) or not isinstance(val, int):
        raise LabApiClientError(400, "bad_request", f"{key} must be an integer")
    if val < minimum or (maximum is not None and val > maximum):
        raise LabApiClientError(400, "bad_request", f"{key} is out of range")
    return val


def _opt_int(args: dict[str, Any], key: str, minimum: int = 1, maximum: Optional[int] = None) -> Optional[int]:
    if key not in args or args[key] is None:
        return None
    return _req_int(args, key, minimum=minimum, maximum=maximum)


def _req_str(args: dict[str, Any], key: str, max_len: int = 128) -> str:
    val = args.get(key)
    if not isinstance(val, str) or not val.strip():
        raise LabApiClientError(400, "bad_request", f"{key} is required and must be a non-empty string")
    s = val.strip()
    if len(s) > max_len:
        raise LabApiClientError(400, "bad_request", f"{key} exceeds {max_len} characters")
    return s


def _opt_str(args: dict[str, Any], key: str, max_len: int = 128) -> Optional[str]:
    if key not in args or args[key] is None or args[key] == "":
        return None
    return _req_str(args, key, max_len=max_len)


def _opt_bool(args: dict[str, Any], key: str) -> Optional[bool]:
    if key not in args or args[key] is None:
        return None
    val = args[key]
    if not isinstance(val, bool):
        raise LabApiClientError(400, "bad_request", f"{key} must be a boolean")
    return val


# ---------------------------------------------------------------------------
# Workspace & Skills
# ---------------------------------------------------------------------------

async def _handle_health_status(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    _, data = await ctx.client.request("GET", "/readyz", token=ctx.token, require_auth=False)
    return data if isinstance(data, dict) else {"raw": data}


async def _handle_get_workspace(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    project_id = ctx.project_id(args)
    _, data = await ctx.client.request("GET", "/api/v1/workspace", token=ctx.token, params={"project_id": project_id})
    return data


async def _handle_get_job(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    job_id = _req_uuid(args, "job_id")
    _, data = await ctx.client.request("GET", f"/api/v1/jobs/{job_id}", token=ctx.token)
    return data


async def _handle_cancel_job(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    job_id = _req_uuid(args, "job_id")
    _, data = await ctx.client.request("POST", f"/api/v1/jobs/{job_id}/cancel", token=ctx.token)
    return data


async def _handle_list_skills(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    cat = args.get("category")
    if cat is not None and not isinstance(cat, str):
        raise LabApiClientError(400, "bad_request", "category must be a string")
    skills = [s.to_summary() for s in ctx.skills.list_skills(category=cat)]
    return {"skills": skills, "count": len(skills)}


async def _handle_get_skill(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    skill_id = _req_str(args, "skill_id", 128)
    skill = ctx.skills.get_skill(skill_id)
    if skill is None:
        raise LabApiClientError(
            404,
            "skill_not_found",
            f"Skill not found: {skill_id}",
            {"available_skills": [s.id for s in ctx.skills.list_skills()]},
        )
    return skill.to_detail()


# ---------------------------------------------------------------------------
# Question Generation Pipeline
# ---------------------------------------------------------------------------

async def _handle_upload_document(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    project_id = ctx.project_id(args)
    file_path = args.get("file_path")
    pdf_base64 = args.get("pdf_base64")
    if bool(file_path) == bool(pdf_base64):
        raise LabApiClientError(400, "bad_request", "Provide exactly one of file_path or pdf_base64")

    if file_path is not None:
        if not ctx.client.allow_local_files:
            raise LabApiClientError(
                403,
                "local_file_access_disabled",
                "file_path is only enabled in local stdio MCP mode; send pdf_base64 over HTTP",
            )
        if not isinstance(file_path, str) or not file_path.strip():
            raise LabApiClientError(400, "bad_request", "file_path must be a non-empty string")
        p = Path(file_path.strip()).expanduser()
        if not p.is_file():
            raise LabApiClientError(400, "bad_request", f"PDF file not found: {p.name}")
        size = p.stat().st_size
        if size <= 0 or size > MAX_LOCAL_UPLOAD_BYTES:
            raise LabApiClientError(400, "bad_request", "PDF file size is invalid or exceeds 50 MiB")
        pdf_bytes = p.read_bytes()
    else:
        if not isinstance(pdf_base64, str) or not pdf_base64.strip():
            raise LabApiClientError(400, "bad_request", "pdf_base64 must be a non-empty base64 string")
        try:
            pdf_bytes = base64.b64decode(pdf_base64.strip(), validate=True)
        except (ValueError, binascii.Error):
            raise LabApiClientError(400, "bad_request", "pdf_base64 is not valid base64") from None

    params: dict[str, Any] = {"project_id": project_id}
    if args.get("logical_id"):
        params["logical_id"] = _req_logical_id(args, "logical_id")
    headers = {"Content-Type": "application/pdf"}
    if isinstance(args.get("idempotency_key"), str) and args["idempotency_key"].strip():
        headers["Idempotency-Key"] = args["idempotency_key"].strip()[:256]

    _, data = await ctx.client.request(
        "POST",
        "/api/v1/documents",
        token=ctx.token,
        params=params,
        content=pdf_bytes,
        headers=headers,
        timeout=DEFAULT_UPLOAD_TIMEOUT_S,
    )
    return data


async def _handle_parse_document(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    doc_id = _req_uuid(args, "document_id")
    body: dict[str, Any] = {}
    if args.get("profile") is not None:
        body["profile"] = _req_str(args, "profile", 128)
    if args.get("page_selection") is not None:
        ps = args["page_selection"]
        if not isinstance(ps, list) or not all(isinstance(x, int) and not isinstance(x, bool) for x in ps):
            raise LabApiClientError(400, "bad_request", "page_selection must be a list of 0-based page integers")
        body["page_selection"] = ps
    if args.get("budget_ref") is not None:
        body["budget_ref"] = _req_str(args, "budget_ref", 128)
    headers: dict[str, str] = {}
    if isinstance(args.get("idempotency_key"), str) and args["idempotency_key"].strip():
        headers["Idempotency-Key"] = args["idempotency_key"].strip()[:256]
    _, data = await ctx.client.request(
        "POST",
        f"/api/v1/documents/{doc_id}/parse",
        token=ctx.token,
        json_body=body,
        headers=headers or None,
    )
    return data


async def _handle_create_benchmark(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    project_id = ctx.project_id(args)
    doc_id = _req_uuid(args, "document_version_id")
    body: dict[str, Any] = {"document_version_id": doc_id}
    if args.get("logical_id"):
        body["logical_id"] = _req_logical_id(args, "logical_id")
    _, data = await ctx.client.request(
        "POST",
        "/api/v1/benchmarks",
        token=ctx.token,
        params={"project_id": project_id},
        json_body=body,
    )
    return data


async def _handle_plan_benchmark(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    project_id = ctx.project_id(args)
    logical_id = _req_logical_id(args)
    revision = _req_int(args, "revision", default=1, minimum=1)
    body: dict[str, Any] = {}
    parse_job_id = _opt_uuid(args, "parse_job_id")
    if parse_job_id:
        body["parse_job_id"] = parse_job_id
    _, data = await ctx.client.request(
        "POST",
        f"/api/v1/benchmarks/{logical_id}/revisions/{revision}/plan",
        token=ctx.token,
        params={"project_id": project_id},
        json_body=body,
    )
    return data


async def _handle_estimate_run(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    project_id = ctx.project_id(args)
    logical_id = _req_logical_id(args)
    revision = _req_int(args, "revision", default=1, minimum=1)
    phase = args.get("phase", "generate")
    if phase not in ("generate", "validate", "answer", "judge"):
        raise LabApiClientError(400, "bad_request", "phase must be generate, validate, answer, or judge")
    params: dict[str, Any] = {"project_id": project_id, "phase": phase}
    qcount = _opt_int(args, "question_count", minimum=1, maximum=1000)
    if qcount is not None:
        params["question_count"] = qcount
    run_id = _opt_uuid(args, "run_id")
    if run_id is not None:
        params["run_id"] = run_id
    if args.get("model"):
        params["model"] = _req_str(args, "model", 128)
    _, data = await ctx.client.request(
        "GET",
        f"/api/v1/benchmarks/{logical_id}/revisions/{revision}/estimate",
        token=ctx.token,
        params=params,
    )
    return data


def _build_model_run_body(args: dict[str, Any], *, allow_question_count: bool = False, allow_judge_errors_only: bool = False) -> dict[str, Any]:
    body: dict[str, Any] = {"model": str(args.get("model") or "claude-haiku-4-5-20251001").strip()}
    if not body["model"]:
        raise LabApiClientError(400, "bad_request", "model must not be empty")
    cap = _opt_int(args, "budget_cap_micros", minimum=1, maximum=1_000_000_000_000)
    if cap is not None:
        body["budget_cap_micros"] = cap
    max_out = _opt_int(args, "max_output_tokens", minimum=1, maximum=500)
    if max_out is not None:
        body["max_output_tokens"] = max_out
    if allow_question_count:
        qc = _opt_int(args, "question_count", minimum=1, maximum=1000)
        if qc is not None:
            body["question_count"] = qc
    if allow_judge_errors_only and isinstance(args.get("judge_errors_only"), bool) and args["judge_errors_only"]:
        body["judge_errors_only"] = True
    return body


async def _handle_generate_questions(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    project_id = ctx.project_id(args)
    logical_id = _req_logical_id(args)
    revision = _req_int(args, "revision", default=1, minimum=1)
    body = _build_model_run_body(args, allow_question_count=True)
    _, data = await ctx.client.request(
        "POST",
        f"/api/v1/benchmarks/{logical_id}/revisions/{revision}/generate",
        token=ctx.token,
        params={"project_id": project_id},
        json_body=body,
    )
    return data


async def _handle_get_generation_tasks(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    project_id = ctx.project_id(args)
    logical_id = _req_logical_id(args)
    revision = _req_int(args, "revision", default=1, minimum=1)
    params: dict[str, Any] = {"project_id": project_id}
    qc = _opt_int(args, "question_count", minimum=1, maximum=1000)
    if qc is not None:
        params["question_count"] = qc
    _, data = await ctx.client.request(
        "GET",
        f"/api/v1/benchmarks/{logical_id}/revisions/{revision}/generation-tasks",
        token=ctx.token,
        params=params,
    )
    return data


async def _handle_submit_generated_questions(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    project_id = ctx.project_id(args)
    logical_id = _req_logical_id(args)
    revision = _req_int(args, "revision", default=1, minimum=1)
    raw_replies = args.get("replies")
    if not isinstance(raw_replies, list):
        raise LabApiClientError(400, "bad_request", "replies must be a list of call_id + reply items")
    body: dict[str, Any] = {
        "generator_model": _opt_str(args, "generator_model", 128) or "cli:agent",
        "replies": raw_replies,
    }
    qc = _opt_int(args, "question_count", minimum=1, maximum=1000)
    if qc is not None:
        body["question_count"] = qc
    _, data = await ctx.client.request(
        "POST",
        f"/api/v1/benchmarks/{logical_id}/revisions/{revision}/generated-questions",
        token=ctx.token,
        params={"project_id": project_id},
        json_body=body,
    )
    return data


async def _handle_get_validation_tasks(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    project_id = ctx.project_id(args)
    logical_id = _req_logical_id(args)
    revision = _req_int(args, "revision", default=1, minimum=1)
    _, data = await ctx.client.request(
        "GET",
        f"/api/v1/benchmarks/{logical_id}/revisions/{revision}/validation-tasks",
        token=ctx.token,
        params={"project_id": project_id},
    )
    return data


async def _handle_submit_validation_verdicts(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    project_id = ctx.project_id(args)
    logical_id = _req_logical_id(args)
    revision = _req_int(args, "revision", default=1, minimum=1)
    raw_verdicts = args.get("verdicts")
    if not isinstance(raw_verdicts, list):
        raise LabApiClientError(400, "bad_request", "verdicts must be a list of validation verdict objects")
    body: dict[str, Any] = {
        "validator_model": _opt_str(args, "validator_model", 128) or "cli:agent",
        "verdicts": raw_verdicts,
    }
    _, data = await ctx.client.request(
        "POST",
        f"/api/v1/benchmarks/{logical_id}/revisions/{revision}/validation-verdicts",
        token=ctx.token,
        params={"project_id": project_id},
        json_body=body,
    )
    return data


async def _handle_get_generation_progress(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    project_id = ctx.project_id(args)
    logical_id = _req_logical_id(args)
    revision = _req_int(args, "revision", default=1, minimum=1)
    _, data = await ctx.client.request(
        "GET",
        f"/api/v1/benchmarks/{logical_id}/revisions/{revision}/generate",
        token=ctx.token,
        params={"project_id": project_id},
    )
    return data


async def _handle_validate_questions(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    project_id = ctx.project_id(args)
    logical_id = _req_logical_id(args)
    revision = _req_int(args, "revision", default=1, minimum=1)
    body = _build_model_run_body(args)
    _, data = await ctx.client.request(
        "POST",
        f"/api/v1/benchmarks/{logical_id}/revisions/{revision}/validate",
        token=ctx.token,
        params={"project_id": project_id},
        json_body=body,
    )
    return data


async def _handle_review_questions(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    project_id = ctx.project_id(args)
    logical_id = _req_logical_id(args)
    revision = _req_int(args, "revision", default=1, minimum=1)
    _, data = await ctx.client.request(
        "GET",
        f"/api/v1/benchmarks/{logical_id}/revisions/{revision}/questions/review",
        token=ctx.token,
        params={"project_id": project_id},
    )
    return data


async def _handle_exclude_question(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    project_id = ctx.project_id(args)
    logical_id = _req_logical_id(args)
    revision = _req_int(args, "revision", default=1, minimum=1)
    question_id = _req_uuid(args, "question_id")
    excluded = args.get("excluded")
    if not isinstance(excluded, bool):
        raise LabApiClientError(400, "bad_request", "excluded must be a boolean")
    reason = _req_str(args, "reason", max_len=500)
    _, data = await ctx.client.request(
        "POST",
        f"/api/v1/benchmarks/{logical_id}/revisions/{revision}/questions/{question_id}/exclusion",
        token=ctx.token,
        params={"project_id": project_id},
        json_body={"excluded": excluded, "reason": reason},
    )
    return data


async def _handle_freeze_benchmark(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    project_id = ctx.project_id(args)
    logical_id = _req_logical_id(args)
    revision = _req_int(args, "revision", default=1, minimum=1)
    compliance = args.get("compliance", "partial")
    if compliance != "partial":
        raise LabApiClientError(400, "bad_request", "compliance must be 'partial'")
    _, data = await ctx.client.request(
        "POST",
        f"/api/v1/benchmarks/{logical_id}/revisions/{revision}/freeze",
        token=ctx.token,
        params={"project_id": project_id},
        json_body={"compliance": "partial"},
    )
    return data


async def _handle_export_questions(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    project_id = ctx.project_id(args)
    logical_id = _req_logical_id(args)
    revision = _req_int(args, "revision", default=1, minimum=1)
    fmt = args.get("format", "json")
    if fmt not in ("json", "jsonl"):
        raise LabApiClientError(400, "bad_request", "format must be json or jsonl")
    _, data = await ctx.client.request(
        "GET",
        f"/api/v1/benchmarks/{logical_id}/revisions/{revision}/questions/export",
        token=ctx.token,
        params={"project_id": project_id, "format": fmt},
    )
    if fmt == "jsonl":
        return {"format": "jsonl", "content": data if isinstance(data, str) else str(data)}
    return data if isinstance(data, dict) else {"data": data}


# ---------------------------------------------------------------------------
# Answer Generation, Submission Parsing & Scoring Pipeline
# ---------------------------------------------------------------------------

async def _handle_get_submission_format(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    _, data = await ctx.client.request("GET", "/api/v1/submission-format", token=ctx.token)
    return data


def _serialize_answers_to_jsonl(
    answers: list[Any],
    *,
    method_name: str,
    method_version: Optional[str],
    notes: Optional[str],
) -> str:
    if not answers:
        raise LabApiClientError(400, "bad_request", "answers must not be empty")
    lines: list[str] = []
    if method_version is not None or notes is not None:
        header: dict[str, str] = {"method_name": method_name}
        if method_version is not None:
            header["method_version"] = method_version
        if notes is not None:
            header["notes"] = notes
        lines.append(json.dumps(header, ensure_ascii=False))
    for idx, item in enumerate(answers):
        if not isinstance(item, dict):
            raise LabApiClientError(400, "bad_request", f"answers[{idx}] must be an object")
        lines.append(json.dumps(item, ensure_ascii=False))
    return "\n".join(lines) + "\n"


async def _handle_submit_answers(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    project_id = ctx.project_id(args)
    logical_id = _req_logical_id(args)
    revision = _req_int(args, "revision", default=1, minimum=1)
    method_name = _req_str(args, "method_name", max_len=128)
    method_version = args.get("method_version")
    if method_version is not None and not isinstance(method_version, str):
        raise LabApiClientError(400, "bad_request", "method_version must be a string")
    notes = args.get("notes")
    if notes is not None and not isinstance(notes, str):
        raise LabApiClientError(400, "bad_request", "notes must be a string")

    raw_content = args.get("file_content")
    answers = args.get("answers")
    if bool(raw_content) == bool(answers):
        raise LabApiClientError(400, "bad_request", "Provide exactly one of file_content (JSONL string) or answers (list)")

    if answers is not None:
        if not isinstance(answers, list):
            raise LabApiClientError(400, "bad_request", "answers must be a list of objects")
        file_content = _serialize_answers_to_jsonl(
            answers,
            method_name=method_name,
            method_version=method_version,
            notes=notes,
        )
    else:
        if not isinstance(raw_content, str) or not raw_content.strip():
            raise LabApiClientError(400, "bad_request", "file_content must be a non-empty JSONL string")
        file_content = raw_content

    body: dict[str, Any] = {
        "method_name": method_name,
        "file_content": file_content,
        "accept_partial": bool(args.get("accept_partial", False)),
    }
    if method_version is not None and method_version.strip():
        body["method_version"] = method_version.strip()
    if notes is not None and notes.strip():
        body["notes"] = notes.strip()

    _, data = await ctx.client.request(
        "POST",
        f"/api/v1/benchmarks/{logical_id}/revisions/{revision}/submissions",
        token=ctx.token,
        params={"project_id": project_id},
        json_body=body,
    )
    return data


async def _handle_list_submissions(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    project_id = ctx.project_id(args)
    logical_id = _req_logical_id(args)
    revision = _req_int(args, "revision", default=1, minimum=1)
    _, data = await ctx.client.request(
        "GET",
        f"/api/v1/benchmarks/{logical_id}/revisions/{revision}/submissions",
        token=ctx.token,
        params={"project_id": project_id},
    )
    return data


async def _handle_run_baseline(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    project_id = ctx.project_id(args)
    logical_id = _req_logical_id(args)
    revision = _req_int(args, "revision", default=1, minimum=1)
    _, data = await ctx.client.request(
        "POST",
        f"/api/v1/benchmarks/{logical_id}/revisions/{revision}/baseline-run",
        token=ctx.token,
        params={"project_id": project_id},
        json_body={},
    )
    return data


async def _handle_run_answering_method(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    project_id = ctx.project_id(args)
    logical_id = _req_logical_id(args)
    revision = _req_int(args, "revision", default=1, minimum=1)
    body = _build_model_run_body(args)
    _, data = await ctx.client.request(
        "POST",
        f"/api/v1/benchmarks/{logical_id}/revisions/{revision}/method-runs",
        token=ctx.token,
        params={"project_id": project_id},
        json_body=body,
    )
    return data


async def _handle_start_judge_run(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    project_id = ctx.project_id(args)
    run_id = _req_uuid(args, "run_id")
    body = _build_model_run_body(args, allow_judge_errors_only=True)
    _, data = await ctx.client.request(
        "POST",
        f"/api/v1/runs/{run_id}/judge-runs",
        token=ctx.token,
        params={"project_id": project_id},
        json_body=body,
    )
    return data


async def _handle_get_judge_tasks(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    project_id = ctx.project_id(args)
    run_id = _req_uuid(args, "run_id")
    only_errors = _opt_bool(args, "judge_errors_only")
    params: dict[str, Any] = {"project_id": project_id}
    if only_errors is not None:
        params["judge_errors_only"] = "true" if only_errors else "false"
    _, data = await ctx.client.request(
        "GET",
        f"/api/v1/runs/{run_id}/judge-tasks",
        token=ctx.token,
        params=params,
    )
    return data


async def _handle_submit_judge_verdicts(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    project_id = ctx.project_id(args)
    run_id = _req_uuid(args, "run_id")
    raw_verdicts = args.get("verdicts")
    if not isinstance(raw_verdicts, list):
        raise LabApiClientError(400, "bad_request", "verdicts must be a list of judge verdict objects")
    body: dict[str, Any] = {
        "judge_model": _opt_str(args, "judge_model", 128) or "cli:agent",
        "verdicts": raw_verdicts,
    }
    only_errors = _opt_bool(args, "judge_errors_only")
    if only_errors is not None:
        body["judge_errors_only"] = only_errors
    _, data = await ctx.client.request(
        "POST",
        f"/api/v1/runs/{run_id}/judge-verdicts",
        token=ctx.token,
        params={"project_id": project_id},
        json_body=body,
    )
    return data


async def _handle_get_run_results(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    run_id = _req_uuid(args, "run_id")
    params: dict[str, Any] = {}
    ev_id = _opt_uuid(args, "evaluation_id")
    if ev_id is not None:
        params["evaluation_id"] = ev_id
    if args.get("metric_name") is not None:
        params["metric_name"] = _req_str(args, "metric_name", 64)
    if args.get("quota_bucket") is not None:
        params["quota_bucket"] = _req_str(args, "quota_bucket", 32)
    limit = _opt_int(args, "limit", minimum=1, maximum=200)
    if limit is not None:
        params["limit"] = limit
    if args.get("cursor") is not None:
        params["cursor"] = _req_str(args, "cursor", 512)
    _, data = await ctx.client.request(
        "GET",
        f"/api/v1/runs/{run_id}/results",
        token=ctx.token,
        params=params or None,
    )
    return data


async def _handle_get_submission_details(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    project_id = ctx.project_id(args)
    run_id = _req_uuid(args, "run_id")
    _, data = await ctx.client.request(
        "GET",
        f"/api/v1/runs/{run_id}/submission-details",
        token=ctx.token,
        params={"project_id": project_id},
    )
    return data


async def _handle_compare_runs(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    raw_ids = args.get("run_ids")
    if not isinstance(raw_ids, list) or not 2 <= len(raw_ids) <= 10:
        raise LabApiClientError(400, "bad_request", "run_ids must be a list of 2..10 UUID strings")
    cleaned: list[str] = []
    for item in raw_ids:
        if not isinstance(item, str):
            raise LabApiClientError(400, "bad_request", "each run_id must be a UUID string")
        try:
            cleaned.append(str(uuid.UUID(item.strip())))
        except ValueError:
            raise LabApiClientError(400, "bad_request", f"invalid run_id: {item}") from None
    _, data = await ctx.client.request(
        "GET",
        "/api/v1/comparisons",
        token=ctx.token,
        params={"run_ids": ",".join(cleaned)},
    )
    return data


async def _handle_submit_run_reviews(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    project_id = ctx.project_id(args)
    run_id = _req_uuid(args, "run_id")
    reviews = args.get("reviews")
    if not isinstance(reviews, list) or not 1 <= len(reviews) <= 100:
        raise LabApiClientError(400, "bad_request", "reviews must be a list of 1..100 review objects")
    _, data = await ctx.client.request(
        "POST",
        f"/api/v1/runs/{run_id}/reviews",
        token=ctx.token,
        params={"project_id": project_id},
        json_body={"reviews": reviews},
    )
    return data


async def _handle_get_run_reviews(ctx: ToolCallContext, args: dict[str, Any]) -> dict[str, Any]:
    project_id = ctx.project_id(args)
    run_id = _req_uuid(args, "run_id")
    _, data = await ctx.client.request(
        "GET",
        f"/api/v1/runs/{run_id}/reviews",
        token=ctx.token,
        params={"project_id": project_id},
    )
    return data


def _proj_prop() -> dict[str, Any]:
    return {"type": "string", "description": "Project UUID (optional when LAB_PROJECT_ID or X-Project-Id is configured)"}


def _bench_props() -> dict[str, Any]:
    return {
        "project_id": _proj_prop(),
        "logical_id": {"type": "string", "description": "Benchmark logical ID (e.g. 'bench-1')"},
        "revision": {"type": "integer", "minimum": 1, "default": 1, "description": "Benchmark revision number (default 1)"},
    }


def build_tool_registry() -> dict[str, ToolSpec]:
    specs = [
        ToolSpec(
            name="lab_health_status",
            description="Check LAB API readiness, database connectivity, and generation worker status.",
            input_schema={"type": "object", "additionalProperties": False, "properties": {}},
            handler=_handle_health_status,
            annotations=_RO,
        ),
        ToolSpec(
            name="lab_get_workspace",
            description="List documents, parse jobs, benchmarks, active question counts, and developer uploads in the project.",
            input_schema={"type": "object", "additionalProperties": False, "properties": {"project_id": _proj_prop()}},
            handler=_handle_get_workspace,
            annotations=_RO,
        ),
        ToolSpec(
            name="lab_get_job",
            description="Get status, stage, attempts, and parse progress of a background job.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["job_id"],
                "properties": {"job_id": {"type": "string", "description": "Job UUID"}},
            },
            handler=_handle_get_job,
            annotations=_RO,
        ),
        ToolSpec(
            name="lab_cancel_job",
            description="Cancel a queued or running background job.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["job_id"],
                "properties": {"job_id": {"type": "string", "description": "Job UUID"}},
            },
            handler=_handle_cancel_job,
            annotations=_DESTRUCTIVE,
        ),
        ToolSpec(
            name="lab_list_skills",
            description="List available Skills over MCP workflows (SKILL.md packages) with their tools and guardrails.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "category": {"type": "string", "description": "Optional skill category filter (e.g. 'generation', 'scoring', 'workspace')"},
                },
            },
            handler=_handle_list_skills,
            annotations=_RO,
        ),
        ToolSpec(
            name="lab_get_skill",
            description="Read the full workflow guide, steps, and guardrails of a Skill package (e.g. doc-eval-question-gen or doc-eval-answer-score).",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["skill_id"],
                "properties": {
                    "skill_id": {"type": "string", "description": "Skill identifier (e.g. 'doc-eval-question-gen', 'doc-eval-answer-score', 'doc-eval-workspace')"},
                },
            },
            handler=_handle_get_skill,
            annotations=_RO,
        ),
        ToolSpec(
            name="lab_upload_document",
            description="Upload a text-based PDF document to the project using either a local file_path (stdio only) or pdf_base64.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "project_id": _proj_prop(),
                    "file_path": {"type": "string", "description": "Local filesystem path to PDF (enabled in stdio mode only)"},
                    "pdf_base64": {"type": "string", "description": "Base64-encoded PDF bytes"},
                    "logical_id": {"type": "string", "description": "Optional logical document identifier"},
                    "idempotency_key": {"type": "string", "description": "Optional idempotency key"},
                },
            },
            handler=_handle_upload_document,
            annotations=_WRITE,
        ),
        ToolSpec(
            name="lab_parse_document",
            description="Queue a document.parse background job for an uploaded PDF version.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["document_id"],
                "properties": {
                    "document_id": {"type": "string", "description": "Document version UUID"},
                    "profile": {"type": "string", "default": "unstructured-oss-fast", "description": "Parser profile name"},
                    "page_selection": {"type": "array", "items": {"type": "integer", "minimum": 0}, "description": "Optional 0-based page indices"},
                    "budget_ref": {"type": "string"},
                    "idempotency_key": {"type": "string"},
                },
            },
            handler=_handle_parse_document,
            annotations=_WRITE,
        ),
        ToolSpec(
            name="lab_create_benchmark",
            description="Create a benchmark revision bound to a document version.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["document_version_id"],
                "properties": {
                    "project_id": _proj_prop(),
                    "document_version_id": {"type": "string", "description": "Document version UUID"},
                    "logical_id": {"type": "string", "description": "Optional benchmark logical ID"},
                },
            },
            handler=_handle_create_benchmark,
            annotations=_WRITE,
        ),
        ToolSpec(
            name="lab_plan_benchmark",
            description="Pin a succeeded parse job to a benchmark revision and build its material plan.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["logical_id"],
                "properties": {
                    **_bench_props(),
                    "parse_job_id": {"type": "string", "description": "Optional parse job UUID (defaults to latest succeeded parse)"},
                },
            },
            handler=_handle_plan_benchmark,
            annotations=_WRITE,
        ),
        ToolSpec(
            name="lab_estimate_run",
            description="Estimate worst-case LLM call count and USD cost before running generate, validate, answer, or judge.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["logical_id", "phase"],
                "properties": {
                    **_bench_props(),
                    "phase": {"type": "string", "enum": ["generate", "validate", "answer", "judge"]},
                    "question_count": {"type": "integer", "minimum": 1, "maximum": 1000},
                    "run_id": {"type": "string", "description": "Required when phase='judge'"},
                    "model": {"type": "string"},
                },
            },
            handler=_handle_estimate_run,
            annotations=_RO,
        ),
        ToolSpec(
            name="lab_get_generation_tasks",
            description="Fetch pinned-parse per-page prompts and bucket schemas (general, cross_page, confusable) so a local CLI agent (Claude/Codex/AGY) can generate questions directly with ZERO backend API key.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["logical_id"],
                "properties": {
                    **_bench_props(),
                    "question_count": {"type": "integer", "minimum": 1, "maximum": 1000},
                },
            },
            handler=_handle_get_generation_tasks,
            annotations=_RO,
        ),
        ToolSpec(
            name="lab_submit_generated_questions",
            description="Submit questions generated directly by a local CLI agent without LAB_GEN_API_KEY; backend validates contracts/attribution/grounding, deduplicates, and writes official questions + gold_answers.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["logical_id", "replies"],
                "properties": {
                    **_bench_props(),
                    "generator_model": {"type": "string", "default": "cli:agent", "description": "Identifier such as cli:claude, cli:codex, cli:agy"},
                    "question_count": {"type": "integer", "minimum": 1, "maximum": 1000},
                    "replies": {
                        "type": "array",
                        "description": "List of {call_id, reply} or {call_id, reply_text} matching lab_get_generation_tasks",
                        "items": {"type": "object"},
                    },
                },
            },
            handler=_handle_submit_generated_questions,
            annotations=_WRITE,
        ),
        ToolSpec(
            name="lab_get_validation_tasks",
            description="Fetch validation prompts (grounding check input) for unvalidated questions so a local CLI agent can validate without LAB_GEN_API_KEY.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["logical_id"],
                "properties": _bench_props(),
            },
            handler=_handle_get_validation_tasks,
            annotations=_RO,
        ),
        ToolSpec(
            name="lab_submit_validation_verdicts",
            description="Submit CLI-evaluated validation verdicts (supported, answerable_from_evidence, needs_outside_context) without LAB_GEN_API_KEY; backend combines code grounding checks and writes question_validations.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["logical_id", "verdicts"],
                "properties": {
                    **_bench_props(),
                    "validator_model": {"type": "string", "default": "cli:agent", "description": "Identifier such as cli:claude, cli:codex, cli:agy"},
                    "verdicts": {
                        "type": "array",
                        "description": "List of {call_id, supported, answerable_from_evidence, needs_outside_context} or {call_id, verdict_text}",
                        "items": {"type": "object"},
                    },
                },
            },
            handler=_handle_submit_validation_verdicts,
            annotations=_WRITE,
        ),
        ToolSpec(
            name="lab_generate_questions",
            description="(Server-worker fallback requiring LAB_GEN_API_KEY) Queue LLM question generation for a planned or validating benchmark.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["logical_id"],
                "properties": {
                    **_bench_props(),
                    "model": {"type": "string", "default": "claude-haiku-4-5-20251001"},
                    "question_count": {"type": "integer", "minimum": 1, "maximum": 1000},
                    "budget_cap_micros": {"type": "integer", "minimum": 1},
                    "max_output_tokens": {"type": "integer", "minimum": 1, "maximum": 500, "default": 500},
                },
            },
            handler=_handle_generate_questions,
            annotations=_WRITE,
        ),
        ToolSpec(
            name="lab_get_generation_progress",
            description="Check question generation/validation progress, counts by bucket, verdict summary, and ledger spend.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["logical_id"],
                "properties": _bench_props(),
            },
            handler=_handle_get_generation_progress,
            annotations=_RO,
        ),
        ToolSpec(
            name="lab_validate_questions",
            description="Queue automated validation (code grounding checks + model check) for generated questions.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["logical_id"],
                "properties": {
                    **_bench_props(),
                    "model": {"type": "string", "default": "claude-haiku-4-5-20251001"},
                    "budget_cap_micros": {"type": "integer", "minimum": 1},
                    "max_output_tokens": {"type": "integer", "minimum": 1, "maximum": 500, "default": 500},
                },
            },
            handler=_handle_validate_questions,
            annotations=_WRITE,
        ),
        ToolSpec(
            name="lab_review_questions",
            description="Owner/maintainer view of generated questions with validation verdicts and exclusion status.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["logical_id"],
                "properties": _bench_props(),
            },
            handler=_handle_review_questions,
            annotations=_RO,
        ),
        ToolSpec(
            name="lab_exclude_question",
            description="Record an append-only exclusion or restoration decision for a question while validating (owner only).",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["logical_id", "question_id", "excluded", "reason"],
                "properties": {
                    **_bench_props(),
                    "question_id": {"type": "string", "description": "Question UUID"},
                    "excluded": {"type": "boolean"},
                    "reason": {"type": "string", "minLength": 1, "maxLength": 500},
                },
            },
            handler=_handle_exclude_question,
            annotations=_DESTRUCTIVE,
        ),
        ToolSpec(
            name="lab_freeze_benchmark",
            description="Freeze a validating benchmark (owner only, all active questions must pass automated validation).",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["logical_id"],
                "properties": {
                    **_bench_props(),
                    "compliance": {"type": "string", "enum": ["partial"], "default": "partial"},
                },
            },
            handler=_handle_freeze_benchmark,
            annotations=_DESTRUCTIVE,
        ),
        ToolSpec(
            name="lab_export_questions",
            description="Export the participant-safe questions-only package of a frozen benchmark (contains zero answers or gold).",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["logical_id"],
                "properties": {
                    **_bench_props(),
                    "format": {"type": "string", "enum": ["json", "jsonl"], "default": "json"},
                },
            },
            handler=_handle_export_questions,
            annotations=_RO,
        ),
        ToolSpec(
            name="lab_get_submission_format",
            description="Fetch the lab-submission-1 JSONL format specification, example lines, and JSON schema.",
            input_schema={"type": "object", "additionalProperties": False, "properties": {}},
            handler=_handle_get_submission_format,
            annotations=_RO,
        ),
        ToolSpec(
            name="lab_submit_answers",
            description="Submit answers for a frozen benchmark (raw JSONL file_content or structured answers list), verify quotes, and compute rule-based scores.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["logical_id", "method_name"],
                "properties": {
                    **_bench_props(),
                    "method_name": {"type": "string", "minLength": 1, "maxLength": 128},
                    "method_version": {"type": "string", "maxLength": 128},
                    "notes": {"type": "string", "maxLength": 500},
                    "accept_partial": {"type": "boolean", "default": False},
                    "file_content": {"type": "string", "description": "Raw lab-submission-1 JSONL content"},
                    "answers": {
                        "type": "array",
                        "description": "Structured answer objects serialized to lab-submission-1 JSONL",
                        "items": {
                            "type": "object",
                            "required": ["question_id", "status"],
                            "properties": {
                                "question_id": {"type": "string"},
                                "status": {"type": "string", "enum": ["answered", "abstained"]},
                                "answer": {"type": "string"},
                                "sources": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "required": ["page", "text"],
                                        "properties": {
                                            "page": {"type": "integer", "minimum": 1},
                                            "text": {"type": "string"},
                                        },
                                    },
                                },
                                "reason": {"type": "string"},
                            },
                        },
                    },
                },
            },
            handler=_handle_submit_answers,
            annotations=_WRITE,
        ),
        ToolSpec(
            name="lab_list_submissions",
            description="List uploaded developer answer runs and their scoring/judging states for a benchmark revision.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["logical_id"],
                "properties": _bench_props(),
            },
            handler=_handle_list_submissions,
            annotations=_RO,
        ),
        ToolSpec(
            name="lab_run_baseline",
            description="Run the built-in local lexical retrieval baseline on a frozen benchmark (no LLM).",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["logical_id"],
                "properties": _bench_props(),
            },
            handler=_handle_run_baseline,
            annotations=_WRITE,
        ),
        ToolSpec(
            name="lab_run_answering_method",
            description="Queue the built-in local-retrieval LLM answering method run on a frozen benchmark.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["logical_id"],
                "properties": {
                    **_bench_props(),
                    "model": {"type": "string", "default": "claude-haiku-4-5-20251001"},
                    "budget_cap_micros": {"type": "integer", "minimum": 1},
                    "max_output_tokens": {"type": "integer", "minimum": 1, "maximum": 500, "default": 500},
                },
            },
            handler=_handle_run_answering_method,
            annotations=_WRITE,
        ),
        ToolSpec(
            name="lab_get_judge_tasks",
            description="Fetch per-question judge prompts, gold facts, claims, and verified source passages for a run so a local CLI agent (Claude/Codex/AGY) can judge directly with ZERO backend API key.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["run_id"],
                "properties": {
                    "project_id": _proj_prop(),
                    "run_id": {"type": "string", "description": "Run UUID"},
                    "judge_errors_only": {"type": "boolean", "default": False},
                },
            },
            handler=_handle_get_judge_tasks,
            annotations=_RO,
        ),
        ToolSpec(
            name="lab_submit_judge_verdicts",
            description="Submit JSON verdicts evaluated by a local CLI agent (Claude/Codex/AGY) without LAB_GEN_API_KEY; backend deterministically verifies spans/numbers/scopes and writes official question_scores.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["run_id", "verdicts"],
                "properties": {
                    "project_id": _proj_prop(),
                    "run_id": {"type": "string", "description": "Run UUID"},
                    "judge_model": {"type": "string", "default": "cli:agent", "description": "Identifier such as cli:claude, cli:codex, cli:agy"},
                    "judge_errors_only": {"type": "boolean", "default": False},
                    "verdicts": {
                        "type": "array",
                        "description": "One entry per judge task with call_id (or question_key) and facts/claims JSON (or raw verdict_text)",
                        "items": {"type": "object"},
                    },
                },
            },
            handler=_handle_submit_judge_verdicts,
            annotations=_WRITE,
        ),
        ToolSpec(
            name="lab_start_judge_run",
            description="(Server-worker fallback requiring LAB_GEN_API_KEY) Queue a background LLM judge job on a finished run.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["run_id"],
                "properties": {
                    "project_id": _proj_prop(),
                    "run_id": {"type": "string", "description": "Run UUID"},
                    "model": {"type": "string", "default": "claude-haiku-4-5-20251001"},
                    "budget_cap_micros": {"type": "integer", "minimum": 1},
                    "max_output_tokens": {"type": "integer", "minimum": 1, "maximum": 500, "default": 500},
                    "judge_errors_only": {"type": "boolean", "default": False},
                },
            },
            handler=_handle_start_judge_run,
            annotations=_WRITE,
        ),
        ToolSpec(
            name="lab_get_run_results",
            description="Fetch per-metric 0-100 summaries, source checks, judge summary (including rejudge_eligible_errors), and paginated scores for a run.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["run_id"],
                "properties": {
                    "run_id": {"type": "string", "description": "Run UUID"},
                    "evaluation_id": {"type": "string"},
                    "metric_name": {"type": "string"},
                    "quota_bucket": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                    "cursor": {"type": "string"},
                },
            },
            handler=_handle_get_run_results,
            annotations=_RO,
        ),
        ToolSpec(
            name="lab_get_submission_details",
            description="Fetch owner/maintainer per-question answers, matched/not-found quotes, scores, and reference side for an uploaded run.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["run_id"],
                "properties": {
                    "project_id": _proj_prop(),
                    "run_id": {"type": "string", "description": "Run UUID"},
                },
            },
            handler=_handle_get_submission_details,
            annotations=_RO,
        ),
        ToolSpec(
            name="lab_compare_runs",
            description="Compare 2 to 10 runs side by side per metric without weighted totals or rankings.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["run_ids"],
                "properties": {
                    "run_ids": {"type": "array", "minItems": 2, "maxItems": 10, "items": {"type": "string"}},
                },
            },
            handler=_handle_compare_runs,
            annotations=_RO,
        ),
        ToolSpec(
            name="lab_submit_run_reviews",
            description="Record append-only reviewed correctness values (0-100, human or model_assisted) next to judge scores.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["run_id", "reviews"],
                "properties": {
                    "project_id": _proj_prop(),
                    "run_id": {"type": "string", "description": "Run UUID"},
                    "reviews": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 100,
                        "items": {
                            "type": "object",
                            "required": ["question_id", "value", "reviewer_kind", "reviewer_label"],
                            "properties": {
                                "question_id": {"type": "string"},
                                "value": {"type": "number", "minimum": 0, "maximum": 100},
                                "reviewer_kind": {"type": "string", "enum": ["human", "model_assisted"]},
                                "reviewer_label": {"type": "string"},
                                "note": {"type": "string", "maxLength": 500},
                            },
                        },
                    },
                },
            },
            handler=_handle_submit_run_reviews,
            annotations=_WRITE,
        ),
        ToolSpec(
            name="lab_get_run_reviews",
            description="List latest reviewed correctness values and judge-vs-reviewed mean summary for a run.",
            input_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["run_id"],
                "properties": {
                    "project_id": _proj_prop(),
                    "run_id": {"type": "string", "description": "Run UUID"},
                },
            },
            handler=_handle_get_run_reviews,
            annotations=_RO,
        ),
    ]
    return {s.name: s for s in specs}
