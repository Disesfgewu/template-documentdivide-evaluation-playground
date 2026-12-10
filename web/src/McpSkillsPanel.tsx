import { useCallback, useEffect, useState } from "react";
import {
  cancelCliRun,
  fetchCliRunnerStatus,
  fetchRunReport,
  fetchRunReportMarkdown,
  getCliRun,
  installCliMcp,
  mcpCallTool,
  mcpInitialize,
  mcpListTools,
  mcpNotifyInitialized,
  mcpReadResource,
  startCliRun,
  type CliName,
  type CliRunJob,
  type CliRunnerStatus,
  type CliWorkflow,
  type McpInitializeResult,
  type McpSkillSummary,
  type McpToolSpec,
  type RunReportJson,
} from "./mcpApi";
import { validateUuid } from "./workflowApi";

type McpTraceEntry = {
  id: number;
  tool: string;
  ok: boolean;
  summary: string;
  at: string;
};

type SubmissionProblem = { line: number; code: string };

type WorkspaceSnap = {
  documents: { id: string; logical_id: string; page_count: number; latest_parse_job_id: string | null; latest_parse_status: string | null }[];
  benchmarks: { logical_id: string; revision: number; status: string; document_logical_id: string; active_questions: number; uploads: number }[];
};

type RunResultsSnap = {
  run_id: string;
  evaluation?: { id: string; grader_revision: string; status: string };
  metrics: { metric_name: string; scored: number; not_applicable: number; pending: number; error: number; mean: number | null }[];
  source_checks?: { total: number; found: number; not_found: number; page_without_text: number; excluded_from_judge: number } | null;
  judge?: { judged_questions: number; rejudge_eligible_errors?: number; model: string; prompt_revision: string; limitation: string } | null;
};

const ENV_TOKEN = (import.meta.env.VITE_LAB_DEV_TOKEN ?? "").trim();
const ENV_PROJECT = (import.meta.env.VITE_LAB_DEV_PROJECT_ID ?? "").trim();

const cardStyle: React.CSSProperties = {
  border: "1px solid var(--border)",
  borderRadius: "10px",
  padding: "1rem",
  marginBottom: "1rem",
  backgroundColor: "var(--surface)",
};

const btnPrimary: React.CSSProperties = {
  padding: "0.45rem 0.9rem",
  borderRadius: "8px",
  border: "1px solid var(--primary)",
  backgroundColor: "var(--primary)",
  color: "#fff",
  fontWeight: 600,
  cursor: "pointer",
};

const btnSecondary: React.CSSProperties = {
  padding: "0.45rem 0.9rem",
  borderRadius: "8px",
  border: "1px solid var(--primary)",
  backgroundColor: "#fff",
  color: "var(--primary)",
  fontWeight: 600,
  cursor: "pointer",
};

function fileToBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(new Error("讀取檔案失敗"));
    reader.onload = () => {
      const res = typeof reader.result === "string" ? reader.result : "";
      const comma = res.indexOf(",");
      resolve(comma >= 0 ? res.slice(comma + 1) : res);
    };
    reader.readAsDataURL(file);
  });
}

