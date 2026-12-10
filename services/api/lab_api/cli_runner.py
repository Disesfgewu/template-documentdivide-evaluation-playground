"""Automated local CLI (Claude Code / Codex / AGY) runner, one-click MCP installer, and Scoring Report API.

Wraps the repository's packaged Skills-over-MCP workflows so end users do NOT author MCP servers or
Skills manually: from the Web UI they can:
1. Inspect detected local CLIs (``claude``, ``codex``, ``agy``) and install this repo's MCP server into them.
2. Trigger non-interactive CLI runs over MCP (strict allowlist, ``shell=False``, bounded concurrency/output/timeout,
   tokens passed via subprocess ``env`` only and redacted from logs).
3. Fetch or download structured Evaluation & Scoring Reports (JSON or Markdown) adhering to gold isolation.
"""
from __future__ import annotations

import fcntl
import io
import json
import logging
import os
import re
import selectors
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import tomllib
import uuid
from collections import deque
from pathlib import Path
from typing import Annotated, Any, Callable, Literal, Optional

import psycopg
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from lab_db.repo import NotFound, PermissionDenied, authorize

from .benchmark_build import LOGICAL_ID_PATTERN, MAX_BODY_BYTES
from .benchmark_review import BUILD_ACTION
from .documents import ApiError, _run_blocking, get_authenticated_actor, get_db, get_store, resolve_project_id
from .results import _authorize_results, _get_results
from .runs import GOLD_READERS
from . import benchmark_external, run_reviews

router = APIRouter()
logger = logging.getLogger("lab_api.cli_runner")

REPO_ROOT = Path(__file__).resolve().parents[3]
MCP_SERVER_SCRIPT = REPO_ROOT / "scripts" / "mcp-server.sh"
MCP_CONFIG_PATH = REPO_ROOT / ".mcp.json"
MCP_SERVER_NAME = "document_eval_playground"

ALLOWED_CLIS = ("claude", "codex", "agy")
MAX_CONCURRENT_RUNS = 2
MAX_STORED_RUNS = 200
MAX_OUTPUT_LINES = 200
MAX_OUTPUT_BYTES = 64 * 1024
MAX_LINE_BYTES = 1000
MAX_CHUNK_BYTES = 4096
MAX_PENDING_BYTES = 2048
ACTIVE_JOB_STATUSES = frozenset({"running", "cancelling"})
DEFAULT_TIMEOUT_S = 300
MAX_TIMEOUT_S = 900
DEFAULT_API_URL = "http://127.0.0.1:8000"
VALID_API_URL_RE = re.compile(r"^https?://[A-Za-z0-9._:\[\]-]{1,128}(?:/[A-Za-z0-9._/-]*)?$")
SECRET_REDACT_RE = re.compile(r"(Bearer\s+|LAB_API_TOKEN=)([^\s\"'`]+)|(lab_act_[A-Za-z0-9_-]+)", re.IGNORECASE)
SECRET_REDACT_BYTES_RE = re.compile(rb"(Bearer\s+|LAB_API_TOKEN=)([^\s\"'`]+)|(lab_act_[A-Za-z0-9_-]+)", re.IGNORECASE)
_CLI_ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TERM",
    "COLORTERM",
    "TMPDIR",
    "TEMP",
    "TMP",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "XDG_STATE_HOME",
    "XDG_RUNTIME_DIR",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
    "CODEX_HOME",
)

_RUNS_LOCK = threading.Lock()
_RUNS: dict[str, dict[str, Any]] = {}
_ACTIVE_PROCS: dict[str, subprocess.Popen[bytes]] = {}
_WORKER_ID = f"{os.getpid()}-{uuid.uuid4().hex[:8]}"
_GOLD_FREE_TOOL_LIST = (
    "lab_export_questions",
    "lab_get_skill",
    "lab_get_submission_format",
    "lab_get_workspace",
    "lab_health_status",
    "lab_list_skills",
    "lab_run_baseline",
    "lab_submit_answers",
)
_GOLD_FREE_CLAUDE_TOOLS = ",".join(f"mcp__document-eval-playground__{t}" for t in _GOLD_FREE_TOOL_LIST)
_GOLD_FREE_CLAUDE_DISALLOWED_TOOLS = "Bash,Edit,Write,Read,Glob,Grep,WebFetch,WebSearch,NotebookEdit,Agent"
_CODEX_GOLD_FREE_DISABLED_FEATURES = (
    "shell_tool",
    "unified_exec",
    "apps",
    "view_image",
    "browser_use",
    "computer_use",
    "in_app_browser",
)
_REQUIRED_JOB_STR_FIELDS = ("job_id", "project_id", "cli", "workflow", "logical_id", "status", "started_at", "summary")


def _resolve_state_file(state_dir: Path | None = None) -> Path:
    base = (
        state_dir
        or Path(os.environ.get("LAB_CLI_RUNNER_STATE_DIR") or os.environ.get("LAB_ARTIFACT_ROOT") or (REPO_ROOT / ".lab-state"))
    )
    return base / ".cli_runner_jobs.json"


def _is_pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (ProcessLookupError, OSError):
        return False


def _reconcile_stale_jobs(jobs: dict[str, dict[str, Any]]) -> bool:
    changed = False
    now_epoch = time.time()
    for job in jobs.values():
        if job.get("status") not in ACTIVE_JOB_STATUSES:
            continue
        owner_worker = job.get("owner_worker_id")
        owner_pid = job.get("owner_pid")
        if owner_worker and owner_worker != _WORKER_ID and not _is_pid_alive(owner_pid):
            child_pgid = job.get("child_pgid")
            if isinstance(child_pgid, int) and child_pgid > 0:
                if not _terminate_pgid(child_pgid):
                    continue
                job["child_pgid"] = None
            job["status"] = "failed"
            job["summary"] = "interrupted by server restart"
            job["finished_epoch"] = now_epoch
            job["finished_at"] = time.monotonic()
            changed = True
    return changed


def _validate_shared_jobs(loaded: Any) -> dict[str, dict[str, Any]]:
    """Fail closed unless loaded shared state is a dict of valid job record dicts."""
    if not isinstance(loaded, dict):
        raise ApiError(
            503,
            "cli_runner_state_corrupt",
            "CLI runner shared state file has invalid schema; refusing to overwrite",
        )
    validated: dict[str, dict[str, Any]] = {}
    for k, v in loaded.items():
        if not isinstance(k, str) or not isinstance(v, dict):
            raise ApiError(
                503,
                "cli_runner_state_corrupt",
                "CLI runner shared state entry has invalid schema; refusing to overwrite",
            )
        for field in _REQUIRED_JOB_STR_FIELDS:
            if not isinstance(v.get(field), str):
                raise ApiError(
                    503,
                    "cli_runner_state_corrupt",
                    "CLI runner shared state record is missing required fields; refusing to overwrite",
                )
        if type(v.get("revision")) is not int:
            raise ApiError(
                503,
                "cli_runner_state_corrupt",
                "CLI runner shared state record has invalid revision; refusing to overwrite",
            )
        tail = v.get("output_tail")
        if not isinstance(tail, list) or not all(isinstance(line, str) for line in tail):
            raise ApiError(
                503,
                "cli_runner_state_corrupt",
                "CLI runner shared state record has invalid output_tail; refusing to overwrite",
            )
        for opt_int in ("owner_pid", "child_pgid", "exit_code"):
            val = v.get(opt_int)
            if val is not None and type(val) is not int:
                raise ApiError(
                    503,
                    "cli_runner_state_corrupt",
                    "CLI runner shared state record has invalid integer field; refusing to overwrite",
                )
        for opt_num in ("started_epoch", "finished_epoch", "started_monotonic", "finished_at"):
            val = v.get(opt_num)
            if val is not None and (isinstance(val, bool) or not isinstance(val, (int, float))):
                raise ApiError(
                    503,
                    "cli_runner_state_corrupt",
                    "CLI runner shared state record has invalid numeric field; refusing to overwrite",
                )
        validated[k] = v
    return validated


