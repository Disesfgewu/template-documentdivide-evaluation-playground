"""Unit tests for packaged CLI runner, one-click MCP installer, and Run Scoring Report endpoints."""
from __future__ import annotations

import io
import os
import sys
import time
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

_REPO = Path(__file__).resolve().parents[2]
for _sub in (_REPO, _REPO / "db", _REPO / "services" / "api", _REPO / "services" / "parser", _REPO / "services" / "mcp", _REPO / "contracts"):
    if _sub.exists() and str(_sub) not in sys.path:
        sys.path.insert(0, str(_sub))

from fastapi.testclient import TestClient

from lab_api.auth import get_signing_secret, issue_actor_token
from lab_api.config import load_settings
from lab_api.documents import get_db, get_store
from lab_api.main import create_app
from lab_db.repo import Decision, PermissionDenied


class CliRunnerApiTests(unittest.TestCase):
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
        self.mock_store = MagicMock()
        self.app.dependency_overrides[get_db] = lambda: self.mock_conn
        self.app.dependency_overrides[get_store] = lambda: self.mock_store
        self.client = TestClient(self.app)
        self.actor_id = uuid.uuid4()
        self.project_id = uuid.uuid4()
        self.token = issue_actor_token(self.actor_id, get_signing_secret(self.settings))
        self.headers = {
            "Authorization": f"Bearer {self.token}",
            "X-Project-Id": str(self.project_id),
        }

    def test_status_detects_clis_without_leaking_tokens_or_host_paths(self) -> None:
        with (
            patch("lab_api.cli_runner.shutil.which", side_effect=lambda n: f"/usr/local/bin/{n}" if n in ("claude", "codex") else None),
            patch("lab_api.cli_runner.subprocess.run") as mock_run,
        ):
            mock_run.side_effect = [
                SimpleNamespace(returncode=0, stdout="2.1.337 (Claude Code)\n", stderr=""),
                SimpleNamespace(returncode=0, stdout="document_eval_playground: connected\n", stderr=""),
                SimpleNamespace(returncode=0, stdout="codex-cli 0.173.0\n", stderr=""),
                SimpleNamespace(returncode=0, stdout="No MCP servers configured\n", stderr=""),
            ]
            res = self.client.get("/api/v1/cli-runner/status")
        self.assertEqual(res.status_code, 200, res.text)
        body = res.json()
        self.assertTrue(body["enabled"])
        by_cli = {c["cli"]: c for c in body["clis"]}
        self.assertTrue(by_cli["claude"]["installed"])
        self.assertTrue(by_cli["claude"]["mcp_installed"])
        self.assertTrue(by_cli["codex"]["installed"])
        self.assertFalse(by_cli["codex"]["mcp_installed"])
        self.assertFalse(by_cli["agy"]["installed"])
        self.assertNotIn("/usr/local/bin", res.text)

    def test_install_mcp_rejects_disallowed_cli_and_participant_role_and_redacts_secrets(self) -> None:
        with patch("lab_api.cli_runner.authorize", side_effect=PermissionDenied("participant cannot manage builds")):
            r_forbid = self.client.post("/api/v1/cli-runner/install-mcp", headers=self.headers, json={"cli": "codex"})
            self.assertEqual(r_forbid.status_code, 403)

        with patch("lab_api.cli_runner.authorize", return_value=Decision(role="owner", condition=None)):
            r_bad_cli = self.client.post("/api/v1/cli-runner/install-mcp", headers=self.headers, json={"cli": "bash"})
            self.assertEqual(r_bad_cli.status_code, 400)

            r_bad_url = self.client.post(
                "/api/v1/cli-runner/install-mcp",
                headers=self.headers,
                json={"cli": "codex", "api_url": "http://127.0.0.1:8000;rm -rf /"},
            )
            self.assertEqual(r_bad_url.status_code, 400)

            with (
                patch("lab_api.cli_runner.shutil.which", return_value="/usr/local/bin/codex"),
                patch("lab_api.cli_runner.subprocess.run") as mock_run,
            ):
                mock_run.return_value = SimpleNamespace(
                    returncode=0,
                    stdout=f"Added document_eval_playground with Bearer {self.token}\n",
                    stderr="",
                )
                r_ok = self.client.post("/api/v1/cli-runner/install-mcp", headers=self.headers, json={"cli": "codex"})
        self.assertEqual(r_ok.status_code, 200, r_ok.text)
        data = r_ok.json()
        self.assertTrue(data["installed"])
        self.assertNotIn(self.token, r_ok.text)
        self.assertIn("[REDACTED]", data["output"])
        # Confirm shell=False list invocation & placeholder env in args (no live token in argv!)
        called_args = mock_run.call_args.args[0]
        self.assertEqual(called_args[0:4], ["/usr/local/bin/codex", "mcp", "add", "document_eval_playground"])
        self.assertNotIn(self.token, " ".join(called_args))

    def test_start_poll_and_cancel_cli_run_with_secret_redaction(self) -> None:
        class _FakeProc:
            def __init__(self) -> None:
                self.pid = 999999
                self.returncode: int | None = 0
                self.stdout = io.BytesIO(
                    f"Starting MCP client with Bearer {outer.token}\nLAB_API_TOKEN=lab_act_secret_xyz completed question generation\n".encode("utf-8")
                )

            def poll(self) -> int | None:
                return self.returncode

            def wait(self, timeout=5) -> int:
                return 0

        outer = self
        fake_proc = _FakeProc()
        with (
            patch.dict(
                os.environ,
                {
                    "LAB_DATABASE_URL": "postgresql://leaked:secret@db/lab",
                    "LAB_AUTH_SECRET": "leaked-signing-secret",
                    "OPENAI_API_KEY": "sk-leaked-provider-key",
                },
            ),
            patch("lab_api.cli_runner.authorize", return_value=Decision(role="owner", condition=None)),
            patch("lab_api.cli_runner.shutil.which", return_value="/usr/local/bin/claude"),
            patch("lab_api.cli_runner.subprocess.Popen", return_value=fake_proc) as mock_popen,
        ):
            r_start = self.client.post(
                "/api/v1/cli-runner/runs",
                headers=self.headers,
                json={"cli": "claude", "workflow": "question_gen", "logical_id": "bench-1", "question_count": 5},
            )
            self.assertEqual(r_start.status_code, 202, r_start.text)
            job_id = r_start.json()["job_id"]
            # Live token passed strictly in env, NEVER in argv; server secrets isolated from subprocess env
            self.assertNotIn(self.token, " ".join(mock_popen.call_args.args[0]))
            child_env = mock_popen.call_args.kwargs["env"]
            self.assertEqual(child_env["LAB_API_TOKEN"], self.token)
            self.assertNotIn("LAB_DATABASE_URL", child_env)
            self.assertNotIn("LAB_AUTH_SECRET", child_env)
            self.assertNotIn("OPENAI_API_KEY", child_env)

            for _ in range(40):
                poll = self.client.get(f"/api/v1/cli-runner/runs/{job_id}", headers=self.headers)
                self.assertEqual(poll.status_code, 200)
                if poll.json()["status"] not in {"running", "cancelling"}:
                    break
                time.sleep(0.02)

            final = poll.json()
            self.assertEqual(final["status"], "succeeded")
            self.assertEqual(final["exit_code"], 0)
            joined = "\n".join(final["output_tail"])
            self.assertNotIn(self.token, joined)
            self.assertNotIn("lab_act_secret_xyz", joined)
            self.assertIn("[REDACTED]", joined)

            cancel = self.client.post(f"/api/v1/cli-runner/runs/{job_id}/cancel", headers=self.headers)
            self.assertEqual(cancel.status_code, 200)

    def test_silent_timeout_unbounded_output_and_sigkill_cancellation(self) -> None:
        from lab_api import cli_runner

        cli_runner._RUNS.clear()
        job_timeout = str(uuid.uuid4())
        cli_runner._RUNS[job_timeout] = {
            "job_id": job_timeout,
            "project_id": str(self.project_id),
            "cli": "codex",
            "workflow": "question_gen",
            "logical_id": "bench-timeout",
            "revision": 1,
            "status": "running",
            "cancel_requested": False,
            "exit_code": None,
            "started_monotonic": time.monotonic(),
            "finished_at": None,
            "started_at": "2026-12-09T00:00:00Z",
            "output_tail": [],
            "summary": "running",
        }
        # Silent process emitting zero output must still time out promptly
        cli_runner._run_subprocess_worker(
            job_timeout,
            [sys.executable, "-c", "import time; time.sleep(10)"],
            cli_runner._build_cli_env("http://127.0.0.1:8000", "tok-123456", self.project_id),
            0.35,
            "tok-123456",
        )
        self.assertEqual(cli_runner._RUNS[job_timeout]["status"], "failed")
        self.assertIn("exceeded timeout", cli_runner._RUNS[job_timeout]["summary"])

        # Huge single line without newlines must stay bounded cleanly
        job_huge = str(uuid.uuid4())
        cli_runner._RUNS[job_huge] = {
            "job_id": job_huge,
            "project_id": str(self.project_id),
            "cli": "codex",
            "workflow": "question_gen",
            "logical_id": "bench-huge",
            "revision": 1,
            "status": "running",
            "cancel_requested": False,
            "exit_code": None,
            "started_monotonic": time.monotonic(),
            "finished_at": None,
            "started_at": "2026-12-09T00:00:00Z",
            "output_tail": [],
            "summary": "running",
        }
        cli_runner._run_subprocess_worker(
            job_huge,
            [sys.executable, "-c", "import sys; sys.stdout.write('A' * (256 * 1024)); sys.stdout.flush()"],
            cli_runner._build_cli_env("http://127.0.0.1:8000", "tok-123456", self.project_id),
            5.0,
            "tok-123456",
        )
        self.assertEqual(cli_runner._RUNS[job_huge]["status"], "succeeded")
        total_stored = sum(len(line) for line in cli_runner._RUNS[job_huge]["output_tail"])
        self.assertLessEqual(total_stored, cli_runner.MAX_OUTPUT_BYTES + cli_runner.MAX_LINE_BYTES)
        self.assertTrue(all(len(line) <= cli_runner.MAX_LINE_BYTES for line in cli_runner._RUNS[job_huge]["output_tail"]))

        # Process trapping SIGTERM must escalate to SIGKILL upon cancel
        with (
            patch("lab_api.cli_runner.authorize", return_value=Decision(role="owner", condition=None)),
            patch("lab_api.cli_runner.shutil.which", return_value=sys.executable),
            patch(
                "lab_api.cli_runner._build_run_command",
                return_value=[sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(10)"],
            ),
        ):
            r_start = self.client.post(
                "/api/v1/cli-runner/runs",
                headers=self.headers,
                json={"cli": "codex", "workflow": "question_gen", "logical_id": "bench-sigkill", "question_count": 2},
            )
            self.assertEqual(r_start.status_code, 202, r_start.text)
            cancel_id = r_start.json()["job_id"]
            time.sleep(0.15)
            r_cancel = self.client.post(f"/api/v1/cli-runner/runs/{cancel_id}/cancel", headers=self.headers)
            self.assertEqual(r_cancel.status_code, 200)
            self.assertIn(r_cancel.json()["status"], {"cancelling", "cancelled"})
            for _ in range(60):
                poll = self.client.get(f"/api/v1/cli-runner/runs/{cancel_id}", headers=self.headers)
                if poll.json()["status"] == "cancelled":
                    break
                time.sleep(0.05)
            self.assertEqual(poll.json()["status"], "cancelled")

        # Surviving descendant ignoring SIGTERM when group leader exits must be SIGKILLed on cancel
        marker_pid_file = Path("/tmp") / f"lab-cli-descendant-{uuid.uuid4().hex}.pid"
        try:
            leader_code = (
                "import signal, subprocess, sys, time; "
                "p = subprocess.Popen([sys.executable, '-c', 'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)']); "
                f"open({str(marker_pid_file)!r}, 'w').write(str(p.pid)); "
                "time.sleep(30)"
            )
            with (
                patch("lab_api.cli_runner.authorize", return_value=Decision(role="owner", condition=None)),
                patch("lab_api.cli_runner.shutil.which", return_value=sys.executable),
                patch("lab_api.cli_runner._build_run_command", return_value=[sys.executable, "-c", leader_code]),
            ):
                r_pg = self.client.post(
                    "/api/v1/cli-runner/runs",
                    headers=self.headers,
                    json={"cli": "codex", "workflow": "question_gen", "logical_id": "bench-pg", "question_count": 2},
                )
                self.assertEqual(r_pg.status_code, 202, r_pg.text)
                pg_id = r_pg.json()["job_id"]
                for _ in range(40):
                    if marker_pid_file.exists() and marker_pid_file.read_text().strip():
                        break
                    time.sleep(0.02)
                child_pid = int(marker_pid_file.read_text().strip())
                r_pg_cancel = self.client.post(f"/api/v1/cli-runner/runs/{pg_id}/cancel", headers=self.headers)
                self.assertEqual(r_pg_cancel.status_code, 200)
                for _ in range(60):
                    poll_pg = self.client.get(f"/api/v1/cli-runner/runs/{pg_id}", headers=self.headers)
                    if poll_pg.json()["status"] == "cancelled":
                        break
                    time.sleep(0.05)
                # Confirm descendant pid no longer exists
                with self.assertRaises(ProcessLookupError):
                    os.kill(child_pid, 0)
        finally:
            if marker_pid_file.exists():
                try:
                    pid_left = int(marker_pid_file.read_text().strip())
                    os.kill(pid_left, 9)
                except Exception:
                    pass
                marker_pid_file.unlink(missing_ok=True)

        # Boundary-crossing secret without newlines must stay redacted across fragment splits
        job_split_sec = str(uuid.uuid4())
        secret_val = "SECRET_BOUNDARY_TOKEN_987654"
        cli_runner._RUNS[job_split_sec] = {
            "job_id": job_split_sec,
            "project_id": str(self.project_id),
            "cli": "codex",
            "workflow": "question_gen",
            "logical_id": "bench-split-sec",
            "revision": 1,
            "status": "running",
            "cancel_requested": False,
            "exit_code": None,
            "started_monotonic": time.monotonic(),
            "finished_at": None,
            "started_at": "2026-12-09T00:00:00Z",
            "output_tail": [],
            "summary": "running",
        }
        payload_expr = f"import sys; sys.stdout.write('x' * 990 + {secret_val!r} + 'y' * 2500); sys.stdout.flush()"
        cli_runner._run_subprocess_worker(
            job_split_sec,
            [sys.executable, "-c", payload_expr],
            cli_runner._build_cli_env("http://127.0.0.1:8000", secret_val, self.project_id),
            5.0,
            secret_val,
        )
        concatenated = "".join(cli_runner._RUNS[job_split_sec]["output_tail"])
        self.assertNotIn(secret_val, concatenated)
        self.assertIn("[REDACTED]", concatenated)

        # Oversized Bearer credential (>4096 bytes) spanning multiple reads must redact all suffix bytes
        job_long_bearer = str(uuid.uuid4())
        cli_runner._RUNS[job_long_bearer] = {
            "job_id": job_long_bearer,
            "project_id": str(self.project_id),
            "cli": "codex",
            "workflow": "question_gen",
            "logical_id": "bench-long-bearer",
            "revision": 1,
            "status": "running",
            "cancel_requested": False,
            "exit_code": None,
            "started_monotonic": time.monotonic(),
            "finished_at": None,
            "started_at": "2026-12-09T00:00:00Z",
            "output_tail": [],
            "summary": "running",
        }
        long_expr = "import sys; sys.stdout.write('prefix Bearer ' + 'Z' * 5000 + ' after\\n'); sys.stdout.flush()"
        cli_runner._run_subprocess_worker(
            job_long_bearer,
            [sys.executable, "-c", long_expr],
            cli_runner._build_cli_env("http://127.0.0.1:8000", "tok-123456", self.project_id),
            5.0,
            "tok-123456",
        )
        long_joined = "\n".join(cli_runner._RUNS[job_long_bearer]["output_tail"])
        self.assertEqual(long_joined, "prefix Bearer [REDACTED] after")

        # Early stdout closure must still wait up to full deadline without premature 5s timeout
        job_early_eof = str(uuid.uuid4())
        cli_runner._RUNS[job_early_eof] = {
            "job_id": job_early_eof,
            "project_id": str(self.project_id),
            "cli": "codex",
            "workflow": "question_gen",
            "logical_id": "bench-eof",
            "revision": 1,
            "status": "running",
            "cancel_requested": False,
            "exit_code": None,
            "started_monotonic": time.monotonic(),
            "finished_at": None,
            "started_at": "2026-12-09T00:00:00Z",
            "output_tail": [],
            "summary": "running",
        }
        cli_runner._run_subprocess_worker(
            job_early_eof,
            [sys.executable, "-c", "import sys, time; sys.stdout.close(); time.sleep(0.3)"],
            cli_runner._build_cli_env("http://127.0.0.1:8000", "tok-123456", self.project_id),
            6.0,
            "tok-123456",
        )
        self.assertEqual(cli_runner._RUNS[job_early_eof]["status"], "succeeded")

        # Simulated clock advancing past 5s after EOF must succeed within timeout_s=10s
        class _SlowAfterEofProc:
            def __init__(self) -> None:
                self.pid = 999998
                self.stdout = io.BytesIO(b"")
                self.wait_calls = 0

            def poll(self) -> int | None:
                return 0 if self.wait_calls >= 3 else None

            def wait(self, timeout=None) -> int:
                self.wait_calls += 1
                if self.wait_calls < 3:
                    raise cli_runner.subprocess.TimeoutExpired(cmd="fake", timeout=timeout or 0.1)
                return 0

        job_slow_eof = str(uuid.uuid4())
        cli_runner._RUNS[job_slow_eof] = {
            "job_id": job_slow_eof,
            "project_id": str(self.project_id),
            "cli": "codex",
            "workflow": "question_gen",
            "logical_id": "bench-slow-eof",
            "revision": 1,
            "status": "running",
            "cancel_requested": False,
            "exit_code": None,
            "started_monotonic": 0.0,
            "finished_at": None,
            "started_at": "2026-12-09T00:00:00Z",
            "output_tail": [],
            "summary": "running",
        }
        ticks = iter([0.0, 0.1, 6.5, 6.6, 6.7, 6.8])
        with (
            patch("lab_api.cli_runner.subprocess.Popen", return_value=_SlowAfterEofProc()),
            patch("lab_api.cli_runner.time.monotonic", side_effect=lambda: next(ticks, 6.9)),
        ):
            cli_runner._run_subprocess_worker(
                job_slow_eof,
                ["fake"],
                cli_runner._build_cli_env("http://127.0.0.1:8000", "tok-123456", self.project_id),
                10.0,
                "tok-123456",
            )
        self.assertEqual(cli_runner._RUNS[job_slow_eof]["status"], "succeeded")
        cli_runner._RUNS.clear()

    def test_report_endpoint_outputs_json_and_markdown_with_gold_isolation(self) -> None:
        run_id = uuid.uuid4()
        fake_results = {
            "run_id": str(run_id),
            "evaluation": {"id": str(uuid.uuid4()), "grader_revision": "g1+llm-judge-1", "status": "provisional", "created_at": "2026-12-09T00:00:00Z"},
            "scale": "0-100",
            "provisional": True,
            "metrics": [
                {"metric_name": "correctness", "scored": 10, "not_applicable": 0, "pending": 0, "error": 0, "mean": 85.0},
                {"metric_name": "faithfulness", "scored": 10, "not_applicable": 0, "pending": 0, "error": 0, "mean": 92.5},
            ],
            "submissions": {"answered": 10, "abstained_by_model": 0, "no_answer_retrieval_only": 0, "method_failures": {}},
            "source_checks": {"total": 10, "found": 9, "not_found": 1, "page_without_text": 0, "excluded_from_judge": 1},
            "judge": {"judged_questions": 10, "questions_with_a_contradicted_fact": 1, "rejudge_eligible_errors": 0, "model": "haiku", "prompt_revision": "judge-v3.1"},
            "retrieval_gold": {"fact_level_questions": 10, "page_level_questions": 0},
            "excluded_questions": [],
        }
        with (
            patch("lab_api.cli_runner._authorize_results", return_value=(self.project_id, uuid.uuid4())),
            patch("lab_api.cli_runner._get_results", return_value=fake_results),
            patch("lab_api.cli_runner.authorize", return_value=Decision(role="participant", condition=None)),
        ):
            r_json = self.client.get(f"/api/v1/runs/{run_id}/report", headers=self.headers)
            self.assertEqual(r_json.status_code, 200, r_json.text)
            body = r_json.json()
            self.assertFalse(body["contains_gold"])
            self.assertIsNone(body["submission_items"])
            self.assertIsNone(body["reviews_summary"])
            self.assertEqual(len(body["metrics"]), 2)

            r_md = self.client.get(f"/api/v1/runs/{run_id}/report?format=markdown", headers=self.headers)
            self.assertEqual(r_md.status_code, 200)
            self.assertIn("text/markdown", r_md.headers["content-type"])
            self.assertIn("correctness", r_md.text)
            self.assertIn("85.00", r_md.text)


if __name__ == "__main__":
    unittest.main()
