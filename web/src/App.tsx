import { useEffect, useState } from "react";
import { fetchApiStatus, type ApiStatus, type GenerationStatus } from "./status";
import { DocumentOperator } from "./DocumentOperator";
import { McpSkillsPanel } from "./McpSkillsPanel";
import { Workflow } from "./Workflow";

export function App({
  load = fetchApiStatus,
  fetchFn = fetch,
  triggerSave,
  initialTab = "workflow",
}: {
  load?: () => Promise<ApiStatus>;
  fetchFn?: typeof fetch;
  triggerSave?: (blob: Blob, filename: string) => void;
  initialTab?: "operator" | "workflow" | "mcp";
}) {
  const [status, setStatus] = useState<ApiStatus>({ kind: "loading" });
  const [activeTab, setActiveTab] = useState<"operator" | "workflow" | "mcp">(initialTab);

  useEffect(() => {
    let alive = true;
    load()
      .catch((): ApiStatus => ({ kind: "error", message: "讀取狀態時發生錯誤" }))
      .then((s) => {
        if (alive) setStatus(s);
      });
    return () => {
      alive = false;
    };
  }, [load]);

  return (
    <main className="app">
      <header className="app-header">
        <h1>文件問答評測 Playground</h1>
        <p className="sub">上傳一份 PDF，自動出題、驗題，再看不同方法答得怎麼樣。</p>
        <StatusView status={status} />
      </header>

      <nav className="tabs" aria-label="主要分頁">
        <button type="button" className="tab" aria-pressed={activeTab === "workflow"} onClick={() => setActiveTab("workflow")}>
          工作流程
        </button>
        <button type="button" className="tab" aria-pressed={activeTab === "operator"} onClick={() => setActiveTab("operator")}>
          文件操作員
        </button>
        <button type="button" className="tab" aria-pressed={activeTab === "mcp"} onClick={() => setActiveTab("mcp")}>
          MCP &amp; Skills
        </button>
      </nav>

      {activeTab === "operator" ? (
        <DocumentOperator fetchFn={fetchFn} triggerSave={triggerSave} />
      ) : activeTab === "mcp" ? (
        <McpSkillsPanel fetchFn={fetchFn} />
      ) : (
        <Workflow fetchFn={fetchFn} />
      )}

      <section aria-label="尚未接入的功能" className="scope-note">
        <strong>目前範圍：</strong>
        只處理文字型 PDF；分數由程式與同一家模型產生，屬暫定結果，人工審查尚未進行。
        方法比較、執行軌跡（trace）與 PDF 高亮畫面還沒有實作。畫面不會顯示任何假資料或假進度。
      </section>
    </main>
  );
}

function StatusView({ status }: { status: ApiStatus }) {
  switch (status.kind) {
    case "loading":
      return <p role="status" className="status-pill">檢查中…</p>;
    case "error":
      return <p role="alert" className="status-pill bad">{status.message}</p>;
    case "ready":
    case "not_ready":
      return (
        <div>
          <p role="status" className={`status-pill ${status.kind === "ready" ? "ok" : "bad"}`}>
            {status.kind === "ready" ? "API 就緒" : "API 未就緒"}
          </p>
          {renderGenerationStatus(status.generation)}
          <details className="status-detail">
            <summary>各項檢查</summary>
            <ul>
              {Object.entries(status.checks).map(([name, c]) => (
                <li key={name}>
                  {name}：{c.ok ? "正常" : "失敗"} — {c.detail}
                </li>
              ))}
              <li>provider_mode（API 服務的舊設定，出題流程不使用）：{status.providerMode}</li>
            </ul>
          </details>
        </div>
      );
  }
}

function renderGenerationStatus(generation: GenerationStatus) {
  if (generation.state === "worker_running") {
    const host = generation.providerHost ?? "";
    const modelPart = generation.model !== null ? `，上次呼叫 ${generation.model}` : "";
    return (
      <p data-testid="generation-status">
        {`題目生成：真實模型（${host}）${modelPart}`}
      </p>
    );
  }
  if (generation.state === "no_worker") {
    return (
      <p
        data-testid="generation-status"
        title={generation.detail ? generation.detail : undefined}
      >
        題目生成：沒有可用的出題 worker（沒有 API key 時它不會啟動），模型步驟會失敗
      </p>
    );
  }
  return <p data-testid="generation-status">題目生成：狀態未知</p>;
}
