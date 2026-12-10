"""Unit tests for packaged CLI runner, one-click MCP installer, and Run Scoring Report endpoints."""
from __future__ import annotations

import io
import os
import sys
import tempfile
import time
import tomllib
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
from lab_api.documents import ApiError, get_db, get_store
from lab_api.main import create_app
from lab_db.repo import Decision, PermissionDenied


class CliRunnerApiTests(unittest.TestCase):
    def setUp(self) -> None:
        from lab_api import cli_runner

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_dir = Path(self._tmp.name)
        self.state_dir = self.tmp_dir / "cli-state"
        self.codex_home = self.tmp_dir / "codex-home"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.codex_home.mkdir(parents=True, exist_ok=True)

        env = {
            "LAB_ENV": "test",
            "LAB_PROVIDER_MODE": "mock",
            "LAB_DATABASE_URL": "postgresql://lab:secret@127.0.0.1:1/lab",
            "LAB_ARTIFACT_ROOT": str(self.tmp_dir / "artifacts"),
            "LAB_CLI_RUNNER_STATE_DIR": str(self.state_dir),
            "LAB_AUTH_SECRET": "test-auth-secret-1234",
            "CODEX_HOME": str(self.codex_home),
        }
        with patch.dict(os.environ, env, clear=True):
            self.settings = load_settings()
        self._env_patch = patch.dict(
            os.environ,
            {"CODEX_HOME": str(self.codex_home), "LAB_CLI_RUNNER_STATE_DIR": str(self.state_dir)},
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        cli_runner.reset_runs_state(self.state_dir)
        self.addCleanup(cli_runner.reset_runs_state, self.state_dir)

        self.app = create_app(self.settings, checks={})
        self.mock_conn = MagicMock()
        self.mock_store = MagicMock()
        self.mock_store.root = self.state_dir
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
                mock_run.side_effect = [
                    SimpleNamespace(
                        returncode=0,
                        stdout=f"Added document_eval_playground with Bearer {self.token}\n",
                        stderr="",
                    ),
                    SimpleNamespace(
                        returncode=0,
                        stdout="document_eval_playground  stdio  enabled\n",
                        stderr="",
                    ),
                ]
                r_ok = self.client.post("/api/v1/cli-runner/install-mcp", headers=self.headers, json={"cli": "codex"})
        self.assertEqual(r_ok.status_code, 200, r_ok.text)
        data = r_ok.json()
        self.assertTrue(data["installed"])
        self.assertTrue(data["verified"])
        self.assertNotIn(self.token, r_ok.text)
        self.assertIn("[REDACTED]", data["output"])
        # Confirm shell=False list invocation & NO literal ${LAB_API_TOKEN}/${LAB_PROJECT_ID} in codex mcp add args
        called_args = mock_run.call_args_list[0].args[0]
        self.assertEqual(called_args[0:4], ["/usr/local/bin/codex", "mcp", "add", "document_eval_playground"])
        self.assertNotIn(self.token, " ".join(called_args))
        self.assertNotIn("${LAB_API_TOKEN}", " ".join(called_args))
        self.assertNotIn("${LAB_PROJECT_ID}", " ".join(called_args))
        # Confirm CODEX_HOME was propagated to both install and probe subprocess calls
        install_env = mock_run.call_args_list[0].kwargs["env"]
        probe_env = mock_run.call_args_list[1].kwargs["env"]
        self.assertEqual(install_env["CODEX_HOME"], str(self.codex_home))
        self.assertEqual(probe_env["CODEX_HOME"], str(self.codex_home))
        # Confirm config.toml contains env_vars passthrough list
        cfg = tomllib.loads((self.codex_home / "config.toml").read_text(encoding="utf-8"))
        self.assertEqual(
            cfg["mcp_servers"]["document_eval_playground"]["env_vars"],
            ["LAB_API_URL", "LAB_API_TOKEN", "LAB_PROJECT_ID"],
        )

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

    def test_ensure_codex_env_vars_updates_existing_and_preserves_other_sections(self) -> None:
        from lab_api import cli_runner

        cfg_path = self.codex_home / "config.toml"
        cfg_path.write_text(
            '[mcp_servers.other]\ncommand = "/bin/true"\n\n'
            '[mcp_servers.document_eval_playground]\ncommand = "/app/scripts/mcp-server.sh"\nenv_vars = ["OLD_VAR"]\n\n'
            '[mcp_servers."document_eval_playground".env]\nLAB_API_URL = "http://127.0.0.1:8000"\n',
            encoding="utf-8",
        )
        out_path = cli_runner._ensure_codex_env_vars(codex_home=self.codex_home)
        self.assertEqual(out_path, cfg_path)
        parsed = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["mcp_servers"]["other"]["command"], "/bin/true")
        self.assertEqual(
            parsed["mcp_servers"]["document_eval_playground"]["env_vars"],
            ["LAB_API_URL", "LAB_API_TOKEN", "LAB_PROJECT_ID"],
        )
        self.assertEqual(
            parsed["mcp_servers"]["document_eval_playground"]["env"]["LAB_API_URL"],
            "http://127.0.0.1:8000",
        )

    def test_stage_isolation_for_full_pipeline_and_answer_score(self) -> None:
        from lab_api import cli_runner

        req_full = cli_runner.StartCliRunRequest(cli="claude", workflow="full_pipeline", logical_id="b1", revision=1, question_count=4)
        stages_full = cli_runner._build_stage_commands(req_full, "/usr/bin/claude", self.project_id, "http://127.0.0.1:8000")
        self.assertEqual([name for name, _ in stages_full], ["question_gen", "answer", "judge"])
        qgen_cmd, ans_cmd, judge_cmd = [cmd for _, cmd in stages_full]
        self.assertIn("mcp__document-eval-playground__*", qgen_cmd)
        self.assertIn("mcp__document-eval-playground__*", judge_cmd)
        allowed_ans = ans_cmd[ans_cmd.index("--allowedTools") + 1]
        self.assertEqual(allowed_ans, cli_runner._GOLD_FREE_CLAUDE_TOOLS)
        self.assertIn("--disallowedTools", ans_cmd)
        self.assertNotIn("lab_get_judge_tasks", allowed_ans)
        self.assertNotIn("lab_get_generation_tasks", allowed_ans)
        self.assertNotIn("lab_freeze_benchmark", allowed_ans)
        self.assertIn("lab_export_questions", allowed_ans)
        self.assertIn("lab_submit_answers", allowed_ans)

        # Codex answer stage enforces --ephemeral, --ignore-user-config, -C work_dir, enabled_tools & gold_free profile
        gf_dir = self.tmp_dir / "gf-empty"
        gf_dir.mkdir(exist_ok=True)
        gf_mcp_cfg = cli_runner._write_gold_free_mcp_config(gf_dir, "http://127.0.0.1:8000")
        gf_cfg_text = gf_mcp_cfg.read_text(encoding="utf-8")
        self.assertIn('"LAB_MCP_TOOL_PROFILE": "gold_free"', gf_cfg_text)
        self.assertIn("${LAB_API_TOKEN}", gf_cfg_text)
        self.assertNotIn(self.token, gf_cfg_text)

        req_codex = cli_runner.StartCliRunRequest(cli="codex", workflow="full_pipeline", logical_id="b1", revision=1)
        stages_codex = cli_runner._build_stage_commands(
            req_codex, "/usr/bin/codex", self.project_id, "http://127.0.0.1:8000", work_dir=gf_dir, mcp_config_path=gf_mcp_cfg
        )
        self.assertEqual([name for name, _ in stages_codex], ["question_gen", "answer", "judge"])
        codex_ans = stages_codex[1][1]
        self.assertIn("--ephemeral", codex_ans)
        self.assertIn("--ignore-user-config", codex_ans)
        self.assertIn("--ignore-rules", codex_ans)
        self.assertIn("--skip-git-repo-check", codex_ans)
        for disabled_feat in cli_runner._CODEX_GOLD_FREE_DISABLED_FEATURES:
            self.assertIn(f"--disable {disabled_feat}", " ".join(codex_ans))
        self.assertEqual(codex_ans[codex_ans.index("-C") + 1], str(gf_dir))
        codex_joined = " ".join(codex_ans)
        self.assertIn('mcp_servers.document_eval_playground.env.LAB_MCP_TOOL_PROFILE="gold_free"', codex_joined)
        self.assertIn("mcp_servers.document_eval_playground.enabled_tools=", codex_joined)
        self.assertIn('shell_environment_policy.inherit="core"', codex_joined)

        # AGY fails closed (409 gold_isolation_unsupported) for automated answering workflows, while allowing question_gen/judge
        with (
            patch("lab_api.cli_runner.authorize", return_value=Decision(role="owner", condition=None)),
            patch("lab_api.cli_runner.shutil.which", return_value="/usr/bin/agy"),
        ):
            for blocked_wf in ("full_pipeline", "answer_score"):
                r_agy = self.client.post(
                    "/api/v1/cli-runner/runs",
                    headers=self.headers,
                    json={"cli": "agy", "workflow": blocked_wf, "logical_id": "b1"},
                )
                self.assertEqual(r_agy.status_code, 409, r_agy.text)
                self.assertEqual(r_agy.json()["error"]["code"], "gold_isolation_unsupported")

            req_agy_judge = cli_runner.StartCliRunRequest(cli="agy", workflow="answer_score", logical_id="b1", run_id=uuid.uuid4())
            self.assertEqual([n for n, _ in cli_runner._build_stage_commands(req_agy_judge, "/usr/bin/agy", self.project_id, "http://127.0.0.1:8000")], ["judge"])
            req_agy_qgen = cli_runner.StartCliRunRequest(cli="agy", workflow="question_gen", logical_id="b1")
            self.assertEqual([n for n, _ in cli_runner._build_stage_commands(req_agy_qgen, "/usr/bin/agy", self.project_id, "http://127.0.0.1:8000")], ["question_gen"])

        req_ans = cli_runner.StartCliRunRequest(cli="claude", workflow="answer_score", logical_id="b1", revision=1)
        stages_ans = cli_runner._build_stage_commands(req_ans, "/usr/bin/claude", self.project_id, "http://127.0.0.1:8000")
        self.assertEqual([name for name, _ in stages_ans], ["answer", "judge"])

        req_judge = cli_runner.StartCliRunRequest(cli="claude", workflow="answer_score", logical_id="b1", revision=1, run_id=uuid.uuid4())
        stages_judge = cli_runner._build_stage_commands(req_judge, "/usr/bin/claude", self.project_id, "http://127.0.0.1:8000")
        self.assertEqual([name for name, _ in stages_judge], ["judge"])

        # Multi-stage worker stops on first failing stage without invoking subsequent stages
        flag_file = self.tmp_dir / "stage2_ran.flag"
        job_multi = str(uuid.uuid4())
        cli_runner._RUNS[job_multi] = {
            "job_id": job_multi,
            "project_id": str(self.project_id),
            "cli": "claude",
            "workflow": "full_pipeline",
            "logical_id": "b1",
            "revision": 1,
            "status": "running",
            "cancel_requested": False,
            "exit_code": None,
            "started_epoch": time.time(),
            "finished_epoch": None,
            "started_monotonic": time.monotonic(),
            "finished_at": None,
            "started_at": "2026-12-09T00:00:00Z",
            "output_tail": [],
            "summary": "running",
        }
        stages = [
            ("question_gen", [sys.executable, "-c", "print('stage1 fail'); raise SystemExit(2)"]),
            ("answer", [sys.executable, "-c", f"open({str(flag_file)!r}, 'w').write('ran')"]),
        ]
        cli_runner._run_subprocess_worker(
            job_multi,
            stages,
            cli_runner._build_cli_env("http://127.0.0.1:8000", "tok-123456", self.project_id),
            5.0,
            "tok-123456",
            self.state_dir,
        )
        self.assertEqual(cli_runner._RUNS[job_multi]["status"], "failed")
        self.assertEqual(cli_runner._RUNS[job_multi]["exit_code"], 2)
        self.assertFalse(flag_file.exists())

    def test_report_markdown_formats_submission_items_with_status_and_value(self) -> None:
        from lab_api import cli_runner

        md = cli_runner._format_markdown_report(
            {
                "run_id": str(uuid.uuid4()),
                "evaluation": {"id": str(uuid.uuid4()), "grader_revision": "g1+cli:claude", "status": "complete"},
                "provisional": False,
                "metrics": [{"metric_name": "correctness", "scored": 1, "not_applicable": 0, "pending": 0, "error": 0, "mean": 100.0}],
                "submissions": {"answered": 1, "abstained_by_model": 0, "no_answer_retrieval_only": 0},
                "submission_items": [
                    {
                        "question_id": "q-123",
                        "status": "answered",
                        "scores": {
                            "correctness": {"status": "scored", "value": 100.0},
                            "faithfulness": {"status": "scored", "value": 50.0},
                        },
                    }
                ],
            }
        )
        self.assertIn("**`q-123`**（`answered`）：correctness=100.00, faithfulness=50.00", md)
        self.assertNotIn("unknown", md)
        self.assertNotIn("None", md)

    def test_shared_job_state_persists_across_workers_and_reconciles_dead_pid(self) -> None:
        from lab_api import cli_runner

        with (
            patch("lab_api.cli_runner.authorize", return_value=Decision(role="owner", condition=None)),
            patch("lab_api.cli_runner.shutil.which", return_value=sys.executable),
            patch("lab_api.cli_runner._build_run_command", return_value=[sys.executable, "-c", "import time; time.sleep(5)"]),
        ):
            started = cli_runner._do_start_run(
                self.mock_conn,
                self.actor_id,
                self.project_id,
                self.token,
                cli_runner.StartCliRunRequest(cli="codex", workflow="question_gen", logical_id="b-shared", revision=1),
                state_dir=self.state_dir,
            )
            job_id = started["job_id"]
            # Simulate another worker without in-process _RUNS state reading & cancelling via shared file
            with cli_runner._RUNS_LOCK:
                proc = cli_runner._ACTIVE_PROCS.get(job_id)
                cli_runner._RUNS.clear()
                cli_runner._ACTIVE_PROCS.clear()

            listed = cli_runner._do_list_runs(self.mock_conn, self.actor_id, self.project_id, state_dir=self.state_dir)
            self.assertTrue(any(it["job_id"] == job_id for it in listed["items"]))
            fetched = cli_runner._do_get_run(self.mock_conn, self.actor_id, self.project_id, job_id, state_dir=self.state_dir)
            self.assertEqual(fetched["status"], "running")

            cancelled = cli_runner._do_cancel_run(self.mock_conn, self.actor_id, self.project_id, job_id, state_dir=self.state_dir)
            self.assertEqual(cancelled["status"], "cancelling")
            self.assertTrue(cli_runner._is_cancel_requested(job_id, self.state_dir))
            if proc is not None:
                cli_runner._signal_process_group(proc, cli_runner.signal.SIGKILL)
            for _ in range(40):
                cur = cli_runner._do_get_run(self.mock_conn, self.actor_id, self.project_id, job_id, state_dir=self.state_dir)
                if cur["status"] not in cli_runner.ACTIVE_JOB_STATUSES:
                    break
                time.sleep(0.03)

        # Dead owner PID on another worker is reconciled to failed & releases concurrency slots
        stale_jobs = {}
        for i in range(cli_runner.MAX_CONCURRENT_RUNS):
            sid = str(uuid.uuid4())
            stale_jobs[sid] = {
                "job_id": sid,
                "project_id": str(self.project_id),
                "cli": "codex",
                "workflow": "question_gen",
                "logical_id": f"stale-{i}",
                "revision": 1,
                "status": "running",
                "cancel_requested": False,
                "owner_pid": 99999999,
                "owner_worker_id": "dead-worker-0",
                "exit_code": None,
                "started_epoch": time.time() - 30.0,
                "finished_epoch": None,
                "started_at": "2026-12-09T00:00:00Z",
                "output_tail": [],
                "summary": "running",
            }
        cli_runner._with_shared_state(lambda jobs: jobs.update(stale_jobs), write=True, state_dir=self.state_dir)
        with (
            patch("lab_api.cli_runner.authorize", return_value=Decision(role="owner", condition=None)),
            patch("lab_api.cli_runner._is_pid_alive", return_value=False),
        ):
            reconciled_list = cli_runner._do_list_runs(self.mock_conn, self.actor_id, self.project_id, state_dir=self.state_dir)
        stale_statuses = {it["job_id"]: it for it in reconciled_list["items"]}
        for sid in stale_jobs:
            self.assertEqual(stale_statuses[sid]["status"], "failed")
            self.assertEqual(stale_statuses[sid]["summary"], "interrupted by server restart")

    def test_shared_state_fails_closed_on_corrupt_or_unwritable_storage(self) -> None:
        from lab_api import cli_runner

        state_file = cli_runner._resolve_state_file(self.state_dir)
        corrupt_payload = "{not valid json"
        state_file.write_text(corrupt_payload, encoding="utf-8")
        with self.assertRaises(ApiError) as ctx_corrupt:
            cli_runner._with_shared_state(lambda jobs: dict(jobs), write=False, state_dir=self.state_dir)
        self.assertEqual(ctx_corrupt.exception.status_code, 503)
        self.assertEqual(ctx_corrupt.exception.code, "cli_runner_state_corrupt")
        self.assertEqual(state_file.read_text(encoding="utf-8"), corrupt_payload)

        for invalid_payload in ("[1, 2, 3]", '{"job": null}', '{"job": {}}'):
            state_file.write_text(invalid_payload, encoding="utf-8")
            with self.assertRaises(ApiError) as ctx_schema:
                cli_runner._with_shared_state(lambda jobs: dict(jobs), write=False, state_dir=self.state_dir)
            self.assertEqual(ctx_schema.exception.status_code, 503)
            self.assertEqual(ctx_schema.exception.code, "cli_runner_state_corrupt")
            self.assertEqual(state_file.read_text(encoding="utf-8"), invalid_payload)

        with patch("lab_api.cli_runner.open", side_effect=OSError("disk full")):
            with self.assertRaises(ApiError) as ctx_io:
                cli_runner._with_shared_state(lambda jobs: dict(jobs), write=True, state_dir=self.state_dir)
        self.assertEqual(ctx_io.exception.status_code, 503)
        self.assertEqual(ctx_io.exception.code, "cli_runner_state_unavailable")
        state_file.unlink(missing_ok=True)

    def test_reconcile_stale_jobs_terminates_orphaned_child_pgid(self) -> None:
        from lab_api import cli_runner

        cli_runner.reset_runs_state(self.state_dir)
        sid = str(uuid.uuid4())
        orphan_pgid = 424242
        orphan_job = {
            "job_id": sid,
            "project_id": str(self.project_id),
            "cli": "codex",
            "workflow": "question_gen",
            "logical_id": "orphan-1",
            "revision": 1,
            "status": "running",
            "cancel_requested": False,
            "owner_pid": 99999998,
            "owner_worker_id": "dead-worker-1",
            "child_pgid": orphan_pgid,
            "exit_code": None,
            "started_epoch": time.time() - 10.0,
            "finished_epoch": None,
            "started_at": "2026-12-09T00:00:00Z",
            "output_tail": [],
            "summary": "running",
        }
        cli_runner._with_shared_state(lambda jobs: jobs.update({sid: dict(orphan_job)}), write=True, state_dir=self.state_dir)

        # If orphaned process group refuses to die, slot remains active
        with (
            patch("lab_api.cli_runner.authorize", return_value=Decision(role="owner", condition=None)),
            patch("lab_api.cli_runner._is_pid_alive", return_value=False),
            patch("lab_api.cli_runner._terminate_pgid", return_value=False) as mock_term_fail,
        ):
            still_running = cli_runner._do_list_runs(self.mock_conn, self.actor_id, self.project_id, state_dir=self.state_dir)
        mock_term_fail.assert_called_once_with(orphan_pgid)
        self.assertEqual(still_running["items"][0]["status"], "running")

        # Once terminated, child_pgid is cleared and job transitions to failed
        with (
            patch("lab_api.cli_runner.authorize", return_value=Decision(role="owner", condition=None)),
            patch("lab_api.cli_runner._is_pid_alive", return_value=False),
            patch("lab_api.cli_runner._terminate_pgid", return_value=True) as mock_term_ok,
        ):
            reconciled = cli_runner._do_list_runs(self.mock_conn, self.actor_id, self.project_id, state_dir=self.state_dir)
        mock_term_ok.assert_called_once_with(orphan_pgid)
        self.assertEqual(reconciled["items"][0]["status"], "failed")
        self.assertEqual(reconciled["items"][0]["summary"], "interrupted by server restart")
        raw_saved = cli_runner._with_shared_state(lambda jobs: dict(jobs), write=False, state_dir=self.state_dir)
        self.assertIsNone(raw_saved[sid]["child_pgid"])

    def test_pgid_persistence_failure_terminates_child_and_fails_job(self) -> None:
        from lab_api import cli_runner

        cli_runner.reset_runs_state(self.state_dir)
        job_id = str(uuid.uuid4())
        cli_runner._RUNS[job_id] = {
            "job_id": job_id,
            "project_id": str(self.project_id),
            "cli": "codex",
            "workflow": "question_gen",
            "logical_id": "pgid-strict",
            "revision": 1,
            "status": "running",
            "cancel_requested": False,
            "child_pgid": None,
            "exit_code": None,
            "started_epoch": time.time(),
            "finished_epoch": None,
            "started_at": "2026-12-09T00:00:00Z",
            "output_tail": [],
            "summary": "running",
        }
        orig_with_shared = cli_runner._with_shared_state

        def _fail_on_child_pgid(mutator, *, write=True, state_dir=None):
            probe = {}
            mutator(probe)
            # Detect PGID update specifically by intercepting writes when _RUNS has child_pgid set
            if write and cli_runner._RUNS.get(job_id, {}).get("child_pgid") is not None and cli_runner._RUNS.get(job_id, {}).get("status") == "running":
                raise ApiError(503, "cli_runner_state_unavailable", "storage write failed")
            return orig_with_shared(mutator, write=write, state_dir=state_dir)

        with (
            patch("lab_api.cli_runner._with_shared_state", side_effect=_fail_on_child_pgid),
            patch("lab_api.cli_runner._terminate_and_reap", wraps=cli_runner._terminate_and_reap) as mock_reap,
        ):
            cli_runner._run_subprocess_worker(
                job_id,
                [sys.executable, "-c", "import time; time.sleep(10)"],
                cli_runner._build_cli_env("http://127.0.0.1:8000", "tok-123456", self.project_id),
                5.0,
                "tok-123456",
                self.state_dir,
            )

        self.assertGreaterEqual(mock_reap.call_count, 1)
        self.assertEqual(cli_runner._RUNS[job_id]["status"], "failed")
        self.assertIn("storage", cli_runner._RUNS[job_id]["summary"])


if __name__ == "__main__":
    unittest.main()
