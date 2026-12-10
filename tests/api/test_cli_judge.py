"""Unit tests for CLI-native zero-API-key semantic judge endpoints (GET judge-tasks & POST judge-verdicts)."""
from __future__ import annotations

import hashlib
import json
import os
import sys
import unittest
import uuid
from fractions import Fraction
from pathlib import Path
from unittest.mock import MagicMock, patch

_REPO = Path(__file__).resolve().parents[2]
for _sub in (_REPO, _REPO / "db", _REPO / "services" / "api", _REPO / "services" / "parser", _REPO / "services" / "mcp", _REPO / "contracts", _REPO / "scoring"):
    if _sub.exists() and str(_sub) not in sys.path:
        sys.path.insert(0, str(_sub))

from fastapi.testclient import TestClient

from lab_api.auth import get_signing_secret, issue_actor_token
from lab_api.config import load_settings
from lab_api.documents import get_db, get_store
from lab_api.main import create_app
from lab_api import judge_run, method_judge
from lab_contracts.method import Answer, Citation, Claim, Hit, PROTOCOL_VERSION, QueryResponse
from lab_contracts.source import FULL_PAGE, RegionKind, SourceRegion
from lab_db.repo import Decision, PermissionDenied


class _FakeConn:
    """Minimal in-memory stand-in for psycopg.Connection covering judge_run queries."""

    def __init__(self, *, items_spec: list[dict], run_status: str = "completed", bench_status: str = "frozen", redo_qids: set | None = None,
                 prev_model: str = "cli:claude", prev_eval_id: uuid.UUID | None = None) -> None:
        self.items_spec = items_spec
        self.run_status = run_status
        self.bench_status = bench_status
        self.redo_qids = redo_qids or set()
        self.prev_model = prev_model
        self.prev_eval_id = prev_eval_id or uuid.uuid4()
        self.inserted_scores: list[tuple] = []
        self.inserted_ops: list[tuple] = []
        self.inserted_audits: list[tuple] = []
        self.benchmark_id = uuid.uuid4()

    def transaction(self):
        conn = self

        class _Tx:
            def __enter__(self_tx):
                return conn

            def __exit__(self_tx, *args):
                return False

        return _Tx()

    def execute(self, sql: str, params=()):
        q = " ".join(sql.split())

        class _Res:
            def __init__(self, rows=None) -> None:
                self._rows = rows or []

            def fetchone(self):
                return self._rows[0] if self._rows else None

            def fetchall(self):
                return list(self._rows)

            def __iter__(self):
                return iter(self._rows)

        if "FROM actors" in q:
            return _Res([(1,)])
        if "SELECT r.benchmark_id, r.status::text, b.status::text FROM runs" in q:
            return _Res([(self.benchmark_id, self.run_status, self.bench_status)])
        if "FROM generate_jobs WHERE project_id" in q:
            return _Res([(1,)])
        if "SELECT 1 FROM runs r JOIN method_revisions" in q:
            return _Res([])
        if "phase IN ('judge', 'answer')" in q:
            return _Res([])
        if "SELECT count(*) FROM submissions WHERE run_id" in q:
            return _Res([(sum(1 for it in self.items_spec if it["answer_status"] == "answered"),)])
        if "to_regclass('fact_scopes')" in q:
            return _Res([(None,)])
        if "FROM active_questions q LEFT JOIN submissions s" in q:
            rows = []
            for it in self.items_spec:
                rows.append((
                    it["qid"], it["qkey"], it["ordinal"], it["question_text"], it["sid"],
                    it["answer_status"], it.get("failure"), it["phash"], it["object_key"], it["size"],
                ))
            return _Res(rows)
        if "FROM gold_answers" in q:
            qid = params[0]
            for it in self.items_spec:
                if it["qid"] == qid:
                    return _Res([({"required_facts": it["facts"]},)])
            return _Res([])
        if "FROM submission_source_matches" in q:
            sid = params[0]
            for it in self.items_spec:
                if it["sid"] == sid:
                    return _Res(it.get("matches", []))
            return _Res([])
        if "SELECT id, grader_revision FROM evaluations" in q:
            rev = "r1+llm-judge-1" if self.redo_qids else "r1"
            return _Res([(self.prev_eval_id, rev)])
        if "SELECT question_id FROM question_scores" in q:
            return _Res([(qid,) for qid in self.redo_qids])
        if "SELECT DISTINCT judge_model, judge_prompt_revision" in q:
            return _Res([(self.prev_model, method_judge.JUDGE_PROMPT_REVISION)])
        if q.startswith("INSERT INTO question_scores") and "VALUES" in q:
            self.inserted_scores.append(params)
            return _Res()
        if q.startswith("INSERT INTO operations"):
            self.inserted_ops.append(params)
            return _Res()
        if q.startswith("INSERT INTO audit_events"):
            self.inserted_audits.append(params)
            return _Res()
        return _Res([])


