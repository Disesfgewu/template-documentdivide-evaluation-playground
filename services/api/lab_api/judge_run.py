"""Judge ONE finished answering-method run (PM-DECISION GO on Issue #7, Refs #12).

A job of phase ``judge`` (migration 0020) makes one lab-gen call per ANSWERED submission of the run: the gold facts of the
question, the submission's answer and claims, and the text of the hits those claims cite (``method_judge``). It writes a NEW
evaluation for the same run (never touching old score rows); the rule-based metrics (recall, complete, localization, textual)
are copied unchanged from the run's latest evaluation, and the four semantic metrics come from the judge:

* answered + valid verdict: correctness, faithfulness, citation_precision, citation_completeness, DERIVED IN CODE from the verdict
  (fact weights from the gold); the rows carry the judge model, prompt revision, prompt sha256 and the limitation text;
* model abstention: correctness by the existing abstention rule (scored 0, reason ``abstained``), the other three not_applicable;
  no call is made for it (no spend);
* method failure (budget, provider, contract, unknown outcome): ``error`` with the failure's code, as in the answering run;
* a judge failure (budget, provider, unknown outcome, unparseable or mismatching verdict, oversized answer): ``error`` with a
  fixed reason, never a guessed value.
The evaluation is ``provisional`` and the run keeps its own status."""
from __future__ import annotations

import hashlib
import json
import uuid
from fractions import Fraction
from typing import Any, Callable, Sequence

import psycopg

from lab_contracts.method import QueryResponse
from lab_db.jobs import ACTIVE_JOB_STATUSES
from lab_db.repo import NotFound, PermissionDenied, authorize
from lab_db.storage import LocalArtifactStore
from lab_api import baseline_eval as be
from lab_api.generate_worker import CallSpec
from lab_api.judge_redo import redo_state
from lab_api.method_judge import (JUDGE_GRADER_SUFFIX, JUDGE_LIMITATION, JUDGE_PROMPT_REVISION, JUDGE_PROMPT_SHA256, MAX_JUDGED_CLAIMS,
                                  SYSTEM, build_judge_call, check_verdict_ex, expand_to_sentences, parse_judge_reply_ex, span_check,
                                  span_in_answer)
from lab_scoring import rules
from .app_log import app_traced, log_op, set_question

ACTION = "register_method_and_submit"
RULE_METRICS = ("recall_at_k", "complete_at_k", "localization_precision", "textual_consistency")
JUDGED_METRICS = be.PENDING_METRICS
MAX_PAYLOAD_BYTES = 4 * 1024 * 1024
JUDGE_LIMITS = [
    "The judge is the same provider/model family that generated the questions and is uncalibrated against human labels: every "
    "judged score is provisional.",
    "One call per answered submission, at most 500 output tokens; it sees the gold facts, the answer, its claims and the cited text only.",
    "Scores are derived in code from the verdict; an unparseable or mismatching verdict is an error for that question, never a guess.",
    "Human review is skipped; this evaluation is never published.",
]


class JudgeRunError(Exception):
    """The judge run cannot start (fixed, value-free message)."""


