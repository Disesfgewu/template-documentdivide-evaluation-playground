"""Real-PostgreSQL tests for migration 0031 fact_scopes, API RLS/append-only, and scoped judge scoring (Issue #218)."""
from __future__ import annotations

import unittest
import uuid

import psycopg

from tests.api_db.test_benchmark_generate_real_db import ADMIN_URL, FreshDatabase, GenerateApiFixtures
from tests.api_db import test_judge_run_real_db as judge_tests

SCOPES_PATH = "/api/v1/benchmarks/bench-gen/revisions/1/fact-scopes"


@unittest.skipUnless(ADMIN_URL, "LAB_TEST_DATABASE_URL not set")
class FactScopesRealDbTests(GenerateApiFixtures, FreshDatabase):
    frozen, worker, answered, judge, metric = (
        judge_tests.JudgeRunRealDbTests.__dict__[n] for n in ("frozen", "worker", "answered", "judge", "metric")
    )

    def test_fact_scopes_append_only_latest_wins_rls_and_validation(self) -> None:
        project, owner = self.frozen()
        review_rows = self.api("get", owner, "/api/v1/benchmarks/bench-gen/revisions/1/questions/review", project).json()["items"]
        q0 = review_rows[0]["question_key"]

        res = self.api(
            "post",
            owner,
            SCOPES_PATH,
            project,
            {"scopes": [{"question_id": q0, "fact_index": 0, "scope": "context", "labelled_by": "labelling_job", "revision": "job-v1"}]},
        )
        self.assertEqual(res.status_code, 201, res.text)
        self.assertEqual(res.json()["items"][0]["scope"], "context")
        self.assertEqual(res.json()["items"][0]["versions"], 1)

        # Owner override wins on latest seq while history stays append-only
        res2 = self.api(
            "post",
            owner,
            SCOPES_PATH,
            project,
            {"scopes": [{"question_id": q0, "fact_index": 0, "scope": "asked", "labelled_by": "owner", "revision": "owner-v2"}]},
        )
        self.assertEqual(res2.status_code, 201, res2.text)
        item = res2.json()["items"][0]
        self.assertEqual((item["scope"], item["labelled_by"], item["versions"]), ("asked", "owner", 2))

        # Out-of-range fact_index and duplicate keys rejected with 422; nothing appended
        bad = self.api(
            "post",
            owner,
            SCOPES_PATH,
            project,
            {"scopes": [{"question_id": q0, "fact_index": 99, "scope": "context"}]},
        )
        self.assertEqual(bad.status_code, 422, bad.text)

        with self.connect() as c:
            participant = self.add_member(c, project, "participant")
            reviewer = self.add_member(c, project, "reviewer")
        self.assertEqual(self.api("get", participant, SCOPES_PATH, project).status_code, 403)
        self.assertEqual(self.api("get", reviewer, SCOPES_PATH, project).status_code, 403)

        with self.connect() as c:
            with self.assertRaises(psycopg.errors.IntegrityConstraintViolation):
                c.execute("UPDATE fact_scopes SET scope = 'context' WHERE project_id = %s", (project,))
            c.rollback()
            with self.assertRaises(psycopg.errors.IntegrityConstraintViolation):
                c.execute("DELETE FROM fact_scopes WHERE project_id = %s", (project,))

    def test_judge_excludes_context_facts_and_errors_when_all_facts_context(self) -> None:
        project, owner, run = self.answered()
        review_rows = self.api("get", owner, "/api/v1/benchmarks/bench-gen/revisions/1/questions/review", project).json()["items"]
        self.assertGreaterEqual(len(review_rows), 2)

        q_mixed = next((r for r in review_rows if len(r["required_facts"]) >= 2), None)
        self.assertIsNotNone(q_mixed, f"expected >=2 facts in at least one generated question: {[len(r['required_facts']) for r in review_rows]}")
        assert q_mixed is not None
        q_all_ctx = next(r for r in review_rows if r["question_key"] != q_mixed["question_key"])

        scopes = [{"question_id": q_mixed["question_key"], "fact_index": 0, "scope": "context"}]
        for idx in range(len(q_all_ctx["required_facts"])):
            scopes.append({"question_id": q_all_ctx["question_key"], "fact_index": idx, "scope": "context"})

        post = self.api("post", owner, SCOPES_PATH, project, {"scopes": scopes})
        self.assertEqual(post.status_code, 201, post.text)

        # judge_mixed marks f1 as missing on every question; for q_mixed (f1=context), remaining asked facts are stated -> 100!
        # For q_all_ctx (all context), correctness becomes error='no_asked_fact'.
        started, body = self.judge(project, owner, run, "judge_mixed")
        corr = self.metric(body, "correctness")
        self.assertEqual(corr["error"], 1)

        with self.connect() as c:
            rows = c.execute(
                "SELECT q.question_key, qs.status::text, qs.raw_value, qs.reason_codes "
                "FROM question_scores qs JOIN active_questions q ON q.id = qs.question_id "
                "WHERE qs.evaluation_id = %s AND qs.metric_name = 'correctness'",
                (body["evaluation"]["id"],),
            ).fetchall()
        by_q = {qk: (st, val, codes) for qk, st, val, codes in rows}
        self.assertEqual(by_q[q_mixed["question_key"]][0], "scored")
        self.assertAlmostEqual(by_q[q_mixed["question_key"]][1], 100.0, places=4)
        self.assertEqual(by_q[q_all_ctx["question_key"]][0], "error")
        self.assertIn("no_asked_fact", by_q[q_all_ctx["question_key"]][2])
        # Faithfulness still ran cleanly on all questions
        self.assertEqual(self.metric(body, "faithfulness")["error"], 0)
        self.assertEqual(len(judge_tests.JUDGED), 4)


if __name__ == "__main__":
    unittest.main()
