/**
 * Typed MCP 2025-03-26 JSON-RPC 2.0 client over HTTP (POST /api/v1/mcp).
 *
 * Security invariants:
 * - Token stays in React memory only and is scrubbed from any error text.
 * - All requests enforce finite timeouts and support AbortController cancellation.
 */
import {
  DEFAULT_REQUEST_TIMEOUT_MS,
  isRecord,
  parseErrorBody,
  sanitizeErrorMessage,
  validateUuid,
  type ApiErrorDetail,
  type ApiResult,
} from "./workflowApi";

export type McpToolSpec = {
  name: string;
  description: string;
  inputSchema: Record<string, unknown>;
};

export type McpSkillSummary = {
  id: string;
  name: string;
  description: string;
  category: string;
  mcp_tools: string[];
  guardrails: string[];
  steps: string[];
  resource_uri: string;
};

export type McpResourceSpec = {
  uri: string;
  name: string;
  description?: string;
  mimeType?: string;
};

export type McpInitializeResult = {
  protocolVersion: string;
  capabilities: Record<string, unknown>;
  serverInfo: { name: string; version: string };
  instructions?: string;
};

export type McpRequestOptions = {
  token?: string;
  projectId?: string;
  baseUrl?: string;
  timeoutMs?: number;
  fetchFn?: typeof fetch;
  signal?: AbortSignal;
};

let rpcCounter = 1;

function sanitizeErrorValue(value: unknown, token?: string): unknown {
  if (typeof value === "string") {
    return sanitizeErrorMessage(value, token);
  }
  if (Array.isArray(value)) {
    return value.map((item) => sanitizeErrorValue(item, token));
  }
  if (isRecord(value)) {
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(value)) {
      out[sanitizeErrorMessage(k, token)] = sanitizeErrorValue(v, token);
    }
    return out;
  }
  return value;
}

async function mcpRpc<T>(
  method: string,
  params: Record<string, unknown> | undefined,
  opts: McpRequestOptions = {},
  isNotification = false,
): Promise<ApiResult<T>> {
  const token = (opts.token ?? "").trim();
  const projectId = (opts.projectId ?? "").trim();
  const fetchFn = opts.fetchFn ?? fetch;
  const timeoutMs = opts.timeoutMs ?? DEFAULT_REQUEST_TIMEOUT_MS;
  const controller = new AbortController();
  let timeoutId: ReturnType<typeof setTimeout> | undefined;

  const onExternalAbort = () => {
    controller.abort(opts.signal?.reason ?? new DOMException("Aborted", "AbortError"));
  };
  if (opts.signal) {
    if (opts.signal.aborted) {
      return { ok: false, error: { message: "操作已取消", code: "aborted" } };
    }
    opts.signal.addEventListener("abort", onExternalAbort, { once: true });
  }
  if (timeoutMs > 0 && timeoutMs < Infinity) {
    timeoutId = setTimeout(() => {
      controller.abort(new DOMException("The operation timed out.", "TimeoutError"));
    }, timeoutMs);
  }

  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    Accept: "application/json, text/event-stream",
  };
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }
  if (projectId && validateUuid(projectId)) {
    headers["X-Lab-Project-Id"] = projectId;
  }

  try {
    let res: Response;
    try {
      res = await fetchFn(`${opts.baseUrl ?? ""}/api/v1/mcp`, {
        method: "POST",
        headers,
        body: JSON.stringify({
          jsonrpc: "2.0",
          ...(isNotification ? {} : { id: rpcCounter++ }),
          method,
          ...(params !== undefined ? { params } : {}),
        }),
        signal: controller.signal,
      });
    } catch (err: unknown) {
      if (opts.signal?.aborted) {
        return { ok: false, error: { message: "操作已取消", code: "aborted" } };
      }
      const isTimeout =
        controller.signal.aborted &&
        (controller.signal.reason?.name === "TimeoutError" ||
          (err instanceof DOMException && err.name === "TimeoutError"));
      if (isTimeout) {
        return { ok: false, status: 408, error: { message: "MCP 請求逾時", status: 408, code: "timeout" } };
      }
      const raw = err instanceof Error ? err.message : String(err);
      return {
        ok: false,
        error: { message: sanitizeErrorMessage(`MCP 連線失敗（${raw}）`, token), code: "network_error" },
      };
    }

    let body: unknown = null;
    try {
      const text = await res.text();
      if (text.trim()) body = JSON.parse(text);
    } catch {
      body = null;
    }

    if (!res.ok) {
      return {
        ok: false,
        status: res.status,
        error: { message: sanitizeErrorMessage(`MCP HTTP ${res.status}`, token), status: res.status },
      };
    }

    if (isNotification && (res.status === 202 || body === null)) {
      return { ok: true, status: res.status, data: {} as T };
    }

    if (isRecord(body) && isRecord(body.error)) {
      const msg = typeof body.error.message === "string" ? body.error.message : "MCP JSON-RPC 錯誤";
      return {
        ok: false,
        status: res.status,
        error: {
          message: sanitizeErrorMessage(msg, token),
          code: String(body.error.code ?? "rpc_error"),
          details: sanitizeErrorValue(body.error.data, token),
        },
      };
    }

    if (isRecord(body) && body.result !== undefined) {
      return { ok: true, status: res.status, data: body.result as T };
    }

    return { ok: false, error: { message: "MCP 回應格式無效", code: "invalid_rpc_response" } };
  } finally {
    if (timeoutId !== undefined) clearTimeout(timeoutId);
    if (opts.signal) opts.signal.removeEventListener("abort", onExternalAbort);
  }
}

