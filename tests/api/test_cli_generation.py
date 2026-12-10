"""Unit tests for CLI-native zero-API-key question generation and validation endpoints (Option B)."""
from __future__ import annotations

import os
import sys
import unittest
import uuid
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
from lab_db.repo import Decision, PermissionDenied


class CliGenerationApiTests(unittest.TestCase):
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
        self.mock_conn = MagicMock()
        self.mock_conn.execute.return_value.fetchone.return_value = (1,)
        self.app.dependency_overrides[get_db] = lambda: self.mock_conn
        self.app.dependency_overrides[get_store] = lambda: MagicMock()
        self.client = TestClient(self.app)
        self.actor_id = uuid.uuid4()
        self.project_id = uuid.uuid4()
        self.bench_id = uuid.uuid4()
        self.token = issue_actor_token(self.actor_id, get_signing_secret(self.settings))
        self.headers = {"Authorization": f"Bearer {self.token}", "X-Project-Id": str(self.project_id)}

    def test_participant_blocked_from_generation_and_validation_cli_endpoints(self) -> None:
        with patch("lab_api.benchmark_build.authorize", side_effect=PermissionDenied("participant cannot build")):
            r1 = self.client.get("/api/v1/benchmarks/b1/revisions/1/generation-tasks", headers=self.headers)
            r2 = self.client.post(
                "/api/v1/benchmarks/b1/revisions/1/generated-questions",
                headers=self.headers,
                json={"generator_model": "cli:claude", "replies": []},
            )
            r3 = self.client.get("/api/v1/benchmarks/b1/revisions/1/validation-tasks", headers=self.headers)
            r4 = self.client.post(
                "/api/v1/benchmarks/b1/revisions/1/validation-verdicts",
                headers=self.headers,
                json={"validator_model": "cli:claude", "verdicts": []},
            )
        for res in (r1, r2, r3, r4):
            self.assertEqual(res.status_code, 403)

    def test_generation_tasks_and_submit_validation_rejects_malformed_or_duplicate_ids(self) -> None:
        doc_id = uuid.uuid4()
        with (
            patch("lab_api.benchmark_build.authorize", return_value=Decision(role="owner", condition=None)),
            patch("lab_api.benchmark_generate._find", return_value=(self.bench_id, doc_id, "planning", 4)),
        ):
            bad_qcount = self.client.get("/api/v1/benchmarks/b1/revisions/1/generation-tasks?question_count=abc", headers=self.headers)
            self.assertEqual(bad_qcount.status_code, 400)

            bad_cid = self.client.post(
                "/api/v1/benchmarks/b1/revisions/1/generated-questions",
                headers=self.headers,
                json={"generator_model": "cli:codex", "replies": [{"call_id": "bad-id", "reply": {}}]},
            )
            self.assertEqual(bad_cid.status_code, 400)

            dup_cid = self.client.post(
                "/api/v1/benchmarks/b1/revisions/1/generated-questions",
                headers=self.headers,
                json={
                    "generator_model": "cli:codex",
                    "replies": [
                        {"call_id": "g0000-p1", "reply": {"question": "q", "reference_answer": "a", "facts": ["f"]}},
                        {"call_id": "g0000-p1", "reply": {"question": "q2", "reference_answer": "a2", "facts": ["f2"]}},
                    ],
                },
            )
            self.assertEqual(dup_cid.status_code, 400)

        with (
            patch("lab_api.benchmark_build.authorize", return_value=Decision(role="owner", condition=None)),
            patch("lab_api.benchmark_generate._find", return_value=(self.bench_id, doc_id, "validating", 4)),
        ):
            bad_vcid = self.client.post(
                "/api/v1/benchmarks/b1/revisions/1/validation-verdicts",
                headers=self.headers,
                json={"validator_model": "cli:claude", "verdicts": [{"call_id": "x1", "supported": True, "answerable_from_evidence": True, "needs_outside_context": False}]},
            )
            self.assertEqual(bad_vcid.status_code, 400)

            missing_bools = self.client.post(
                "/api/v1/benchmarks/b1/revisions/1/validation-verdicts",
                headers=self.headers,
                json={"validator_model": "cli:claude", "verdicts": [{"call_id": "v0001", "supported": True}]},
            )
            self.assertEqual(missing_bools.status_code, 400)

            for bad_bool in ("true", 1, 0):
                coerced = self.client.post(
                    "/api/v1/benchmarks/b1/revisions/1/validation-verdicts",
                    headers=self.headers,
                    json={"validator_model": "cli:claude", "verdicts": [{"call_id": "v0001", "supported": bad_bool, "answerable_from_evidence": True, "needs_outside_context": False}]},
                )
                self.assertEqual(coerced.status_code, 400)

            alias_dup = self.client.post(
                "/api/v1/benchmarks/b1/revisions/1/validation-verdicts",
                headers=self.headers,
                json={
                    "validator_model": "cli:claude",
                    "verdicts": [
                        {"call_id": "v1", "supported": True, "answerable_from_evidence": True, "needs_outside_context": False},
                        {"call_id": "v0001", "supported": True, "answerable_from_evidence": True, "needs_outside_context": False},
                    ],
                },
            )
            self.assertEqual(alias_dup.status_code, 400)

    def test_generation_and_validation_endpoints_return_tasks_and_persist_results(self) -> None:
        doc_id = uuid.uuid4()
        fake_gen_tasks = {
            "benchmark_revision_id": str(self.bench_id),
            "logical_id": "b1",
            "revision": 1,
            "benchmark_status": "planning",
            "requested": {"general": 2, "cross_page": 1, "confusable": 1},
            "prompt_versions": {"general": "gen-v1", "cross_page": "cross-v1", "confusable": "conf-v1"},
            "system_prompts": {"general": "sys"},
            "reply_schemas": {},
            "tasks": [{"call_id": "g0000-p1", "bucket": "general", "user_prompt": "Page 1 text"}],
            "task_count": 1,
            "submit_url": "/api/v1/benchmarks/b1/revisions/1/generated-questions",
        }
        fake_gen_submit = {
            "job_id": str(uuid.uuid4()),
            "benchmark_revision_id": str(self.bench_id),
            "logical_id": "b1",
            "revision": 1,
            "benchmark_status": "validating",
            "generator_model": "cli:claude",
            "replies": 1,
            "written": 1,
            "cross_written": 0,
            "confusable_written": 0,
            "unparseable": 0,
            "invalid": 0,
            "duplicate": 0,
            "declined": 0,
            "reasons": {},
            "total_questions": 1,
            "validation_tasks_url": "/api/v1/benchmarks/b1/revisions/1/validation-tasks",
        }
        with (
            patch("lab_api.benchmark_build.authorize", return_value=Decision(role="owner", condition=None)),
            patch("lab_api.benchmark_generate._find", return_value=(self.bench_id, doc_id, "planning", 4)),
            patch("lab_api.benchmark_generate.get_generation_tasks", return_value=fake_gen_tasks),
            patch("lab_api.benchmark_generate.submit_generated_questions", return_value=fake_gen_submit),
        ):
            r_gt = self.client.get("/api/v1/benchmarks/b1/revisions/1/generation-tasks?question_count=4", headers=self.headers)
            self.assertEqual(r_gt.status_code, 200, r_gt.text)
            self.assertEqual(r_gt.json()["task_count"], 1)

            r_gs = self.client.post(
                "/api/v1/benchmarks/b1/revisions/1/generated-questions",
                headers=self.headers,
                json={"generator_model": "cli:claude", "question_count": 4, "replies": [{"call_id": "g0000-p1", "reply": {"question": "Q?", "reference_answer": "A", "facts": ["F"]}}]},
            )
            self.assertEqual(r_gs.status_code, 201, r_gs.text)
            self.assertEqual(r_gs.json()["written"], 1)

        fake_val_tasks = {
            "benchmark_revision_id": str(self.bench_id),
            "logical_id": "b1",
            "revision": 1,
            "benchmark_status": "validating",
            "validator_revision": "code-grounding-v1+llm-same-model-validate-v1",
            "validation_prompt_version": "validate-v1",
            "system_prompt": "sys",
            "verdict_schema": {},
            "tasks": [{"call_id": "v0001", "user_prompt": "Evidence"}],
            "task_count": 1,
            "submit_url": "/api/v1/benchmarks/b1/revisions/1/validation-verdicts",
        }
        fake_val_submit = {
            "job_id": str(uuid.uuid4()),
            "benchmark_revision_id": str(self.bench_id),
            "logical_id": "b1",
            "revision": 1,
            "validator_model": "cli:claude",
            "validator_revision": "code-grounding-v1+llm-same-model-validate-v1",
            "validation_prompt_version": "validate-v1",
            "submitted": 1,
            "counts": {"pass": 1, "fail": 0, "needs_review": 0},
            "review_url": "/api/v1/benchmarks/b1/revisions/1/questions/review",
        }
        with (
            patch("lab_api.benchmark_build.authorize", return_value=Decision(role="owner", condition=None)),
            patch("lab_api.benchmark_generate._find", return_value=(self.bench_id, doc_id, "validating", 4)),
            patch("lab_api.benchmark_generate.get_validation_tasks", return_value=fake_val_tasks),
            patch("lab_api.benchmark_generate.submit_validation_verdicts", return_value=fake_val_submit),
        ):
            r_vt = self.client.get("/api/v1/benchmarks/b1/revisions/1/validation-tasks", headers=self.headers)
            self.assertEqual(r_vt.status_code, 200, r_vt.text)
            self.assertEqual(r_vt.json()["task_count"], 1)

            r_vs = self.client.post(
                "/api/v1/benchmarks/b1/revisions/1/validation-verdicts",
                headers=self.headers,
                json={"validator_model": "cli:claude", "verdicts": [{"call_id": "v0001", "supported": True, "answerable_from_evidence": True, "needs_outside_context": False}]},
            )
            self.assertEqual(r_vs.status_code, 201, r_vs.text)
            self.assertEqual(r_vs.json()["counts"]["pass"], 1)


if __name__ == "__main__":
    unittest.main()