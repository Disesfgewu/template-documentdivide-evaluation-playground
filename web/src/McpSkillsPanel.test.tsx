import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { App } from "./App";
import { fetchCliRunnerStatus } from "./mcpApi";
import { McpSkillsPanel } from "./McpSkillsPanel";

afterEach(cleanup);

const P = "11111111-1111-1111-1111-111111111111";
const RUN1 = "55555555-5555-5555-5555-555555555551";

const SKILLS = [
  {
    id: "doc-eval-question-gen",
    name: "Document QA Question Generation (Skills over MCP)",
    description: "Generate and validate questions from PDFs.",
    category: "generation",
    mcp_tools: ["lab_upload_document", "lab_generate_questions", "lab_freeze_benchmark"],
    guardrails: ["Never fabricate questions."],
    steps: ["Upload PDF", "Generate"],
    resource_uri: "lab://skills/doc-eval-question-gen",
  },
  {
    id: "doc-eval-answer-score",
    name: "Document QA Answer Submission & Scoring (Skills over MCP)",
    description: "Submit answers and judge runs.",
    category: "scoring",
    mcp_tools: ["lab_submit_answers", "lab_get_run_results", "lab_start_judge_run"],
    guardrails: ["Verify quotes."],
    steps: ["Export questions", "Submit answers"],
    resource_uri: "lab://skills/doc-eval-answer-score",
  },
];

