"""CLI-native zero-API-key question generation and automated validation (Option B).

Reuses the exact prompt construction, contract checks, grounding rules, attribution checks,
and PostgreSQL persistence hooks from ``generate_questions`` and ``validate_questions``
without requiring ``LAB_GEN_API_KEY`` or a background ``generate-worker`` process.
"""
from __future__ import annotations

import json
import re
import uuid
from typing import Any, Optional, Sequence

import psycopg

from lab_db.generation import GenerationError, MAX_OUTPUT_TOKENS, benchmark_budget
from lab_db.jobs import ACTIVE_JOB_STATUSES
from lab_db.repo import NotFound, transition_benchmark

from .benchmark_build import ApiError
from . import run_estimate as est
from .generate_prompts import CONFUSABLE_PROMPT_VERSION, CROSS_PAGE_PROMPT_VERSION, PROMPT_VERSION
from .generate_questions import (
    confusable_target,
    cross_page_target,
    general_target,
    make_build_calls as make_gen_build_calls,
    make_on_results as make_gen_on_results,
)
from .validate_questions import (
    SYSTEM as VALIDATE_SYSTEM,
    VALIDATION_PROMPT_VERSION,
    VALIDATOR_REVISION,
    make_build_calls as make_val_build_calls,
    make_on_results as make_val_on_results,
)

_GEN_CALL_ID_RE = re.compile(r"^(?:g(\d{1,6})-p(\d{1,6})|x(\d{1,6})-p(\d{1,6})-p(\d{1,6})|c(\d{1,6})-a(\d{1,6})-d(\d{1,6}))$")
_VAL_CALL_ID_RE = re.compile(r"^v(\d{1,6})$")


def _canonical_gen_key(cid: str) -> Optional[tuple[Any, ...]]:
    m = _GEN_CALL_ID_RE.fullmatch(cid)
    if m is None:
        return None
    if m.group(1) is not None:
        return ("general", int(m.group(1)), int(m.group(2)))
    if m.group(3) is not None:
        return ("cross_page", int(m.group(3)), int(m.group(4)), int(m.group(5)))
    return ("confusable", int(m.group(6)), int(m.group(7)), int(m.group(8)))


def _bucket_for_call_id(cid: str) -> str:
    if cid.startswith("x"):
        return "cross_page"
    if cid.startswith("c"):
        return "confusable"
    return "general"


def get_generation_tasks(
    conn: psycopg.Connection,
    project_id: uuid.UUID,
    benchmark_id: uuid.UUID,
    status: str,
    page_count: int,
    logical_id: str,
    revision: int,
    *,
    question_count: Optional[int] = None,
) -> dict[str, Any]:
    if status not in ("planning", "validating", "generating"):
        raise ApiError(409, "conflict", f"benchmark must be planning, validating, or generating to export generation tasks (is {status})")
    try:
        if question_count is not None:
            requested = est.split_question_count(page_count, question_count)
        else:
            requested = (general_target(page_count), cross_page_target(page_count), confusable_target(page_count))
        with conn.transaction():
            calls = make_gen_build_calls()(conn, project_id, benchmark_id, requested=requested)
    except LookupError:
        raise ApiError(409, "conflict", "benchmark has no pinned parse") from None
    except est.EstimateError as exc:
        raise ApiError(400, "bad_request", str(exc)) from None

    system_prompts: dict[str, str] = {}
    tasks: list[dict[str, str]] = []
    for c in calls:
        bucket = _bucket_for_call_id(c.id)
        if bucket not in system_prompts:
            system_prompts[bucket] = c.system
        tasks.append({"call_id": c.id, "bucket": bucket, "user_prompt": c.user})

    return {
        "benchmark_revision_id": str(benchmark_id),
        "logical_id": logical_id,
        "revision": revision,
        "benchmark_status": status,
        "requested": {"general": requested[0], "cross_page": requested[1], "confusable": requested[2]},
        "prompt_versions": {
            "general": PROMPT_VERSION,
            "cross_page": CROSS_PAGE_PROMPT_VERSION,
            "confusable": CONFUSABLE_PROMPT_VERSION,
        },
        "system_prompts": system_prompts,
        "reply_schemas": {
            "general": {"question": "...", "reference_answer": "...", "facts": ["..."], "or_skip": {"skip": "reason"}},
            "cross_page": {"question": "...", "reference_answer": "...", "facts": [{"statement": "...", "source": "A|B"}], "or_skip": {"skip": "reason"}},
            "confusable": {
                "question": "...",
                "reference_answer": "...",
                "facts": ["..."],
                "confusion_reason": "...",
                "disambiguating_condition": "...",
                "or_skip": {"skip": "reason"},
            },
        },
        "tasks": tasks,
        "task_count": len(tasks),
        "submit_url": f"/api/v1/benchmarks/{logical_id}/revisions/{revision}/generated-questions",
    }