def start_judge_run(conn: psycopg.Connection, project_id: uuid.UUID, run_id: uuid.UUID, actor_id: uuid.UUID, *, model: str,
                    budget_cap_micros: int, currency: str = "USD", pricing_revision: str = "configured-prices",
                    max_output_tokens: int = 500, only_errors: bool = False) -> dict:
    """Queue the judge job for a finished answering run. Authorized for ``register_method_and_submit`` (owner/maintainer).

    ``only_errors`` queues a job that judges AGAIN only the questions whose judged correctness is an error the judge side caused (``judge_redo``), with
    the same model and prompt revision as the evaluation it extends; every other row is copied unchanged (Issue #215 item 3)."""
    from lab_db.generation import MAX_OUTPUT_TOKENS, benchmark_budget
    if not 1 <= max_output_tokens <= MAX_OUTPUT_TOKENS or budget_cap_micros <= 0:
        raise JudgeRunError("max_output_tokens_or_budget_out_of_range")
    decision = authorize(conn, project_id, actor_id, ACTION)
    if decision.condition is not None:
        raise PermissionDenied(f"{decision.role} may not judge a run on this benchmark")
    job_id, op_id = uuid.uuid4(), uuid.uuid4()
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"judge_run:{project_id}:{run_id}",))
        run = conn.execute("SELECT r.benchmark_id, r.status::text, b.status::text FROM runs r JOIN benchmark_revisions b "
                           "ON b.id = r.benchmark_id WHERE r.id = %s AND r.project_id = %s FOR SHARE OF r", (run_id, project_id)).fetchone()
        if run is None:
            raise NotFound("run")
        benchmark_id, run_status, bench_status = run
        if bench_status != "frozen":
            raise JudgeRunError("benchmark_is_not_frozen")
        if run_status not in ("completed", "completed_with_errors"):
            raise JudgeRunError("the_run_is_not_finished")
        answering = conn.execute("SELECT 1 FROM generate_jobs WHERE project_id = %s AND run_id = %s AND phase = 'answer'",
                                 (project_id, run_id)).fetchone()
        uploaded = conn.execute("SELECT 1 FROM runs r JOIN method_revisions m ON m.id = r.method_revision_id WHERE r.id = %s "
                                "AND m.execution_mode = 'offline_file'", (run_id,)).fetchone()
        if answering is None and uploaded is None:      # a model-answering run or an uploaded developer file; a retrieval-only baseline has no answer
            raise JudgeRunError("only_a_run_with_answers_can_be_judged")
        active = conn.execute(
            "SELECT 1 FROM generate_jobs g JOIN jobs j ON j.project_id = g.project_id AND j.id = g.job_id "
            "WHERE g.project_id = %s AND g.benchmark_id = %s AND g.phase IN ('judge', 'answer') AND j.status::text = ANY(%s) LIMIT 1",
            (project_id, benchmark_id, list(ACTIVE_JOB_STATUSES))).fetchone()
        if active is not None:
            raise JudgeRunError("a_method_or_judge_run_is_already_active_for_this_benchmark")
        answered = conn.execute("SELECT count(*) FROM submissions WHERE run_id = %s AND status = 'accepted' AND answer_status = 'answered' "
                                "AND failure_reason IS NULL", (run_id,)).fetchone()[0]
        if answered == 0:
            raise JudgeRunError("the_run_has_no_answered_submission_to_judge")
        redo_count = None
        if only_errors:
            state = redo_state(conn, run_id)
            if not state["judged"]:
                raise JudgeRunError("nothing_was_judged_yet")
            if not state["question_ids"]:
                raise JudgeRunError("no_judge_errors_to_redo")
            if state["models"] != {model}:
                raise JudgeRunError("the_model_differs_from_the_one_that_judged_this_run")
            if state["revisions"] != {JUDGE_PROMPT_REVISION}:
                raise JudgeRunError("the_judge_prompt_revision_differs_from_the_one_that_judged_this_run")
            redo_count = len(state["question_ids"])
        used = benchmark_budget(conn, project_id, benchmark_id, 0)
        total_cap = used.spent + used.held + budget_cap_micros          # the request is THIS judge run's budget
        conn.execute("INSERT INTO operations (id, project_id, kind, actor_id, status, finished_at) "
                     "VALUES (%s, %s, 'method.run', %s, 'succeeded', now())", (op_id, project_id, actor_id))
        conn.execute("INSERT INTO jobs (id, project_id, kind, stage, max_attempts, retryable) VALUES (%s, %s, 'document.generate', 'queued', 3, true)",
                     (job_id, project_id))
        conn.execute(
            "INSERT INTO generate_jobs (job_id, project_id, benchmark_id, operation_id, requested_by, model, max_output_tokens, "
            "budget_cap_micros, currency, pricing_revision, phase, run_id, judge_scope) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'judge', %s, %s)",
            (job_id, project_id, benchmark_id, op_id, actor_id, model, max_output_tokens, total_cap, currency, pricing_revision, run_id,
             "errors" if only_errors else "all"))
        conn.execute(
            "INSERT INTO audit_events (event_id, project_id, actor_id, action, resource_type, resource_id, outcome, operation_id) "
            "VALUES (%s, %s, %s, 'run.requested', 'run', %s, 'succeeded', %s)", (uuid.uuid4(), project_id, actor_id, run_id, op_id))
    return {"run_id": str(run_id), "job_id": str(job_id), "status": "queued", "model": model, "max_output_tokens": max_output_tokens,
            "budget_cap_micros": budget_cap_micros, "benchmark_cap_micros": total_cap, "answered_submissions": answered,
            "scope": "errors" if only_errors else "all", "questions_to_judge_again": redo_count,
            "judge_prompt_revision": JUDGE_PROMPT_REVISION, "judge_prompt_sha256": JUDGE_PROMPT_SHA256, "limits": JUDGE_LIMITS}


