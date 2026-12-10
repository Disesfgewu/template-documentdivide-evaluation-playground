"""Integration tests for ``POST /api/v1/mcp`` mounted on FastAPI."""
from __future__ import annotations

import json
import os
import sys
import unittest
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _sub in (
    _REPO_ROOT,
    _REPO_ROOT / "db",
    _REPO_ROOT / "services" / "api",
    _REPO_ROOT / "services" / "mcp",
    _REPO_ROOT / "contracts",
):
    if _sub.exists() and str(_sub) not in sys.path:
        sys.path.insert(0, str(_sub))

from fastapi.testclient import TestClient

from lab_api.auth import get_signing_secret, issue_actor_token
from lab_api.config import load_settings
from lab_api.documents import ApiError, get_db, get_store
from lab_api.main import create_app
from lab_api.readiness import CheckResult


class McpHttpEndpointTests(unittest.TestCase):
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
        self.app = create_app(
            self.settings,
            checks={"database": lambda: CheckResult(ok=True, detail="ok")},
            generation=lambda: {"state": "no_worker", "detail": "mock"},
        )
        self.mock_conn = MagicMock()
        self.mock_store = MagicMock()
        self.app.dependency_overrides[get_db] = lambda: self.mock_conn
        self.app.dependency_overrides[get_store] = lambda: self.mock_store
        self.client = TestClient(self.app)
        self.actor_id = uuid.uuid4()
        self.project_id = uuid.uuid4()
        self.token = issue_actor_token(self.actor_id, get_signing_secret(self.settings))

    def _rpc(self, method: str, params: dict | None = None, *, auth: bool = True, project: bool = True):
        headers = {}
        if auth:
            headers["Authorization"] = f"Bearer {self.token}"
        if project:
            headers["X-Lab-Project-Id"] = str(self.project_id)
        return self.client.post(
            "/api/v1/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        )

    def test_initialize_tools_and_skills_work_without_project_data_leak(self) -> None:
        res = self._rpc("initialize", auth=False, project=False)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["result"]["protocolVersion"], "2025-03-26")

        skills_res = self._rpc("resources/read", {"uri": "lab://skills"}, auth=False, project=False)
        self.assertEqual(skills_res.status_code, 200)
        parsed = json.loads(skills_res.json()["result"]["contents"][0]["text"])
        self.assertEqual({s["id"] for s in parsed["skills"]}, {"doc-eval-question-gen", "doc-eval-answer-score", "doc-eval-workspace"})

        get_skill_res = self._rpc("tools/call", {"name": "lab_get_skill", "arguments": {"skill_id": "doc-eval-answer-score"}}, auth=False, project=False)
        self.assertEqual(get_skill_res.status_code, 200)
        self.assertFalse(get_skill_res.json()["result"]["isError"])
        self.assertIn("lab_submit_answers", get_skill_res.json()["result"]["structuredContent"]["raw_markdown"])

        health_res = self._rpc("tools/call", {"name": "lab_health_status", "arguments": {}}, auth=False, project=False)
        self.assertEqual(health_res.status_code, 200)
        self.assertFalse(health_res.json()["result"]["isError"])
        self.assertEqual(health_res.json()["result"]["structuredContent"]["status"], "ready")

    def test_protected_tool_enforces_bearer_auth_even_with_server_env_token(self) -> None:
        with patch.dict(os.environ, {"LAB_API_TOKEN": self.token, "LAB_PROJECT_ID": str(self.project_id)}):
            res = self._rpc("tools/call", {"name": "lab_get_workspace", "arguments": {}}, auth=False, project=True)
            self.assertEqual(res.status_code, 200)
            err = res.json()["result"]["structuredContent"]["error"]
            self.assertTrue(res.json()["result"]["isError"])
            self.assertEqual(err["status_code"], 401)

    def test_origin_validation_batches_and_get_405(self) -> None:
        evil = self.client.post(
            "/api/v1/mcp",
            headers={"Origin": "https://evil.example", "Host": "evil.example"},
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        )
        self.assertEqual(evil.status_code, 403)

        invalid_batch = self.client.post("/api/v1/mcp", json=[{}])
        self.assertEqual(invalid_batch.status_code, 200)
        self.assertEqual(invalid_batch.json()[0]["error"]["code"], -32600)

        ping_notif = self.client.post("/api/v1/mcp", json=[{"jsonrpc": "2.0", "method": "ping"}])
        self.assertEqual(ping_notif.status_code, 202)

        local = self.client.post(
            "/api/v1/mcp",
            headers={"Origin": "http://localhost:5173"},
            json=[
                {"jsonrpc": "2.0", "id": 1, "method": "ping"},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
            ],
        )
        self.assertEqual(local.status_code, 200)
        self.assertEqual(len(local.json()), 1)
        self.assertEqual(local.json()[0]["id"], 1)

        notif_batch = self.client.post(
            "/api/v1/mcp",
            json=[{"jsonrpc": "2.0", "method": "notifications/initialized"}],
        )
        self.assertEqual(notif_batch.status_code, 202)

        get_res = self.client.get("/api/v1/mcp")
        self.assertEqual(get_res.status_code, 405)
        self.assertEqual(get_res.headers.get("allow"), "POST")

    def test_question_generation_and_answer_scoring_tools_forward_auth_and_payloads(self) -> None:
        # 1) Question generation tool via ASGITransport
        gen_payload = {"job_id": str(uuid.uuid4()), "status": "queued", "phase": "generate"}
        with patch("lab_api.benchmark_generate._start", return_value=gen_payload) as mock_gen:
            res = self._rpc(
                "tools/call",
                {
                    "name": "lab_generate_questions",
                    "arguments": {"logical_id": "bench-1", "revision": 1, "model": "claude-haiku-4-5-20251001", "question_count": 15},
                },
            )
            self.assertEqual(res.status_code, 200)
            self.assertFalse(res.json()["result"]["isError"])
            self.assertEqual(res.json()["result"]["structuredContent"]["status"], "queued")
            self.assertEqual(mock_gen.call_args.args[1], self.actor_id)
            self.assertEqual(mock_gen.call_args.args[2], self.project_id)

        # 2) Answer submission tool with 422 problem report preserves line-level report cleanly
        report = {"problem_count": 1, "problems": [{"line": 1, "code": "unknown_question"}]}
        with patch(
            "lab_api.benchmark_external._upload",
            side_effect=ApiError(422, "submission_rejected", "the upload was not imported", details={"report": report}),
        ):
            bad_res = self._rpc(
                "tools/call",
                {
                    "name": "lab_submit_answers",
                    "arguments": {
                        "logical_id": "bench-1",
                        "method_name": "codex-rag",
                        "answers": [{"question_id": "q-nope", "status": "abstained", "reason": "n/a"}],
                    },
                },
            )
            self.assertEqual(bad_res.status_code, 200)
            self.assertTrue(bad_res.json()["result"]["isError"])
            err = bad_res.json()["result"]["structuredContent"]["error"]
            self.assertEqual(err["status_code"], 422)
            self.assertEqual(err["details"]["report"]["problems"][0]["code"], "unknown_question")

        # 3) Judge run tool forwards judge_errors_only flag
        run_id = str(uuid.uuid4())
        with patch("lab_api.benchmark_method._start_judge", return_value={"run_id": run_id, "job_id": str(uuid.uuid4()), "scope": "errors"}) as mock_judge:
            judge_res = self._rpc(
                "tools/call",
                {
                    "name": "lab_start_judge_run",
                    "arguments": {"run_id": run_id, "model": "claude-haiku-4-5-20251001", "judge_errors_only": True},
                },
            )
            self.assertEqual(judge_res.status_code, 200)
            self.assertFalse(judge_res.json()["result"]["isError"])
            self.assertTrue(mock_judge.call_args.args[4].judge_errors_only)

        # 4) Zero-API-key CLI-native judge tools (lab_get_judge_tasks & lab_submit_judge_verdicts)
        with patch(
            "lab_api.benchmark_method._get_judge_tasks_op",
            return_value={"run_id": run_id, "task_count": 1, "tasks": [{"call_id": "j0001"}]},
        ) as mock_tasks:
            tasks_res = self._rpc("tools/call", {"name": "lab_get_judge_tasks", "arguments": {"run_id": run_id}})
            self.assertEqual(tasks_res.status_code, 200)
            self.assertFalse(tasks_res.json()["result"]["isError"], tasks_res.text)
            self.assertEqual(tasks_res.json()["result"]["structuredContent"]["task_count"], 1)
            self.assertEqual(mock_tasks.call_args.args[3], self.project_id)

        with patch(
            "lab_api.benchmark_method._submit_judge_verdicts_op",
            return_value={"run_id": run_id, "evaluation_id": str(uuid.uuid4()), "judge_model": "cli:codex", "submitted_verdicts": 1},
        ) as mock_submit:
            sub_res = self._rpc(
                "tools/call",
                {
                    "name": "lab_submit_judge_verdicts",
                    "arguments": {
                        "run_id": run_id,
                        "judge_model": "cli:codex",
                        "verdicts": [{"call_id": "j0001", "facts": [], "claims": []}],
                    },
                },
            )
            self.assertEqual(sub_res.status_code, 200)
            self.assertFalse(sub_res.json()["result"]["isError"])
            self.assertEqual(sub_res.json()["result"]["structuredContent"]["judge_model"], "cli:codex")
            self.assertEqual(mock_submit.call_args.args[5].judge_model, "cli:codex")

        # 5) Zero-API-key CLI-native generation & validation tools
        with patch(
            "lab_api.benchmark_generate._get_generation_tasks_op",
            return_value={"benchmark_status": "planning", "task_count": 2, "tasks": [{"call_id": "g0000-p1"}]},
        ):
            gt_res = self._rpc("tools/call", {"name": "lab_get_generation_tasks", "arguments": {"logical_id": "bench-1", "question_count": 2}})
            self.assertEqual(gt_res.status_code, 200)
            self.assertFalse(gt_res.json()["result"]["isError"], gt_res.text)
            self.assertEqual(gt_res.json()["result"]["structuredContent"]["task_count"], 2)

        with patch(
            "lab_api.benchmark_generate._submit_generated_questions_op",
            return_value={"generator_model": "cli:claude", "written": 2, "total_questions": 2, "benchmark_status": "validating"},
        ):
            sg_res = self._rpc(
                "tools/call",
                {
                    "name": "lab_submit_generated_questions",
                    "arguments": {"logical_id": "bench-1", "generator_model": "cli:claude", "replies": [{"call_id": "g0000-p1", "reply": {"question": "Q", "reference_answer": "A", "facts": ["F"]}}]},
                },
            )
            self.assertEqual(sg_res.status_code, 200)
            self.assertFalse(sg_res.json()["result"]["isError"], sg_res.text)
            self.assertEqual(sg_res.json()["result"]["structuredContent"]["written"], 2)

        with patch(
            "lab_api.benchmark_generate._get_validation_tasks_op",
            return_value={"benchmark_status": "validating", "task_count": 2, "tasks": [{"call_id": "v0001"}]},
        ):
            vt_res = self._rpc("tools/call", {"name": "lab_get_validation_tasks", "arguments": {"logical_id": "bench-1"}})
            self.assertEqual(vt_res.status_code, 200)
            self.assertFalse(vt_res.json()["result"]["isError"], vt_res.text)
            self.assertEqual(vt_res.json()["result"]["structuredContent"]["task_count"], 2)

        with patch(
            "lab_api.benchmark_generate._submit_validation_verdicts_op",
            return_value={"validator_model": "cli:claude", "counts": {"pass": 2, "fail": 0, "needs_review": 0}},
        ):
            sv_res = self._rpc(
                "tools/call",
                {
                    "name": "lab_submit_validation_verdicts",
                    "arguments": {"logical_id": "bench-1", "validator_model": "cli:claude", "verdicts": [{"call_id": "v0001", "supported": True, "answerable_from_evidence": True, "needs_outside_context": False}]},
                },
            )
            self.assertEqual(sv_res.status_code, 200)
            self.assertFalse(sv_res.json()["result"]["isError"], sv_res.text)
            self.assertEqual(sv_res.json()["result"]["structuredContent"]["counts"]["pass"], 2)

    def test_token_never_leaks_on_downstream_error(self) -> None:
        with patch(
            "lab_api.workspace._workspace",
            side_effect=ApiError(403, "permission_denied", f"denied for {self.token}", details={"nested": [self.token]}),
        ):
            res = self._rpc("tools/call", {"name": "lab_get_workspace", "arguments": {}})
            self.assertNotIn(self.token, res.text)
            self.assertIn("[REDACTED]", res.text)
            err = res.json()["result"]["structuredContent"]["error"]
            self.assertEqual(err["details"]["nested"][0], "[REDACTED]")