def _insert_completed_cli_job(
    conn: psycopg.Connection,
    *,
    project_id: uuid.UUID,
    benchmark_id: uuid.UUID,
    actor_id: uuid.UUID,
    model: str,
    phase: str,
    requested: tuple[int, int, int] | None = None,
) -> tuple[uuid.UUID, uuid.UUID]:
    job_id, op_id = uuid.uuid4(), uuid.uuid4()
    used = benchmark_budget(conn, project_id, benchmark_id, 0)
    cap_micros = max(1, used.spent + used.held + 1)
    conn.execute(
        "INSERT INTO operations (id, project_id, kind, actor_id, status, finished_at) "
        "VALUES (%s, %s, 'document.generate', %s, 'succeeded', now())",
        (op_id, project_id, actor_id),
    )
    conn.execute(
        "INSERT INTO jobs (id, project_id, kind, stage, status, attempt, max_attempts, retryable) "
        "VALUES (%s, %s, 'document.generate', 'done', 'succeeded', 1, 1, false)",
        (job_id, project_id),
    )
    conn.execute(
        "INSERT INTO generate_jobs (job_id, project_id, benchmark_id, operation_id, requested_by, model, "
        "max_output_tokens, budget_cap_micros, currency, pricing_revision, phase, requested_general, "
        "requested_cross_page, requested_confusable) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'USD', "
        "'cli-native', %s, %s, %s, %s)",
        (
            job_id,
            project_id,
            benchmark_id,
            op_id,
            actor_id,
            model,
            MAX_OUTPUT_TOKENS,
            cap_micros,
            phase,
            *(requested or (None, None, None)),
        ),
    )
    conn.execute(
        "INSERT INTO audit_events (event_id, project_id, actor_id, action, resource_type, resource_id, outcome, operation_id) "
        "VALUES (%s, %s, %s, %s, 'generate_job', %s, 'succeeded', %s)",
        (uuid.uuid4(), project_id, actor_id, "generate.requested" if phase == "generate" else "validate.requested", job_id, op_id),
    )
    return job_id, op_id


