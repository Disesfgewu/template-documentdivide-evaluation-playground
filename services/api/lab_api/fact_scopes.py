"""Owner/maintainer fact-scope labels ('asked' vs 'context') per question fact (Issue #218 item 1).

* ``GET  /api/v1/benchmarks/{logical_id}/revisions/{revision}/fact-scopes``
* ``POST /api/v1/benchmarks/{logical_id}/revisions/{revision}/fact-scopes``

Gold-protected (owner/maintainer only). Frozen gold is never modified: ``fact_scopes`` (migration 0031)
is append-only so the latest row per ``(question_id, fact_index)`` wins and unlabelled facts default to ``asked``.
"""
from __future__ import annotations

import uuid
from typing import Annotated, Literal

import psycopg
import psycopg.errors
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from lab_db.repo import NotFound, PermissionDenied, authorize

from .benchmark_build import MAX_BODY_BYTES, _find
from .benchmark_review import BUILD_ACTION
from .documents import ApiError, _run_blocking, get_authenticated_actor, get_db, resolve_project_id

router = APIRouter()
MAX_BATCH = 200


class FactScopeItem(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    question_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    fact_index: Annotated[int, Field(ge=0, le=100)]
    scope: Literal["asked", "context"]
    labelled_by: Literal["owner", "validator", "labelling_job"] = "owner"
    revision: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)] = "owner-v1"


class FactScopeBatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    scopes: Annotated[list[FactScopeItem], Field(min_length=1, max_length=MAX_BATCH)]


def _authorize_gold(conn: psycopg.Connection, project_id: uuid.UUID, actor_id: uuid.UUID, logical_id: str, revision: int) -> uuid.UUID:
    missing = ApiError(404, "not_found", "benchmark revision not found")
    try:
        decision = authorize(conn, project_id, actor_id, BUILD_ACTION)
    except NotFound:
        raise missing from None
    except PermissionDenied as exc:
        raise ApiError(403, "permission_denied", str(exc)) from None
    if decision.condition is not None:
        raise ApiError(403, "permission_denied", f"{decision.role} may not read or label fact scopes of this benchmark")
    benchmark_id, _dv, _status, _pages = _find(conn, project_id, logical_id, revision)
    return benchmark_id


def _latest(conn: psycopg.Connection, benchmark_id: uuid.UUID) -> list[dict]:
    rows = conn.execute(
        "SELECT q.question_key, fs.fact_index, fs.scope, fs.labelled_by, fs.revision, fs.actor_id, fs.created_at, "
        "(SELECT count(*) FROM fact_scopes o WHERE o.question_id = fs.question_id AND o.fact_index = fs.fact_index) "
        "FROM fact_scopes fs JOIN questions q ON q.benchmark_id = fs.benchmark_id AND q.id = fs.question_id "
        "WHERE fs.benchmark_id = %s AND fs.seq = (SELECT max(m.seq) FROM fact_scopes m "
        "WHERE m.question_id = fs.question_id AND m.fact_index = fs.fact_index) "
        "ORDER BY q.ordinal, fs.fact_index",
        (benchmark_id,),
    ).fetchall()
    return [
        {
            "question_id": qkey,
            "fact_index": int(idx),
            "scope": scope,
            "labelled_by": labelled_by,
            "revision": rev,
            "actor_id": str(actor),
            "created_at": created.isoformat(),
            "versions": int(versions),
        }
        for qkey, idx, scope, labelled_by, rev, actor, created, versions in rows
    ]


def _list(conn: psycopg.Connection, actor_id: uuid.UUID, project_id: uuid.UUID, logical_id: str, revision: int) -> dict:
    benchmark_id = _authorize_gold(conn, project_id, actor_id, logical_id, revision)
    with conn.transaction():
        conn.execute("SELECT set_config('lab.actor_id', %s, true)", (str(actor_id),))
        items = _latest(conn, benchmark_id)
    return {
        "benchmark_revision_id": str(benchmark_id),
        "logical_id": logical_id,
        "revision": revision,
        "items": items,
        "contains_gold": True,
    }