export async function mcpInitialize(opts: McpRequestOptions = {}): Promise<ApiResult<McpInitializeResult>> {
  return mcpRpc<McpInitializeResult>(
    "initialize",
    {
      protocolVersion: "2025-03-26",
      capabilities: {},
      clientInfo: { name: "lab-web-frontend", version: "0.1.0" },
    },
    opts,
  );
}

export async function mcpNotifyInitialized(opts: McpRequestOptions = {}): Promise<ApiResult<Record<string, unknown>>> {
  return mcpRpc<Record<string, unknown>>("notifications/initialized", {}, opts, true);
}

export async function mcpListTools(opts: McpRequestOptions = {}): Promise<ApiResult<{ tools: McpToolSpec[] }>> {
  return mcpRpc<{ tools: McpToolSpec[] }>("tools/list", {}, opts);
}

export async function mcpListResources(
  opts: McpRequestOptions = {},
): Promise<ApiResult<{ resources: McpResourceSpec[] }>> {
  return mcpRpc<{ resources: McpResourceSpec[] }>("resources/list", {}, opts);
}

export async function mcpReadResource(
  uri: string,
  opts: McpRequestOptions = {},
): Promise<ApiResult<{ contents: { uri: string; mimeType?: string; text: string }[] }>> {
  return mcpRpc("resources/read", { uri }, opts);
}

export async function mcpCallTool<T = Record<string, unknown>>(
  name: string,
  args: Record<string, unknown> = {},
  opts: McpRequestOptions = {},
): Promise<ApiResult<T>> {
  const rpcRes = await mcpRpc<{
    content?: { type: string; text?: string }[];
    structuredContent?: unknown;
    isError?: boolean;
  }>("tools/call", { name, arguments: args }, opts);

  if (!rpcRes.ok) {
    return rpcRes;
  }

  const payload = rpcRes.data;
  let structured: unknown = payload.structuredContent;
  if (structured === undefined && Array.isArray(payload.content)) {
    const firstText = payload.content.find((c) => c.type === "text" && typeof c.text === "string")?.text;
    if (firstText) {
      try {
        structured = JSON.parse(firstText);
      } catch {
        structured = { text: firstText };
      }
    }
  }

  if (payload.isError) {
    const errRec = isRecord(structured) && isRecord(structured.error) ? structured.error : null;
    const message =
      errRec && typeof errRec.message === "string"
        ? errRec.message
        : `MCP tool ${name} failed`;
    const detail: ApiErrorDetail = {
      message: sanitizeErrorMessage(message, opts.token),
      code: errRec && typeof errRec.code === "string" ? sanitizeErrorMessage(errRec.code, opts.token) : "tool_error",
      status: errRec && typeof errRec.status_code === "number" ? errRec.status_code : undefined,
      details: sanitizeErrorValue(errRec ? errRec.details : structured, opts.token),
    };
    return { ok: false, status: detail.status, error: detail };
  }

  return { ok: true, status: 200, data: (structured ?? {}) as T };
}