def submit_generated_questions(
    conn: psycopg.Connection,
    project_id: uuid.UUID,
    benchmark_id: uuid.UUID,
    page_count: int,
    logical_id: str,
    revision: int,
    actor_id: uuid.UUID,
    *,
    generator_model: str,
    replies: Sequence[dict[str, Any]],
    question_count: Optional[int] = None,
) -> dict[str, Any]:
    model_name = generator_model.strip()
    if not 1 <= len(model_name) <= 128:
        raise ApiError(400, "bad_request", "generator_model must be between 1 and 128 characters")

    rows: list[dict[str, str]] = []
    seen_cids: set[str] = set()
    seen_keys: set[tuple[Any, ...]] = set()
    for idx, item in enumerate(replies):
        cid = str(item.get("call_id") or "").strip()
        ckey = _canonical_gen_key(cid)
        if ckey is None:
            raise ApiError(400, "bad_request", f"replies[{idx}].call_id is missing or malformed")
        if cid in seen_cids or ckey in seen_keys:
            raise ApiError(400, "bad_request", f"duplicate call_id in replies: {cid}")
        seen_cids.add(cid)
        seen_keys.add(ckey)
        if item.get("reply_text") is not None:
            text = str(item["reply_text"])
        elif isinstance(item.get("reply"), dict):
            text = json.dumps(item["reply"], ensure_ascii=False)
        else:
            raise ApiError(400, "bad_request", f"replies[{idx}] must include reply (object) or reply_text (string)")
        rows.append({"call_id": cid, "status": "ok", "text": text})

    try:
        requested = est.split_question_count(page_count, question_count) if question_count is not None else None
    except est.EstimateError as exc:
        raise ApiError(400, "bad_request", str(exc)) from None

    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"cli_gen:{project_id}:{benchmark_id}",))
        bench = conn.execute(
            "SELECT status::text, row_version FROM benchmark_revisions WHERE project_id = %s AND id = %s FOR UPDATE",
            (project_id, benchmark_id),
        ).fetchone()
        if bench is None:
            raise NotFound("benchmark")
        cur_status, row_ver = bench
        if cur_status not in ("planning", "validating", "generating"):
            raise ApiError(409, "conflict", f"benchmark cannot accept generated questions in status '{cur_status}'")
        if conn.execute("SELECT 1 FROM benchmark_parse_sources WHERE benchmark_id = %s", (benchmark_id,)).fetchone() is None:
            raise ApiError(409, "conflict", "benchmark has no pinned parse")
        active = conn.execute(
            "SELECT j.id FROM generate_jobs g JOIN jobs j ON j.project_id = g.project_id AND j.id = g.job_id "
            "WHERE g.project_id = %s AND g.benchmark_id = %s AND j.status::text = ANY(%s) LIMIT 1",
            (project_id, benchmark_id, list(ACTIVE_JOB_STATUSES)),
        ).fetchone()
        if active is not None:
            raise ApiError(409, "conflict", "a generation job is already active for this benchmark")

        job_id, _ = _insert_completed_cli_job(
            conn,
            project_id=project_id,
            benchmark_id=benchmark_id,
            actor_id=actor_id,
            model=model_name,
            phase="generate",
            requested=requested,
        )
        if cur_status != "generating":
            transition_benchmark(
                conn,
                project_id,
                benchmark_id,
                row_ver,
                "generating",
                f"cli-native question generation ({model_name})",
                actor_id,
            )

        stats = make_gen_on_results()(conn, project_id, benchmark_id, rows, job_id)
        total_questions = int(
            conn.execute("SELECT count(*) FROM questions WHERE benchmark_id = %s", (benchmark_id,)).fetchone()[0]
        )
        after = conn.execute(
            "SELECT status::text, row_version FROM benchmark_revisions WHERE id = %s",
            (benchmark_id,),
        ).fetchone()
        final_status, after_ver = after
        if total_questions == 0 and final_status == "generating":
            transition_benchmark(
                conn,
                project_id,
                benchmark_id,
                after_ver,
                "planning",
                "cli-native generation wrote zero valid questions; returned to planning",
                actor_id,
            )
            final_status = "planning"

    return {
        "job_id": str(job_id),
        "benchmark_revision_id": str(benchmark_id),
        "logical_id": logical_id,
        "revision": revision,
        "benchmark_status": final_status,
        "generator_model": model_name,
        "replies": stats.replies,
        "written": stats.written,
        "cross_written": stats.cross_written,
        "confusable_written": stats.confusable_written,
        "unparseable": stats.unparseable,
        "invalid": stats.invalid,
        "duplicate": stats.duplicate,
        "declined": stats.declined,
        "reasons": stats.reasons,
        "total_questions": total_questions,
        "validation_tasks_url": f"/api/v1/benchmarks/{logical_id}/revisions/{revision}/validation-tasks",
    }


def get_validation_tasks(
    conn: psycopg.Connection,
    project_id: uuid.UUID,
    benchmark_id: uuid.UUID,
    status: str,
    logical_id: str,
    revision: int,
    actor_id: uuid.UUID,
) -> dict[str, Any]:
    if status != "validating":
        raise ApiError(409, "conflict", f"benchmark must be validating to fetch validation tasks (is {status})")
    with conn.transaction():
        conn.execute("SELECT set_config('lab.actor_id', %s, true)", (str(actor_id),))
        calls = make_val_build_calls()(conn, project_id, benchmark_id)
    return {
        "benchmark_revision_id": str(benchmark_id),
        "logical_id": logical_id,
        "revision": revision,
        "benchmark_status": status,
        "validator_revision": VALIDATOR_REVISION,
        "validation_prompt_version": VALIDATION_PROMPT_VERSION,
        "system_prompt": VALIDATE_SYSTEM,
        "verdict_schema": {
            "type": "object",
            "required": ["supported", "answerable_from_evidence", "needs_outside_context"],
            "properties": {
                "supported": {"type": "boolean"},
                "answerable_from_evidence": {"type": "boolean"},
                "needs_outside_context": {"type": "boolean"},
            },
        },
        "tasks": [{"call_id": c.id, "user_prompt": c.user} for c in calls],
        "task_count": len(calls),
        "submit_url": f"/api/v1/benchmarks/{logical_id}/revisions/{revision}/validation-verdicts",
    }