def _record(
    conn: psycopg.Connection,
    actor_id: uuid.UUID,
    project_id: uuid.UUID,
    logical_id: str,
    revision: int,
    batch: FactScopeBatch,
) -> dict:
    benchmark_id = _authorize_gold(conn, project_id, actor_id, logical_id, revision)
    pairs = [(s.question_id, s.fact_index) for s in batch.scopes]
    if len(set(pairs)) != len(pairs):
        raise ApiError(422, "invalid_fact_scopes", "duplicate (question_id, fact_index) entry in one batch")

    keys = sorted({s.question_id for s in batch.scopes})
    qrows = conn.execute(
        "SELECT question_key, id FROM questions WHERE benchmark_id = %s AND question_key = ANY(%s)",
        (benchmark_id, keys),
    ).fetchall()
    qids_by_key = {k: q for k, q in qrows}
    unknown = [k for k in keys if k not in qids_by_key]
    if unknown:
        raise ApiError(
            422,
            "invalid_fact_scopes",
            f"{len(unknown)} question_id value(s) are not questions of this benchmark; nothing was recorded",
            details={"unknown_question_ids": unknown[:20]},
        )

    op_id = uuid.uuid4()
    try:
        with conn.transaction():
            conn.execute("SELECT set_config('lab.actor_id', %s, true)", (str(actor_id),))
            fact_counts: dict[uuid.UUID, int] = {}
            for qid, payload in conn.execute(
                "SELECT question_id, payload FROM gold_answers WHERE question_id = ANY(%s) AND kind = 'semantic'",
                (list(qids_by_key.values()),),
            ).fetchall():
                rf = payload.get("required_facts") if isinstance(payload, dict) else None
                fact_counts[qid] = len(rf) if isinstance(rf, list) else 0

            bad_indices = [
                {"question_id": s.question_id, "fact_index": s.fact_index}
                for s in batch.scopes
                if s.fact_index >= fact_counts.get(qids_by_key[s.question_id], 0)
            ]
            if bad_indices:
                raise ApiError(
                    422,
                    "invalid_fact_scopes",
                    "one or more fact_index values are out of range for the question's required_facts",
                    details={"out_of_range": bad_indices[:20]},
                )

            conn.execute(
                "INSERT INTO operations (id, project_id, kind, actor_id, status, finished_at) "
                "VALUES (%s, %s, 'benchmark.fact_scopes', %s, 'succeeded', now())",
                (op_id, project_id, actor_id),
            )
            for s in batch.scopes:
                conn.execute(
                    "INSERT INTO fact_scopes (id, project_id, benchmark_id, question_id, fact_index, scope, labelled_by, revision, actor_id) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        uuid.uuid4(),
                        project_id,
                        benchmark_id,
                        qids_by_key[s.question_id],
                        s.fact_index,
                        s.scope,
                        s.labelled_by,
                        s.revision,
                        actor_id,
                    ),
                )
            conn.execute(
                "INSERT INTO audit_events (event_id, project_id, actor_id, action, resource_type, resource_id, reason, outcome, operation_id) "
                "VALUES (%s, %s, %s, 'benchmark.fact_scopes_recorded', 'benchmark_revision', %s, %s, 'succeeded', %s)",
                (uuid.uuid4(), project_id, actor_id, benchmark_id, f"recorded {len(batch.scopes)} fact scope label(s)", op_id),
            )
            items = _latest(conn, benchmark_id)
    except psycopg.errors.InsufficientPrivilege:
        raise ApiError(403, "permission_denied", "only a project owner or maintainer may label fact scopes") from None

    return {
        "benchmark_revision_id": str(benchmark_id),
        "logical_id": logical_id,
        "revision": revision,
        "recorded": len(batch.scopes),
        "items": items,
        "contains_gold": True,
    }


async def list_handler(
    logical_id: str,
    revision: int,
    request: Request,
    conn: psycopg.Connection = Depends(get_db),
    actor_id: uuid.UUID = Depends(get_authenticated_actor),
) -> JSONResponse:
    project_id = resolve_project_id(request)
    return JSONResponse(await _run_blocking(request, "meta", _list, conn, actor_id, project_id, logical_id, revision))


async def record_handler(
    logical_id: str,
    revision: int,
    request: Request,
    conn: psycopg.Connection = Depends(get_db),
    actor_id: uuid.UUID = Depends(get_authenticated_actor),
) -> JSONResponse:
    project_id = resolve_project_id(request)
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise ApiError(413, "payload_too_large", "request body is too large")
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise ApiError(413, "payload_too_large", "request body is too large")
    try:
        batch = FactScopeBatch.model_validate_json(raw)
    except ValidationError:
        raise ApiError(
            400,
            "bad_request",
            'the body must be {"scopes": [{"question_id", "fact_index", "scope": "asked"|"context", "labelled_by"?, "revision"?}]}',
        ) from None
    return JSONResponse(
        status_code=201,
        content=await _run_blocking(request, "meta", _record, conn, actor_id, project_id, logical_id, revision, batch),
    )


router.add_api_route(
    "/api/v1/benchmarks/{logical_id}/revisions/{revision}/fact-scopes",
    list_handler,
    methods=["GET"],
    name="list_fact_scopes_v1",
)
router.add_api_route(
    "/api/v1/benchmarks/{logical_id}/revisions/{revision}/fact-scopes",
    record_handler,
    methods=["POST"],
    name="record_fact_scopes_v1",
    status_code=201,
)