def _store_score(conn, evaluation_id, run_id, benchmark_id, qid, submission_id, r, judged: bool, model: str) -> None:
    conn.execute(
        "INSERT INTO question_scores (evaluation_id, run_id, benchmark_id, question_id, submission_id, metric_name, status, "
        "raw_value, numerator, denominator, reason_codes, judge_model, judge_prompt_revision, judge_prompt_sha256, judge_limitation) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (evaluation_id, run_id, benchmark_id, qid, submission_id, r.metric, r.status, r.raw_value, r.numerator, r.denominator,
         list(r.reason_codes), model if judged else None, JUDGE_PROMPT_REVISION if judged else None,
         JUDGE_PROMPT_SHA256 if judged else None, JUDGE_LIMITATION if judged else None))


def _load_judge_items(conn: psycopg.Connection, store: LocalArtifactStore, run_id: uuid.UUID, benchmark_id: uuid.UUID) -> list[dict]:
    """Every question of the benchmark with its submission of this run, in order. Deterministic and read-only."""
    out = []
    scope_map: dict[tuple, str] = {}
    has_table = conn.execute("SELECT to_regclass('fact_scopes') IS NOT NULL").fetchone()
    if has_table and has_table[0]:
        for s_qid, s_idx, s_val in conn.execute(
            "SELECT DISTINCT ON (question_id, fact_index) question_id, fact_index, scope "
            "FROM fact_scopes WHERE benchmark_id = %s ORDER BY question_id, fact_index, seq DESC",
            (benchmark_id,),
        ).fetchall():
            scope_map[(s_qid, int(s_idx))] = s_val
    subs = conn.execute(
        "SELECT q.id, q.question_key, q.ordinal, q.question_text, s.id, s.answer_status, s.failure_reason, s.payload_hash, a.object_key, a.size_bytes "
        "FROM active_questions q LEFT JOIN submissions s ON s.question_id = q.id AND s.run_id = %s AND s.status = 'accepted' "
        "LEFT JOIN artifacts a ON a.id = s.payload_artifact_id WHERE q.benchmark_id = %s ORDER BY q.ordinal",
        (run_id, benchmark_id)).fetchall()
    for qid, qkey, ordinal, qtext, sid, status, failure, phash, object_key, size in subs:
        set_question(qkey, ordinal)
        item = {"qid": qid, "qkey": qkey, "ordinal": ordinal, "question": qtext, "sid": sid, "status": status, "failure": failure,
                "call_id": f"j{ordinal:04d}", "facts": None, "weights": None, "fact_scopes": None, "response": None, "claims": None}
        gold = conn.execute("SELECT payload FROM gold_answers WHERE question_id = %s AND kind = 'semantic'", (qid,)).fetchone()
        facts = (gold[0].get("required_facts") if gold else None) or []
        if facts and all(isinstance(f, dict) and isinstance(f.get("statement"), str) and f.get("weight") is not None for f in facts):
            item["facts"] = [f["statement"] for f in facts]
            item["weights"] = [be._fraction(f["weight"]) for f in facts]
            item["fact_scopes"] = [scope_map.get((qid, idx), "asked") for idx in range(len(facts))]
        if sid is not None and status == "answered" and failure is None:
            data = store.open(object_key, expected_size=size, max_bytes=MAX_PAYLOAD_BYTES)
            if hashlib.sha256(data).hexdigest() != phash:
                raise be.BaselineError("a_submission_payload_does_not_match_its_hash")
            resp = QueryResponse.model_validate_json(data)
            cited: dict[str, list[str]] = {}
            for cit in resp.citations:
                cited.setdefault(cit.claim_id, []).append(cit.hit_id)
            matches = conn.execute("SELECT hit_key, matched_text FROM submission_source_matches WHERE submission_id = %s", (sid,)).fetchall()
            offline = bool(matches)
            found = {k: t for k, t in matches if t is not None}
            log_op("judge_source_filter", stage="judge", offered_hit_ids=sorted(found),
                   excluded_hit_ids=[k for k, t in matches if t is None], reason="quote_not_found")
            if offline:
                item["hit_text"] = found
                item["not_found"] = len(matches) - len(found)
                cited = {cid: [h for h in hids if h in found] for cid, hids in cited.items()}
            else:
                item["hit_text"] = {h.hit_id: h.content for h in resp.retrieved_hits}
                item["not_found"] = 0
            item["response"] = resp
            item["claims"] = [(c.claim_id, c.text, list(dict.fromkeys(cited.get(c.claim_id, [])))) for c in resp.answer.claims]
        out.append(item)
    set_question(None)
    return out


