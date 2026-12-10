"""Start a run of the answering method on a frozen benchmark (PM-DECISION on Issue #7, item (a), Refs #12).

``POST /api/v1/benchmarks/{logical_id}/revisions/{revision}/method-runs`` (owner/maintainer; the benchmark must be frozen; body as
for generation: model, budget_cap_micros [this run's budget], max_output_tokens <= 500): creates the method revision, the run and
an ``answer`` job and returns 202. The API makes no model call: the generation worker runs the job. Read the run with
``GET /api/v1/runs/{id}`` and its scores with ``GET /api/v1/runs/{id}/results`` (``submissions`` counts answered / model
abstentions / method failures separately). A second concurrent method run on the same benchmark is refused (409)."""
from __future__ import annotations

from typing import Any, Optional
import uuid

import psycopg
import psycopg.errors
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .documents import ApiError, _run_blocking, get_authenticated_actor, get_db, get_store, resolve_project_id
from .benchmark_build import MAX_BODY_BYTES, _find
from .benchmark_generate import GenerateRequest
from .answer_run import AnswerRunError, start_answer_run
from .baseline_eval import BaselineError
from .judge_run import JudgeRunError, MAX_PAYLOAD_BYTES, get_judge_tasks, start_judge_run, submit_judge_verdicts
from . import run_estimate as est
from lab_db.repo import NotFound, PermissionDenied
from lab_db.storage import LocalArtifactStore

router = APIRouter()


def _cap(body: GenerateRequest, derive, judge: bool = False) -> tuple[int, dict | None]:
    """The explicit cap, or the derived one (``derive()`` returns an estimate); question_count does not apply to these runs."""
    if body.question_count is not None:
        raise ApiError(400, "bad_request", "question_count only applies to generation")
    if body.judge_errors_only and not judge:
        raise ApiError(400, "bad_request", "judge_errors_only only applies to a judge run")
    if body.budget_cap_micros is not None:
        return body.budget_cap_micros, None
    try:
        info = derive()
    except est.EstimateError as exc:
        raise ApiError(409, "conflict", str(exc)) from None
    if info["calls"] == 0:
        raise ApiError(409, "conflict", "there is nothing to send: no call would be made for this request")
    return info["estimated_max_micros"], info


def _start(conn: psycopg.Connection, actor_id: uuid.UUID, project_id: uuid.UUID, logical_id: str, revision: int,
           body: GenerateRequest, settings=None) -> dict:
    missing = ApiError(404, "not_found", "benchmark revision not found")
    try:
        benchmark_id, _, _, _ = _find(conn, project_id, logical_id, revision)
        cap, info = _cap(body, lambda: est.estimate_answer(conn, settings, project_id, benchmark_id, body.max_output_tokens, body.model))
        out = start_answer_run(conn, project_id, benchmark_id, actor_id, model=body.model, budget_cap_micros=cap,
                               currency=body.currency, pricing_revision=body.pricing_revision,
                               max_output_tokens=body.max_output_tokens)
    except psycopg.errors.UniqueViolation:
        raise ApiError(409, "conflict", "another method run is registering the same method revision; try again") from None
    except NotFound:
        raise missing from None
    except PermissionDenied as exc:
        raise ApiError(403, "permission_denied", str(exc)) from None
    except AnswerRunError as exc:
        raise ApiError(409, "conflict", f"the method run cannot start: {exc}") from None
    out["results_url"] = f"/api/v1/runs/{out['run_id']}/results"
    out["budget_derived"] = info is not None
    if info is not None:
        out["estimate"] = info
    return out


async def start_handler(logical_id: str, revision: int, request: Request, conn: psycopg.Connection = Depends(get_db),
                        actor_id: uuid.UUID = Depends(get_authenticated_actor)) -> JSONResponse:
    project_id = resolve_project_id(request)
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise ApiError(413, "payload_too_large", "request body is too large")
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise ApiError(413, "payload_too_large", "request body is too large")
    try:
        body = GenerateRequest.model_validate_json(raw)
    except ValidationError:
        raise ApiError(400, "bad_request", "invalid request body") from None
    return JSONResponse(status_code=202, content=await _run_blocking(
        request, "meta", _start, conn, actor_id, project_id, logical_id, revision, body, request.app.state.settings))


router.add_api_route("/api/v1/benchmarks/{logical_id}/revisions/{revision}/method-runs", start_handler, methods=["POST"],
                     name="start_method_run_v1", status_code=202)


def _start_judge(conn: psycopg.Connection, actor_id: uuid.UUID, project_id: uuid.UUID, run_id: uuid.UUID, body: GenerateRequest,
                 settings=None) -> dict:
    try:
        row = conn.execute("SELECT benchmark_id FROM runs WHERE id = %s AND project_id = %s", (run_id, project_id)).fetchone()
        if row is None:
            raise NotFound("run")
        cap, info = _cap(body, lambda: est.estimate_judge(conn, settings, project_id, row[0], run_id, body.max_output_tokens, body.model, only_errors=body.judge_errors_only),
                         judge=True)
        out = start_judge_run(conn, project_id, run_id, actor_id, model=body.model, budget_cap_micros=cap,
                              currency=body.currency, pricing_revision=body.pricing_revision, max_output_tokens=body.max_output_tokens,
                              only_errors=body.judge_errors_only)
    except NotFound:
        raise ApiError(404, "not_found", "run not found") from None
    except PermissionDenied as exc:
        raise ApiError(403, "permission_denied", str(exc)) from None
    except JudgeRunError as exc:
        raise ApiError(409, "conflict", f"the judge run cannot start: {exc}") from None
    out["results_url"] = f"/api/v1/runs/{out['run_id']}/results"
    out["budget_derived"] = info is not None
    if info is not None:
        out["estimate"] = info
    return out


