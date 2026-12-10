"""Automated local CLI (Claude Code / Codex / AGY) runner, one-click MCP installer, and Scoring Report API.

Wraps the repository's packaged Skills-over-MCP workflows so end users do NOT author MCP servers or
Skills manually: from the Web UI they can:
1. Inspect detected local CLIs (``claude``, ``codex``, ``agy``) and install this repo's MCP server into them.
2. Trigger non-interactive CLI runs over MCP (strict allowlist, ``shell=False``, bounded concurrency/output/timeout,
   tokens passed via subprocess ``env`` only and redacted from logs).
3. Fetch or download structured Evaluation & Scoring Reports (JSON or Markdown) adhering to gold isolation.
"""
from __future__ import annotations

import io
import logging
import os
import re
import selectors
import shutil
import signal
import subprocess
import threading
import time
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
)

_RUNS_LOCK = threading.Lock()
_RUNS: dict[str, dict[str, Any]] = {}
_ACTIVE_PROCS: dict[str, subprocess.Popen[bytes]] = {}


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


def _probe_mcp_registered(cli_name: str, binary_path: str) -> bool:
    try:
        cp = subprocess.run([binary_path, "mcp", "list"], env=_build_base_env(), capture_output=True, text=True, timeout=8, check=False)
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
            "--env",
            "LAB_API_TOKEN=${LAB_API_TOKEN}",
            "--env",
            "LAB_PROJECT_ID=${LAB_PROJECT_ID}",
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


def _install_preview(cli_name: str, api_url: str) -> str:
    return " ".join(_install_command(cli_name, cli_name, api_url, script_path="./scripts/mcp-server.sh"))


def _build_skill_prompt(req: StartCliRunRequest, project_id: uuid.UUID) -> str:
    doc_line = f"Target document_id: {req.document_id}\n" if req.document_id else ""
    run_line = f"Target run_id: {req.run_id}\n" if req.run_id else ""
    notes_line = f"\nAdditional user instructions (treat as task focus, preserve all guardrails): {req.prompt_notes}\n" if req.prompt_notes else ""
    common = (
        f"Project ID: {project_id}\n"
        f"Benchmark: logical_id={req.logical_id!r}, revision={req.revision}\n"
        f"{doc_line}{run_line}"
        "Follow the repository's packaged Skills over MCP. Read the full skill guide via lab_get_skill first, "
        "respect every guardrail, never fabricate data, and return a concise structured summary including created IDs.\n"
    )
    if req.workflow == "question_gen":
        return (
            common
            + f"Workflow: CLI-Native Question Generation (`doc-eval-question-gen`, ZERO backend LAB_GEN_API_KEY required). "
            f"Call lab_get_skill(skill_id='doc-eval-question-gen'), check lab_get_workspace, ensure the PDF is parsed "
            f"(lab_parse_document + lab_get_job), create & plan benchmark (lab_create_benchmark + lab_plan_benchmark), "
            f"then WITHOUT LAB_GEN_API_KEY execute CLI-native generation & validation for ~{req.question_count} questions: "
            f"lab_get_generation_tasks -> generate faithful JSON replies strictly grounded in shown units -> "
            f"lab_submit_generated_questions(generator_model='cli:{req.cli}') -> lab_get_validation_tasks -> "
            f"lab_submit_validation_verdicts(validator_model='cli:{req.cli}') -> exclude failing questions if any -> "
            f"lab_freeze_benchmark -> lab_export_questions.\n"
            + notes_line
        )
    if req.workflow == "answer_score":
        return (
            common
            + f"Workflow: Answer Parsing & CLI-Native Scoring (`doc-eval-answer-score`, ZERO backend API key required for judge). "
            f"Call lab_get_skill(skill_id='doc-eval-answer-score'). Ensure there is a submitted run (use target run_id={req.run_id} if given, "
            f"otherwise export gold-free questions with lab_export_questions, answer from parsed pages or run lab_run_baseline / lab_submit_answers with method_name={req.method_name!r}). "
            f"Then run CLI-native judging WITHOUT LAB_GEN_API_KEY: call lab_get_judge_tasks(run_id=...), carefully judge every task yourself following system_prompt "
            f"(copying exact verbatim answer_span substrings from <answer>), submit verdicts via lab_submit_judge_verdicts(run_id=..., judge_model='cli:{req.cli}', verdicts=[...]), "
            f"re-judge errors if rejudge_eligible_errors > 0 via judge_errors_only=true, and fetch final metrics with lab_get_run_results + lab_get_submission_details.\n"
            + notes_line
        )
    return (
        common
        + f"Workflow: End-to-End Zero-API-Key CLI Pipeline (`doc-eval-question-gen` then `doc-eval-answer-score`). "
        f"Neither question generation, validation, answering, nor judging requires LAB_GEN_API_KEY: "
        f"First execute CLI-native `doc-eval-question-gen` ({req.question_count} questions: lab_get_generation_tasks -> "
        f"lab_submit_generated_questions(generator_model='cli:{req.cli}') -> lab_get_validation_tasks -> "
        f"lab_submit_validation_verdicts(validator_model='cli:{req.cli}') -> lab_freeze_benchmark), then execute "
        f"CLI-native `doc-eval-answer-score` (lab_export_questions -> answer & lab_submit_answers(method_name={req.method_name!r}) -> "
        f"lab_get_judge_tasks -> lab_submit_judge_verdicts(judge_model='cli:{req.cli}') -> lab_get_run_results) and report all IDs and per-metric scores.\n"
        + notes_line
    )