def _is_judgeable_item(it: dict) -> bool:
    return it["response"] is not None and it["facts"] is not None and len(it["claims"]) <= MAX_JUDGED_CLAIMS


@app_traced(stage="judge")
def _derive_judge_scores(it: dict, verdict, grader: str) -> list:
    qkey = it["qkey"]
    answer = it["response"].answer.text
    scopes = it.get("fact_scopes") or ["asked"] * len(it["facts"])
    final: list[tuple[str, str]] = []
    decisions: list[str] = []
    downgrades: list[tuple[str, str]] = []
    asked_contradicted = 0
    for label, v, span in verdict.facts:
        idx = int(label[1:]) - 1
        scope = scopes[idx] if idx < len(scopes) else "asked"
        if scope == "context":
            final.append((label, v))
            decisions.append(f"{label}: {v} [context]")
            continue
        said, code = v, ""
        if v in ("stated", "contradicted") and not span_in_answer(span, answer):
            v, code = "missing", "judge_span_not_in_answer"
        elif v == "stated":
            new_v, why = span_check(it["facts"][idx], expand_to_sentences(span, answer), it.get("question", ""), answer)
            if new_v != "ok":
                v, code = new_v, why
        if code:
            downgrades.append((label, code))
            log_op("judge_verdict_downgraded", question_key=qkey, ordinal=it["ordinal"], fact=label, judge_said=said,
                   now=v, reason=code, stage="judge")
        if v == "contradicted":
            asked_contradicted += 1
        final.append((label, v))
        decisions.append(f"{label}: {v}" + (f" (judge said {said})" if said != v else "") + (f" span={span[:120]!r}" if span else " no span")
                         + (f" DOWNGRADE {code}" if code else ""))
    overruled = [(l, c) for l, c in downgrades if c != "judge_span_not_in_answer"]
    span_missing = [(l, c) for l, c in downgrades if c == "judge_span_not_in_answer"]
    score = {label: Fraction(1) if v == "stated" else Fraction(0) for label, v in final}
    asked_facts = [(it["weights"][i], score[f"f{i + 1}"]) for i, sc in enumerate(scopes) if sc == "asked"]
    no_passage = {cid for cid, _, ids in it["claims"] if not ids}
    if no_passage:
        log_op("judge_unsupported_by_construction", question_key=qkey, claims=sorted(no_passage), stage="judge")
    supported = {cid: ((False, set()) if cid in no_passage else (ok, set(hids))) for cid, ok, hids in verdict.claims}
    citations = [(cit.claim_id, frozenset({cit.hit_id}), cit.hit_id in supported[cit.claim_id][1]) for cit in it["response"].citations]
    fully = sum(1 for ok, hids in supported.values() if ok and hids)
    if not asked_facts:
        correctness = rules._error(qkey, "correctness", grader, ["no_asked_fact"])
    else:
        correctness = rules.correctness(qkey, asked_facts, False, grader)
        codes = (["contradicted_fact"] if asked_contradicted else []) + (["judge_overruled_by_number_check"] if overruled else []) + (["judge_span_not_in_answer"] if span_missing else []) + [f"fact_downgraded:{label}:{why}" for label, why in downgrades]
        if codes:
            correctness = correctness.model_copy(update={"reason_codes": codes})
    out = [correctness,
           rules.faithfulness(qkey, len(supported), sum(1 for ok, _ in supported.values() if ok), grader),
           rules.citation_precision(qkey, citations, True, grader),
           rules.citation_completeness(qkey, len(supported), fully, grader)]
    log_op("question_summary", question_key=qkey, ordinal=it["ordinal"], stage="judge",
           fact_decisions=decisions, final_fact_verdicts=[f"{l}={v}" for l, v in final],
           downgrades=[f"{l}:{why}" for l, why in downgrades], claims_supported=f"{sum(1 for ok, _ in supported.values() if ok)}/{len(supported)}",
           claims_without_passage=sorted(no_passage),
           scores=[f"{m.metric}={m.raw_value if m.raw_value is not None else m.status}" for m in out])
    return out