def _build_submission_item(*, qkey: str = "q-1", ordinal: int = 1, answer_text: str = "The thermal cap is 80°C.",
                           facts: list[dict] | None = None, claims: list[tuple[str, str, list[str]]] | None = None,
                           matches: list[tuple[str, str | None]] | None = None) -> tuple[dict, bytes]:
    qid, sid = uuid.uuid4(), uuid.uuid4()
    c_defs = claims or [("c1", "Cap is 80°C.", ["p1-c0"])]
    all_hids = list(dict.fromkeys([hid for _, _, hids in c_defs for hid in hids] or ["p1-c0"]))
    dummy_sha = "a" * 64
    resp = QueryResponse(
        protocol_version=PROTOCOL_VERSION,
        request_id="req-1",
        question_id=qkey,
        index_id="idx-1",
        status="answered",
        answer=Answer(
            text=answer_text,
            claims=[Claim(claim_id=cid, text=ctext) for cid, ctext, _ in c_defs],
        ),
        citations=[Citation(claim_id=cid, hit_id=hid, region_indices=[0]) for cid, _, hids in c_defs for hid in hids],
        retrieved_hits=[
            Hit(
                hit_id=hid,
                rank=idx + 1,
                content=f"Passage for {hid} maximum operating temp is 80°C.",
                regions=[SourceRegion(document_id="doc-1", document_sha256=dummy_sha, page_index=0, bbox=FULL_PAGE, kind=RegionKind.page, quote=None)],
            )
            for idx, hid in enumerate(all_hids)
        ],
    )
    raw = resp.model_dump_json().encode("utf-8")
    spec = {
        "qid": qid,
        "qkey": qkey,
        "ordinal": ordinal,
        "question_text": "What is the thermal cap?",
        "sid": sid,
        "answer_status": "answered",
        "failure": None,
        "phash": hashlib.sha256(raw).hexdigest(),
        "object_key": f"sub/{sid}.json",
        "size": len(raw),
        "facts": facts or [{"statement": "The thermal cap is 80°C.", "weight": "1"}],
        "matches": matches if matches is not None else [],
    }
    return spec, raw


