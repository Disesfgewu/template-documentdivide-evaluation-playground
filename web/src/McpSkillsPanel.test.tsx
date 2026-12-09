import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { App } from "./App";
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

  const fetchFn = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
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

  return { fetchFn, rpcCalls };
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
    expect(screen.getByTestId("mcp-client-snippet").textContent).toContain("codex mcp add document-eval-playground");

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
});
