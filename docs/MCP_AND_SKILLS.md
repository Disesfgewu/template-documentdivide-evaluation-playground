# Skills over MCP Architecture (`document-eval-playground-mcp`)

This repository exposes its PDF QA generation, submission parsing, quote verification, semantic judging, and score review pipelines through a **Skills over MCP** architecture:

- **MCP Server (`services/mcp/lab_mcp`)**: Implements the MCP `2025-03-26` JSON-RPC 2.0 specification over both **stdio** (`scripts/mcp-server.sh` / `python3 -m lab_mcp`) and **HTTP** (`POST /api/v1/mcp` on the LAB API, or standalone `python3 -m lab_mcp --transport http`). All 35 tools carry standard MCP `annotations` (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`), including `lab_get_generation_tasks`, `lab_submit_generated_questions`, `lab_get_validation_tasks`, `lab_submit_validation_verdicts`, `lab_get_judge_tasks`, and `lab_submit_judge_verdicts` for full zero-API-key CLI-native execution.
- **Portable Skills (`skills/*/SKILL.md`)**: Declarative workflow skills exposed via MCP `resources/list`, `resources/read` (`lab://skills`, `lab://skills/{skill_id}`), `prompts/list`, `prompts/get`, and the `lab_list_skills` / `lab_get_skill` tools:
  - [`doc-eval-question-gen`](../skills/doc-eval-question-gen/SKILL.md): PDF upload/parse, benchmark planning, cost estimation, question generation, automated validation, owner exclusion, freeze, and participant-safe export.
  - [`doc-eval-answer-score`](../skills/doc-eval-answer-score/SKILL.md): Questions-only export, `lab-submission-1` answer submission & line-by-line parsing, quote verification, rule scoring, semantic judge (`judge_errors_only` supported), run comparison, and append-only score reviews.
  - [`doc-eval-workspace`](../skills/doc-eval-workspace/SKILL.md): API/worker readiness checks, workspace resume, and job inspection/cancellation.

## Security & Isolation Guarantees

1. **No auth bypass**: `POST /api/v1/mcp` forwards the caller's `Authorization: Bearer` token in-process via `httpx.ASGITransport` so FastAPI RBAC and PostgreSQL gold RLS enforce the exact same boundaries.
2. **No local file disclosure over HTTP**: `lab_upload_document` allows `file_path` only in local `--transport stdio` mode; HTTP callers must pass `pdf_base64`.
3. **Zero gold leakage**: `lab_export_questions` only reads participant-safe columns (`contains_gold: false`).
4. **No secret storage**: Config templates use environment variable placeholders (`LAB_API_URL`, `LAB_API_TOKEN`, `LAB_PROJECT_ID`).

## Client Setup

### 1. Claude Code

The repository includes [`.mcp.json`](../.mcp.json) at the project root for automatic discovery. Export your dev session variables (from `scripts/demo.sh ui` / `web/.env.local`):

```bash
export LAB_API_URL="http://127.0.0.1:8000"
export LAB_API_TOKEN="<your-lab_act-token>"
export LAB_PROJECT_ID="<your-project-uuid>"
claude
```

### 2. Codex CLI

Register the stdio MCP server with Codex (use underscore `document_eval_playground` so resource/tool router names match consistently across clients):

```bash
codex mcp add document_eval_playground \
  --env LAB_API_URL=http://127.0.0.1:8000 \
  --env LAB_API_TOKEN="$LAB_API_TOKEN" \
  --env LAB_PROJECT_ID="$LAB_PROJECT_ID" \
  -- /path/to/repo/scripts/mcp-server.sh
```

> Read-only tools (`lab_list_skills`, `lab_get_skill`, `lab_health_status`, `lab_get_workspace`, etc.) mark `readOnlyHint: true` in MCP `annotations`, allowing Codex CLI (`approval=never`) to execute them without extra approval overrides. Mutating/destructive tools can be granted `approval_mode="approve"` per tool when running non-interactive workflows.

Or connect Codex to the HTTP endpoint (`http://127.0.0.1:8000/api/v1/mcp`) with your Bearer token.

### 3. AGY (Antigravity)

Add to your AGY `mcp_config.json`:

```json
{
  "mcpServers": {
    "document-eval-playground": {
      "command": "/path/to/repo/scripts/mcp-server.sh",
      "env": {
        "LAB_API_URL": "http://127.0.0.1:8000",
        "LAB_API_TOKEN": "${LAB_API_TOKEN}",
        "LAB_PROJECT_ID": "${LAB_PROJECT_ID}"
      }
    }
  }
}
```

### 4. React Web Frontend & Automated CLI Runner

Open the **MCP & Skills** tab in the web UI (`web/src/McpSkillsPanel.tsx`):

1. **Detect Local CLIs & One-Click Install MCP**: Automatically probes `GET /api/v1/cli-runner/status` (`claude`, `codex`, `agy`) and lets users click **一鍵安裝 MCP** (`POST /api/v1/cli-runner/install-mcp`) without manual JSON editing.
2. **Upload PDF/Answers & Auto-Run Local CLI**: Uploads attached files via `POST /api/v1/mcp` and launches non-interactive local CLI execution via `POST /api/v1/cli-runner/runs` (strict CLI allowlist, `shell=False`, env-only Bearer token isolation, and secret redaction in streamed logs).
3. **Evaluation & Scoring Report Center**: Loads `GET /api/v1/runs/{run_id}/report` and exports Markdown (`?format=markdown`) or JSON reports adhering to role-based gold isolation.
4. **Advanced `<details>`**: Preserves direct manual MCP tool launchers, **MCP Tool Explorer**, and copyable setup snippets.