async def judge_handler(run_id: uuid.UUID, request: Request, conn: psycopg.Connection = Depends(get_db),
                        actor_id: uuid.UUID = Depends(get_authenticated_actor)) -> JSONResponse:
    project_id = resolve_project_id(request)
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise ApiError(413, "payload_too_large", "request body is too large")
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise ApiError(413, "payload_too_large", "request body is too large")
    try:
        body = GenerateRequest.model_validate_json(raw)
    except ValidationError:
        raise ApiError(400, "bad_request", "invalid request body") from None
    return JSONResponse(status_code=202, content=await _run_blocking(request, "meta", _start_judge, conn, actor_id, project_id, run_id, body, request.app.state.settings))


router.add_api_route("/api/v1/runs/{run_id}/judge-runs", judge_handler, methods=["POST"], name="start_judge_run_v1", status_code=202)


class JudgeVerdictItemRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    call_id: Optional[str] = Field(default=None, min_length=1, max_length=64)
    question_key: Optional[str] = Field(default=None, min_length=1, max_length=128)
    facts: Optional[list[dict[str, Any]]] = None
    claims: Optional[list[dict[str, Any]]] = None
    verdict_text: Optional[str] = Field(default=None, max_length=65536)


class SubmitJudgeVerdictsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    judge_model: str = Field(default="cli:agent", min_length=1, max_length=128)
    judge_errors_only: bool = False
    verdicts: list[JudgeVerdictItemRequest]


def _get_judge_tasks_op(
    conn: psycopg.Connection,
    store: LocalArtifactStore,
    actor_id: uuid.UUID,
    project_id: uuid.UUID,
    run_id: uuid.UUID,
    only_errors: bool,
) -> dict:
    try:
        return get_judge_tasks(conn, store, project_id, run_id, actor_id, only_errors=only_errors)
    except NotFound:
        raise ApiError(404, "not_found", "run not found") from None
    except PermissionDenied as exc:
        raise ApiError(403, "permission_denied", str(exc)) from None
    except (JudgeRunError, BaselineError) as exc:
        raise ApiError(409, "conflict", f"cannot fetch judge tasks: {exc}") from None


async def judge_tasks_handler(
    run_id: uuid.UUID,
    request: Request,
    judge_errors_only: bool = False,
    conn: psycopg.Connection = Depends(get_db),
    store: LocalArtifactStore = Depends(get_store),
    actor_id: uuid.UUID = Depends(get_authenticated_actor),
) -> JSONResponse:
    project_id = resolve_project_id(request)
    content = await _run_blocking(request, "meta", _get_judge_tasks_op, conn, store, actor_id, project_id, run_id, judge_errors_only)
    return JSONResponse(status_code=200, content=content)


def _submit_judge_verdicts_op(
    conn: psycopg.Connection,
    store: LocalArtifactStore,
    actor_id: uuid.UUID,
    project_id: uuid.UUID,
    run_id: uuid.UUID,
    body: SubmitJudgeVerdictsRequest,
) -> dict:
    try:
        return submit_judge_verdicts(
            conn,
            store,
            project_id,
            run_id,
            actor_id,
            judge_model=body.judge_model,
            verdicts=[v.model_dump() for v in body.verdicts],
            only_errors=body.judge_errors_only,
        )
    except NotFound:
        raise ApiError(404, "not_found", "run not found") from None
    except PermissionDenied as exc:
        raise ApiError(403, "permission_denied", str(exc)) from None
    except ValueError as exc:
        raise ApiError(400, "bad_request", str(exc)) from None
    except (JudgeRunError, BaselineError) as exc:
        raise ApiError(409, "conflict", f"cannot score judge verdicts: {exc}") from None


async def submit_judge_verdicts_handler(
    run_id: uuid.UUID,
    request: Request,
    conn: psycopg.Connection = Depends(get_db),
    store: LocalArtifactStore = Depends(get_store),
    actor_id: uuid.UUID = Depends(get_authenticated_actor),
) -> JSONResponse:
    project_id = resolve_project_id(request)
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_PAYLOAD_BYTES:
        raise ApiError(413, "payload_too_large", "request body is too large")
    raw = await request.body()
    if len(raw) > MAX_PAYLOAD_BYTES:
        raise ApiError(413, "payload_too_large", "request body is too large")
    try:
        body = SubmitJudgeVerdictsRequest.model_validate_json(raw)
    except ValidationError:
        raise ApiError(400, "bad_request", "invalid request body") from None
    content = await _run_blocking(request, "meta", _submit_judge_verdicts_op, conn, store, actor_id, project_id, run_id, body)
    return JSONResponse(status_code=201, content=content)


router.add_api_route("/api/v1/runs/{run_id}/judge-tasks", judge_tasks_handler, methods=["GET"], name="get_judge_tasks_v1")
router.add_api_route("/api/v1/runs/{run_id}/judge-verdicts", submit_judge_verdicts_handler, methods=["POST"], name="submit_judge_verdicts_v1", status_code=201)