export type CliName = "claude" | "codex" | "agy";
export type CliWorkflow = "question_gen" | "answer_score" | "full_pipeline";

export type CliStatusEntry = {
  cli: CliName;
  installed: boolean;
  binary: string | null;
  version: string | null;
  mcp_installed: boolean;
  install_command: string;
};

export type CliRunnerStatus = {
  enabled: boolean;
  mcp_server_name: string;
  mcp_endpoint: string;
  clis: CliStatusEntry[];
  skills: { id: string; label: string }[];
};

export type CliInstallResult = {
  cli: CliName;
  installed: boolean;
  mcp_server_name: string;
  command_preview: string;
  output: string;
};

export type CliRunJob = {
  job_id: string;
  project_id: string;
  cli: CliName;
  workflow: CliWorkflow;
  logical_id: string;
  revision: number;
  status: "running" | "cancelling" | "succeeded" | "failed" | "cancelled";
  exit_code: number | null;
  elapsed_seconds: number;
  started_at: string;
  output_tail: string[];
  summary: string;
};

export type RunReportJson = {
  run_id: string;
  project_id: string;
  evaluation: { id: string; grader_revision: string; status: string; created_at: string };
  scale: string;
  provisional: boolean;
  metrics: { metric_name: string; scored: number; not_applicable: number; pending: number; error: number; mean: number | null }[];
  submissions: { answered: number; abstained_by_model: number; no_answer_retrieval_only: number; method_failures: Record<string, number> };
  source_checks?: { total: number; found: number; not_found: number; page_without_text: number; excluded_from_judge: number } | null;
  judge?: { judged_questions: number; questions_with_a_contradicted_fact: number; rejudge_eligible_errors?: number; model: string; prompt_revision: string; limitation?: string } | null;
  reviews_summary?: { questions_reviewed: number; judge_mean: number | null; reviewed_mean: number | null } | null;
  submission_items?: { question_id: string; status: string; scores?: Record<string, { status: string; value: number | null; reason_codes?: string[] }> }[] | null;
  contains_gold: boolean;
};