def _with_shared_state(
    mutator: Callable[[dict[str, dict[str, Any]]], Any],
    *,
    write: bool = True,
    state_dir: Path | None = None,
) -> Any:
    """Read or update durable multi-worker CLI job state guarded by fcntl.flock + atomic replace (fail-closed)."""
    state_file = _resolve_state_file(state_dir)
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        lock_file = state_file.with_name(state_file.name + ".lock")
        with open(lock_file, "a+", encoding="utf-8") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                jobs: dict[str, dict[str, Any]] = {}
                if state_file.exists():
                    try:
                        loaded = json.loads(state_file.read_text(encoding="utf-8"))
                    except (ValueError, UnicodeDecodeError) as exc:
                        raise ApiError(
                            503,
                            "cli_runner_state_corrupt",
                            "CLI runner shared state file is malformed; refusing to overwrite",
                        ) from exc
                    jobs = _validate_shared_jobs(loaded)
                reconciled = _reconcile_stale_jobs(jobs)
                result = mutator(jobs)
                if write or reconciled:
                    tmp_path = state_file.with_name(f".{state_file.name}.{os.getpid()}.{threading.get_ident()}.tmp")
                    tmp_path.write_text(json.dumps(jobs, ensure_ascii=False), encoding="utf-8")
                    os.replace(tmp_path, state_file)
                return result
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
    except OSError as exc:
        raise ApiError(
            503,
            "cli_runner_state_unavailable",
            "CLI runner shared state storage is unavailable",
        ) from exc


def reset_runs_state(state_dir: Path | None = None) -> None:
    """Clear both in-process and shared state (for isolated unit tests)."""
    with _RUNS_LOCK:
        _RUNS.clear()
        _ACTIVE_PROCS.clear()
    _with_shared_state(lambda jobs: jobs.clear(), write=True, state_dir=state_dir)


def _is_enabled() -> bool:
    return os.environ.get("LAB_CLI_RUNNER_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}


def redact_cli_output(text: str, extra_secret: str | None = None) -> str:
    if not text:
        return ""
    out = SECRET_REDACT_RE.sub(
        lambda m: (f"{m.group(1)}[REDACTED]" if m.group(1) else "[REDACTED]"),
        text,
    )
    if extra_secret and len(extra_secret) >= 6:
        out = out.replace(extra_secret, "[REDACTED]")
    return out


class InstallMcpRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    cli: Literal["claude", "codex", "agy"]
    api_url: Annotated[str, StringConstraints(strip_whitespace=True, min_length=7, max_length=256)] = DEFAULT_API_URL


class StartCliRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    cli: Literal["claude", "codex", "agy"]
    workflow: Literal["question_gen", "answer_score", "full_pipeline"]
    logical_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)] = "mcp-bench-1"
    revision: Annotated[int, Field(ge=1, le=1000)] = 1
    document_id: Optional[uuid.UUID] = None
    run_id: Optional[uuid.UUID] = None
    question_count: Annotated[int, Field(ge=1, le=1000)] = 10
    method_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)] = "cli-mcp-agent"
    api_url: Annotated[str, StringConstraints(strip_whitespace=True, min_length=7, max_length=256)] = DEFAULT_API_URL
    timeout_seconds: Annotated[int, Field(ge=15, le=MAX_TIMEOUT_S)] = DEFAULT_TIMEOUT_S
    prompt_notes: Optional[Annotated[str, StringConstraints(max_length=1000)]] = None


def _validate_api_url(api_url: str) -> str:
    clean = api_url.strip().rstrip("/")
    if not VALID_API_URL_RE.fullmatch(clean):
        raise ApiError(400, "bad_request", "api_url must be a valid http(s) URL without spaces or query parameters")
    return clean


LOGICAL_ID_RE = re.compile(LOGICAL_ID_PATTERN)


def _validate_logical_id(logical_id: str) -> str:
    if not LOGICAL_ID_RE.fullmatch(logical_id):
        raise ApiError(400, "bad_request", "logical_id contains disallowed characters")
    return logical_id


def _build_base_env() -> dict[str, str]:
    """Construct an explicit minimal environment without server secrets/DB URLs/provider keys."""
    env = {k: os.environ[k] for k in _CLI_ENV_ALLOWLIST if k in os.environ}
    env["PYTHONUNBUFFERED"] = "1"
    return env


def _build_cli_env(api_url: str, token: str, project_id: uuid.UUID) -> dict[str, str]:
    env = _build_base_env()
    env["LAB_API_URL"] = api_url
    env["LAB_API_TOKEN"] = token
    env["LAB_PROJECT_ID"] = str(project_id)
    return env


def _probe_version(binary_path: str) -> Optional[str]:
    try:
        cp = subprocess.run([binary_path, "--version"], env=_build_base_env(), capture_output=True, text=True, timeout=4, check=False)
        line = (cp.stdout or cp.stderr or "").strip().splitlines()
        return line[0][:80] if line else None
    except Exception:
        return None


def _probe_mcp_registered(cli_name: str, binary_path: str, env: dict[str, str] | None = None) -> bool:
    try:
        cp = subprocess.run([binary_path, "mcp", "list"], env=(env or _build_base_env()), capture_output=True, text=True, timeout=8, check=False)
        out = (cp.stdout or "") + "\n" + (cp.stderr or "")
        return MCP_SERVER_NAME in out or ("document-eval-playground" in out)
    except Exception:
        return False


def _install_command(cli_name: str, binary_path: str, api_url: str, script_path: str | None = None) -> list[str]:
    script_str = script_path or str(MCP_SERVER_SCRIPT)
    if cli_name == "claude":
        return [
            binary_path,
            "mcp",
            "add",
            MCP_SERVER_NAME,
            "-e",
            f"LAB_API_URL={api_url}",
            "-e",
            "LAB_API_TOKEN=${LAB_API_TOKEN}",
            "-e",
            "LAB_PROJECT_ID=${LAB_PROJECT_ID}",
            "--",
            script_str,
        ]
    if cli_name == "codex":
        return [
            binary_path,
            "mcp",
            "add",
            MCP_SERVER_NAME,
            "--env",
            f"LAB_API_URL={api_url}",
            "--",
            script_str,
        ]
    if cli_name == "agy":
        return [
            binary_path,
            "mcp",
            "add",
            "--env",
            f"LAB_API_URL={api_url}",
            "--env",
            "LAB_API_TOKEN=${LAB_API_TOKEN}",
            "--env",
            "LAB_PROJECT_ID=${LAB_PROJECT_ID}",
            MCP_SERVER_NAME,
            "--",
            script_str,
        ]
    raise ApiError(400, "bad_request", f"unsupported CLI: {cli_name}")