export function McpSkillsPanel({
  fetchFn = fetch,
  devToken = ENV_TOKEN,
  devProjectId = ENV_PROJECT,
}: {
  fetchFn?: typeof fetch;
  devToken?: string;
  devProjectId?: string;
}) {
  const [token, setToken] = useState(devToken);
  const [projectId, setProjectId] = useState(devProjectId);

  const [initInfo, setInitInfo] = useState<McpInitializeResult | null>(null);
  const [mcpError, setMcpError] = useState<string | null>(null);
  const [tools, setTools] = useState<McpToolSpec[]>([]);
  const [skills, setSkills] = useState<McpSkillSummary[]>([]);
  const [clientTab, setClientTab] = useState<"claude" | "codex" | "agy">("claude");
  const [trace, setTrace] = useState<McpTraceEntry[]>([]);
  const [workspace, setWorkspace] = useState<WorkspaceSnap | null>(null);

  // Skill 1: Question Generation state
  const [pdfFile, setPdfFile] = useState<File | null>(null);
  const [docLogicalId, setDocLogicalId] = useState("mcp-doc-1");
  const [documentId, setDocumentId] = useState("");
  const [parseJobId, setParseJobId] = useState("");
  const [benchLogicalId, setBenchLogicalId] = useState("mcp-bench-1");
  const [benchRevision, setBenchRevision] = useState(1);
  const [questionCount, setQuestionCount] = useState(10);
  const [modelName, setModelName] = useState("claude-haiku-4-5-20251001");
  const [genOutput, setGenOutput] = useState<Record<string, unknown> | null>(null);
  const [genError, setGenError] = useState<string | null>(null);
  const [genBusy, setGenBusy] = useState(false);

  // Skill 2: Answer Submission & Scoring state
  const [scoreLogicalId, setScoreLogicalId] = useState("mcp-bench-1");
  const [scoreRevision, setScoreRevision] = useState(1);
  const [methodName, setMethodName] = useState("mcp-agent-rag");
  const [methodVersion, setMethodVersion] = useState("0.1");
  const [acceptPartial, setAcceptPartial] = useState(false);
  const [answersJsonl, setAnswersJsonl] = useState("");
  const [exportedQuestions, setExportedQuestions] = useState<Record<string, unknown> | null>(null);
  const [submissionProblems, setSubmissionProblems] = useState<SubmissionProblem[] | null>(null);
  const [activeRunId, setActiveRunId] = useState("");
  const [runResults, setRunResults] = useState<RunResultsSnap | null>(null);
  const [submissionDetails, setSubmissionDetails] = useState<Record<string, unknown> | null>(null);
  const [reviewQuestionId, setReviewQuestionId] = useState("");
  const [reviewValue, setReviewValue] = useState("100");
  const [reviewKind, setReviewKind] = useState<"human" | "model_assisted">("human");
  const [reviewNote, setReviewNote] = useState("");
  const [scoreOutput, setScoreOutput] = useState<Record<string, unknown> | null>(null);
  const [scoreError, setScoreError] = useState<string | null>(null);
  const [scoreBusy, setScoreBusy] = useState(false);

  // Explorer state
  const [selectedTool, setSelectedTool] = useState("lab_get_workspace");
  const [explorerArgs, setExplorerArgs] = useState("{}");
  const [explorerOut, setExplorerOut] = useState<string>("");

  // End-user packaged CLI installer, Auto-Run & Report Center state
  const [cliStatus, setCliStatus] = useState<CliRunnerStatus | null>(null);
  const [cliStatusErr, setCliStatusErr] = useState<string | null>(null);
  const [apiUrlInput, setApiUrlInput] = useState("http://127.0.0.1:8000");
  const [installingCli, setInstallingCli] = useState<CliName | null>(null);
  const [installFeedback, setInstallFeedback] = useState<string | null>(null);

  const [selectedCli, setSelectedCli] = useState<CliName>("claude");
  const [selectedWorkflow, setSelectedWorkflow] = useState<CliWorkflow>("full_pipeline");
  const [autoPdfFile, setAutoPdfFile] = useState<File | null>(null);
  const [autoAnswersJsonl, setAutoAnswersJsonl] = useState("");
  const [autoNotes, setAutoNotes] = useState("");
  const [cliJob, setCliJob] = useState<CliRunJob | null>(null);
  const [cliRunErr, setCliRunErr] = useState<string | null>(null);
  const [cliRunBusy, setCliRunBusy] = useState(false);

  const [reportRunId, setReportRunId] = useState("");
  const [reportData, setReportData] = useState<RunReportJson | null>(null);
  const [reportErr, setReportErr] = useState<string | null>(null);
  const [reportBusy, setReportBusy] = useState(false);

  const addTrace = useCallback((tool: string, ok: boolean, summary: string) => {
    setTrace((prev) => [
      { id: Date.now() + Math.random(), tool, ok, summary, at: new Date().toLocaleTimeString() },
      ...prev.slice(0, 19),
    ]);
  }, []);

  const connectMcp = useCallback(async () => {
    setMcpError(null);
    const opts = { token, projectId, fetchFn };
    const initRes = await mcpInitialize(opts);
    if (!initRes.ok) {
      setMcpError(initRes.error.message);
      return;
    }
    setInitInfo(initRes.data);
    await mcpNotifyInitialized(opts);

    const [toolsRes, skillsRes] = await Promise.all([
      mcpListTools(opts),
      mcpReadResource("lab://skills", opts),
    ]);
    if (toolsRes.ok) {
      setTools(toolsRes.data.tools);
      if (toolsRes.data.tools.length > 0 && !toolsRes.data.tools.some((t) => t.name === selectedTool)) {
        setSelectedTool(toolsRes.data.tools[0].name);
      }
    }
    if (skillsRes.ok && skillsRes.data.contents[0]?.text) {
      try {
        const parsed = JSON.parse(skillsRes.data.contents[0].text) as { skills?: McpSkillSummary[] };
        if (Array.isArray(parsed.skills)) setSkills(parsed.skills);
      } catch {
        /* ignore malformed skill json */
      }
    }
  }, [token, projectId, fetchFn, selectedTool]);

  const loadCliStatus = useCallback(async () => {
    const res = await fetchCliRunnerStatus({ fetchFn });
    if (res.ok) {
      setCliStatus(res.data);
      setCliStatusErr(null);
      const firstInstalled = res.data.clis.find((c) => c.installed);
      if (firstInstalled) setSelectedCli(firstInstalled.cli);
    } else {
      setCliStatusErr(res.error.message);
    }
  }, [fetchFn]);

  useEffect(() => {
    void connectMcp();
    void loadCliStatus();
  }, [connectMcp, loadCliStatus]);

  useEffect(() => {
    if (!cliJob || (cliJob.status !== "running" && cliJob.status !== "cancelling")) return;
    const timer = setInterval(() => {
      void (async () => {
        const res = await getCliRun(cliJob.job_id, { token, projectId, fetchFn });
        if (res.ok) setCliJob(res.data);
      })();
    }, 1500);
    return () => clearInterval(timer);
  }, [cliJob, token, projectId, fetchFn]);

  const handleInstallCliMcp = async (cli: CliName) => {
    setInstallingCli(cli);
    setInstallFeedback(null);
    const res = await installCliMcp(cli, apiUrlInput, { token, projectId, fetchFn });
    setInstallingCli(null);
    if (!res.ok) {
      setInstallFeedback(`安裝 ${cli} MCP 失敗：${res.error.message}`);
      return;
    }
    setInstallFeedback(`已將 ${res.data.mcp_server_name} 安裝至 ${cli}：${res.data.output}`);
    void loadCliStatus();
  };

  const handleStartCliRun = async () => {
    setCliRunBusy(true);
    setCliRunErr(null);
    let docIdForRun = documentId.trim() || undefined;
    let runIdForRun = activeRunId.trim() || undefined;

    if (autoPdfFile && (selectedWorkflow === "question_gen" || selectedWorkflow === "full_pipeline")) {
      try {
        const b64 = await fileToBase64(autoPdfFile);
        const up = await callTool<{ document_version_id?: string; document_id?: string }>(
          "lab_upload_document",
          { pdf_base64: b64, logical_id: docLogicalId.trim() || undefined },
          (m) => setCliRunErr(m),
        );
        if (!up) {
          setCliRunBusy(false);
          return;
        }
        docIdForRun = String(up.document_version_id ?? up.document_id ?? "");
        if (docIdForRun) setDocumentId(docIdForRun);
      } catch (e: unknown) {
        setCliRunErr(e instanceof Error ? e.message : String(e));
        setCliRunBusy(false);
        return;
      }
    }

    if (autoAnswersJsonl.trim() && selectedWorkflow === "answer_score") {
      const sub = await callTool<{ run_id?: string }>(
        "lab_submit_answers",
        {
          logical_id: scoreLogicalId.trim(),
          revision: scoreRevision,
          method_name: methodName.trim(),
          method_version: methodVersion.trim() || undefined,
          file_content: autoAnswersJsonl,
          accept_partial: acceptPartial,
        },
        (m) => setCliRunErr(m),
      );
      if (!sub) {
        setCliRunBusy(false);
        return;
      }
      if (sub.run_id) {
        runIdForRun = sub.run_id;
        setActiveRunId(sub.run_id);
        setReportRunId(sub.run_id);
      }
    }

    const res = await startCliRun(
      {
        cli: selectedCli,
        workflow: selectedWorkflow,
        logical_id: selectedWorkflow === "answer_score" ? scoreLogicalId.trim() : benchLogicalId.trim(),
        revision: selectedWorkflow === "answer_score" ? scoreRevision : benchRevision,
        document_id: docIdForRun,
        run_id: runIdForRun,
        question_count: questionCount,
        method_name: methodName.trim() || "cli-mcp-agent",
        api_url: apiUrlInput,
        prompt_notes: autoNotes.trim() || undefined,
      },
      { token, projectId, fetchFn },
    );
    setCliRunBusy(false);
    if (!res.ok) {
      setCliRunErr(res.error.message);
      return;
    }
    setCliJob(res.data);
  };

  const handleCancelCliRun = async () => {
    if (!cliJob) return;
    const res = await cancelCliRun(cliJob.job_id, { token, projectId, fetchFn });
    if (res.ok) setCliJob(res.data);
  };

  const handleLoadReport = async () => {
    const rid = (reportRunId || activeRunId).trim();
    if (!validateUuid(rid)) {
      setReportErr("請輸入有效的 Run ID (UUID)");
      return;
    }
    setReportBusy(true);
    setReportErr(null);
    const res = await fetchRunReport(rid, { token, projectId, fetchFn });
    setReportBusy(false);
    if (!res.ok) {
      setReportErr(res.error.message);
      return;
    }
    setReportData(res.data);
  };

  const triggerDownload = (filename: string, content: string, mime: string) => {
    const blob = new Blob([content], { type: mime });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  };

  const handleDownloadMarkdown = async () => {
    const rid = (reportRunId || activeRunId).trim();
    if (!validateUuid(rid)) {
      setReportErr("請輸入有效的 Run ID (UUID)");
      return;
    }
    const res = await fetchRunReportMarkdown(rid, { token, projectId, fetchFn });
    if (!res.ok) {
      setReportErr(res.error.message);
      return;
    }
    triggerDownload(`run-${rid}-report.md`, res.data, "text/markdown;charset=utf-8");
  };

  const callTool = useCallback(
    async <T = Record<string, unknown>>(
      toolName: string,
      args: Record<string, unknown>,
      onErr: (msg: string, details?: unknown) => void,
    ): Promise<T | null> => {
      const res = await mcpCallTool<T>(toolName, args, { token, projectId, fetchFn });
      if (!res.ok) {
        addTrace(toolName, false, res.error.message);
        onErr(res.error.message, res.error.details);
        return null;
      }
      addTrace(toolName, true, "OK");
      return res.data;
    },
    [token, projectId, fetchFn, addTrace],
  );

  const loadWorkspace = async () => {
    setGenError(null);
    const data = await callTool<WorkspaceSnap>("lab_get_workspace", {}, (m) => setGenError(m));
    if (data) {
      setWorkspace(data);
      if (data.documents.length > 0 && !documentId) {
        setDocumentId(data.documents[0].id);
        if (data.documents[0].latest_parse_job_id) setParseJobId(data.documents[0].latest_parse_job_id);
      }
      const frozen = data.benchmarks.find((b) => b.status === "frozen");
      if (frozen) {
        setScoreLogicalId(frozen.logical_id);
        setScoreRevision(frozen.revision);
      }
    }
  };

  // --- Skill 1 actions ---
  const runUploadPdf = async () => {
    if (!pdfFile) return;
    setGenBusy(true);
    setGenError(null);
    try {
      const b64 = await fileToBase64(pdfFile);
      const data = await callTool<{ document_version_id?: string; document_id?: string }>(
        "lab_upload_document",
        { pdf_base64: b64, logical_id: docLogicalId.trim() || undefined },
        (m) => setGenError(m),
      );
      if (data) {
        const docId = String(data.document_version_id ?? data.document_id ?? "");
        if (docId) setDocumentId(docId);
        setGenOutput(data);
      }
    } catch (e: unknown) {
      setGenError(e instanceof Error ? e.message : String(e));
    } finally {
      setGenBusy(false);
    }
  };

  const runParsePdf = async () => {
    if (!documentId.trim()) return;
    setGenBusy(true);
    setGenError(null);
    const data = await callTool<{ job_id?: string }>(
      "lab_parse_document",
      { document_id: documentId.trim() },
      (m) => setGenError(m),
    );
    if (data) {
      if (data.job_id) setParseJobId(String(data.job_id));
      setGenOutput(data);
    }
    setGenBusy(false);
  };

  const runCheckParseJob = async () => {
    if (!parseJobId.trim()) return;
    setGenBusy(true);
    setGenError(null);
    const data = await callTool("lab_get_job", { job_id: parseJobId.trim() }, (m) => setGenError(m));
    if (data) setGenOutput(data);
    setGenBusy(false);
  };

  const runCreateAndPlan = async () => {
    if (!documentId.trim()) return;
    setGenBusy(true);
    setGenError(null);
    const created = await callTool<{ logical_id?: string; revision?: number }>(
      "lab_create_benchmark",
      { document_version_id: documentId.trim(), logical_id: benchLogicalId.trim() || undefined },
      (m) => setGenError(m),
    );
    if (!created) {
      setGenBusy(false);
      return;
    }
    const lid = String(created.logical_id ?? benchLogicalId.trim());
    const rev = Number(created.revision ?? 1);
    setBenchLogicalId(lid);
    setBenchRevision(rev);
    const planned = await callTool(
      "lab_plan_benchmark",
      { logical_id: lid, revision: rev, ...(parseJobId.trim() ? { parse_job_id: parseJobId.trim() } : {}) },
      (m) => setGenError(m),
    );
    if (planned) setGenOutput(planned);
    setGenBusy(false);
  };

  const runEstimate = async (phase: "generate" | "validate") => {
    setGenBusy(true);
    setGenError(null);
    const args: Record<string, unknown> = {
      logical_id: benchLogicalId.trim(),
      revision: benchRevision,
      phase,
      model: modelName.trim(),
    };
    if (phase === "generate") args.question_count = questionCount;
    const data = await callTool("lab_estimate_run", args, (m) => setGenError(m));
    if (data) setGenOutput(data);
    setGenBusy(false);
  };

  const runGenerate = async () => {
    setGenBusy(true);
    setGenError(null);
    const data = await callTool(
      "lab_generate_questions",
      { logical_id: benchLogicalId.trim(), revision: benchRevision, model: modelName.trim(), question_count: questionCount },
      (m) => setGenError(m),
    );
    if (data) setGenOutput(data);
    setGenBusy(false);
  };

  const runGenProgress = async () => {
    setGenBusy(true);
    setGenError(null);
    const data = await callTool(
      "lab_get_generation_progress",
      { logical_id: benchLogicalId.trim(), revision: benchRevision },
      (m) => setGenError(m),
    );
    if (data) setGenOutput(data);
    setGenBusy(false);
  };

  const runValidate = async () => {
    setGenBusy(true);
    setGenError(null);
    const data = await callTool(
      "lab_validate_questions",
      { logical_id: benchLogicalId.trim(), revision: benchRevision, model: modelName.trim() },
      (m) => setGenError(m),
    );
    if (data) setGenOutput(data);
    setGenBusy(false);
  };

  const runFreeze = async () => {
    setGenBusy(true);
    setGenError(null);
    const data = await callTool(
      "lab_freeze_benchmark",
      { logical_id: benchLogicalId.trim(), revision: benchRevision, compliance: "partial" },
      (m) => setGenError(m),
    );
    if (data) {
      setGenOutput(data);
      setScoreLogicalId(benchLogicalId.trim());
      setScoreRevision(benchRevision);
    }
    setGenBusy(false);
  };

  // --- Skill 2 actions ---
  const runExportQuestions = async () => {
    setScoreBusy(true);
    setScoreError(null);
    const data = await callTool(
      "lab_export_questions",
      { logical_id: scoreLogicalId.trim(), revision: scoreRevision, format: "json" },
      (m) => setScoreError(m),
    );
    if (data) setExportedQuestions(data);
    setScoreBusy(false);
  };

  const runSubmitAnswers = async (forcePartial = acceptPartial) => {
    if (!answersJsonl.trim()) {
      setScoreError("請貼上或選擇 JSONL 答案檔內容");
      return;
    }
    setScoreBusy(true);
    setScoreError(null);
    setSubmissionProblems(null);
    const data = await callTool<{ run_id?: string }>(
      "lab_submit_answers",
      {
        logical_id: scoreLogicalId.trim(),
        revision: scoreRevision,
        method_name: methodName.trim(),
        method_version: methodVersion.trim() || undefined,
        accept_partial: forcePartial,
        file_content: answersJsonl,
      },
      (msg, details) => {
        setScoreError(msg);
        if (details && typeof details === "object" && "report" in details) {
          const rep = (details as { report?: { problems?: SubmissionProblem[] } }).report;
          if (rep && Array.isArray(rep.problems)) setSubmissionProblems(rep.problems);
        }
      },
    );
    if (data) {
      setScoreOutput(data);
      if (data.run_id) {
        setActiveRunId(String(data.run_id));
        const res = await callTool<RunResultsSnap>("lab_get_run_results", { run_id: String(data.run_id) }, () => {});
        if (res) setRunResults(res);
      }
    }
    setScoreBusy(false);
  };

  const runBuiltIn = async (tool: "lab_run_baseline" | "lab_run_answering_method") => {
    setScoreBusy(true);
    setScoreError(null);
    const args: Record<string, unknown> = { logical_id: scoreLogicalId.trim(), revision: scoreRevision };
    if (tool === "lab_run_answering_method") args.model = modelName.trim();
    const data = await callTool<{ run_id?: string }>(tool, args, (m) => setScoreError(m));
    if (data) {
      setScoreOutput(data);
      if (data.run_id) setActiveRunId(String(data.run_id));
    }
    setScoreBusy(false);
  };

  const runJudge = async (onlyErrors: boolean) => {
    if (!activeRunId.trim()) return;
    setScoreBusy(true);
    setScoreError(null);
    const data = await callTool(
      "lab_start_judge_run",
      { run_id: activeRunId.trim(), model: modelName.trim(), judge_errors_only: onlyErrors },
      (m) => setScoreError(m),
    );
    if (data) setScoreOutput(data);
    setScoreBusy(false);
  };

  const runFetchResults = async () => {
    if (!activeRunId.trim()) return;
    setScoreBusy(true);
    setScoreError(null);
    const data = await callTool<RunResultsSnap>(
      "lab_get_run_results",
      { run_id: activeRunId.trim() },
      (m) => setScoreError(m),
    );
    if (data) setRunResults(data);
    setScoreBusy(false);
  };

  const runFetchDetails = async () => {
    if (!activeRunId.trim()) return;
    setScoreBusy(true);
    setScoreError(null);
    const data = await callTool(
      "lab_get_submission_details",
      { run_id: activeRunId.trim() },
      (m) => setScoreError(m),
    );
    if (data) {
      setSubmissionDetails(data);
      const items = (data as { items?: { question_id?: string }[] }).items;
      if (Array.isArray(items) && items[0]?.question_id && !reviewQuestionId) {
        setReviewQuestionId(items[0].question_id);
      }
    }
    setScoreBusy(false);
  };

  const runSubmitReview = async () => {
    if (!activeRunId.trim() || !reviewQuestionId.trim()) return;
    const val = Number(reviewValue);
    if (Number.isNaN(val) || val < 0 || val > 100) {
      setScoreError("覆核分數必須介於 0 到 100");
      return;
    }
    setScoreBusy(true);
    setScoreError(null);
    const data = await callTool(
      "lab_submit_run_reviews",
      {
        run_id: activeRunId.trim(),
        reviews: [
          {
            question_id: reviewQuestionId.trim(),
            value: val,
            reviewer_kind: reviewKind,
            reviewer_label: reviewKind === "human" ? "owner" : "mcp-agent",
            ...(reviewNote.trim() ? { note: reviewNote.trim() } : {}),
          },
        ],
      },
      (m) => setScoreError(m),
    );
    if (data) setScoreOutput(data);
    setScoreBusy(false);
  };

  const runExplorerTool = async () => {
    let parsed: Record<string, unknown> = {};
    try {
      parsed = JSON.parse(explorerArgs || "{}");
    } catch {
      setExplorerOut("參數 JSON 格式錯誤");
      return;
    }
    const res = await mcpCallTool(selectedTool, parsed, { token, projectId, fetchFn });
    if (res.ok) {
      addTrace(selectedTool, true, "Explorer OK");
      setExplorerOut(JSON.stringify(res.data, null, 2));
    } else {
      addTrace(selectedTool, false, res.error.message);
      setExplorerOut(JSON.stringify(res.error, null, 2));
    }
  };

  const eligibleErrors = runResults?.judge?.rejudge_eligible_errors ?? 0;
  const isProjectValid = validateUuid(projectId);

  return (
    <section aria-label="MCP 與 Skills 整合介面" style={{ marginTop: "1rem" }}>
      <h2 className="page-title">Skills over MCP 控制中心</h2>
      <p className="muted">
        系統已將「出題流水線」與「作答解析評分」封裝為標準 Skills over MCP（<code>POST /api/v1/mcp</code> 與 <code>scripts/mcp-server.sh</code>）。
        只需在此頁面一鍵安裝 MCP 至本地 CLI（Claude Code / Codex / AGY），上傳檔案即可自動由本地 CLI 免後端 API Key 直接完成出題、驗證、Judge 與評分報表。
      </p>

      {/* Section 1: Auth + Local CLI Detection & One-Click MCP Install */}
      <div style={cardStyle} data-testid="cli-installer-section">
        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "0.5rem", flexWrap: "wrap" }}>
          <h3 style={{ margin: 0 }}>1. 本地 CLI 偵測與一鍵安裝 MCP</h3>
          <div style={{ display: "flex", gap: "0.4rem", flexWrap: "wrap" }}>
            <button type="button" style={btnSecondary} onClick={() => void loadCliStatus()}>
              重新偵測 CLI
            </button>
            <button type="button" style={btnSecondary} onClick={() => void connectMcp()}>
              重新測試 MCP
            </button>
          </div>
        </div>

        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(220px, 1fr))", gap: "0.75rem", marginTop: "0.75rem" }}>
          <div>
            <label htmlFor="mcp-token" style={{ display: "block", fontWeight: 600 }}>Bearer Token *</label>
            <input
              id="mcp-token"
              type="password"
              value={token}
              onChange={(e) => setToken(e.target.value)}
              placeholder="lab_act_<actor_uuid>_<hmac>"
              style={{ width: "100%" }}
              autoComplete="off"
            />
          </div>
          <div>
            <label htmlFor="mcp-project-id" style={{ display: "block", fontWeight: 600 }}>Project ID (UUID) *</label>
            <input
              id="mcp-project-id"
              type="text"
              value={projectId}
              onChange={(e) => setProjectId(e.target.value)}
              placeholder="00000000-0000-0000-0000-000000000000"
              style={{ width: "100%" }}
            />
            {projectId.trim() && !isProjectValid && <span className="small tone-bad">Project ID 必須為有效 UUID</span>}
          </div>
          <div>
            <label htmlFor="cli-api-url" style={{ display: "block", fontWeight: 600 }}>LAB API URL</label>
            <input
              id="cli-api-url"
              type="text"
              value={apiUrlInput}
              onChange={(e) => setApiUrlInput(e.target.value)}
              style={{ width: "100%" }}
            />
          </div>
        </div>

        <div style={{ marginTop: "0.75rem", display: "flex", gap: "0.5rem", alignItems: "center", flexWrap: "wrap" }}>
          {initInfo ? (
            <span className="status-pill ok" data-testid="mcp-status-ok">
              MCP {initInfo.protocolVersion} 就緒（{tools.length} 個 Tools，{skills.length} 個 Skills）
            </span>
          ) : (
            <span className="status-pill bad" data-testid="mcp-status-err">
              {mcpError ?? "尚未連線 MCP"}
            </span>
          )}
          <button type="button" style={btnSecondary} onClick={() => void loadWorkspace()} disabled={!token.trim() || !isProjectValid}>
            從 MCP 載入專案資料
          </button>
        </div>

        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(230px, 1fr))", gap: "0.75rem", marginTop: "0.85rem" }}>
          {(cliStatus?.clis ?? [
            { cli: "claude" as CliName, installed: false, binary: null, version: null, mcp_installed: false, install_command: "" },
            { cli: "codex" as CliName, installed: false, binary: null, version: null, mcp_installed: false, install_command: "" },
            { cli: "agy" as CliName, installed: false, binary: null, version: null, mcp_installed: false, install_command: "" },
          ]).map((entry) => (
            <div
              key={entry.cli}
              data-testid={`cli-card-${entry.cli}`}
              style={{ border: "1px solid var(--border)", borderRadius: "8px", padding: "0.75rem", background: "#f9fafc" }}
            >
              <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "0.4rem" }}>
                <strong style={{ textTransform: "uppercase" }}>
                  {entry.cli === "claude" ? "Claude Code" : entry.cli === "codex" ? "Codex CLI" : "AGY CLI"}
                </strong>
                <span className={entry.installed ? "status-pill ok" : "status-pill"}>
                  {entry.installed ? "已安裝 CLI" : "未偵測到"}
                </span>
              </div>
              <div className="small muted" style={{ marginTop: "0.3rem", minHeight: "1.2rem" }}>
                {entry.version ?? (cliStatusErr ? "離線或未偵測" : "請先安裝本機 CLI")}
              </div>
              <div style={{ marginTop: "0.5rem", display: "flex", justifyContent: "space-between", alignItems: "center", gap: "0.4rem", flexWrap: "wrap" }}>
                <span className="small">{entry.mcp_installed ? "MCP 已註冊" : "MCP 尚未註冊"}</span>
                <button
                  type="button"
                  style={btnPrimary}
                  data-testid={`btn-install-${entry.cli}`}
                  disabled={!entry.installed || installingCli !== null || !token.trim() || !isProjectValid}
                  onClick={() => void handleInstallCliMcp(entry.cli)}
                >
                  {installingCli === entry.cli ? "安裝中…" : "一鍵安裝 MCP"}
                </button>
              </div>
            </div>
          ))}
        </div>
        {installFeedback && (
          <div className="box" data-testid="cli-install-feedback" style={{ marginTop: "0.65rem" }}>
            {installFeedback}
          </div>
        )}
      </div>

      {/* Section 2: Upload PDF/Answers & Auto-Run Local CLI via MCP */}
      <div style={cardStyle} data-testid="cli-autorun-section">
        <h3 style={{ margin: "0 0 0.5rem" }}>2. 上傳檔案並自動呼叫本地 CLI 執行</h3>
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(210px, 1fr))", gap: "0.6rem" }}>
          <div>
            <label htmlFor="autorun-cli-select" style={{ display: "block", fontWeight: 600 }}>執行代理（本地 CLI）</label>
            <select
              id="autorun-cli-select"
              value={selectedCli}
              onChange={(e) => setSelectedCli(e.target.value as CliName)}
              style={{ width: "100%" }}
            >
              <option value="claude">Claude Code CLI</option>
              <option value="codex">Codex CLI</option>
              <option value="agy">AGY (Antigravity) CLI</option>
            </select>
          </div>
          <div>
            <label htmlFor="autorun-workflow-select" style={{ display: "block", fontWeight: 600 }}>執行工作流（Skill）</label>
            <select
              id="autorun-workflow-select"
              value={selectedWorkflow}
              onChange={(e) => setSelectedWorkflow(e.target.value as CliWorkflow)}
              style={{ width: "100%" }}
            >
              <option value="full_pipeline">一條龍：PDF 上傳 → 出題 → 作答評分報告</option>
              <option value="question_gen">產生題目流水線（doc-eval-question-gen）</option>
              <option value="answer_score">答案解析與評分（doc-eval-answer-score）</option>
            </select>
          </div>
          <div>
            <label htmlFor="autorun-bench-id" style={{ display: "block", fontWeight: 600 }}>Benchmark Logical ID</label>
            <input
              id="autorun-bench-id"
              type="text"
              value={selectedWorkflow === "answer_score" ? scoreLogicalId : benchLogicalId}
              onChange={(e) => {
                setBenchLogicalId(e.target.value);
                setScoreLogicalId(e.target.value);
              }}
              style={{ width: "100%" }}
            />
          </div>
          <div>
            <label htmlFor="autorun-qcount" style={{ display: "block", fontWeight: 600 }}>目標題數</label>
            <input
              id="autorun-qcount"
              type="number"
              min={1}
              max={1000}
              value={questionCount}
              onChange={(e) => setQuestionCount(Number(e.target.value) || 10)}
              style={{ width: "100%" }}
            />
          </div>
        </div>

        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(260px, 1fr))", gap: "0.75rem", marginTop: "0.65rem" }}>
          <div>
            <label htmlFor="autorun-pdf-file" style={{ display: "block", fontWeight: 600 }}>上傳來源 PDF（自動呼叫 lab_upload_document）</label>
            <input
              id="autorun-pdf-file"
              type="file"
              accept="application/pdf,.pdf"
              onChange={(e) => setAutoPdfFile(e.target.files?.[0] ?? null)}
            />
          </div>
          <div>
            <label htmlFor="autorun-notes" style={{ display: "block", fontWeight: 600 }}>補充指示（選填）</label>
            <input
              id="autorun-notes"
              type="text"
              value={autoNotes}
              onChange={(e) => setAutoNotes(e.target.value)}
              placeholder="例如：聚焦安全章節並產出 Markdown 評分摘要"
              style={{ width: "100%" }}
            />
          </div>
        </div>

        {selectedWorkflow === "answer_score" && (
          <div style={{ marginTop: "0.55rem" }}>
            <label htmlFor="autorun-answers-jsonl" style={{ display: "block", fontWeight: 600 }}>
              答案檔內容（選填，<code>lab-submission-1</code> JSONL；留空則由 CLI 依題庫執行方法，並直接由本地 CLI Agent 免 API Key 完成語義評分）
            </label>
            <textarea
              id="autorun-answers-jsonl"
              rows={3}
              value={autoAnswersJsonl}
              onChange={(e) => setAutoAnswersJsonl(e.target.value)}
              placeholder={'{"question_id":"q-1","status":"answered","answer":"...","sources":[{"page":1,"text":"..."}]}'}
              style={{ width: "100%", fontFamily: "monospace", fontSize: "0.82rem", padding: "0.45rem", borderRadius: "8px", border: "1px solid var(--border)" }}
            />
          </div>
        )}

        <div style={{ display: "flex", gap: "0.5rem", flexWrap: "wrap", marginTop: "0.75rem", alignItems: "center" }}>
          <button
            type="button"
            style={btnPrimary}
            data-testid="btn-start-cli-run"
            disabled={cliRunBusy || cliJob?.status === "running" || cliJob?.status === "cancelling" || !token.trim() || !isProjectValid}
            onClick={() => void handleStartCliRun()}
          >
            {cliRunBusy ? "啟動中…" : "一鍵啟動本地 CLI 自動執行"}
          </button>
          {(cliJob?.status === "running" || cliJob?.status === "cancelling") && (
            <button
              type="button"
              style={btnSecondary}
              data-testid="btn-cancel-cli-run"
              disabled={cliJob.status === "cancelling"}
              onClick={() => void handleCancelCliRun()}
            >
              {cliJob.status === "cancelling" ? "中止中…" : "取消執行"}
            </button>
          )}
          {cliJob && (
            <span className={cliJob.status === "succeeded" ? "status-pill ok" : cliJob.status === "failed" ? "status-pill bad" : "status-pill"} data-testid="cli-job-status">
              {cliJob.cli.toUpperCase()} ｜ {cliJob.status} ｜ {cliJob.elapsed_seconds}s
            </span>
          )}
        </div>
        {cliRunErr && <div role="alert" className="box box-error" data-testid="cli-run-error" style={{ marginTop: "0.5rem" }}>{cliRunErr}</div>}
        {cliJob && (
          <pre
            data-testid="cli-run-log"
            style={{ background: "#111827", color: "#e5e7eb", padding: "0.75rem", borderRadius: "8px", overflowX: "auto", fontSize: "0.8rem", marginTop: "0.6rem", maxHeight: "220px" }}
          >
            {cliJob.output_tail.length > 0 ? cliJob.output_tail.join("\n") : `[${cliJob.cli}] ${cliJob.summary}`}
          </pre>
        )}
      </div>

      {/* Section 3: Evaluation & Scoring Report Center */}
      <div style={cardStyle} data-testid="report-center-section">
        <h3 style={{ margin: "0 0 0.5rem" }}>3. 評測報表與評分報告中心</h3>
        <div style={{ display: "flex", gap: "0.5rem", flexWrap: "wrap", alignItems: "end" }}>
          <div style={{ flex: "1 1 260px" }}>
            <label htmlFor="report-run-id" style={{ display: "block", fontWeight: 600 }}>報告 Run ID (UUID)</label>
            <input
              id="report-run-id"
              type="text"
              value={reportRunId || activeRunId}
              onChange={(e) => setReportRunId(e.target.value)}
              placeholder="貼上或自動帶入 Run UUID"
              style={{ width: "100%" }}
            />
          </div>
          <button
            type="button"
            style={btnPrimary}
            data-testid="btn-load-report"
            disabled={reportBusy || !token.trim()}
            onClick={() => void handleLoadReport()}
          >
            {reportBusy ? "載入中…" : "載入評分報告"}
          </button>
          <button
            type="button"
            style={btnSecondary}
            data-testid="btn-download-md-report"
            disabled={!token.trim()}
            onClick={() => void handleDownloadMarkdown()}
          >
            下載 Markdown 報表
          </button>
          {reportData && (
            <button
              type="button"
              style={btnSecondary}
              data-testid="btn-download-json-report"
              onClick={() => triggerDownload(`run-${reportData.run_id}-report.json`, JSON.stringify(reportData, null, 2), "application/json")}
            >
              下載 JSON 報告
            </button>
          )}
        </div>

        {reportErr && <div role="alert" className="box box-error" data-testid="report-error" style={{ marginTop: "0.5rem" }}>{reportErr}</div>}

        {reportData && (
          <div data-testid="report-output" style={{ marginTop: "0.75rem" }}>
            <div className="small muted" style={{ marginBottom: "0.5rem" }}>
              Evaluation: <code>{reportData.evaluation.id}</code> ｜ Grader: <code>{reportData.evaluation.grader_revision}</code> ｜ Provisional: <code>{String(reportData.provisional)}</code>
            </div>
            <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(155px, 1fr))", gap: "0.5rem" }}>
              {reportData.metrics.map((m) => (
                <div key={m.metric_name} style={{ border: "1px solid var(--border)", borderRadius: "8px", padding: "0.55rem" }}>
                  <div className="small muted">{m.metric_name}</div>
                  <strong style={{ fontSize: "1.15rem" }}>{m.mean !== null ? `${m.mean.toFixed(1)}%` : "—"}</strong>
                  <div className="small muted">scored {m.scored} / err {m.error}</div>
                </div>
              ))}
            </div>
            {reportData.source_checks && (
              <p className="small" style={{ marginTop: "0.5rem" }}>
                引文核對：找到 {reportData.source_checks.found} / {reportData.source_checks.total}（未找到：{reportData.source_checks.not_found}）
              </p>
            )}
            {reportData.judge && (
              <p className="small" style={{ marginTop: "0.25rem" }}>
                語義裁判（{reportData.judge.model} / {reportData.judge.prompt_revision}）：已判 {reportData.judge.judged_questions} 題，錯題待重判 {reportData.judge.rejudge_eligible_errors ?? 0} 題
              </p>
            )}
            {reportData.reviews_summary && (
              <p className="small" style={{ marginTop: "0.25rem" }}>
                覆核分數：已覆核 {reportData.reviews_summary.questions_reviewed} 題（Judge mean: {reportData.reviews_summary.judge_mean ?? "—"} → Reviewed mean: {reportData.reviews_summary.reviewed_mean ?? "—"}）
              </p>
            )}
          </div>
        )}
      </div>

      {/* Advanced / Developer Manual MCP Tools (collapsible) */}
      <details data-testid="advanced-mcp-details" style={{ marginTop: "1rem" }}>
        <summary style={{ cursor: "pointer", fontWeight: 600, padding: "0.4rem 0" }}>
          進階開發者模式：手動 CLI 設定範本、單步 MCP 觸發與 Tool Explorer
        </summary>

        {/* Connection & Client Config Card */}
        <div style={cardStyle} data-testid="mcp-connection-card">
          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "0.5rem", flexWrap: "wrap" }}>
            <h3 style={{ margin: 0 }}>手動代理端設定範本</h3>
          </div>

        <div style={{ marginTop: "0.75rem" }}>
          <div style={{ display: "flex", gap: "0.4rem", marginBottom: "0.4rem" }}>
            <button type="button" style={clientTab === "claude" ? btnPrimary : btnSecondary} onClick={() => setClientTab("claude")}>
              Claude Code (.mcp.json)
            </button>
            <button type="button" style={clientTab === "codex" ? btnPrimary : btnSecondary} onClick={() => setClientTab("codex")}>
              Codex CLI
            </button>
            <button type="button" style={clientTab === "agy" ? btnPrimary : btnSecondary} onClick={() => setClientTab("agy")}>
              AGY (Antigravity)
            </button>
          </div>
          <pre
            data-testid="mcp-client-snippet"
            style={{ background: "#eef1f7", padding: "0.6rem", borderRadius: "8px", overflowX: "auto", fontSize: "0.82rem", margin: 0 }}
          >
            {clientTab === "claude"
              ? JSON.stringify(
                  {
                    mcpServers: {
                      "document-eval-playground": {
                        command: "./scripts/mcp-server.sh",
                        env: {
                          LAB_API_URL: "http://127.0.0.1:8000",
                          LAB_API_TOKEN: "${LAB_API_TOKEN}",
                          LAB_PROJECT_ID: "${LAB_PROJECT_ID}",
                        },
                      },
                    },
                  },
                  null,
                  2,
                )
              : clientTab === "codex"
                ? `codex mcp add document_eval_playground \\\n  --env LAB_API_URL=http://127.0.0.1:8000 \\\n  --env LAB_API_TOKEN="$LAB_API_TOKEN" \\\n  --env LAB_PROJECT_ID="$LAB_PROJECT_ID" \\\n  -- ./scripts/mcp-server.sh`
                : JSON.stringify(
                    {
                      mcpServers: {
                        "document-eval-playground": {
                          command: "/path/to/repo/scripts/mcp-server.sh",
                          env: {
                            LAB_API_URL: "http://127.0.0.1:8000",
                            LAB_API_TOKEN: "${LAB_API_TOKEN}",
                            LAB_PROJECT_ID: "${LAB_PROJECT_ID}",
                          },
                        },
                      },
                    },
                    null,
                    2,
                  )}
          </pre>
        </div>
      </div>

      {/* Skills Catalog */}
      {skills.length > 0 && (
        <div style={cardStyle} data-testid="mcp-skills-catalog">
          <h3 style={{ margin: "0 0 0.5rem" }}>2. 可用的 Skills over MCP</h3>
          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(250px, 1fr))", gap: "0.75rem" }}>
            {skills.map((sk) => (
              <div key={sk.id} style={{ border: "1px solid var(--border)", borderRadius: "8px", padding: "0.75rem" }} data-testid={`skill-card-${sk.id}`}>
                <strong>{sk.name}</strong>
                <div className="small muted">{sk.id} ｜ {sk.category}</div>
                <p className="small" style={{ margin: "0.4rem 0" }}>{sk.description}</p>
                <div className="small muted">MCP Tools: {sk.mcp_tools.slice(0, 4).join(", ")}{sk.mcp_tools.length > 4 ? ` (+${sk.mcp_tools.length - 4})` : ""}</div>
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Skill 1: Question Generation */}
      <div style={cardStyle} data-testid="skill-question-gen">
        <h3 style={{ margin: "0 0 0.5rem" }}>3. Skill：產生題目流水線（doc-eval-question-gen）</h3>
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(200px, 1fr))", gap: "0.5rem" }}>
          <div>
            <label htmlFor="mcp-pdf-file" style={{ display: "block" }}>選擇 PDF（base64 上傳）</label>
            <input id="mcp-pdf-file" type="file" accept="application/pdf" onChange={(e) => setPdfFile(e.target.files?.[0] ?? null)} />
          </div>
          <div>
            <label htmlFor="mcp-doc-logical-id" style={{ display: "block" }}>文件 Logical ID</label>
            <input id="mcp-doc-logical-id" type="text" value={docLogicalId} onChange={(e) => setDocLogicalId(e.target.value)} style={{ width: "100%" }} />
          </div>
          <div>
            <label htmlFor="mcp-document-id" style={{ display: "block" }}>Document ID (UUID)</label>
            <input id="mcp-document-id" type="text" value={documentId} onChange={(e) => setDocumentId(e.target.value)} style={{ width: "100%" }} />
          </div>
          <div>
            <label htmlFor="mcp-bench-logical-id" style={{ display: "block" }}>Benchmark Logical ID</label>
            <input id="mcp-bench-logical-id" type="text" value={benchLogicalId} onChange={(e) => setBenchLogicalId(e.target.value)} style={{ width: "100%" }} />
          </div>
          <div>
            <label htmlFor="mcp-question-count" style={{ display: "block" }}>目標題數</label>
            <input id="mcp-question-count" type="number" min={1} max={1000} value={questionCount} onChange={(e) => setQuestionCount(Number(e.target.value) || 1)} style={{ width: "100%" }} />
          </div>
          <div>
            <label htmlFor="mcp-model-name" style={{ display: "block" }}>模型名稱</label>
            <input id="mcp-model-name" type="text" value={modelName} onChange={(e) => setModelName(e.target.value)} style={{ width: "100%" }} />
          </div>
        </div>

        {workspace && workspace.documents.length > 0 && (
          <p className="small muted" style={{ marginTop: "0.4rem" }}>
            工作區已有文件：{workspace.documents.map((d) => `${d.logical_id} (${d.id.slice(0, 8)}…)`).join("、")}
          </p>
        )}

        <div style={{ display: "flex", gap: "0.45rem", flexWrap: "wrap", marginTop: "0.75rem" }}>
          <button type="button" style={btnSecondary} disabled={genBusy || !pdfFile} onClick={() => void runUploadPdf()}>
            上傳 PDF (MCP)
          </button>
          <button type="button" style={btnSecondary} disabled={genBusy || !documentId.trim()} onClick={() => void runParsePdf()}>
            解析 PDF (MCP)
          </button>
          <button type="button" style={btnSecondary} disabled={genBusy || !parseJobId.trim()} onClick={() => void runCheckParseJob()}>
            查解析進度
          </button>
          <button type="button" style={btnSecondary} disabled={genBusy || !documentId.trim()} onClick={() => void runCreateAndPlan()}>
            建立並規劃題庫
          </button>
          <button type="button" style={btnSecondary} disabled={genBusy} onClick={() => void runEstimate("generate")}>
            預估出題費用
          </button>
          <button type="button" style={btnPrimary} disabled={genBusy} onClick={() => void runGenerate()}>
            觸發產生題目 (MCP)
          </button>
          <button type="button" style={btnSecondary} disabled={genBusy} onClick={() => void runGenProgress()}>
            查出題進度
          </button>
          <button type="button" style={btnSecondary} disabled={genBusy} onClick={() => void runValidate()}>
            觸發自動驗題
          </button>
          <button type="button" style={btnSecondary} disabled={genBusy} onClick={() => void runFreeze()}>
            凍結題庫
          </button>
        </div>

        {genError && <div role="alert" className="box box-error" data-testid="mcp-gen-error">{genError}</div>}
        {genOutput && (
          <pre data-testid="mcp-gen-output" style={{ background: "#eef1f7", padding: "0.6rem", borderRadius: "8px", overflowX: "auto", fontSize: "0.82rem", marginTop: "0.5rem" }}>
            {JSON.stringify(genOutput, null, 2)}
          </pre>
        )}
      </div>

      {/* Skill 2: Answer Submission & Scoring */}
      <div style={cardStyle} data-testid="skill-answer-score">
        <h3 style={{ margin: "0 0 0.5rem" }}>4. Skill：答案解析與評分系統（doc-eval-answer-score）</h3>
        <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(180px, 1fr))", gap: "0.5rem" }}>
          <div>
            <label htmlFor="mcp-score-bench" style={{ display: "block" }}>已凍結 Benchmark</label>
            <input id="mcp-score-bench" type="text" value={scoreLogicalId} onChange={(e) => setScoreLogicalId(e.target.value)} style={{ width: "100%" }} />
          </div>
          <div>
            <label htmlFor="mcp-score-rev" style={{ display: "block" }}>Revision</label>
            <input id="mcp-score-rev" type="number" min={1} value={scoreRevision} onChange={(e) => setScoreRevision(Number(e.target.value) || 1)} style={{ width: "100%" }} />
          </div>
          <div>
            <label htmlFor="mcp-method-name" style={{ display: "block" }}>方法名稱</label>
            <input id="mcp-method-name" type="text" value={methodName} onChange={(e) => setMethodName(e.target.value)} style={{ width: "100%" }} />
          </div>
          <div>
            <label htmlFor="mcp-method-version" style={{ display: "block" }}>方法版本</label>
            <input id="mcp-method-version" type="text" value={methodVersion} onChange={(e) => setMethodVersion(e.target.value)} style={{ width: "100%" }} />
          </div>
          <div>
            <label htmlFor="mcp-run-id" style={{ display: "block" }}>Run ID (UUID)</label>
            <input id="mcp-run-id" type="text" value={activeRunId} onChange={(e) => setActiveRunId(e.target.value)} placeholder="提交答案後自動填入" style={{ width: "100%" }} />
          </div>
        </div>

        <div style={{ marginTop: "0.6rem" }}>
          <label htmlFor="mcp-answers-jsonl" style={{ display: "block", fontWeight: 600 }}>
            答案檔內容（<code>lab-submission-1</code> JSONL）
          </label>
          <textarea
            id="mcp-answers-jsonl"
            rows={4}
            value={answersJsonl}
            onChange={(e) => setAnswersJsonl(e.target.value)}
            placeholder={'{"question_id":"q-1","status":"answered","answer":"...","sources":[{"page":1,"text":"..."}]}'}
            style={{ width: "100%", fontFamily: "monospace", fontSize: "0.85rem", padding: "0.5rem", borderRadius: "8px", border: "1px solid var(--border)" }}
          />
          <label className="small" style={{ display: "inline-flex", alignItems: "center", gap: "0.35rem", marginTop: "0.3rem" }}>
            <input type="checkbox" checked={acceptPartial} onChange={(e) => setAcceptPartial(e.target.checked)} />
            若部分行有誤，允許只匯入有效行（accept_partial）
          </label>
        </div>

        <div style={{ display: "flex", gap: "0.45rem", flexWrap: "wrap", marginTop: "0.6rem" }}>
          <button type="button" style={btnSecondary} disabled={scoreBusy} onClick={() => void runExportQuestions()}>
            匯出純題目檔 (MCP)
          </button>
          <button type="button" style={btnPrimary} disabled={scoreBusy || !methodName.trim()} onClick={() => void runSubmitAnswers(acceptPartial)}>
            提交答案並解析評分 (MCP)
          </button>
          <button type="button" style={btnSecondary} disabled={scoreBusy} onClick={() => void runBuiltIn("lab_run_baseline")}>
            執行詞彙 Baseline
          </button>
          <button type="button" style={btnSecondary} disabled={scoreBusy} onClick={() => void runBuiltIn("lab_run_answering_method")}>
            執行系統作答方法
          </button>
          <button type="button" style={btnSecondary} disabled={scoreBusy || !activeRunId.trim()} onClick={() => void runJudge(false)}>
            啟動語意 Judge
          </button>
          {eligibleErrors > 0 && (
            <button type="button" style={btnSecondary} disabled={scoreBusy} onClick={() => void runJudge(true)} data-testid="mcp-rejudge-errors">
              只重評出錯題（{eligibleErrors} 題）
            </button>
          )}
          <button type="button" style={btnSecondary} disabled={scoreBusy || !activeRunId.trim()} onClick={() => void runFetchResults()}>
            讀取評分結果
          </button>
          <button type="button" style={btnSecondary} disabled={scoreBusy || !activeRunId.trim()} onClick={() => void runFetchDetails()}>
            檢視逐題引文與詳情
          </button>
        </div>

        {scoreError && <div role="alert" className="box box-error" data-testid="mcp-score-error">{scoreError}</div>}
        {submissionProblems && submissionProblems.length > 0 && (
          <div className="box box-error" data-testid="mcp-submission-problems">
            <strong>答案檔格式問題（共 {submissionProblems.length} 處）：</strong>
            <ul style={{ margin: "0.25rem 0", paddingLeft: "1.2rem" }}>
              {submissionProblems.map((p, idx) => (
                <li key={`${p.line}-${p.code}-${idx}`}>第 {p.line} 行：{p.code}</li>
              ))}
            </ul>
            <button type="button" style={btnSecondary} onClick={() => void runSubmitAnswers(true)}>
              只匯入沒有問題的行
            </button>
          </div>
        )}

        {runResults && (
          <div style={{ marginTop: "0.75rem" }} data-testid="mcp-run-results">
            <strong>評分結果（Run {runResults.run_id}）</strong>
            <div className="table-wrap" style={{ marginTop: "0.35rem" }}>
              <table className="data-table">
                <thead>
                  <tr><th>指標</th><th>平均分數 (0–100)</th><th>已評分</th><th>不適用</th><th>待評分</th><th>錯誤</th></tr>
                </thead>
                <tbody>
                  {runResults.metrics.map((m) => (
                    <tr key={m.metric_name}>
                      <td>{m.metric_name}</td>
                      <td>{m.mean !== null ? m.mean.toFixed(1) : "尚未評分"}</td>
                      <td>{m.scored}</td>
                      <td>{m.not_applicable}</td>
                      <td>{m.pending}</td>
                      <td>{m.error}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {runResults.source_checks && (
              <p className="small muted" data-testid="mcp-source-checks">
                引文核對：共 {runResults.source_checks.total} 段，找到 {runResults.source_checks.found} 段、找不到 {runResults.source_checks.not_found} 段、無文字頁 {runResults.source_checks.page_without_text} 段（已從評分排除 {runResults.source_checks.excluded_from_judge} 段）。
              </p>
            )}
          </div>
        )}

        {/* Append-only correctness review form */}
        {activeRunId.trim() && (
          <div style={{ marginTop: "0.75rem", paddingTop: "0.75rem", borderTop: "1px solid var(--border)" }}>
            <strong>記錄覆核正確性（append-only）</strong>
            <div style={{ display: "flex", gap: "0.45rem", flexWrap: "wrap", alignItems: "center", marginTop: "0.35rem" }}>
              <input
                type="text"
                aria-label="覆核題號"
                value={reviewQuestionId}
                onChange={(e) => setReviewQuestionId(e.target.value)}
                placeholder="question_id (e.g. q-1)"
              />
              <input
                type="number"
                aria-label="覆核分數"
                min={0}
                max={100}
                value={reviewValue}
                onChange={(e) => setReviewValue(e.target.value)}
                style={{ width: "5.5rem" }}
              />
              <select aria-label="覆核類型" value={reviewKind} onChange={(e) => setReviewKind(e.target.value as "human" | "model_assisted")}>
                <option value="human">human（人工覆核）</option>
                <option value="model_assisted">model_assisted（模型協助）</option>
              </select>
              <input
                type="text"
                aria-label="覆核備註"
                value={reviewNote}
                onChange={(e) => setReviewNote(e.target.value)}
                placeholder="備註（選填）"
              />
              <button type="button" style={btnSecondary} disabled={scoreBusy || !reviewQuestionId.trim()} onClick={() => void runSubmitReview()}>
                送出覆核 (MCP)
              </button>
            </div>
          </div>
        )}

        {exportedQuestions && (
          <pre data-testid="mcp-exported-questions" style={{ background: "#eef1f7", padding: "0.6rem", borderRadius: "8px", overflowX: "auto", fontSize: "0.82rem", marginTop: "0.5rem" }}>
            {JSON.stringify(exportedQuestions, null, 2)}
          </pre>
        )}
        {submissionDetails && (
          <pre data-testid="mcp-submission-details" style={{ background: "#eef1f7", padding: "0.6rem", borderRadius: "8px", overflowX: "auto", fontSize: "0.82rem", marginTop: "0.5rem" }}>
            {JSON.stringify(submissionDetails, null, 2)}
          </pre>
        )}
        {scoreOutput && (
          <pre data-testid="mcp-score-output" style={{ background: "#eef1f7", padding: "0.6rem", borderRadius: "8px", overflowX: "auto", fontSize: "0.82rem", marginTop: "0.5rem" }}>
            {JSON.stringify(scoreOutput, null, 2)}
          </pre>
        )}
      </div>

      {/* MCP Tool Explorer & Call Trace */}
      <div style={cardStyle} data-testid="mcp-tool-explorer">
        <h3 style={{ margin: "0 0 0.5rem" }}>5. MCP Tool Explorer & 呼叫紀錄</h3>
        <div style={{ display: "flex", gap: "0.5rem", flexWrap: "wrap", alignItems: "center" }}>
          <label htmlFor="mcp-tool-select">Tool：</label>
          <select id="mcp-tool-select" value={selectedTool} onChange={(e) => setSelectedTool(e.target.value)}>
            {(tools.length > 0 ? tools : [{ name: "lab_get_workspace", description: "", inputSchema: {} }]).map((t) => (
              <option key={t.name} value={t.name}>{t.name}</option>
            ))}
          </select>
          <button type="button" style={btnPrimary} onClick={() => void runExplorerTool()}>
            執行 MCP Tool
          </button>
        </div>
        <textarea
          aria-label="MCP Tool JSON 參數"
          rows={3}
          value={explorerArgs}
          onChange={(e) => setExplorerArgs(e.target.value)}
          style={{ width: "100%", marginTop: "0.45rem", fontFamily: "monospace", fontSize: "0.85rem", padding: "0.5rem", borderRadius: "8px", border: "1px solid var(--border)" }}
        />
        {explorerOut && (
          <pre data-testid="mcp-explorer-output" style={{ background: "#eef1f7", padding: "0.6rem", borderRadius: "8px", overflowX: "auto", fontSize: "0.82rem", marginTop: "0.5rem" }}>
            {explorerOut}
          </pre>
        )}
        {trace.length > 0 && (
          <ul className="small muted" style={{ marginTop: "0.5rem", paddingLeft: "1.2rem" }} data-testid="mcp-call-trace">
            {trace.map((item) => (
              <li key={item.id}>
                [{item.at}] <code>{item.tool}</code> — {item.ok ? "成功" : `失敗：${item.summary}`}
              </li>
            ))}
          </ul>
        )}
      </div>
      </details>
    </section>
  );
}