function mockMcpBackend(opts: { rejectFirstSubmit?: boolean } = {}) {
  const rpcCalls: { method: string; params?: Record<string, unknown>; auth: string | null; accept: string | null }[] = [];
  let submitCount = 0;

  const cliCalls: { url: string; body?: Record<string, unknown> }[] = [];
  const JOB_ID = "99999999-9999-9999-9999-999999999991";

  const fetchFn = vi.fn(async (urlInfo: RequestInfo | URL, init?: RequestInit) => {
    const url = String(urlInfo);
    if (url.includes("/api/v1/cli-runner/status")) {
      return new Response(
        JSON.stringify({
          enabled: true,
          mcp_server_name: "document_eval_playground",
          mcp_endpoint: "/api/v1/mcp",
          clis: [
            { cli: "claude", installed: true, binary: "claude", version: "2.1.337 (Claude Code)", mcp_installed: true, install_command: "" },
            { cli: "codex", installed: true, binary: "codex", version: "codex-cli 0.173.0", mcp_installed: false, install_command: "" },
            { cli: "agy", installed: true, binary: "agy", version: "1.0.0", mcp_installed: false, install_command: "" },
          ],
          skills: [],
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/api/v1/cli-runner/install-mcp")) {
      const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
      cliCalls.push({ url, body });
      return new Response(
        JSON.stringify({
          cli: body.cli,
          installed: true,
          mcp_server_name: "document_eval_playground",
          command_preview: `${body.cli} mcp add document_eval_playground`,
          output: "Registered document_eval_playground",
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/api/v1/cli-runner/runs")) {
      const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : undefined;
      cliCalls.push({ url, body });
      return new Response(
        JSON.stringify({
          job_id: JOB_ID,
          project_id: P,
          cli: body?.cli ?? "codex",
          workflow: body?.workflow ?? "full_pipeline",
          logical_id: "mcp-bench-1",
          revision: 1,
          status: "succeeded",
          exit_code: 0,
          elapsed_seconds: 1.2,
          started_at: "2026-12-09T00:00:00Z",
          output_tail: ["[codex] completed question generation and scoring report"],
          summary: "completed",
        }),
        { status: 202, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url.includes("/report?format=markdown")) {
      return new Response("# 評測與評分報告\n\n| correctness | 87.50 |\n", {
        status: 200,
        headers: { "Content-Type": "text/markdown" },
      });
    }
    if (url.includes("/report")) {
      return new Response(
        JSON.stringify({
          run_id: RUN1,
          project_id: P,
          evaluation: { id: "eval-1", grader_revision: "g1+llm-judge-1", status: "provisional", created_at: "2026-12-09T00:00:00Z" },
          scale: "0-100",
          provisional: true,
          metrics: [
            { metric_name: "correctness", scored: 10, not_applicable: 0, pending: 0, error: 0, mean: 87.5 },
            { metric_name: "faithfulness", scored: 10, not_applicable: 0, pending: 0, error: 0, mean: 95.0 },
          ],
          submissions: { answered: 10, abstained_by_model: 0, no_answer_retrieval_only: 0, method_failures: {} },
          source_checks: { total: 10, found: 10, not_found: 0, page_without_text: 0, excluded_from_judge: 0 },
          judge: { judged_questions: 10, questions_with_a_contradicted_fact: 0, rejudge_eligible_errors: 0, model: "haiku", prompt_revision: "judge-v3.1" },
          submission_items: [
            {
              question_id: "q-1",
              status: "answered",
              scores: { correctness: { status: "scored", value: 87.5, reason_codes: [] } },
            },
          ],
          contains_gold: true,
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }

    const req = JSON.parse(String(init?.body ?? "{}")) as {
      id?: number;
      method: string;
      params?: Record<string, unknown>;
    };
    const hdrs = new Headers(init?.headers);
    const auth = hdrs.get("Authorization");
    const accept = hdrs.get("Accept");
    rpcCalls.push({ method: req.method, params: req.params, auth, accept });

    const ok = (result: unknown) =>
      new Response(JSON.stringify({ jsonrpc: "2.0", id: req.id, result }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });

    if (req.method === "notifications/initialized") {
      return new Response(null, { status: 202 });
    }

    if (req.method === "initialize") {
      return ok({
        protocolVersion: "2025-03-26",
        capabilities: { tools: {}, resources: {}, prompts: {} },
        serverInfo: { name: "document-eval-playground-mcp", version: "0.1.0" },
      });
    }
    if (req.method === "tools/list") {
      return ok({
        tools: [
          { name: "lab_get_workspace", description: "Workspace", inputSchema: {} },
          { name: "lab_health_status", description: "Health", inputSchema: {} },
          { name: "lab_generate_questions", description: "Generate", inputSchema: {} },
          { name: "lab_submit_answers", description: "Submit", inputSchema: {} },
          { name: "lab_get_run_results", description: "Results", inputSchema: {} },
        ],
      });
    }
    if (req.method === "resources/read" && req.params?.uri === "lab://skills") {
      return ok({
        contents: [{ uri: "lab://skills", mimeType: "application/json", text: JSON.stringify({ skills: SKILLS }) }],
      });
    }
    if (req.method === "tools/call") {
      const name = String(req.params?.name ?? "");
      const args = (req.params?.arguments ?? {}) as Record<string, unknown>;
      if (name === "lab_generate_questions") {
        return ok({
          isError: false,
          structuredContent: { job_id: "job-gen-1", status: "queued", phase: "generate", model: args.model },
        });
      }
      if (name === "lab_submit_answers") {
        submitCount += 1;
        if (opts.rejectFirstSubmit && submitCount === 1 && !args.accept_partial) {
          return ok({
            isError: true,
            structuredContent: {
              error: {
                status_code: 422,
                code: "submission_rejected",
                message: "the upload was not imported",
                details: { report: { problem_count: 1, problems: [{ line: 1, code: "unknown_question" }] } },
              },
            },
          });
        }
        return ok({
          isError: false,
          structuredContent: { run_id: RUN1, status: "completed", report: { answered: 1, abstained: 0, not_submitted: 0 } },
        });
      }
      if (name === "lab_get_run_results") {
        return ok({
          isError: false,
          structuredContent: {
            run_id: RUN1,
            metrics: [
              { metric_name: "recall_at_k", scored: 1, not_applicable: 0, pending: 0, error: 0, mean: 100 },
              { metric_name: "correctness", scored: 0, not_applicable: 0, pending: 0, error: 2, mean: null },
            ],
            source_checks: { total: 1, found: 1, not_found: 0, page_without_text: 0, excluded_from_judge: 0 },
            judge: {
              judged_questions: 1,
              rejudge_eligible_errors: 1,
              model: "claude-haiku-4-5-20251001",
              prompt_revision: "judge-v3.1",
              limitation: "provisional",
            },
          },
        });
      }
      if (name === "lab_start_judge_run") {
        return ok({ isError: false, structuredContent: { run_id: RUN1, job_id: "job-judge-1", status: "queued" } });
      }
      if (name === "lab_get_workspace") {
        if (opts.rejectFirstSubmit === false) {
          return ok({ isError: false, structuredContent: { documents: [], benchmarks: [] } });
        }
        return ok({ isError: false, structuredContent: { documents: [], benchmarks: [] } });
      }
      if (name === "lab_health_status") {
        return ok({
          isError: true,
          structuredContent: {
            error: { status_code: 403, code: "denied", message: "bad tok lab_act_secret_tok", details: { nested: ["lab_act_secret_tok"] } },
          },
        });
      }
    }
    return ok({ isError: false, structuredContent: {} });
  }) as unknown as typeof fetch;

  return { fetchFn, rpcCalls, cliCalls };
}

describe("McpSkillsPanel", () => {
  it("connects via MCP initialize, sends notifications/initialized and Accept header, loads skills, and switches Claude Code / Codex / AGY config snippets", async () => {
    const { fetchFn, rpcCalls } = mockMcpBackend();
    render(<McpSkillsPanel fetchFn={fetchFn} devToken="lab_act_secret_tok" devProjectId={P} />);

    await waitFor(() => expect(screen.getByTestId("mcp-status-ok").textContent).toContain("MCP 2025-03-26"));
    expect(rpcCalls[0].method).toBe("initialize");
    expect(rpcCalls[0].accept).toBe("application/json, text/event-stream");
    expect(rpcCalls[1].method).toBe("notifications/initialized");
    expect(screen.getByTestId("mcp-status-ok").textContent).toContain("5 個 Tools");
    expect(screen.getByTestId("mcp-status-ok").textContent).toContain("2 個 Skills");
    expect(screen.getByTestId("skill-card-doc-eval-question-gen")).toBeTruthy();
    expect(screen.getByTestId("skill-card-doc-eval-answer-score")).toBeTruthy();

    // Config snippets never embed the live token
    expect(screen.getByTestId("mcp-client-snippet").textContent).toContain("./scripts/mcp-server.sh");
    expect(screen.getByTestId("mcp-client-snippet").textContent).not.toContain("lab_act_secret_tok");

    // Explorer redacts nested secrets in error details
    fireEvent.change(screen.getByLabelText("Tool："), { target: { value: "lab_health_status" } });
    fireEvent.click(screen.getByRole("button", { name: "執行 MCP Tool" }));
    await waitFor(() => expect(screen.getByTestId("mcp-explorer-output")).toBeTruthy());
    expect(screen.getByTestId("mcp-explorer-output").textContent).not.toContain("lab_act_secret_tok");
    expect(screen.getByTestId("mcp-explorer-output").textContent).toContain("[REDACTED]");

    fireEvent.click(screen.getByRole("button", { name: "Codex CLI" }));
    expect(screen.getByTestId("mcp-client-snippet").textContent).toContain("codex mcp add document_eval_playground");

    fireEvent.click(screen.getByRole("button", { name: "AGY (Antigravity)" }));
    expect(screen.getByTestId("mcp-client-snippet").textContent).toContain("mcpServers");
  });

  it("triggers question generation and answer submission + scoring + error rejudge over MCP", async () => {
    const { fetchFn, rpcCalls } = mockMcpBackend({ rejectFirstSubmit: true });
    render(<McpSkillsPanel fetchFn={fetchFn} devToken="tok" devProjectId={P} />);
    await waitFor(() => expect(screen.getByTestId("mcp-status-ok")).toBeTruthy());

    // Trigger question generation
    fireEvent.click(screen.getByRole("button", { name: "觸發產生題目 (MCP)" }));
    await waitFor(() => expect(screen.getByTestId("mcp-gen-output").textContent).toContain("job-gen-1"));

    // Submit answers -> 422 problem list -> retry partial -> results + rejudge button
    fireEvent.change(screen.getByLabelText(/答案檔內容/), {
      target: { value: '{"question_id":"q-1","status":"answered","answer":"yes","sources":[{"page":1,"text":"yes"}]}' },
    });
    fireEvent.click(screen.getByRole("button", { name: "提交答案並解析評分 (MCP)" }));
    await waitFor(() => expect(screen.getByTestId("mcp-submission-problems").textContent).toContain("unknown_question"));

    fireEvent.click(screen.getByRole("button", { name: "只匯入沒有問題的行" }));
    await waitFor(() => expect(screen.getByTestId("mcp-run-results").textContent).toContain("recall_at_k"));
    expect(screen.getByTestId("mcp-source-checks").textContent).toContain("找到 1 段");

    const rejudgeBtn = screen.getByTestId("mcp-rejudge-errors");
    expect(rejudgeBtn.textContent).toContain("1 題");
    fireEvent.click(rejudgeBtn);
    await waitFor(() =>
      expect(
        rpcCalls.some(
          (c) =>
            c.method === "tools/call" &&
            c.params?.name === "lab_start_judge_run" &&
            (c.params?.arguments as Record<string, unknown>)?.judge_errors_only === true,
        ),
      ).toBe(true),
    );
  });

  it("can open the MCP & Skills tab from App", async () => {
    const { fetchFn } = mockMcpBackend();
    render(
      <App
        fetchFn={fetchFn}
        load={async () => ({
          kind: "ready",
          providerMode: "mock",
          generation: { state: "no_worker", providerHost: null, model: null, lastCallAt: null, detail: null },
          checks: { database: { ok: true, detail: "ok" } },
        })}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "MCP & Skills" }));
    await waitFor(() => expect(screen.getByText("Skills over MCP 控制中心")).toBeTruthy());
  });

  it("supports one-click CLI MCP install, automated CLI execution, and Scoring Report viewing", async () => {
    const { fetchFn, cliCalls } = mockMcpBackend();
    render(<McpSkillsPanel fetchFn={fetchFn} devToken="tok" devProjectId={P} />);

    await waitFor(() => expect(screen.getByTestId("cli-card-codex").textContent).toContain("已安裝 CLI"));

    fireEvent.click(screen.getByTestId("btn-install-codex"));
    await waitFor(() => expect(screen.getByTestId("cli-install-feedback").textContent).toContain("document_eval_playground"));
    expect(cliCalls.some((c) => c.url.includes("install-mcp") && c.body?.cli === "codex")).toBe(true);

    fireEvent.change(screen.getByLabelText("執行代理（本地 CLI）"), { target: { value: "codex" } });
    fireEvent.click(screen.getByTestId("btn-start-cli-run"));
    await waitFor(() => expect(screen.getByTestId("cli-run-log").textContent).toContain("completed question generation and scoring report"));

    fireEvent.change(screen.getByLabelText("報告 Run ID (UUID)"), { target: { value: RUN1 } });
    fireEvent.click(screen.getByTestId("btn-load-report"));
    await waitFor(() => expect(screen.getByTestId("report-output").textContent).toContain("87.5%"));
    expect(screen.getByTestId("report-output").textContent).toContain("correctness");
  });

  it("propagates external AbortSignal through restRequest timeout controller", async () => {
    const ext = new AbortController();
    let seenSignal: AbortSignal | undefined;
    const hangingFetch = vi.fn((_url: RequestInfo | URL, init?: RequestInit) => {
      seenSignal = init?.signal ?? undefined;
      return new Promise<Response>((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () => {
          reject(new DOMException("Aborted", "AbortError"));
        });
      });
    });

    const p = fetchCliRunnerStatus({
      fetchFn: hangingFetch,
      signal: ext.signal,
      timeoutMs: 30_000,
    });
    expect(seenSignal).toBeDefined();
    expect(seenSignal).not.toBe(ext.signal);
    expect(seenSignal?.aborted).toBe(false);
    ext.abort();
    const res = await p;
    expect(res.ok).toBe(false);
    if (!res.ok) {
      expect(res.error.code).toBe("network_error");
      expect(res.error.message).toMatch(/Aborted/);
    }
    expect(seenSignal?.aborted).toBe(true);
  });
});