class CliJudgeApiTests(unittest.TestCase):
    def setUp(self) -> None:
        env = {
            "LAB_ENV": "test",
            "LAB_PROVIDER_MODE": "mock",
            "LAB_DATABASE_URL": "postgresql://lab:secret@127.0.0.1:1/lab",
            "LAB_ARTIFACT_ROOT": "/tmp/test-artifacts",
            "LAB_AUTH_SECRET": "test-auth-secret-1234",
        }
        with patch.dict(os.environ, env, clear=True):
            self.settings = load_settings()
        self.app = create_app(self.settings, checks={})
        self.actor_id = uuid.uuid4()
        self.project_id = uuid.uuid4()
        self.run_id = uuid.uuid4()
        self.token = issue_actor_token(self.actor_id, get_signing_secret(self.settings))
        self.headers = {"Authorization": f"Bearer {self.token}", "X-Project-Id": str(self.project_id)}

    def test_participant_blocked_from_judge_tasks_and_verdicts_for_gold_isolation(self) -> None:
        self.app.dependency_overrides[get_db] = lambda: _FakeConn(items_spec=[])
        self.app.dependency_overrides[get_store] = lambda: MagicMock()
        client = TestClient(self.app)
        with patch("lab_api.judge_run.authorize", side_effect=PermissionDenied("participant cannot read gold")):
            r1 = client.get(f"/api/v1/runs/{self.run_id}/judge-tasks", headers=self.headers)
            r2 = client.post(
                f"/api/v1/runs/{self.run_id}/judge-verdicts",
                headers=self.headers,
                json={"judge_model": "cli:claude", "verdicts": []},
            )
        self.assertEqual(r1.status_code, 403)
        self.assertEqual(r2.status_code, 403)

    def test_get_judge_tasks_filters_unfound_quotes_and_returns_prompt_without_api_key(self) -> None:
        spec, raw = _build_submission_item(
            claims=[("c1", "Supported quote.", ["p1-c0"]), ("c2", "Invented quote.", ["p9-c0"])],
            matches=[("p1-c0", "Official parsed 80°C passage"), ("p9-c0", None)],
        )
        conn = _FakeConn(items_spec=[spec])
        store = MagicMock()
        store.open.return_value = raw
        self.app.dependency_overrides[get_db] = lambda: conn
        self.app.dependency_overrides[get_store] = lambda: store
        client = TestClient(self.app)
        with patch("lab_api.judge_run.authorize", return_value=Decision(role="owner", condition=None)):
            res = client.get(f"/api/v1/runs/{self.run_id}/judge-tasks", headers=self.headers)
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertEqual(body["task_count"], 1)
        self.assertEqual(body["judge_prompt_sha256"], method_judge.JUDGE_PROMPT_SHA256)
        self.assertIn("strict grader", body["system_prompt"])
        task = body["tasks"][0]
        self.assertEqual(task["call_id"], "j0001")
        self.assertEqual(task["question_key"], "q-1")
        self.assertEqual(task["fact_ids"], ["f1"])
        self.assertEqual(task["claim_ids"], ["c1", "c2"])
        self.assertEqual(task["not_found_quotes"], 1)
        self.assertIn("Official parsed 80°C passage", task["user_prompt"])
        self.assertNotIn("p9-c0", task["user_prompt"].split("<hit")[1])

    def test_submit_judge_verdicts_scores_valid_and_downgrades_hallucinated_span_and_bad_number(self) -> None:
        s1, r1 = _build_submission_item(qkey="q-ok", ordinal=1, answer_text="The thermal cap is 80°C.")
        s2, r2 = _build_submission_item(qkey="q-badspan", ordinal=2, answer_text="Cap is around 80°C.",
                                        claims=[("c1", "Cap 80°C.", ["p1-c0"])])
        s3, r3 = _build_submission_item(qkey="q-badnum", ordinal=3, answer_text="The thermal cap is 95°C.",
                                        claims=[("c1", "Cap 95°C.", ["p1-c0"])])
        blobs = {s1["object_key"]: r1, s2["object_key"]: r2, s3["object_key"]: r3}
        conn = _FakeConn(items_spec=[s1, s2, s3])
        store = MagicMock()
        store.open.side_effect = lambda key, **kwargs: blobs[key]
        self.app.dependency_overrides[get_db] = lambda: conn
        self.app.dependency_overrides[get_store] = lambda: store
        client = TestClient(self.app)

        payload = {
            "judge_model": "cli:codex",
            "verdicts": [
                {
                    "call_id": "j0001",
                    "facts": [{"id": "f1", "verdict": "stated", "answer_span": "thermal cap is 80°C"}],
                    "claims": [{"id": "c1", "supported": True, "supporting_hit_ids": ["p1-c0"]}],
                },
                {
                    # Span copied from hit instead of answer -> downgraded to missing (correctness=0, judge_span_not_in_answer)
                    "question_key": "q-badspan",
                    "facts": [{"id": "f1", "verdict": "stated", "answer_span": "VERBATIM_NOT_IN_ANSWER"}],
                    "claims": [{"id": "c1", "supported": True, "supporting_hit_ids": ["p1-c0"]}],
                },
                {
                    # Judge claims stated on wrong number 95°C vs 80°C -> span_check downgrades to contradicted (0)
                    "call_id": "j0003",
                    "facts": [{"id": "f1", "verdict": "stated", "answer_span": "The thermal cap is 95°C."}],
                    "claims": [{"id": "c1", "supported": False, "supporting_hit_ids": []}],
                },
            ],
        }
        with patch("lab_api.judge_run.authorize", return_value=Decision(role="owner", condition=None)):
            res = client.post(f"/api/v1/runs/{self.run_id}/judge-verdicts", headers=self.headers, json=payload)
        self.assertEqual(res.status_code, 201, res.text)
        data = res.json()
        self.assertEqual(data["judge_model"], "cli:codex")
        self.assertEqual(data["submitted_verdicts"], 3)
        self.assertEqual(data["failures"], {})
        self.assertEqual(len(conn.inserted_ops), 1)
        self.assertEqual(len(conn.inserted_audits), 1)
        self.assertEqual(conn.inserted_audits[0][3], self.run_id)

        # 3 questions x 4 judged metrics = 12 inserted score rows
        self.assertEqual(len(conn.inserted_scores), 12)
        by_q_metric = {(row[3], row[5]): row for row in conn.inserted_scores}
        # q-ok correctness = 100
        self.assertEqual(by_q_metric[(s1["qid"], "correctness")][7], Fraction(100))
        # q-badspan correctness = 0 with judge_span_not_in_answer
        self.assertEqual(by_q_metric[(s2["qid"], "correctness")][7], Fraction(0))
        self.assertIn("judge_span_not_in_answer", by_q_metric[(s2["qid"], "correctness")][10])
        # q-badnum correctness = 0 with judge_overruled_by_number_check
        self.assertEqual(by_q_metric[(s3["qid"], "correctness")][7], Fraction(0))
        self.assertIn("judge_overruled_by_number_check", by_q_metric[(s3["qid"], "correctness")][10])
        # judge_model stamped as "cli:codex"
        self.assertEqual(by_q_metric[(s1["qid"], "correctness")][11], "cli:codex")

    def test_duplicate_unknown_and_omitted_verdicts_and_errors_only_redo(self) -> None:
        s1, r1 = _build_submission_item(qkey="q-1", ordinal=1)
        s2, r2 = _build_submission_item(qkey="q-2", ordinal=2)
        blobs = {s1["object_key"]: r1, s2["object_key"]: r2}
        conn = _FakeConn(items_spec=[s1, s2], redo_qids={s2["qid"]}, prev_model="cli:claude")
        store = MagicMock()
        store.open.side_effect = lambda key, **kwargs: blobs[key]
        self.app.dependency_overrides[get_db] = lambda: conn
        self.app.dependency_overrides[get_store] = lambda: store
        client = TestClient(self.app)

        with patch("lab_api.judge_run.authorize", return_value=Decision(role="owner", condition=None)):
            r_dup = client.post(
                f"/api/v1/runs/{self.run_id}/judge-verdicts",
                headers=self.headers,
                json={
                    "judge_model": "cli:claude",
                    "verdicts": [
                        {"call_id": "j0001", "verdict_text": "{}"},
                        {"question_key": "q-1", "verdict_text": "{}"},
                    ],
                },
            )
            self.assertEqual(r_dup.status_code, 400)

            r_unk = client.post(
                f"/api/v1/runs/{self.run_id}/judge-verdicts",
                headers=self.headers,
                json={"judge_model": "cli:claude", "verdicts": [{"call_id": "j9999", "verdict_text": "{}"}]},
            )
            self.assertEqual(r_unk.status_code, 400)

            # Error-only redo fetches only s2 and scores only s2 (redone == 1)
            r_tasks = client.get(f"/api/v1/runs/{self.run_id}/judge-tasks?judge_errors_only=true", headers=self.headers)
            self.assertEqual(r_tasks.status_code, 200, r_tasks.text)
            self.assertEqual([t["call_id"] for t in r_tasks.json()["tasks"]], ["j0002"])

            r_redo = client.post(
                f"/api/v1/runs/{self.run_id}/judge-verdicts",
                headers=self.headers,
                json={
                    "judge_model": "cli:claude",
                    "judge_errors_only": True,
                    "verdicts": [
                        {
                            "call_id": "j0002",
                            "facts": [{"id": "f1", "verdict": "stated", "answer_span": "thermal cap is 80°C"}],
                            "claims": [{"id": "c1", "supported": True, "supporting_hit_ids": ["p1-c0"]}],
                        }
                    ],
                },
            )
            self.assertEqual(r_redo.status_code, 201, r_redo.text)
            self.assertEqual(r_redo.json()["redone"], 1)
            # Only 1 question x 4 judged metrics = 4 rows written for redo
            self.assertEqual(len(conn.inserted_scores), 4)


if __name__ == "__main__":
    unittest.main()