@app_traced(stage="judge", is_stage=True)
def _apply_judge_results(
    conn: psycopg.Connection,
    store: LocalArtifactStore,
    run_id: uuid.UUID,
    benchmark_id: uuid.UUID,
    model: str,
    actor: uuid.UUID,
    by_call: dict[str, dict],
    *,
    scope: str = "all",
    items: list[dict] | None = None,
    derive_fn: Callable = _derive_judge_scores,
) -> dict:
    conn.execute("SELECT set_config('lab.actor_id', %s, true)", (str(actor),))
    if items is None:
        items = _load_judge_items(conn, store, run_id, benchmark_id)
    prev = conn.execute("SELECT id, grader_revision FROM evaluations WHERE run_id = %s ORDER BY created_at DESC, id DESC LIMIT 1",
                        (run_id,)).fetchone()
    if prev is None:
        raise be.BaselineError("the_run_has_no_evaluation_to_extend")
    redo = redo_state(conn, run_id)["question_ids"] if scope == "errors" else None
    grader = prev[1] if redo is not None else prev[1].split("+")[0] + JUDGE_GRADER_SUFFIX
    evaluation_id = uuid.uuid4()
    conn.execute("INSERT INTO evaluations (id, run_id, benchmark_id, grader_revision, status) VALUES (%s, %s, %s, %s, 'provisional')",
                 (evaluation_id, run_id, benchmark_id, grader))
    if redo is None:
        conn.execute(
            "INSERT INTO question_scores (evaluation_id, run_id, benchmark_id, question_id, submission_id, metric_name, status, "
            "raw_value, numerator, denominator, reason_codes) SELECT %s, run_id, benchmark_id, question_id, submission_id, metric_name, "
            "status, raw_value, numerator, denominator, reason_codes FROM question_scores WHERE evaluation_id = %s AND metric_name = ANY(%s)",
            (evaluation_id, prev[0], list(RULE_METRICS)))
    else:
        conn.execute(
            "INSERT INTO question_scores (evaluation_id, run_id, benchmark_id, question_id, submission_id, metric_name, status, raw_value, numerator, "
            "denominator, reason_codes, judge_model, judge_prompt_revision, judge_prompt_sha256, judge_limitation) SELECT %s, run_id, benchmark_id, "
            "question_id, submission_id, metric_name, status, raw_value, numerator, denominator, reason_codes, judge_model, judge_prompt_revision, "
            "judge_prompt_sha256, judge_limitation FROM question_scores WHERE evaluation_id = %s "
            "AND NOT (question_id = ANY(%s) AND metric_name = ANY(%s))", (evaluation_id, prev[0], list(redo), list(JUDGED_METRICS)))
    counts: dict[str, int] = {}
    for it in items:
        if redo is not None and it["qid"] not in redo:
            continue
        qkey = it["qkey"]
        set_question(qkey, it["ordinal"])
        judged = False
        if it["sid"] is None:
            continue
        if it["failure"] is not None:
            results = [rules._error(qkey, m, grader, [it["failure"]]) for m in JUDGED_METRICS]
        elif it["status"] == "abstained":
            if it["facts"] is None:
                results = [rules._error(qkey, m, grader, ["gold_facts_missing"]) for m in JUDGED_METRICS]
            else:
                scopes = it.get("fact_scopes") or ["asked"] * len(it["weights"])
                asked_weights = [w for i, w in enumerate(it["weights"]) if scopes[i] == "asked"]
                if not asked_weights:
                    results = [rules._error(qkey, "correctness", grader, ["no_asked_fact"])]
                else:
                    results = [rules.correctness(qkey, [(w, Fraction(0)) for w in asked_weights], False, grader, abstained=True)]
                results += [rules._na(qkey, m, grader, ["abstained"]) for m in JUDGED_METRICS[1:]]
        else:
            judged = True
            code, detail, results = None, None, None
            call = by_call.get(it["call_id"])
            if it["facts"] is None:
                code, judged = "gold_facts_missing", False
            elif len(it["claims"]) > MAX_JUDGED_CLAIMS:
                code = "judge_input_too_large"
            elif call is None or call["status"] in ("outcome_unknown",):
                code = "outcome_unknown"
            elif call["status"] in ("skipped_budget", "skipped_after_stop"):
                code = "budget_exhausted"
            elif call["status"] == "failed":
                code = "provider_error"
            elif call["status"] != "ok":
                code = "outcome_unknown"
            else:
                obj, parse_code = parse_judge_reply_ex(call.get("text", ""))
                if obj is None:
                    code, detail = "invalid_judge_reply", parse_code
                else:
                    verdict, why, sub = check_verdict_ex(obj, len(it["facts"]), it["claims"])
                    if verdict is None:
                        code, detail = why, sub
                    else:
                        results = derive_fn(it, verdict, grader)
            if results is None:
                results = [rules._error(qkey, m, grader, [code] + ([detail] if detail else [])) for m in JUDGED_METRICS]
                key = code + (":" + detail if detail else "")
                counts[key] = counts.get(key, 0) + 1
        for r in results:
            _store_score(conn, evaluation_id, run_id, benchmark_id, it["qid"], it["sid"], r, judged, model)
    set_question(None)
    return {"evaluation_id": str(evaluation_id), "failures": counts, **({"redone": len(redo)} if redo is not None else {})}