async function restRequest<T>(
  method: "GET" | "POST",
  path: string,
  opts: McpRequestOptions = {},
  jsonBody?: unknown,
  expectText = false,
): Promise<ApiResult<T>> {
  const token = (opts.token ?? "").trim();
  const projectId = (opts.projectId ?? "").trim();
  const fetchFn = opts.fetchFn ?? fetch;
  const controller = new AbortController();
  const timeoutId = setTimeout(
    () => controller.abort(new DOMException("The operation timed out.", "TimeoutError")),
    opts.timeoutMs ?? DEFAULT_REQUEST_TIMEOUT_MS,
  );
  const onExternalAbort = () => controller.abort(opts.signal?.reason);
  if (opts.signal) {
    if (opts.signal.aborted) {
      controller.abort(opts.signal.reason);
    } else {
      opts.signal.addEventListener("abort", onExternalAbort, { once: true });
    }
  }
  const headers: Record<string, string> = {};
  if (token) headers.Authorization = `Bearer ${token}`;
  if (projectId && validateUuid(projectId)) headers["X-Project-Id"] = projectId;
  if (jsonBody !== undefined) headers["Content-Type"] = "application/json";

  try {
    const res = await fetchFn(`${opts.baseUrl ?? ""}${path}`, {
      method,
      headers,
      body: jsonBody !== undefined ? JSON.stringify(jsonBody) : undefined,
      signal: controller.signal,
    });
    const text = await res.text();
    if (!res.ok) {
      let parsed: unknown = null;
      try {
        parsed = text.trim() ? JSON.parse(text) : null;
      } catch {
        parsed = null;
      }
      return { ok: false, status: res.status, error: parseErrorBody(res.status, parsed, token) };
    }
    if (expectText) {
      return { ok: true, status: res.status, data: text as unknown as T };
    }
    return { ok: true, status: res.status, data: (text.trim() ? JSON.parse(text) : {}) as T };
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : String(err);
    return { ok: false, error: { message: sanitizeErrorMessage(`請求失敗（${msg}）`, token), code: "network_error" } };
  } finally {
    clearTimeout(timeoutId);
    opts.signal?.removeEventListener("abort", onExternalAbort);
  }
}

export async function fetchCliRunnerStatus(opts: McpRequestOptions = {}): Promise<ApiResult<CliRunnerStatus>> {
  return restRequest<CliRunnerStatus>("GET", "/api/v1/cli-runner/status", opts);
}

export async function installCliMcp(
  cli: CliName,
  apiUrl: string,
  opts: McpRequestOptions = {},
): Promise<ApiResult<CliInstallResult>> {
  const qs = opts.projectId && validateUuid(opts.projectId) ? `?project_id=${encodeURIComponent(opts.projectId.trim())}` : "";
  return restRequest<CliInstallResult>("POST", `/api/v1/cli-runner/install-mcp${qs}`, opts, { cli, api_url: apiUrl });
}

export async function startCliRun(
  payload: {
    cli: CliName;
    workflow: CliWorkflow;
    logical_id: string;
    revision: number;
    document_id?: string;
    run_id?: string;
    question_count: number;
    method_name: string;
    api_url?: string;
    prompt_notes?: string;
  },
  opts: McpRequestOptions = {},
): Promise<ApiResult<CliRunJob>> {
  const qs = opts.projectId && validateUuid(opts.projectId) ? `?project_id=${encodeURIComponent(opts.projectId.trim())}` : "";
  return restRequest<CliRunJob>("POST", `/api/v1/cli-runner/runs${qs}`, opts, payload);
}

export async function getCliRun(jobId: string, opts: McpRequestOptions = {}): Promise<ApiResult<CliRunJob>> {
  const qs = opts.projectId && validateUuid(opts.projectId) ? `?project_id=${encodeURIComponent(opts.projectId.trim())}` : "";
  return restRequest<CliRunJob>("GET", `/api/v1/cli-runner/runs/${encodeURIComponent(jobId)}${qs}`, opts);
}

export async function cancelCliRun(jobId: string, opts: McpRequestOptions = {}): Promise<ApiResult<CliRunJob>> {
  const qs = opts.projectId && validateUuid(opts.projectId) ? `?project_id=${encodeURIComponent(opts.projectId.trim())}` : "";
  return restRequest<CliRunJob>("POST", `/api/v1/cli-runner/runs/${encodeURIComponent(jobId)}/cancel${qs}`, opts);
}

export async function fetchRunReport(runId: string, opts: McpRequestOptions = {}): Promise<ApiResult<RunReportJson>> {
  return restRequest<RunReportJson>("GET", `/api/v1/runs/${encodeURIComponent(runId.trim())}/report`, opts);
}

export async function fetchRunReportMarkdown(runId: string, opts: McpRequestOptions = {}): Promise<ApiResult<string>> {
  return restRequest<string>("GET", `/api/v1/runs/${encodeURIComponent(runId.trim())}/report?format=markdown`, opts, undefined, true);
}