def submit_validation_verdicts(
    conn: psycopg.Connection,
    project_id: uuid.UUID,
    benchmark_id: uuid.UUID,
    logical_id: str,
    revision: int,
    actor_id: uuid.UUID,
    *,
    validator_model: str,
    verdicts: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    model_name = validator_model.strip()
    if not 1 <= len(model_name) <= 128:
        raise ApiError(400, "bad_request", "validator_model must be between 1 and 128 characters")

    rows: list[dict[str, str]] = []
    seen_ordinals: set[int] = set()
    for idx, item in enumerate(verdicts):
        cid = str(item.get("call_id") or "").strip()
        m = _VAL_CALL_ID_RE.fullmatch(cid)
        if m is None:
            raise ApiError(400, "bad_request", f"verdicts[{idx}].call_id must match vNNNN")
        ordinal = int(m.group(1))
        if ordinal in seen_ordinals:
            raise ApiError(400, "bad_request", f"duplicate call_id in verdicts: {cid} (ordinal {ordinal})")
        seen_ordinals.add(ordinal)
        if item.get("verdict_text") is not None:
            text = str(item["verdict_text"])
        else:
            s = item.get("supported")
            a = item.get("answerable_from_evidence")
            o = item.get("needs_outside_context")
            if not (isinstance(s, bool) and isinstance(a, bool) and isinstance(o, bool)):
                raise ApiError(
                    400,
                    "bad_request",
                    f"verdicts[{idx}] must include boolean supported/answerable_from_evidence/needs_outside_context or verdict_text",
                )
            text = json.dumps(
                {
                    "supported": s,
                    "answerable_from_evidence": a,
                    "needs_outside_context": o,
                }
            )
        rows.append({"call_id": cid, "status": "ok", "text": text})

    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"cli_gen:{project_id}:{benchmark_id}",))
        bench = conn.execute(
            "SELECT status::text FROM benchmark_revisions WHERE project_id = %s AND id = %s FOR UPDATE",
            (project_id, benchmark_id),
        ).fetchone()
        if bench is None:
            raise NotFound("benchmark")
        if bench[0] != "validating":
            raise ApiError(409, "conflict", f"benchmark must be validating to store validation verdicts (is {bench[0]})")
        active = conn.execute(
            "SELECT j.id FROM generate_jobs g JOIN jobs j ON j.project_id = g.project_id AND j.id = g.job_id "
            "WHERE g.project_id = %s AND g.benchmark_id = %s AND j.status::text = ANY(%s) LIMIT 1",
            (project_id, benchmark_id, list(ACTIVE_JOB_STATUSES)),
        ).fetchone()
        if active is not None:
            raise ApiError(409, "conflict", "a generation job is already active for this benchmark")

        job_id, _ = _insert_completed_cli_job(
            conn,
            project_id=project_id,
            benchmark_id=benchmark_id,
            actor_id=actor_id,
            model=model_name,
            phase="validate",
        )
        counts = make_val_on_results()(conn, project_id, benchmark_id, rows, job_id)

    return {
        "job_id": str(job_id),
        "benchmark_revision_id": str(benchmark_id),
        "logical_id": logical_id,
        "revision": revision,
        "validator_model": model_name,
        "validator_revision": VALIDATOR_REVISION,
        "validation_prompt_version": VALIDATION_PROMPT_VERSION,
        "submitted": len(rows),
        "counts": counts,
        "review_url": f"/api/v1/benchmarks/{logical_id}/revisions/{revision}/questions/review",
    }