def make_judge_hooks(store: LocalArtifactStore, run_id: uuid.UUID, scope: str = "all") -> tuple[Callable, Callable]:
    """(build_calls, on_results) for one judge job. Both run as the job's requester (an owner or maintainer): the gold is read here.
    ``scope='errors'`` judges only the questions ``judge_redo`` names and copies every other score row of the latest evaluation unchanged."""

    def load(conn, benchmark_id) -> list[dict]:
        return _load_judge_items(conn, store, run_id, benchmark_id)

    @app_traced(stage="judge")
    def build_calls(conn, project_id, benchmark_id) -> Sequence[CallSpec]:
        calls = []
        redo = redo_state(conn, run_id)["question_ids"] if scope == "errors" else None
        for it in load(conn, benchmark_id):
            if _is_judgeable_item(it) and (redo is None or it["qid"] in redo):
                set_question(it["qkey"], it["ordinal"])
                calls.append(build_judge_call(it["call_id"], it["facts"], it["response"].answer.text, it["claims"], it["hit_text"], it.get("question", "")))
        set_question(None)
        return calls

    def on_results(conn, project_id, benchmark_id, rows, job_id) -> dict:
        row = conn.execute("SELECT model, requested_by FROM generate_jobs WHERE job_id = %s", (job_id,)).fetchone()
        model, actor = row
        by_call = {r["call_id"]: r for r in rows}
        return _apply_judge_results(conn, store, run_id, benchmark_id, model, actor, by_call, scope=scope, derive_fn=_derive_judge_scores)

    on_results.derive = _derive_judge_scores           # exposed so a test can feed a hand-written verdict and assert the exact scores
    return build_calls, on_results


def _validate_run_for_judge(conn: psycopg.Connection, project_id: uuid.UUID, run_id: uuid.UUID, *, check_active: bool = False) -> tuple[uuid.UUID, int]:
    run = conn.execute("SELECT r.benchmark_id, r.status::text, b.status::text FROM runs r JOIN benchmark_revisions b "
                       "ON b.id = r.benchmark_id WHERE r.id = %s AND r.project_id = %s FOR SHARE OF r", (run_id, project_id)).fetchone()
    if run is None:
        raise NotFound("run")
    benchmark_id, run_status, bench_status = run
    if bench_status != "frozen":
        raise JudgeRunError("benchmark_is_not_frozen")
    if run_status not in ("completed", "completed_with_errors"):
        raise JudgeRunError("the_run_is_not_finished")
    answering = conn.execute("SELECT 1 FROM generate_jobs WHERE project_id = %s AND run_id = %s AND phase = 'answer'",
                             (project_id, run_id)).fetchone()
    uploaded = conn.execute("SELECT 1 FROM runs r JOIN method_revisions m ON m.id = r.method_revision_id WHERE r.id = %s "
                            "AND m.execution_mode = 'offline_file'", (run_id,)).fetchone()
    if answering is None and uploaded is None:
        raise JudgeRunError("only_a_run_with_answers_can_be_judged")
    if check_active:
        active = conn.execute(
            "SELECT 1 FROM generate_jobs g JOIN jobs j ON j.project_id = g.project_id AND j.id = g.job_id "
            "WHERE g.project_id = %s AND g.benchmark_id = %s AND g.phase IN ('judge', 'answer') AND j.status::text = ANY(%s) LIMIT 1",
            (project_id, benchmark_id, list(ACTIVE_JOB_STATUSES))).fetchone()
        if active is not None:
            raise JudgeRunError("a_method_or_judge_run_is_already_active_for_this_benchmark")
    answered = conn.execute("SELECT count(*) FROM submissions WHERE run_id = %s AND status = 'accepted' AND answer_status = 'answered' "
                            "AND failure_reason IS NULL", (run_id,)).fetchone()[0]
    if answered == 0:
        raise JudgeRunError("the_run_has_no_answered_submission_to_judge")
    return benchmark_id, int(answered)