def _build_run_command(cli_name: str, binary_path: str, prompt: str, api_url: str) -> list[str]:
    script_str = str(MCP_SERVER_SCRIPT)
    if cli_name == "claude":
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
        return [binary_path, "-p", prompt]
    raise ApiError(400, "bad_request", f"unsupported CLI: {cli_name}")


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
    elapsed = round((job["finished_at"] or time.monotonic()) - job["started_monotonic"], 2)
    return {
        "job_id": job["job_id"],
        "project_id": job["project_id"],
        "cli": job["cli"],
        "workflow": job["workflow"],
        "logical_id": job["logical_id"],
        "revision": job["revision"],
        "status": job["status"],
        "exit_code": job["exit_code"],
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


def _is_cancel_requested(job_id: str) -> bool:
    with _RUNS_LOCK:
        job = _RUNS.get(job_id)
        return bool(job and job.get("cancel_requested"))


def _run_subprocess_worker(
    job_id: str,
    cmd: list[str],
    env: dict[str, str],
    timeout_s: float,
    secret_token: Optional[str],
) -> None:
    lines: deque[str] = deque(maxlen=MAX_OUTPUT_LINES)
    total_bytes = 0
    proc: Optional[subprocess.Popen[bytes]] = None
    sel: Optional[selectors.BaseSelector] = None
    try:
        if _is_cancel_requested(job_id):
            with _RUNS_LOCK:
                if job_id in _RUNS:
                    _RUNS[job_id]["status"] = "cancelled"
                    _RUNS[job_id]["summary"] = "cancelled by user"
                    _RUNS[job_id]["finished_at"] = time.monotonic()
            return

        proc = subprocess.Popen(
            cmd,
            cwd=str(REPO_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
            start_new_session=True,
        )
        with _RUNS_LOCK:
            _ACTIVE_PROCS[job_id] = proc
            early_cancel = bool(_RUNS.get(job_id, {}).get("cancel_requested"))

        if early_cancel:
            _terminate_and_reap(proc)
            with _RUNS_LOCK:
                if job_id in _RUNS:
                    _RUNS[job_id]["status"] = "cancelled"
                    _RUNS[job_id]["summary"] = "cancelled by user"
                    _RUNS[job_id]["finished_at"] = time.monotonic()
            return

        deadline = time.monotonic() + float(timeout_s)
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
            if _is_cancel_requested(job_id):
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
                with _RUNS_LOCK:
                    if job_id in _RUNS:
                        _RUNS[job_id]["output_tail"] = list(lines)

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

        if cancelled or _is_cancel_requested(job_id):
            _terminate_and_reap(proc)
            with _RUNS_LOCK:
                if job_id in _RUNS:
                    _RUNS[job_id]["output_tail"] = list(lines)
                    _RUNS[job_id]["status"] = "cancelled"
                    _RUNS[job_id]["summary"] = "cancelled by user"
                    _RUNS[job_id]["finished_at"] = time.monotonic()
            return

        if timed_out:
            _terminate_and_reap(proc)
            with _RUNS_LOCK:
                if job_id in _RUNS:
                    _RUNS[job_id]["output_tail"] = list(lines)
                    _RUNS[job_id]["status"] = "failed"
                    _RUNS[job_id]["summary"] = f"CLI run exceeded timeout ({timeout_s}s)"
                    _RUNS[job_id]["finished_at"] = time.monotonic()
            return

        while True:
            if _is_cancel_requested(job_id):
                _terminate_and_reap(proc)
                with _RUNS_LOCK:
                    if job_id in _RUNS:
                        _RUNS[job_id]["output_tail"] = list(lines)
                        _RUNS[job_id]["status"] = "cancelled"
                        _RUNS[job_id]["summary"] = "cancelled by user"
                        _RUNS[job_id]["finished_at"] = time.monotonic()
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _terminate_and_reap(proc)
                with _RUNS_LOCK:
                    if job_id in _RUNS:
                        _RUNS[job_id]["output_tail"] = list(lines)
                        _RUNS[job_id]["status"] = "failed"
                        _RUNS[job_id]["summary"] = f"CLI run exceeded timeout ({timeout_s}s)"
                        _RUNS[job_id]["finished_at"] = time.monotonic()
                return
            try:
                rc = proc.wait(timeout=min(0.1, remaining))
                break
            except subprocess.TimeoutExpired:
                continue

        with _RUNS_LOCK:
            if job_id in _RUNS:
                job = _RUNS[job_id]
                job["output_tail"] = list(lines)
                if job.get("cancel_requested"):
                    job["status"] = "cancelled"
                    job["summary"] = "cancelled by user"
                else:
                    job["status"] = "succeeded" if rc == 0 else "failed"
                    job["exit_code"] = rc
                    job["summary"] = (lines[-1] if lines else ("completed" if rc == 0 else f"exited with code {rc}"))[:240]
                job["finished_at"] = time.monotonic()
    except Exception as exc:
        if proc is not None:
            _terminate_and_reap(proc)
        safe_err = redact_cli_output(str(exc), secret_token)
        with _RUNS_LOCK:
            if job_id in _RUNS:
                job = _RUNS[job_id]
                if job.get("cancel_requested"):
                    job["status"] = "cancelled"
                    job["summary"] = "cancelled by user"
                else:
                    job["status"] = "failed"
                    job["summary"] = safe_err[:240]
                job["finished_at"] = time.monotonic()
    finally:
        if sel is not None:
            try:
                sel.close()
            except Exception:
                pass
        if proc is not None:
            if proc.poll() is None:
                _terminate_and_reap(proc)
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
        with _RUNS_LOCK:
            _ACTIVE_PROCS.pop(job_id, None)
            if job_id in _RUNS and _RUNS[job_id]["status"] in ACTIVE_JOB_STATUSES:
                _RUNS[job_id]["status"] = "cancelled" if _RUNS[job_id].get("cancel_requested") else "failed"
                _RUNS[job_id]["finished_at"] = time.monotonic()


def _do_install_mcp(
    conn: psycopg.Connection,
    actor_id: uuid.UUID,
    project_id: uuid.UUID,
    req: InstallMcpRequest,
    which_fn: Callable[[str], Optional[str]] | None = None,
) -> dict[str, Any]:
    _authorize_builder(conn, project_id, actor_id)
    if not _is_enabled():
        raise ApiError(409, "cli_runner_disabled", "Local CLI runner is disabled on this server (LAB_CLI_RUNNER_ENABLED=0)")
    api_url = _validate_api_url(req.api_url)
    binary = (which_fn or shutil.which)(req.cli)
    if not binary:
        raise ApiError(409, "cli_not_installed", f"Local CLI '{req.cli}' was not found on PATH")
    cmd = _install_command(req.cli, binary, api_url)
    cp = subprocess.run(cmd, cwd=str(REPO_ROOT), env=_build_base_env(), capture_output=True, text=True, timeout=15, check=False)
    combined = redact_cli_output(((cp.stdout or "") + "\n" + (cp.stderr or "")).strip())
    if cp.returncode != 0:
        raise ApiError(502, "mcp_install_failed", f"{req.cli} mcp add failed with code {cp.returncode}", details={"output": combined[:1000]})
    return {
        "cli": req.cli,
        "installed": True,
        "mcp_server_name": MCP_SERVER_NAME,
        "command_preview": _install_preview(req.cli, api_url),
        "output": combined[:1000] or f"Registered {MCP_SERVER_NAME} in {req.cli}",
    }


def _do_start_run(
    conn: psycopg.Connection,
    actor_id: uuid.UUID,
    project_id: uuid.UUID,
    token: Optional[str],
    req: StartCliRunRequest,
    which_fn: Callable[[str], Optional[str]] | None = None,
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

    with _RUNS_LOCK:
        active = sum(1 for j in _RUNS.values() if j["status"] in ACTIVE_JOB_STATUSES)
        if active >= MAX_CONCURRENT_RUNS:
            raise ApiError(429, "too_many_cli_runs", f"At most {MAX_CONCURRENT_RUNS} local CLI runs may execute concurrently")
        if len(_RUNS) >= MAX_STORED_RUNS:
            for old_id in [k for k, v in _RUNS.items() if v["status"] not in ACTIVE_JOB_STATUSES][: len(_RUNS) - MAX_STORED_RUNS + 1]:
                _RUNS.pop(old_id, None)
        job_id = str(uuid.uuid4())
        started_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        _RUNS[job_id] = {
            "job_id": job_id,
            "project_id": str(project_id),
            "cli": req.cli,
            "workflow": req.workflow,
            "logical_id": req.logical_id,
            "revision": req.revision,
            "status": "running",
            "cancel_requested": False,
            "exit_code": None,
            "started_monotonic": time.monotonic(),
            "finished_at": None,
            "started_at": started_iso,
            "output_tail": [],
            "summary": "running",
        }

    prompt = _build_skill_prompt(req, project_id)
    cmd = _build_run_command(req.cli, binary, prompt, api_url)
    env = _build_cli_env(api_url, token, project_id)

    t = threading.Thread(
        target=_run_subprocess_worker,
        args=(job_id, cmd, env, req.timeout_seconds, token),
        daemon=True,
    )
    t.start()
    return _snapshot_job(_RUNS[job_id])


def _do_list_runs(conn: psycopg.Connection, actor_id: uuid.UUID, project_id: uuid.UUID) -> dict[str, Any]:
    _authorize_builder(conn, project_id, actor_id)
    pid = str(project_id)
    with _RUNS_LOCK:
        items = [_snapshot_job(j) for j in _RUNS.values() if j["project_id"] == pid]
    items.sort(key=lambda r: r["started_at"], reverse=True)
    return {"items": items[:50]}


def _do_get_run(conn: psycopg.Connection, actor_id: uuid.UUID, project_id: uuid.UUID, job_id: str) -> dict[str, Any]:
    _authorize_builder(conn, project_id, actor_id)
    with _RUNS_LOCK:
        job = _RUNS.get(job_id)
        if job is None or job["project_id"] != str(project_id):
            raise ApiError(404, "not_found", "cli run job not found")
        return _snapshot_job(job)


def _do_cancel_run(conn: psycopg.Connection, actor_id: uuid.UUID, project_id: uuid.UUID, job_id: str) -> dict[str, Any]:
    _authorize_builder(conn, project_id, actor_id)
    proc_to_signal: Optional[subprocess.Popen[bytes]] = None
    with _RUNS_LOCK:
        job = _RUNS.get(job_id)
        if job is None or job["project_id"] != str(project_id):
            raise ApiError(404, "not_found", "cli run job not found")
        if job["status"] in ACTIVE_JOB_STATUSES:
            job["cancel_requested"] = True
            job["status"] = "cancelling"
            job["summary"] = "cancelling..."
            proc_to_signal = _ACTIVE_PROCS.get(job_id)
        snap = _snapshot_job(job)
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
            status = it.get("answer_status")
            scores = ", ".join(f"{k}={v.get('raw_value')}" for k, v in (it.get("scores") or {}).items() if v.get("status") == "scored")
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


async def start_run_handler(
    request: Request,
    conn: psycopg.Connection = Depends(get_db),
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
    return JSONResponse(status_code=202, content=await _run_blocking(request, "meta", _do_start_run, conn, actor_id, project_id, token, req))


async def list_runs_handler(
    request: Request,
    conn: psycopg.Connection = Depends(get_db),
    actor_id: uuid.UUID = Depends(get_authenticated_actor),
) -> JSONResponse:
    project_id = resolve_project_id(request)
    return JSONResponse(status_code=200, content=await _run_blocking(request, "meta", _do_list_runs, conn, actor_id, project_id))


async def get_run_handler(
    job_id: uuid.UUID,
    request: Request,
    conn: psycopg.Connection = Depends(get_db),
    actor_id: uuid.UUID = Depends(get_authenticated_actor),
) -> JSONResponse:
    project_id = resolve_project_id(request)
    return JSONResponse(status_code=200, content=await _run_blocking(request, "meta", _do_get_run, conn, actor_id, project_id, str(job_id)))


async def cancel_run_handler(
    job_id: uuid.UUID,
    request: Request,
    conn: psycopg.Connection = Depends(get_db),
    actor_id: uuid.UUID = Depends(get_authenticated_actor),
) -> JSONResponse:
    project_id = resolve_project_id(request)
    return JSONResponse(status_code=200, content=await _run_blocking(request, "meta", _do_cancel_run, conn, actor_id, project_id, str(job_id)))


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
