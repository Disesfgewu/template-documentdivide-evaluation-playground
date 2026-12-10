"""Unit tests for the LAB MCP protocol, Skills registry, and stdio runner."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _sub in (_REPO_ROOT, _REPO_ROOT / "services" / "mcp"):
    if _sub.exists() and str(_sub) not in sys.path:
        sys.path.insert(0, str(_sub))

from lab_mcp.client import LabApiClient, LabApiClientError, redact_secrets, redact_value
from lab_mcp.protocol import GOLD_FREE_TOOL_NAMES, MCP_PROTOCOL_VERSION, McpServer, is_allowed_origin
from lab_mcp.server import run_stdio_stream
from lab_mcp.skills_registry import SkillRegistry, parse_frontmatter
from lab_mcp.tools import _serialize_answers_to_jsonl


class SkillsRegistryTests(unittest.TestCase):
    def test_discovers_repo_skills_with_stdlib_frontmatter_parser(self) -> None:
        reg = SkillRegistry()
        skills = reg.list_skills()
        ids = {s.id for s in skills}
        self.assertEqual(ids, {"doc-eval-question-gen", "doc-eval-answer-score", "doc-eval-workspace"})

        qgen = reg.get_skill("doc-eval-question-gen")
        self.assertIsNotNone(qgen)
        assert qgen is not None
        self.assertEqual(qgen.category, "generation")
        self.assertIn("lab_generate_questions", qgen.mcp_tools)
        self.assertIn("job.status", qgen.raw_markdown)
        self.assertGreater(len(qgen.guardrails), 0)
        self.assertGreater(len(qgen.steps), 0)

    def test_frontmatter_handles_inline_lists_and_quotes(self) -> None:
        md = '---\nid: "sample-skill"\nmcp_tools: ["tool_a", "tool_b"]\n---\n# Body\nHello'
        meta, body = parse_frontmatter(md)
        self.assertEqual(meta["id"], "sample-skill")
        self.assertEqual(meta["mcp_tools"], ["tool_a", "tool_b"])
        self.assertEqual(body, "# Body\nHello")


class ProtocolAndStdioTests(unittest.IsolatedAsyncioTestCase):
    async def test_initialize_tools_resources_prompts_and_stdio_stream(self) -> None:
        server = McpServer(client=LabApiClient(base_url="http://127.0.0.1:8000", token="lab_act_00000000-0000-0000-0000-000000000001_" + "a" * 64))
        lines = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}),
            json.dumps({"jsonrpc": "2.0", "id": 4, "method": "resources/list"}),
            json.dumps({"jsonrpc": "2.0", "id": 5, "method": "resources/read", "params": {"uri": "lab://skills"}}),
            json.dumps({"jsonrpc": "2.0", "id": 6, "method": "resources/read", "params": {"uri": "lab://skills/doc-eval-answer-score"}}),
            json.dumps({"jsonrpc": "2.0", "id": 7, "method": "prompts/list"}),
            json.dumps({"jsonrpc": "2.0", "id": 8, "method": "prompts/get", "params": {"name": "question-generation-workflow"}}),
            json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "lab_list_skills", "arguments": {"category": "scoring"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "lab_get_skill", "arguments": {"skill_id": "doc-eval-question-gen"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "lab_get_skill", "arguments": {"skill_id": "does-not-exist"}}}),
            "not-valid-json",
        ]) + "\n"
        out = io.StringIO()
        rc = await run_stdio_stream(server, stdin=io.StringIO(lines), stdout=out)
        self.assertEqual(rc, 0)

        responses = [json.loads(line) for line in out.getvalue().strip().splitlines()]
        # notifications/initialized produces no response; 11 requests + 1 parse error = 12 responses
        self.assertEqual(len(responses), 12)
        by_id = {r["id"]: r for r in responses if r["id"] is not None}

        self.assertEqual(by_id[1]["result"]["protocolVersion"], MCP_PROTOCOL_VERSION)
        tools_by_name = {t["name"]: t for t in by_id[3]["result"]["tools"]}
        self.assertIn("lab_generate_questions", tools_by_name)
        self.assertIn("lab_get_generation_tasks", tools_by_name)
        self.assertIn("lab_submit_generated_questions", tools_by_name)
        self.assertIn("lab_get_validation_tasks", tools_by_name)
        self.assertIn("lab_submit_validation_verdicts", tools_by_name)
        self.assertIn("lab_submit_answers", tools_by_name)
        self.assertIn("lab_get_judge_tasks", tools_by_name)
        self.assertIn("lab_submit_judge_verdicts", tools_by_name)
        self.assertIn("lab_start_judge_run", tools_by_name)
        self.assertIn("lab_get_skill", tools_by_name)
        self.assertGreaterEqual(len(tools_by_name), 35)
        self.assertTrue(tools_by_name["lab_list_skills"]["annotations"]["readOnlyHint"])
        self.assertTrue(tools_by_name["lab_get_skill"]["annotations"]["readOnlyHint"])
        self.assertTrue(tools_by_name["lab_get_generation_tasks"]["annotations"]["readOnlyHint"])
        self.assertFalse(tools_by_name["lab_submit_generated_questions"]["annotations"]["readOnlyHint"])
        self.assertTrue(tools_by_name["lab_get_validation_tasks"]["annotations"]["readOnlyHint"])
        self.assertFalse(tools_by_name["lab_submit_validation_verdicts"]["annotations"]["readOnlyHint"])
        self.assertTrue(tools_by_name["lab_get_judge_tasks"]["annotations"]["readOnlyHint"])
        self.assertFalse(tools_by_name["lab_submit_judge_verdicts"]["annotations"]["readOnlyHint"])
        self.assertTrue(tools_by_name["lab_health_status"]["annotations"]["readOnlyHint"])
        self.assertTrue(tools_by_name["lab_estimate_run"]["annotations"]["readOnlyHint"])
        self.assertFalse(tools_by_name["lab_generate_questions"]["annotations"]["readOnlyHint"])
        self.assertFalse(tools_by_name["lab_submit_answers"]["annotations"]["readOnlyHint"])
        self.assertTrue(tools_by_name["lab_freeze_benchmark"]["annotations"]["destructiveHint"])

        uris = {r["uri"] for r in by_id[4]["result"]["resources"]}
        self.assertIn("lab://skills", uris)
        self.assertIn("lab://skills/doc-eval-question-gen", uris)

        skills_json = json.loads(by_id[5]["result"]["contents"][0]["text"])
        self.assertEqual(len(skills_json["skills"]), 3)
        self.assertIn("lab_submit_answers", by_id[6]["result"]["contents"][0]["text"])
        self.assertEqual(len(by_id[7]["result"]["prompts"]), 3)
        self.assertIn("Document QA Question Generation", by_id[8]["result"]["messages"][0]["content"]["text"])
        self.assertEqual(by_id[9]["result"]["structuredContent"]["count"], 1)
        self.assertEqual(by_id[10]["result"]["structuredContent"]["id"], "doc-eval-question-gen")
        self.assertIn("lab_generate_questions", by_id[10]["result"]["structuredContent"]["raw_markdown"])
        self.assertTrue(by_id[11]["result"]["isError"])
        self.assertEqual(by_id[11]["result"]["structuredContent"]["error"]["code"], "skill_not_found")

        parse_err = next(r for r in responses if r["id"] is None)
        self.assertEqual(parse_err["error"]["code"], -32700)

    async def test_local_file_upload_blocked_when_allow_local_files_false(self) -> None:
        with tempfile.NamedTemporaryFile(suffix=".pdf") as tmp:
            tmp.write(b"%PDF-1.4\n")
            tmp.flush()
            client = LabApiClient(
                base_url="http://127.0.0.1:8000",
                token="lab_act_00000000-0000-0000-0000-000000000001_" + "a" * 64,
                default_project_id="00000000-0000-0000-0000-000000000099",
                allow_local_files=False,
            )
            server = McpServer(client=client)
            res = await server.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "lab_upload_document", "arguments": {"file_path": tmp.name}},
                }
            )
            assert res is not None
            self.assertTrue(res["result"]["isError"])
            self.assertEqual(res["result"]["structuredContent"]["error"]["code"], "local_file_access_disabled")

    def test_structured_answers_serialize_to_jsonl_and_secret_redaction(self) -> None:
        jsonl = _serialize_answers_to_jsonl(
            [{"question_id": "q-1", "status": "answered", "answer": "42", "sources": [{"page": 1, "text": "Answer is 42."}]}],
            method_name="codex-rag",
            method_version="1.0",
            notes="test",
        )
        lines = jsonl.strip().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[0]), {"method_name": "codex-rag", "method_version": "1.0", "notes": "test"})
        self.assertEqual(json.loads(lines[1])["question_id"], "q-1")

        secret = "lab_act_11111111-1111-1111-1111-111111111111_" + "f" * 64
        self.assertNotIn(secret, redact_secrets(f"Bearer {secret} failed", secret))

    async def test_path_injection_in_logical_id_rejected(self) -> None:
        client = LabApiClient(
            base_url="http://127.0.0.1:8000",
            token="lab_act_00000000-0000-0000-0000-000000000001_" + "a" * 64,
            default_project_id="00000000-0000-0000-0000-000000000099",
        )
        server = McpServer(client=client)
        res = await server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "lab_freeze_benchmark", "arguments": {"logical_id": "../etc/passwd"}},
            }
        )
        assert res is not None
        self.assertTrue(res["result"]["isError"])
        self.assertEqual(res["result"]["structuredContent"]["error"]["code"], "bad_request")

    async def test_jsonrpc_batches_origin_policy_env_token_isolation_and_nested_redaction(self) -> None:
        server = McpServer(client=LabApiClient(base_url="http://127.0.0.1:8000"))

        empty_res = await server.handle_request([])
        self.assertEqual(empty_res["error"]["code"], -32600)

        notif_only = await server.handle_request([{"jsonrpc": "2.0", "method": "notifications/initialized"}])
        self.assertIsNone(notif_only)

        ping_notif_only = await server.handle_request([{"jsonrpc": "2.0", "method": "ping"}])
        self.assertIsNone(ping_notif_only)

        invalid_batch = await server.handle_request([{}])
        self.assertIsInstance(invalid_batch, list)
        assert isinstance(invalid_batch, list)
        self.assertEqual(invalid_batch[0]["error"]["code"], -32600)

        mixed_res = await server.handle_request([
            {"jsonrpc": "2.0", "id": 10, "method": "ping"},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "method": "unknown/notify"},
            {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "lab_list_skills", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 12, "method": "unknown/method"},
        ])
        self.assertIsInstance(mixed_res, list)
        assert isinstance(mixed_res, list)
        self.assertEqual([r["id"] for r in mixed_res], [10, 11, 12])
        self.assertEqual(mixed_res[1]["result"]["structuredContent"]["count"], 3)
        self.assertEqual(mixed_res[2]["error"]["code"], -32601)

        unknown_single = await server.handle_request({"jsonrpc": "2.0", "id": 13, "method": "does/not/exist"})
        assert unknown_single is not None
        self.assertEqual(unknown_single["error"]["code"], -32601)
        unknown_notif = await server.handle_request({"jsonrpc": "2.0", "method": "does/not/exist"})
        self.assertIsNone(unknown_notif)

        bad_prompt_name = await server.handle_request(
            {"jsonrpc": "2.0", "id": 14, "method": "prompts/get", "params": {"name": ["not-a-str"]}}
        )
        assert bad_prompt_name is not None
        self.assertEqual(bad_prompt_name["error"]["code"], -32602)

        bad_prompt_args = await server.handle_request(
            {"jsonrpc": "2.0", "id": 15, "method": "prompts/get", "params": {"name": "question-generation-workflow", "arguments": []}}
        )
        assert bad_prompt_args is not None
        self.assertEqual(bad_prompt_args["error"]["code"], -32602)

        bad_tool_args = await server.handle_request(
            {"jsonrpc": "2.0", "id": 16, "method": "tools/call", "params": {"name": "lab_list_skills", "arguments": []}}
        )
        assert bad_tool_args is not None
        self.assertEqual(bad_tool_args["error"]["code"], -32602)

        self.assertTrue(is_allowed_origin(None))
        self.assertTrue(is_allowed_origin("http://localhost:5173"))
        self.assertTrue(is_allowed_origin("https://app.example.com:8443", extra_origins_env="https://app.example.com:8443"))
        self.assertFalse(is_allowed_origin("http://app.example.com", extra_origins_env="https://app.example.com:8443"))
        self.assertFalse(is_allowed_origin("https://evil.example"))
        self.assertFalse(is_allowed_origin("null"))

        with patch.dict(os.environ, {"LAB_API_TOKEN": "lab_act_server_secret", "LAB_PROJECT_ID": "00000000-0000-0000-0000-000000000001"}):
            http_client = LabApiClient(allow_env_token=False)
            self.assertIsNone(http_client.default_token)
            self.assertIsNone(http_client.default_project_id)

        secret = "lab_act_11111111-1111-1111-1111-111111111111_" + "e" * 64
        redacted = redact_value({"nested": [{"hint": f"Bearer {secret}"}], "code": secret}, secret)
        self.assertNotIn(secret, json.dumps(redacted))

    async def test_gold_free_tool_profile_filters_tools_list_and_blocks_gold_calls(self) -> None:
        with patch.dict(os.environ, {"LAB_MCP_TOOL_PROFILE": "gold_free"}):
            gf_server = McpServer(client=LabApiClient(base_url="http://127.0.0.1:8000", token="tok"))
        listed = await gf_server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert listed is not None
        names = {t["name"] for t in listed["result"]["tools"]}
        self.assertEqual(names, set(GOLD_FREE_TOOL_NAMES))
        self.assertNotIn("lab_get_judge_tasks", names)
        self.assertNotIn("lab_get_generation_tasks", names)
        self.assertNotIn("lab_freeze_benchmark", names)

        for blocked in ("lab_get_judge_tasks", "lab_get_generation_tasks", "lab_freeze_benchmark"):
            resp = await gf_server.handle_request(
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": blocked, "arguments": {}}}
            )
            assert resp is not None
            self.assertEqual(resp["error"]["code"], -32602)
            self.assertIn("Unknown tool", resp["error"]["message"])