def get_judge_tasks(
    conn: psycopg.Connection,
    store: LocalArtifactStore,
    project_id: uuid.UUID,
    run_id: uuid.UUID,
    actor_id: uuid.UUID,
    *,
    only_errors: bool = False,
) -> dict[str, Any]:
    """Export deterministic per-question judge tasks (owner/maintainer only) so a local CLI agent can judge without ``LAB_GEN_API_KEY``."""
    decision = authorize(conn, project_id, actor_id, ACTION)
    if decision.condition is not None:
        raise PermissionDenied(f"{decision.role} may not judge a run on this benchmark")
    with conn.transaction():
        benchmark_id, answered = _validate_run_for_judge(conn, project_id, run_id, check_active=False)
        conn.execute("SELECT set_config('lab.actor_id', %s, true)", (str(actor_id),))
        redo_qids = None
        if only_errors:
            state = redo_state(conn, run_id)
            if not state["judged"]:
                raise JudgeRunError("nothing_was_judged_yet")
            if not state["question_ids"]:
                raise JudgeRunError("no_judge_errors_to_redo")
            redo_qids = state["question_ids"]
        items = _load_judge_items(conn, store, run_id, benchmark_id)
        tasks: list[dict[str, Any]] = []
        skipped = {"abstained_or_missing": 0, "gold_facts_missing": 0, "too_many_claims": 0}
        for it in items:
            if redo_qids is not None and it["qid"] not in redo_qids:
                continue
            if it["response"] is None:
                skipped["abstained_or_missing"] += 1
                continue
            if it["facts"] is None:
                skipped["gold_facts_missing"] += 1
                continue
            if len(it["claims"]) > MAX_JUDGED_CLAIMS:
                skipped["too_many_claims"] += 1
                continue
            set_question(it["qkey"], it["ordinal"])
            spec = build_judge_call(it["call_id"], it["facts"], it["response"].answer.text, it["claims"], it["hit_text"], it.get("question", ""))
            tasks.append({
                "call_id": it["call_id"],
                "question_key": it["qkey"],
                "ordinal": int(it["ordinal"]),
                "fact_ids": [f"f{i + 1}" for i in range(len(it["facts"]))],
                "claim_ids": [cid for cid, _, _ in it["claims"]],
                "fact_count": len(it["facts"]),
                "claim_count": len(it["claims"]),
                "not_found_quotes": int(it.get("not_found") or 0),
                "user_prompt": spec.user,
            })
        set_question(None)
    return {
        "run_id": str(run_id),
        "benchmark_id": str(benchmark_id),
        "scope": "errors" if only_errors else "all",
        "answered_submissions": answered,
        "judge_prompt_revision": JUDGE_PROMPT_REVISION,
        "judge_prompt_sha256": JUDGE_PROMPT_SHA256,
        "system_prompt": SYSTEM,
        "verdict_schema": {
            "type": "object",
            "required": ["facts", "claims"],
            "properties": {
                "facts": [{"id": "f1", "verdict": "stated|missing|contradicted", "answer_span": "exact substring from <answer> (omit if missing)"}],
                "claims": [{"id": "c1", "supported": True, "supporting_hit_ids": ["hit_id"]}],
            },
        },
        "tasks": tasks,
        "task_count": len(tasks),
        "skipped": skipped,
        "limits": JUDGE_LIMITS,
        "submit_url": f"/api/v1/runs/{run_id}/judge-verdicts",
    }