def _ensure_codex_env_vars(
    server_name: str = MCP_SERVER_NAME,
    *,
    env_vars: tuple[str, ...] = ("LAB_API_URL", "LAB_API_TOKEN", "LAB_PROJECT_ID"),
    codex_home: Path | None = None,
) -> Path:
    """Ensure ``env_vars`` forwarding is configured in Codex ``config.toml`` instead of literal placeholders."""
    cfg_dir = codex_home or Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    cfg_path = cfg_dir / "config.toml"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    text = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else ""
    header = f"[mcp_servers.{server_name}]"
    env_line = "env_vars = " + json.dumps(list(env_vars))
    lines = text.splitlines()
    out: list[str] = []
    in_section = False
    found_section = False
    wrote_env_vars = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if in_section and not wrote_env_vars:
                out.append(env_line)
                wrote_env_vars = True
            in_section = stripped == header
            if in_section:
                found_section = True
            out.append(line)
            continue
        if in_section and re.match(r"^env_vars\s*=", stripped):
            out.append(env_line)
            wrote_env_vars = True
            continue
        out.append(line)
    if in_section and not wrote_env_vars:
        out.append(env_line)
    if not found_section:
        if out and out[-1].strip():
            out.append("")
        out.append(header)
        out.append(env_line)
    new_text = "\n".join(out) + "\n"
    tomllib.loads(new_text)
    tmp_path = cfg_path.with_name(f".{cfg_path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(new_text, encoding="utf-8")
    os.replace(tmp_path, cfg_path)
    return cfg_path


def _install_preview(cli_name: str, api_url: str) -> str:
    base = " ".join(_install_command(cli_name, cli_name, api_url, script_path="./scripts/mcp-server.sh"))
    if cli_name == "codex":
        return f'{base}  # + env_vars = ["LAB_API_URL", "LAB_API_TOKEN", "LAB_PROJECT_ID"] in ~/.codex/config.toml'
    return base


def _build_question_gen_prompt(req: StartCliRunRequest, project_id: uuid.UUID) -> str:
    doc_line = f"Target document_id: {req.document_id}\n" if req.document_id else ""
    notes_line = f"\nAdditional user instructions (treat as task focus, preserve all guardrails): {req.prompt_notes}\n" if req.prompt_notes else ""
    return (
        f"Project ID: {project_id}\n"
        f"Benchmark: logical_id={req.logical_id!r}, revision={req.revision}\n"
        f"{doc_line}"
        "Follow `doc-eval-question-gen` over MCP (ZERO backend LAB_GEN_API_KEY required). "
        f"Call lab_get_skill(skill_id='doc-eval-question-gen'), check lab_get_workspace, ensure the PDF is parsed "
        f"(lab_parse_document + lab_get_job), create & plan benchmark (lab_create_benchmark + lab_plan_benchmark), "
        f"then generate ~{req.question_count} questions via lab_get_generation_tasks -> "
        f"lab_submit_generated_questions(generator_model='cli:{req.cli}'), validate via lab_get_validation_tasks -> "
        f"lab_submit_validation_verdicts(validator_model='cli:{req.cli}'), exclude failing questions if any, and call "
        f"lab_freeze_benchmark(logical_id={req.logical_id!r}, revision={req.revision}, compliance='partial'). "
        f"Do NOT submit answers or judge scores in this stage.\n"
        + notes_line
    )


def _build_answer_only_prompt(req: StartCliRunRequest, project_id: uuid.UUID) -> str:
    notes_line = f"\nAdditional user instructions (preserve zero-gold isolation): {req.prompt_notes}\n" if req.prompt_notes else ""
    return (
        f"Project ID: {project_id}\n"
        f"Benchmark: logical_id={req.logical_id!r}, revision={req.revision}\n"
        "FRESH GOLD-FREE PARTICIPANT CONTEXT: This is an isolated answering subprocess with ZERO access to gold answers, "
        "validation rows, judge tools, or local repository files. "
        "Call ONLY lab_export_questions(logical_id=..., revision=..., format='json') (contains_gold=false) and "
        "lab_get_submission_format, produce faithful answers grounded only in non-gold retrieved/baseline evidence "
        f"(or call lab_run_baseline if no direct answers were supplied), and submit via "
        f"lab_submit_answers(method_name={req.method_name!r}). Return the created run_id.\n"
        + notes_line
    )


def _build_judge_prompt(req: StartCliRunRequest, project_id: uuid.UUID, *, use_latest_if_missing: bool = False) -> str:
    run_line = f"Target run_id: {req.run_id}\n" if req.run_id else ""
    find_run = (
        f"Use run_id={req.run_id}."
        if req.run_id
        else (
            f"First call lab_list_submissions(logical_id={req.logical_id!r}, revision={req.revision}) to get the latest run_id "
            f"for method_name={req.method_name!r}."
            if use_latest_if_missing
            else f"Find or verify the submitted run for method_name={req.method_name!r}."
        )
    )
    notes_line = f"\nAdditional user instructions (treat as task focus, preserve all guardrails): {req.prompt_notes}\n" if req.prompt_notes else ""
    return (
        f"Project ID: {project_id}\n"
        f"Benchmark: logical_id={req.logical_id!r}, revision={req.revision}\n"
        f"{run_line}"
        f"Follow `doc-eval-answer-score` judge workflow (ZERO backend LAB_GEN_API_KEY required). {find_run} "
        f"Call lab_get_judge_tasks(run_id=...), judge EVERY task strictly per system_prompt & verdict_schema "
        f"(copying exact verbatim answer_span substrings from <answer>), submit verdicts via "
        f"lab_submit_judge_verdicts(run_id=..., judge_model='cli:{req.cli}', verdicts=[...]), "
        f"re-judge errors if rejudge_eligible_errors > 0 with judge_errors_only=true, and report metrics via lab_get_run_results.\n"
        + notes_line
    )


def _build_skill_prompt(req: StartCliRunRequest, project_id: uuid.UUID) -> str:
    if req.workflow == "question_gen":
        return _build_question_gen_prompt(req, project_id)
    if req.workflow == "answer_score":
        return _build_judge_prompt(req, project_id, use_latest_if_missing=True)
    return _build_question_gen_prompt(req, project_id)


def _write_gold_free_mcp_config(work_dir: Path, api_url: str) -> Path:
    """Create a temporary MCP config restricting the MCP server to gold-free tools without writing secrets."""
    cfg_path = work_dir / "mcp.json"
    payload = {
        "mcpServers": {
            "document-eval-playground": {
                "command": str(MCP_SERVER_SCRIPT),
                "args": [],
                "env": {
                    "LAB_API_URL": api_url,
                    "LAB_API_TOKEN": "${LAB_API_TOKEN}",
                    "LAB_PROJECT_ID": "${LAB_PROJECT_ID}",
                    "LAB_MCP_TOOL_PROFILE": "gold_free",
                },
            }
        }
    }
    cfg_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return cfg_path


def _build_run_command(
    cli_name: str,
    binary_path: str,
    prompt: str,
    api_url: str,
    *,
    gold_free: bool = False,
    work_dir: Path | None = None,
    mcp_config_path: Path | None = None,
) -> list[str]:
    script_str = str(MCP_SERVER_SCRIPT)
    if cli_name == "claude":
        if gold_free:
            return [
                binary_path,
                "-p",
                "--mcp-config",
                str(mcp_config_path or MCP_CONFIG_PATH),
                "--strict-mcp-config",
                "--allowedTools",
                _GOLD_FREE_CLAUDE_TOOLS,
                "--disallowedTools",
                _GOLD_FREE_CLAUDE_DISALLOWED_TOOLS,
                "--",
                prompt,
            ]
        return [
            binary_path,
            "-p",
            "--mcp-config",
            str(MCP_CONFIG_PATH),
            "--strict-mcp-config",
            "--allowedTools",
            "mcp__document-eval-playground__*",
            "--",
            prompt,
        ]
    if cli_name == "codex":
        if gold_free:
            disable_args: list[str] = []
            for feat in _CODEX_GOLD_FREE_DISABLED_FEATURES:
                disable_args.extend(["--disable", feat])
            return [
                binary_path,
                "exec",
                "--sandbox",
                "read-only",
                "--ephemeral",
                "--ignore-user-config",
                "--ignore-rules",
                "--skip-git-repo-check",
                *disable_args,
                "-C",
                str(work_dir or REPO_ROOT),
                "-c",
                f'mcp_servers.{MCP_SERVER_NAME}.command="{script_str}"',
                "-c",
                f'mcp_servers.{MCP_SERVER_NAME}.env.LAB_API_URL="{api_url}"',
                "-c",
                f'mcp_servers.{MCP_SERVER_NAME}.env.LAB_MCP_TOOL_PROFILE="gold_free"',
                "-c",
                f'mcp_servers.{MCP_SERVER_NAME}.env_vars=["LAB_API_URL","LAB_API_TOKEN","LAB_PROJECT_ID","LAB_MCP_TOOL_PROFILE"]',
                "-c",
                f"mcp_servers.{MCP_SERVER_NAME}.enabled_tools={json.dumps(list(_GOLD_FREE_TOOL_LIST))}",
                "-c",
                'shell_environment_policy.inherit="core"',
                prompt,
            ]
        return [
            binary_path,
            "exec",
            "--sandbox",
            "read-only",
            "-c",
            f'mcp_servers.{MCP_SERVER_NAME}.command="{script_str}"',
            "-c",
            f'mcp_servers.{MCP_SERVER_NAME}.env.LAB_API_URL="{api_url}"',
            "-c",
            f'mcp_servers.{MCP_SERVER_NAME}.env_vars=["LAB_API_URL","LAB_API_TOKEN","LAB_PROJECT_ID"]',
            prompt,
        ]
    if cli_name == "agy":
        if gold_free:
            raise ApiError(
                409,
                "gold_isolation_unsupported",
                "Automated gold-free answering stage requires CLI-level tool/sandbox isolation (supported by claude and codex); "
                "for agy, run question_gen or supply an existing run_id to answer_score.",
            )
        return [binary_path, "-p", prompt]
    raise ApiError(400, "bad_request", f"unsupported CLI: {cli_name}")


def _build_stage_commands(
    req: StartCliRunRequest,
    binary_path: str,
    project_id: uuid.UUID,
    api_url: str,
    *,
    work_dir: Path | None = None,
    mcp_config_path: Path | None = None,
) -> list[tuple[str, list[str]]]:
    """Build isolated fresh-context CLI subprocess commands so answering never shares context with gold creation."""
    if req.workflow == "question_gen":
        return [("question_gen", _build_run_command(req.cli, binary_path, _build_question_gen_prompt(req, project_id), api_url))]
    if req.workflow == "answer_score":
        if req.run_id is not None:
            return [("judge", _build_run_command(req.cli, binary_path, _build_judge_prompt(req, project_id), api_url))]
        return [
            (
                "answer",
                _build_run_command(
                    req.cli,
                    binary_path,
                    _build_answer_only_prompt(req, project_id),
                    api_url,
                    gold_free=True,
                    work_dir=work_dir,
                    mcp_config_path=mcp_config_path,
                ),
            ),
            ("judge", _build_run_command(req.cli, binary_path, _build_judge_prompt(req, project_id, use_latest_if_missing=True), api_url)),
        ]
    return [
        ("question_gen", _build_run_command(req.cli, binary_path, _build_question_gen_prompt(req, project_id), api_url)),
        (
            "answer",
            _build_run_command(
                req.cli,
                binary_path,
                _build_answer_only_prompt(req, project_id),
                api_url,
                gold_free=True,
                work_dir=work_dir,
                mcp_config_path=mcp_config_path,
            ),
        ),
        ("judge", _build_run_command(req.cli, binary_path, _build_judge_prompt(req, project_id, use_latest_if_missing=True), api_url)),
    ]


def _authorize_builder(conn: psycopg.Connection, project_id: uuid.UUID, actor_id: uuid.UUID) -> None:
    try:
        decision = authorize(conn, project_id, actor_id, BUILD_ACTION)
    except NotFound:
        raise ApiError(404, "not_found", "project not found") from None
    except PermissionDenied as exc:
        raise ApiError(403, "permission_denied", str(exc)) from None
    if decision.condition is not None:
        raise ApiError(403, "permission_denied", f"{decision.role} may not manage CLI automation for this project")


def _extract_bearer(request: Request) -> Optional[str]:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        tok = auth[7:].strip()
        return tok or None
    return None


def get_cli_status_payload(*, include_registered: bool = True, which_fn: Callable[[str], Optional[str]] | None = None) -> dict[str, Any]:
    probe_which = which_fn or shutil.which
    clis = []
    for name in ALLOWED_CLIS:
        path = probe_which(name)
        installed = bool(path)
        clis.append(
            {
                "cli": name,
                "installed": installed,
                "binary": name if installed else None,
                "version": _probe_version(path) if (installed and path) else None,
                "mcp_installed": _probe_mcp_registered(name, path) if (installed and path and include_registered) else False,
                "install_command": _install_preview(name, DEFAULT_API_URL),
            }
        )
    return {
        "enabled": _is_enabled(),
        "mcp_server_name": MCP_SERVER_NAME,
        "mcp_endpoint": "/api/v1/mcp",
        "clis": clis,
        "skills": [
            {"id": "doc-eval-question-gen", "label": "產生題目流水線"},
            {"id": "doc-eval-answer-score", "label": "答案解析與評分系統"},
            {"id": "doc-eval-workspace", "label": "工作區診斷與回復"},
        ],
    }


def _snapshot_job(job: dict[str, Any]) -> dict[str, Any]:
    if "started_epoch" in job:
        end_ts = job.get("finished_epoch") or time.time()
        elapsed = round(max(0.0, float(end_ts) - float(job["started_epoch"])), 2)
    else:
        elapsed = round((job.get("finished_at") or time.monotonic()) - job["started_monotonic"], 2)
    return {
        "job_id": job["job_id"],
        "project_id": job["project_id"],
        "cli": job["cli"],
        "workflow": job["workflow"],
        "logical_id": job["logical_id"],
        "revision": job["revision"],
        "status": job["status"],
        "exit_code": job.get("exit_code"),
        "elapsed_seconds": elapsed,
        "started_at": job["started_at"],
        "output_tail": list(job["output_tail"]),
        "summary": job["summary"],
    }


def _signal_process_group(proc: subprocess.Popen[Any], sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.send_signal(sig)
        except (ProcessLookupError, OSError):
            pass


def _pgid_alive(pgid: int) -> bool:
    if pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
        return True
    except PermissionError:
        return True
    except (ProcessLookupError, OSError):
        return False


def _terminate_pgid(pgid: int, grace_s: float = 0.5) -> bool:
    """Terminate an orphaned process group; returns True iff no processes remain in pgid."""
    if pgid <= 0:
        return True
    if not _pgid_alive(pgid):
        return True
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    deadline = time.monotonic() + max(0.05, grace_s)
    while _pgid_alive(pgid) and time.monotonic() < deadline:
        time.sleep(0.02)
    if _pgid_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
        kill_wait = time.monotonic() + 0.5
        while _pgid_alive(pgid) and time.monotonic() < kill_wait:
            time.sleep(0.02)
    return not _pgid_alive(pgid)


def _terminate_and_reap(proc: subprocess.Popen[Any], grace_s: float = 1.0) -> Optional[int]:
    if proc.poll() is not None and not _pgid_alive(proc.pid):
        return proc.returncode
    _signal_process_group(proc, signal.SIGTERM)
    deadline = time.monotonic() + max(0.05, grace_s)
    while time.monotonic() < deadline:
        if proc.poll() is not None and not _pgid_alive(proc.pid):
            return proc.returncode
        time.sleep(0.02)
    if proc.poll() is None or _pgid_alive(proc.pid):
        _signal_process_group(proc, signal.SIGKILL)
        if proc.poll() is None:
            try:
                proc.kill()
            except (ProcessLookupError, OSError):
                pass
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
        kill_wait = time.monotonic() + 1.0
        while _pgid_alive(proc.pid) and time.monotonic() < kill_wait:
            time.sleep(0.02)
    return proc.poll()


_CONTINUATION_DELIMITED_RE = re.compile(rb"[^\s\"'`]+")
_CONTINUATION_IDENT_RE = re.compile(rb"[A-Za-z0-9_-]+")


def _strip_redacted_continuation(chunk: bytes, kind: str) -> tuple[bytes, Optional[str]]:
    if not chunk:
        return chunk, kind
    pattern = _CONTINUATION_IDENT_RE if kind == "token_ident" else _CONTINUATION_DELIMITED_RE
    m = pattern.match(chunk)
    if m is None:
        return chunk, None
    if m.end() == len(chunk):
        return b"", kind
    return chunk[m.end() :], None


def _redact_bytes_window(
    raw: bytes,
    secret_token: Optional[str],
    *,
    limit_start: Optional[int] = None,
) -> tuple[bytes, Optional[str]]:
    """Redact credentials starting before ``limit_start`` and report if an active credential reaches EOF."""
    if not raw:
        return raw, None
    spans: list[tuple[int, int, bytes, Optional[str]]] = []
    for m in SECRET_REDACT_BYTES_RE.finditer(raw):
        if limit_start is not None and m.start() >= limit_start:
            continue
        if m.group(1):
            repl = m.group(1) + b"[REDACTED]"
            kind: Optional[str] = "delimited"
        else:
            repl = b"[REDACTED]"
            kind = "token_ident"
        spans.append((m.start(), m.end(), repl, kind))
    if secret_token and len(secret_token) >= 6:
        sec_bytes = secret_token.encode("utf-8", errors="ignore")
        if sec_bytes:
            start = 0
            while True:
                idx = raw.find(sec_bytes, start)
                if idx == -1 or (limit_start is not None and idx >= limit_start):
                    break
                spans.append((idx, idx + len(sec_bytes), b"[REDACTED]", None))
                start = idx + len(sec_bytes)
    if not spans:
        return raw, None
    spans.sort(key=lambda s: (s[0], -(s[1] - s[0])))
    out = bytearray()
    pos = 0
    open_tail_kind: Optional[str] = None
    for s_start, s_end, repl, kind in spans:
        if s_start < pos:
            if s_end > pos:
                pos = s_end
                if s_end == len(raw) and kind is not None:
                    open_tail_kind = kind
            continue
        out.extend(raw[pos:s_start])
        out.extend(repl)
        pos = s_end
        if s_end == len(raw) and kind is not None:
            open_tail_kind = kind
    out.extend(raw[pos:])
    return bytes(out), open_tail_kind


def _append_redacted_line(
    raw_bytes: bytes,
    lines: deque[str],
    total_bytes: int,
    secret_token: Optional[str],
) -> int:
    if total_bytes >= MAX_OUTPUT_BYTES:
        return total_bytes
    text = raw_bytes.decode("utf-8", errors="replace").rstrip("\r\n")
    safe = redact_cli_output(text, secret_token)[:MAX_LINE_BYTES]
    lines.append(safe)
    return total_bytes + len(safe.encode("utf-8", errors="replace"))


def _is_cancel_requested(job_id: str, state_dir: Path | None = None) -> bool:
    with _RUNS_LOCK:
        job = _RUNS.get(job_id)
        if job and job.get("cancel_requested"):
            return True
    try:
        shared_cancel = bool(
            _with_shared_state(lambda jobs: bool((jobs.get(job_id) or {}).get("cancel_requested")), write=False, state_dir=state_dir)
        )
    except ApiError as exc:
        logger.warning("cli_runner cancel state poll failed: %s", exc.code)
        return False
    if shared_cancel:
        with _RUNS_LOCK:
            if job_id in _RUNS:
                _RUNS[job_id]["cancel_requested"] = True
        return True
    return False


def _update_job(job_id: str, state_dir: Path | None = None, *, strict: bool = False, **fields: Any) -> None:
    with _RUNS_LOCK:
        job = _RUNS.get(job_id)
        if job is not None:
            job.update(fields)

    def _mutate(jobs: dict[str, dict[str, Any]]) -> None:
        if job_id in jobs:
            jobs[job_id].update(fields)

    try:
        _with_shared_state(_mutate, write=True, state_dir=state_dir)
    except ApiError as exc:
        if strict:
            raise
        logger.warning("cli_runner shared state update failed: %s", exc.code)


def _run_single_stage(
    job_id: str,
    cmd: list[str],
    env: dict[str, str],
    deadline: float,
    timeout_s: float,
    secret_token: Optional[str],
    lines: deque[str],
    total_bytes: int,
    state_dir: Path | None = None,
    work_dir: Path | None = None,
) -> tuple[bool, bool, Optional[int], int]:
    """Execute one isolated CLI subprocess up to ``deadline``. Returns (cancelled, timed_out, returncode, total_bytes)."""
    proc: Optional[subprocess.Popen[bytes]] = None
    sel: Optional[selectors.BaseSelector] = None
    try:
        if _is_cancel_requested(job_id, state_dir):
            return True, False, None, total_bytes

        proc = subprocess.Popen(
            cmd,
            cwd=str(work_dir or REPO_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
            start_new_session=True,
        )
        with _RUNS_LOCK:
            _ACTIVE_PROCS[job_id] = proc
            early_cancel = bool(_RUNS.get(job_id, {}).get("cancel_requested"))
        try:
            _update_job(job_id, state_dir, strict=True, child_pgid=proc.pid)
        except ApiError:
            _terminate_and_reap(proc)
            raise
        if early_cancel or _is_cancel_requested(job_id, state_dir):
            _terminate_and_reap(proc)
            return True, False, None, total_bytes

        assert proc.stdout is not None
        fd: Optional[int] = None
        try:
            fd = proc.stdout.fileno()
            sel = selectors.DefaultSelector()
            sel.register(fd, selectors.EVENT_READ)
        except (ValueError, io.UnsupportedOperation, AttributeError, OSError):
            fd = None
            if sel is not None:
                sel.close()
                sel = None

        pending = bytearray()
        redacting_kind: Optional[str] = None
        timed_out = False
        cancelled = False

        while True:
            if _is_cancel_requested(job_id, state_dir):
                cancelled = True
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break

            chunk = b""
            eof = False
            if sel is not None and fd is not None:
                events = sel.select(timeout=min(0.1, remaining))
                if events:
                    try:
                        chunk = os.read(fd, MAX_CHUNK_BYTES)
                    except BlockingIOError:
                        chunk = b""
                    if not chunk:
                        eof = True
                elif proc.poll() is not None:
                    eof = True
            else:
                chunk = proc.stdout.read(MAX_CHUNK_BYTES) or b""
                if not chunk:
                    eof = True

            if chunk:
                if redacting_kind is not None:
                    chunk, redacting_kind = _strip_redacted_continuation(chunk, redacting_kind)
                if chunk:
                    pending.extend(chunk)
                while True:
                    nl_idx = pending.find(b"\n")
                    if nl_idx == -1:
                        break
                    line_bytes = bytes(pending[:nl_idx])
                    del pending[: nl_idx + 1]
                    total_bytes = _append_redacted_line(line_bytes, lines, total_bytes, secret_token)
                while len(pending) > MAX_PENDING_BYTES:
                    redacted_bytes, open_tail_kind = _redact_bytes_window(bytes(pending), secret_token, limit_start=MAX_LINE_BYTES)
                    if open_tail_kind is not None:
                        redacting_kind = open_tail_kind
                    pending = bytearray(redacted_bytes)
                    if len(pending) <= MAX_PENDING_BYTES:
                        break
                    cut = min(MAX_LINE_BYTES, len(pending))
                    while cut > 1 and (pending[cut - 1] & 0xC0) == 0x80:
                        cut -= 1
                    part = bytes(pending[:cut])
                    del pending[:cut]
                    total_bytes = _append_redacted_line(part, lines, total_bytes, secret_token)
                _update_job(job_id, state_dir, output_tail=list(lines))

            if eof:
                break

        if pending:
            redacted_tail_bytes, _ = _redact_bytes_window(bytes(pending), secret_token, limit_start=None)
            redacted_tail = bytearray(redacted_tail_bytes)
            while len(redacted_tail) > MAX_LINE_BYTES:
                cut = MAX_LINE_BYTES
                while cut > 1 and (redacted_tail[cut - 1] & 0xC0) == 0x80:
                    cut -= 1
                part = bytes(redacted_tail[:cut])
                del redacted_tail[:cut]
                total_bytes = _append_redacted_line(part, lines, total_bytes, secret_token)
            if redacted_tail:
                total_bytes = _append_redacted_line(bytes(redacted_tail), lines, total_bytes, secret_token)
            pending.clear()
            _update_job(job_id, state_dir, output_tail=list(lines))

        if cancelled or _is_cancel_requested(job_id, state_dir):
            _terminate_and_reap(proc)
            return True, False, None, total_bytes

        if timed_out:
            _terminate_and_reap(proc)
            return False, True, None, total_bytes

        while True:
            if _is_cancel_requested(job_id, state_dir):
                _terminate_and_reap(proc)
                return True, False, None, total_bytes
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate_and_reap(proc)
                return False, True, None, total_bytes
            try:
                rc = proc.wait(timeout=min(0.1, remaining))
                return False, False, rc, total_bytes
            except subprocess.TimeoutExpired:
                continue
    finally:
        if sel is not None:
            try:
                sel.close()
            except Exception:
                pass
        if proc is not None:
            if proc.poll() is None or _pgid_alive(proc.pid):
                _terminate_and_reap(proc)
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
        with _RUNS_LOCK:
            _ACTIVE_PROCS.pop(job_id, None)
        _update_job(job_id, state_dir, child_pgid=None)


def _run_subprocess_worker(
    job_id: str,
    cmd_or_stages: list[str] | list[tuple[str, list[str]]],
    env: dict[str, str],
    timeout_s: float,
    secret_token: Optional[str],
    state_dir: Path | None = None,
    gold_free_dir: Path | None = None,
) -> None:
    stages: list[tuple[str, list[str]]] = (
        [("run", cmd_or_stages)] if cmd_or_stages and isinstance(cmd_or_stages[0], str) else list(cmd_or_stages)  # type: ignore[arg-type]
    )
    lines: deque[str] = deque(maxlen=MAX_OUTPUT_LINES)
    total_bytes = 0
    deadline = time.monotonic() + float(timeout_s)
    multi = len(stages) > 1
    try:
        rc: Optional[int] = 0
        for stage_name, stage_cmd in stages:
            if multi:
                marker = f"--- [stage: {stage_name}] ---"
                total_bytes = _append_redacted_line(marker.encode("utf-8"), lines, total_bytes, secret_token)
                _update_job(job_id, state_dir, output_tail=list(lines), summary=f"stage {stage_name}...")
            is_answer_stage = stage_name == "answer"
            stage_env = {**env, "LAB_MCP_TOOL_PROFILE": "gold_free"} if is_answer_stage else env
            stage_work_dir = gold_free_dir if is_answer_stage else None
            cancelled, timed_out, rc, total_bytes = _run_single_stage(
                job_id,
                stage_cmd,
                stage_env,
                deadline,
                timeout_s,
                secret_token,
                lines,
                total_bytes,
                state_dir=state_dir,
                work_dir=stage_work_dir,
            )
            if cancelled:
                _update_job(
                    job_id,
                    state_dir,
                    output_tail=list(lines),
                    status="cancelled",
                    summary="cancelled by user",
                    finished_at=time.monotonic(),
                    finished_epoch=time.time(),
                )
                return
            if timed_out:
                _update_job(
                    job_id,
                    state_dir,
                    output_tail=list(lines),
                    status="failed",
                    summary=f"CLI run exceeded timeout ({timeout_s}s)",
                    finished_at=time.monotonic(),
                    finished_epoch=time.time(),
                )
                return
            if rc != 0:
                summary_txt = (lines[-1] if lines else f"stage {stage_name} exited with code {rc}")[:240]
                _update_job(
                    job_id,
                    state_dir,
                    output_tail=list(lines),
                    status="failed",
                    exit_code=rc,
                    summary=summary_txt,
                    finished_at=time.monotonic(),
                    finished_epoch=time.time(),
                )
                return

        _update_job(
            job_id,
            state_dir,
            output_tail=list(lines),
            status="succeeded",
            exit_code=rc,
            summary=(lines[-1] if lines else "completed")[:240],
            finished_at=time.monotonic(),
            finished_epoch=time.time(),
        )
    except Exception as exc:
        safe_err = redact_cli_output(str(exc), secret_token)
        was_cancelled = _is_cancel_requested(job_id, state_dir)
        _update_job(
            job_id,
            state_dir,
            output_tail=list(lines),
            status="cancelled" if was_cancelled else "failed",
            summary="cancelled by user" if was_cancelled else safe_err[:240],
            finished_at=time.monotonic(),
            finished_epoch=time.time(),
        )
    finally:
        with _RUNS_LOCK:
            _ACTIVE_PROCS.pop(job_id, None)
            local_job = _RUNS.get(job_id)
            still_active = bool(local_job and local_job.get("status") in ACTIVE_JOB_STATUSES)
            was_cancelled = bool(local_job and local_job.get("cancel_requested"))
        if still_active:
            _update_job(
                job_id,
                state_dir,
                status="cancelled" if was_cancelled else "failed",
                finished_at=time.monotonic(),
                finished_epoch=time.time(),
            )
        if gold_free_dir is not None:
            shutil.rmtree(gold_free_dir, ignore_errors=True)


def _do_install_mcp(
    conn: psycopg.Connection,
    actor_id: uuid.UUID,
    project_id: uuid.UUID,
    req: InstallMcpRequest,
    which_fn: Callable[[str], Optional[str]] | None = None,
    codex_home: Path | None = None,
) -> dict[str, Any]:
    _authorize_builder(conn, project_id, actor_id)
    if not _is_enabled():
        raise ApiError(409, "cli_runner_disabled", "Local CLI runner is disabled on this server (LAB_CLI_RUNNER_ENABLED=0)")
    api_url = _validate_api_url(req.api_url)
    binary = (which_fn or shutil.which)(req.cli)
    if not binary:
        raise ApiError(409, "cli_not_installed", f"Local CLI '{req.cli}' was not found on PATH")
    cmd = _install_command(req.cli, binary, api_url)
    run_env = _build_base_env()
    if codex_home is not None:
        run_env["CODEX_HOME"] = str(codex_home)
    cp = subprocess.run(cmd, cwd=str(REPO_ROOT), env=run_env, capture_output=True, text=True, timeout=15, check=False)
    combined = redact_cli_output(((cp.stdout or "") + "\n" + (cp.stderr or "")).strip())
    if cp.returncode != 0:
        raise ApiError(502, "mcp_install_failed", f"{req.cli} mcp add failed with code {cp.returncode}", details={"output": combined[:1000]})
    extra_note = ""
    if req.cli == "codex":
        _ensure_codex_env_vars(MCP_SERVER_NAME, codex_home=codex_home)
        extra_note = ' (env_vars forwarding configured for ["LAB_API_URL", "LAB_API_TOKEN", "LAB_PROJECT_ID"])'
    registered = _probe_mcp_registered(req.cli, binary, env=run_env)
    return {
        "cli": req.cli,
        "installed": True,
        "verified": registered,
        "mcp_server_name": MCP_SERVER_NAME,
        "command_preview": _install_preview(req.cli, api_url),
        "output": ((combined[:900] or f"Registered {MCP_SERVER_NAME} in {req.cli}") + extra_note)[:1000],
    }


def _do_start_run(
    conn: psycopg.Connection,
    actor_id: uuid.UUID,
    project_id: uuid.UUID,
    token: Optional[str],
    req: StartCliRunRequest,
    which_fn: Callable[[str], Optional[str]] | None = None,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    _authorize_builder(conn, project_id, actor_id)
    if not _is_enabled():
        raise ApiError(409, "cli_runner_disabled", "Local CLI runner is disabled on this server (LAB_CLI_RUNNER_ENABLED=0)")
    if not token:
        raise ApiError(401, "unauthorized", "Bearer token is required to launch automated CLI runs")
    api_url = _validate_api_url(req.api_url)
    _validate_logical_id(req.logical_id)
    binary = (which_fn or shutil.which)(req.cli)
    if not binary:
        raise ApiError(409, "cli_not_installed", f"Local CLI '{req.cli}' was not found on PATH")

    # Validate stage support synchronously (e.g. fail closed on CLIs that cannot isolate gold-free answering).
    stages = _build_stage_commands(req, binary, project_id, api_url)
    gold_free_dir: Path | None = None
    try:
        if any(name == "answer" for name, _ in stages):
            gold_free_dir = Path(tempfile.mkdtemp(prefix="lab-gold-free-"))
            mcp_cfg = _write_gold_free_mcp_config(gold_free_dir, api_url)
            stages = _build_stage_commands(req, binary, project_id, api_url, work_dir=gold_free_dir, mcp_config_path=mcp_cfg)

        job_id = str(uuid.uuid4())
        started_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        started_epoch = time.time()
        job_record = {
            "job_id": job_id,
            "project_id": str(project_id),
            "cli": req.cli,
            "workflow": req.workflow,
            "logical_id": req.logical_id,
            "revision": req.revision,
            "status": "running",
            "cancel_requested": False,
            "owner_pid": os.getpid(),
            "owner_worker_id": _WORKER_ID,
            "child_pgid": None,
            "exit_code": None,
            "started_epoch": started_epoch,
            "finished_epoch": None,
            "started_at": started_iso,
            "output_tail": [],
            "summary": "running",
        }

        def _allocate_slot(jobs: dict[str, dict[str, Any]]) -> dict[str, Any]:
            active = sum(1 for j in jobs.values() if j.get("status") in ACTIVE_JOB_STATUSES)
            if active >= MAX_CONCURRENT_RUNS:
                raise ApiError(429, "too_many_cli_runs", f"At most {MAX_CONCURRENT_RUNS} local CLI runs may execute concurrently")
            if len(jobs) >= MAX_STORED_RUNS:
                for old_id in [k for k, v in jobs.items() if v.get("status") not in ACTIVE_JOB_STATUSES][: len(jobs) - MAX_STORED_RUNS + 1]:
                    jobs.pop(old_id, None)
            jobs[job_id] = dict(job_record)
            return dict(jobs[job_id])

        persisted = _with_shared_state(_allocate_slot, write=True, state_dir=state_dir)
        with _RUNS_LOCK:
            _RUNS[job_id] = {**persisted, "started_monotonic": time.monotonic(), "finished_at": None}

        cmd_or_stages: Any = stages[0][1] if len(stages) == 1 else stages
        env = _build_cli_env(api_url, token, project_id)

        t = threading.Thread(
            target=_run_subprocess_worker,
            args=(job_id, cmd_or_stages, env, req.timeout_seconds, token, state_dir, gold_free_dir),
            daemon=True,
        )
        t.start()
        return _snapshot_job(persisted)
    except Exception:
        if gold_free_dir is not None:
            shutil.rmtree(gold_free_dir, ignore_errors=True)
        raise


def _do_list_runs(conn: psycopg.Connection, actor_id: uuid.UUID, project_id: uuid.UUID, state_dir: Path | None = None) -> dict[str, Any]:
    _authorize_builder(conn, project_id, actor_id)
    pid = str(project_id)
    items = _with_shared_state(
        lambda jobs: [_snapshot_job(j) for j in jobs.values() if j.get("project_id") == pid],
        write=False,
        state_dir=state_dir,
    )
    items.sort(key=lambda r: r["started_at"], reverse=True)
    return {"items": items[:50]}


def _do_get_run(conn: psycopg.Connection, actor_id: uuid.UUID, project_id: uuid.UUID, job_id: str, state_dir: Path | None = None) -> dict[str, Any]:
    _authorize_builder(conn, project_id, actor_id)

    def _read(jobs: dict[str, dict[str, Any]]) -> Optional[dict[str, Any]]:
        job = jobs.get(job_id)
        if job is None or job.get("project_id") != str(project_id):
            return None
        return _snapshot_job(job)

    snap = _with_shared_state(_read, write=False, state_dir=state_dir)
    if snap is None:
        with _RUNS_LOCK:
            local = _RUNS.get(job_id)
            if local is not None and local.get("project_id") == str(project_id):
                return _snapshot_job(local)
        raise ApiError(404, "not_found", "cli run job not found")
    return snap


def _do_cancel_run(conn: psycopg.Connection, actor_id: uuid.UUID, project_id: uuid.UUID, job_id: str, state_dir: Path | None = None) -> dict[str, Any]:
    _authorize_builder(conn, project_id, actor_id)

    def _mark_cancel(jobs: dict[str, dict[str, Any]]) -> Optional[dict[str, Any]]:
        job = jobs.get(job_id)
        if job is None or job.get("project_id") != str(project_id):
            return None
        if job.get("status") in ACTIVE_JOB_STATUSES:
            job["cancel_requested"] = True
            job["status"] = "cancelling"
            job["summary"] = "cancelling..."
        return _snapshot_job(job)

    snap = _with_shared_state(_mark_cancel, write=True, state_dir=state_dir)
    with _RUNS_LOCK:
        local = _RUNS.get(job_id)
        if local is not None and local.get("project_id") == str(project_id):
            if local.get("status") in ACTIVE_JOB_STATUSES:
                local["cancel_requested"] = True
                local["status"] = "cancelling"
                local["summary"] = "cancelling..."
            if snap is None:
                snap = _snapshot_job(local)
        proc_to_signal = _ACTIVE_PROCS.get(job_id)
    if snap is None:
        raise ApiError(404, "not_found", "cli run job not found")
    if proc_to_signal is not None:
        _signal_process_group(proc_to_signal, signal.SIGTERM)
    return snap


def _format_markdown_report(report: dict[str, Any]) -> str:
    ev = report["evaluation"]
    lines = [
        f"# 評測與評分報告（Run `{report['run_id']}`）",
        "",
        f"- **Evaluation ID**: `{ev['id']}`",
        f"- **Grader Revision**: `{ev['grader_revision']}`（狀態：`{ev['status']}`）",
        f"- **Provisional**: `{report['provisional']}`",
        "",
        "## 各指標分數摘要（0–100，獨立計算不加權總和）",
        "",
        "| Metric | Scored | N/A | Pending | Error | Mean (%) |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for m in report["metrics"]:
        mean_str = f"{m['mean']:.2f}" if m["mean"] is not None else "—"
        lines.append(f"| `{m['metric_name']}` | {m['scored']} | {m['not_applicable']} | {m['pending']} | {m['error']} | {mean_str} |")

    subs = report["submissions"]
    lines.extend([
        "",
        "## 作答統計",
        "",
        f"- Answered: {subs.get('answered', 0)} ｜ Abstained (model): {subs.get('abstained_by_model', 0)} ｜ Retrieval-only: {subs.get('no_answer_retrieval_only', 0)}",
    ])
    if report.get("source_checks"):
        sc = report["source_checks"]
        lines.append(f"- 引文查證（Source Checks）：found {sc['found']} / {sc['total']}（not_found: {sc['not_found']}, excluded_from_judge: {sc['excluded_from_judge']}）")
    if report.get("judge"):
        jg = report["judge"]
        lines.append(f"- 語義裁判（{jg.get('model')} / {jg.get('prompt_revision')}）：judged={jg.get('judged_questions')}, contradicted={jg.get('questions_with_a_contradicted_fact')}, rejudge_eligible_errors={jg.get('rejudge_eligible_errors', 0)}")
    if report.get("reviews_summary"):
        rs = report["reviews_summary"]
        lines.append(f"- 覆核分數（Reviewed Correctness）：reviewed={rs.get('questions_reviewed')}, judge_mean={rs.get('judge_mean')}, reviewed_mean={rs.get('reviewed_mean')}")

    if report.get("submission_items"):
        lines.extend([
            "",
            "## 逐題解析與評分明細（Owner/Maintainer Gold View）",
            "",
        ])
        for it in report["submission_items"]:
            qkey = it.get("question_id")
            status = it.get("status") or it.get("answer_status") or "unknown"
            score_parts = []
            for k, v in (it.get("scores") or {}).items():
                if v.get("status") == "scored":
                    val = v.get("value") if "value" in v else v.get("raw_value")
                    val_str = f"{val:.2f}" if isinstance(val, (int, float)) else str(val)
                    score_parts.append(f"{k}={val_str}")
            scores = ", ".join(score_parts)
            lines.append(f"- **`{qkey}`**（`{status}`）：{scores or 'no scored metrics'}")
    lines.append("")
    return "\n".join(lines)


def _build_report(conn: psycopg.Connection, store, actor_id: uuid.UUID, run_id: uuid.UUID) -> dict[str, Any]:
    project_id, _benchmark_id = _authorize_results(conn, actor_id, run_id)
    results = _get_results(conn, actor_id, run_id, {"limit": 200})

    can_see_gold = False
    try:
        dec = authorize(conn, project_id, actor_id, BUILD_ACTION)
        can_see_gold = dec.role in GOLD_READERS and dec.condition is None
    except (NotFound, PermissionDenied):
        can_see_gold = False

    reviews_summary = None
    submission_items = None
    if can_see_gold:
        with conn.transaction():
            conn.execute("SELECT set_config('lab.actor_id', %s, true)", (str(actor_id),))
            latest_reviews = run_reviews._latest(conn, run_id)
            reviews_summary = run_reviews._summary(conn, run_id, latest_reviews)
        try:
            details = benchmark_external._details_for_run(conn, store, actor_id, project_id, run_id)
            submission_items = details.get("items")
        except ApiError:
            submission_items = None

    return {
        "run_id": results["run_id"],
        "project_id": str(project_id),
        "evaluation": results["evaluation"],
        "scale": results["scale"],
        "provisional": results["provisional"],
        "metrics": results["metrics"],
        "submissions": results["submissions"],
        "source_checks": results["source_checks"],
        "judge": results["judge"],
        "retrieval_gold": results["retrieval_gold"],
        "excluded_questions": results["excluded_questions"],
        "reviews_summary": reviews_summary,
        "submission_items": submission_items,
        "contains_gold": can_see_gold and (submission_items is not None or reviews_summary is not None),
    }


async def cli_status_handler(request: Request) -> JSONResponse:
    include_reg = request.query_params.get("probe", "1") != "0"
    return JSONResponse(status_code=200, content=await _run_blocking(request, "meta", lambda: get_cli_status_payload(include_registered=include_reg)))


async def install_mcp_handler(
    request: Request,
    conn: psycopg.Connection = Depends(get_db),
    actor_id: uuid.UUID = Depends(get_authenticated_actor),
) -> JSONResponse:
    project_id = resolve_project_id(request)
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise ApiError(413, "payload_too_large", "request body is too large")
    try:
        req = InstallMcpRequest.model_validate_json(raw)
    except ValidationError:
        raise ApiError(400, "bad_request", 'body must be {"cli": "claude"|"codex"|"agy", "api_url"?}') from None
    return JSONResponse(status_code=200, content=await _run_blocking(request, "meta", _do_install_mcp, conn, actor_id, project_id, req))


def _request_state_dir(request: Request, store: Any = None) -> Path | None:
    store_root = getattr(store, "root", None)
    if isinstance(store_root, (str, os.PathLike)):
        return Path(store_root)
    settings_root = getattr(getattr(request.app.state, "settings", None), "artifact_root", None)
    if isinstance(settings_root, (str, os.PathLike)):
        return Path(settings_root)
    return None


async def start_run_handler(
    request: Request,
    conn: psycopg.Connection = Depends(get_db),
    store=Depends(get_store),
    actor_id: uuid.UUID = Depends(get_authenticated_actor),
) -> JSONResponse:
    project_id = resolve_project_id(request)
    token = _extract_bearer(request)
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise ApiError(413, "payload_too_large", "request body is too large")
    try:
        req = StartCliRunRequest.model_validate_json(raw)
    except ValidationError:
        raise ApiError(400, "bad_request", "invalid CLI runner request payload") from None
    state_dir = _request_state_dir(request, store)
    return JSONResponse(status_code=202, content=await _run_blocking(request, "meta", _do_start_run, conn, actor_id, project_id, token, req, None, state_dir))


async def list_runs_handler(
    request: Request,
    conn: psycopg.Connection = Depends(get_db),
    store=Depends(get_store),
    actor_id: uuid.UUID = Depends(get_authenticated_actor),
) -> JSONResponse:
    project_id = resolve_project_id(request)
    state_dir = _request_state_dir(request, store)
    return JSONResponse(status_code=200, content=await _run_blocking(request, "meta", _do_list_runs, conn, actor_id, project_id, state_dir))


async def get_run_handler(
    job_id: uuid.UUID,
    request: Request,
    conn: psycopg.Connection = Depends(get_db),
    store=Depends(get_store),
    actor_id: uuid.UUID = Depends(get_authenticated_actor),
) -> JSONResponse:
    project_id = resolve_project_id(request)
    state_dir = _request_state_dir(request, store)
    return JSONResponse(status_code=200, content=await _run_blocking(request, "meta", _do_get_run, conn, actor_id, project_id, str(job_id), state_dir))


async def cancel_run_handler(
    job_id: uuid.UUID,
    request: Request,
    conn: psycopg.Connection = Depends(get_db),
    store=Depends(get_store),
    actor_id: uuid.UUID = Depends(get_authenticated_actor),
) -> JSONResponse:
    project_id = resolve_project_id(request)
    state_dir = _request_state_dir(request, store)
    return JSONResponse(status_code=200, content=await _run_blocking(request, "meta", _do_cancel_run, conn, actor_id, project_id, str(job_id), state_dir))


async def run_report_handler(
    run_id: uuid.UUID,
    request: Request,
    conn: psycopg.Connection = Depends(get_db),
    store=Depends(get_store),
    actor_id: uuid.UUID = Depends(get_authenticated_actor),
):
    fmt = request.query_params.get("format", "json")
    if fmt not in ("json", "markdown"):
        raise ApiError(400, "bad_request", "format must be json or markdown")
    report = await _run_blocking(request, "meta", _build_report, conn, store, actor_id, run_id)
    if fmt == "markdown":
        md = _format_markdown_report(report)
        return Response(
            content=md.encode("utf-8"),
            media_type="text/markdown; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="run-{run_id}-report.md"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )
    return JSONResponse(status_code=200, content=report)


router.add_api_route("/api/v1/cli-runner/status", cli_status_handler, methods=["GET"], name="cli_runner_status_v1")
router.add_api_route("/api/v1/cli-runner/install-mcp", install_mcp_handler, methods=["POST"], name="cli_runner_install_mcp_v1")
router.add_api_route("/api/v1/cli-runner/runs", start_run_handler, methods=["POST"], name="cli_runner_start_v1", status_code=202)
router.add_api_route("/api/v1/cli-runner/runs", list_runs_handler, methods=["GET"], name="cli_runner_list_v1")
router.add_api_route("/api/v1/cli-runner/runs/{job_id}", get_run_handler, methods=["GET"], name="cli_runner_get_v1")
router.add_api_route("/api/v1/cli-runner/runs/{job_id}/cancel", cancel_run_handler, methods=["POST"], name="cli_runner_cancel_v1")
router.add_api_route("/api/v1/runs/{run_id}/report", run_report_handler, methods=["GET"], name="get_run_report_v1")