def submit_judge_verdicts(
    conn: psycopg.Connection,
    store: LocalArtifactStore,
    project_id: uuid.UUID,
    run_id: uuid.UUID,
    actor_id: uuid.UUID,
    *,
    judge_model: str,
    verdicts: Sequence[dict[str, Any]],
    only_errors: bool = False,
) -> dict[str, Any]:
    """Score judge verdicts produced directly by a local CLI agent (`claude`/`codex`/`agy`) using the exact same deterministic derivation rules."""
    model_name = judge_model.strip()
    if not 1 <= len(model_name) <= 128:
        raise ValueError("judge_model must be between 1 and 128 characters")
    decision = authorize(conn, project_id, actor_id, ACTION)
    if decision.condition is not None:
        raise PermissionDenied(f"{decision.role} may not judge a run on this benchmark")
    op_id = uuid.uuid4()
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"judge_run:{project_id}:{run_id}",))
        benchmark_id, answered = _validate_run_for_judge(conn, project_id, run_id, check_active=True)
        conn.execute("SELECT set_config('lab.actor_id', %s, true)", (str(actor_id),))
        if only_errors:
            state = redo_state(conn, run_id)
            if not state["judged"]:
                raise JudgeRunError("nothing_was_judged_yet")
            if not state["question_ids"]:
                raise JudgeRunError("no_judge_errors_to_redo")
            if state["models"] != {model_name}:
                raise JudgeRunError("the_model_differs_from_the_one_that_judged_this_run")
            if state["revisions"] != {JUDGE_PROMPT_REVISION}:
                raise JudgeRunError("the_judge_prompt_revision_differs_from_the_one_that_judged_this_run")
        items = _load_judge_items(conn, store, run_id, benchmark_id)
        all_cids = {it["call_id"] for it in items}
        by_qkey = {it["qkey"]: it["call_id"] for it in items}
        by_call: dict[str, dict] = {}
        for idx, v in enumerate(verdicts):
            cid = v.get("call_id")
            qkey = v.get("question_key")
            if not cid and not qkey:
                raise ValueError(f"verdicts[{idx}] must provide call_id or question_key")
            resolved_cid = cid if cid is not None else by_qkey.get(str(qkey))
            if not resolved_cid or resolved_cid not in all_cids:
                raise ValueError(f"verdicts[{idx}] references unknown call_id/question_key")
            if resolved_cid in by_call:
                raise ValueError(f"duplicate verdict for {resolved_cid}")
            if v.get("verdict_text") is not None:
                text = str(v["verdict_text"])
            else:
                if v.get("facts") is None or v.get("claims") is None:
                    raise ValueError(f"verdicts[{idx}] must include facts and claims (or verdict_text)")
                text = json.dumps({"facts": v["facts"], "claims": v["claims"]}, ensure_ascii=False)
            by_call[resolved_cid] = {"call_id": resolved_cid, "status": "ok", "text": text}
        out = _apply_judge_results(
            conn,
            store,
            run_id,
            benchmark_id,
            model_name,
            actor_id,
            by_call,
            scope=("errors" if only_errors else "all"),
            items=items,
            derive_fn=_derive_judge_scores,
        )
        conn.execute("INSERT INTO operations (id, project_id, kind, actor_id, status, finished_at) "
                     "VALUES (%s, %s, 'method.run', %s, 'succeeded', now())", (op_id, project_id, actor_id))
        conn.execute("INSERT INTO audit_events (event_id, project_id, actor_id, action, resource_type, resource_id, outcome, operation_id) "
                     "VALUES (%s, %s, %s, 'run.judged_direct', 'run', %s, 'succeeded', %s)",
                     (uuid.uuid4(), project_id, actor_id, run_id, op_id))
    return {
        "run_id": str(run_id),
        "evaluation_id": out["evaluation_id"],
        "judge_model": model_name,
        "judge_prompt_revision": JUDGE_PROMPT_REVISION,
        "judge_prompt_sha256": JUDGE_PROMPT_SHA256,
        "scope": "errors" if only_errors else "all",
        "answered_submissions": answered,
        "submitted_verdicts": len(by_call),
        "failures": out["failures"],
        **({"redone": out["redone"]} if "redone" in out else {}),
        "limits": JUDGE_LIMITS,
        "results_url": f"/api/v1/runs/{run_id}/results",
        "report_url": f"/api/v1/runs/{run_id}/report",
    }
