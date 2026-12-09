# 文件問答評測 Playground（Skills over MCP + Web UI）

本專案是一套用於 **PDF 文件問答出題、自動化驗證、外部系統作答提交、逐行引文查證與語義裁判評分** 的評測平台，採用 **Skills over MCP（Model Context Protocol `2025-03-26`）** 架構：

- **同一組核心工具與流程規範**：後端提供 FastAPI `POST /api/v1/mcp` 與 stdio 啟動腳本 [`scripts/mcp-server.sh`](scripts/mcp-server.sh)，共 **29 個型別化 MCP 工具**（含 MCP `annotations` 唯讀／寫入／破壞性提示）、MCP Resources（`lab://skills`、`lab://skills/{skill_id}`、`lab://submission-format`、`lab://workspace`）與 MCP Prompts。
- **可攜式 Skills（`skills/*/SKILL.md`）**：
  - [`doc-eval-question-gen`](skills/doc-eval-question-gen/SKILL.md)：PDF 上傳 → 解析 → 建立題庫 → 費用預估 → 出題 → 驗證 → 凍結 → 去 gold 匯出。
  - [`doc-eval-answer-score`](skills/doc-eval-answer-score/SKILL.md)：純題目匯出 → `lab-submission-1` JSONL 作答提交與引文核對 → 規則評分 / 語義裁判（支援 `judge_errors_only` 錯題重判）→ 人工／輔助覆核紀錄。
  - [`doc-eval-workspace`](skills/doc-eval-workspace/SKILL.md)：就緒檢查、專案狀態回復與工作排程查詢／取消。
- **多端互通**：可由 **Claude Code CLI**、**Codex CLI**、**AGY（Antigravity）** 透過 MCP 呼叫，亦可直接在 **React 前端 Web UI** 的 **MCP & Skills** 分頁觸發整套流程。

---

## 一、快速啟動（後端 API + Web 前端）

### 1. 啟動開發環境（Docker / DB / API / UI）

```bash
# 啟動示範堆疊並取得 dev Bearer Token 與 Project UUID
scripts/demo.sh ui
```

或手動分別啟動 API 與前端（前端 Vite dev server 會將 `/api/*` 代理至 `LAB_API_URL`，預設 `http://127.0.0.1:8000`）：

```bash
# 終端機 1：啟動後端 API
PYTHONPATH=services/mcp:services/api:contracts:db \
  uvicorn --factory lab_api.main:create_app --host 127.0.0.1 --port 8000

# 終端機 2：啟動前端（預設 http://127.0.0.1:5173）
cd web && npm install && npm run dev
```

啟動後開啟瀏覽器前往 `http://127.0.0.1:5173`。

---

## 二、前端介面使用說明（Agent Eye 實機畫面導覽）

> 以下畫面皆透過 `agent-eye` 於本機實機瀏覽器驗證並擷取。

### 1. 主工作流程介面（工作流程分頁）

首頁上方顯示即時 API 就緒狀態與題目生成 Worker 狀態，提供 **工作流程**、**文件操作員** 與 **MCP & Skills** 三個分頁。在步驟 1 填入 `Bearer Token` 與 `Project ID (UUID)` 後，即可依序執行上傳、解析、出題、驗題、凍結與作答提交：

![主工作流程介面](docs/images/ui-workflow.png)

### 2. MCP & Skills 控制中心：連線狀態與 CLI 設定切換

切換至 **MCP & Skills** 分頁後，前端會自動向 `POST /api/v1/mcp` 發送 `initialize` 交握、載入所有 Tools 與 Skills，並直接提供 **Claude Code (`.mcp.json`)**、**Codex CLI**、**AGY (Antigravity)** 的連線設定範本可一鍵複製（範本僅含環境變數佔位符，不嵌入即時 Token）：

![MCP 連線狀態與 CLI 設定切換](docs/images/ui-mcp-tools-clients.png)

### 3. 前端觸發：產生題目流水線（`doc-eval-question-gen`）

填入 PDF 檔案（前端以 Base64 透過 `lab_upload_document` 上傳）或既有的 `Document ID (UUID)`，即可直接觸發解析 PDF、建立並規劃題庫、預估出題費用（`lab_estimate_run`）、觸發產生題目（`lab_generate_questions`）、查進度、觸發自動驗題與凍結題庫：

![產生題目流水線操作面板](docs/images/ui-mcp-question-gen.png)

### 4. 前端觸發：答案解析與評分系統（`doc-eval-answer-score`）

針對已凍結的 benchmark，可匯出純題目檔（不含 gold answers），貼入 `lab-submission-1` JSONL 答案內容後執行 **提交答案並解析評分 (MCP)**：

- 若部分行格式或引用有誤，系統會拒絕整個檔案並列出逐行問題；可勾選或點擊一鍵只匯入沒有問題的行（`accept_partial`）。
- 支援執行內建詞彙 Baseline（`lab_run_baseline`）、系統作答方法（`lab_run_answering_method`）、語義裁判（`lab_start_judge_run`）以及只針對錯誤題重判（`judge_errors_only=true`），並顯示逐題引文核對與各指標 0–100 分數。

![答案解析與評分操作面板](docs/images/ui-mcp-answer-score.png)

### 5. MCP Tool Explorer & 呼叫紀錄

最下方提供進階工具測試區，可直接從下拉選單選擇任意 MCP 工具（例如 `lab_get_skill`）並傳入 JSON 參數，即時檢視結構化回傳內容與下方呼叫追蹤紀錄（內建敏感 Token 自動遮罩）：

![MCP Tool Explorer 與執行結果](docs/images/ui-mcp-explorer.png)

---

## 三、在 Claude Code CLI / Codex CLI / AGY 使用

先設定環境變數（可從 `scripts/demo.sh ui` 取得 Dev Token 與 Project UUID）：

```bash
export LAB_API_URL="http://127.0.0.1:8000"
export LAB_API_TOKEN="<your-lab_act-token>"
export LAB_PROJECT_ID="<your-project-uuid>"
```

### 1. Claude Code CLI

專案根目錄已附 [`.mcp.json`](.mcp.json)，在專案目錄啟動 Claude Code 即可自動探索 `document-eval-playground` MCP Server：

```bash
claude
```

或使用非互動測試：

```bash
claude -p --mcp-config .mcp.json --strict-mcp-config \
  --allowedTools "mcp__document-eval-playground__*" \
  -- "列出可用的 Skills，並使用 lab_get_skill 讀取 doc-eval-question-gen 與 doc-eval-answer-score 流程。"
```

### 2. Codex CLI

建議使用底線名稱 `document_eval_playground` 註冊（避免部分 client 在讀取 resource 時因連字號與底線正規化差異產生名稱比對錯誤）：

```bash
codex mcp add document_eval_playground \
  --env LAB_API_URL=http://127.0.0.1:8000 \
  --env LAB_API_TOKEN="$LAB_API_TOKEN" \
  --env LAB_PROJECT_ID="$LAB_PROJECT_ID" \
  -- /path/to/repo/scripts/mcp-server.sh
```

> 本專案所有 29 個 MCP 工具皆已依 MCP `2025-03-26` 規範附上 `annotations`（`readOnlyHint` / `destructiveHint` / `idempotentHint`）：因此唯讀工具（`lab_list_skills`、`lab_get_skill`、`lab_health_status`、`lab_get_workspace` 等）在 Codex CLI 即使預設 `approval=never` 也能免確認直接執行；而寫入／破壞性工具（如觸發產生題目或凍結題庫）在非互動模式執行時，可依需求在該工具設定 `approval_mode="approve"`。

### 3. AGY (Antigravity)

在 AGY 的 `mcp_config.json` 中加入：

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

或直接透過 HTTP 連線 `POST http://127.0.0.1:8000/api/v1/mcp`（需帶 `Authorization: Bearer $LAB_API_TOKEN`）。

---

## 四、標準工作流對照表

| 任務目標 | 對應 Skill | 關鍵 MCP 工具 |
|---|---|---|
| 檢查就緒狀態與既有資料 | `doc-eval-workspace` | `lab_health_status`, `lab_get_workspace`, `lab_list_skills`, `lab_get_skill`, `lab_get_job` |
| PDF 解析與產生題目 | `doc-eval-question-gen` | `lab_upload_document` → `lab_parse_document` → `lab_create_benchmark` → `lab_plan_benchmark` → `lab_estimate_run` → `lab_generate_questions` → `lab_validate_questions` → `lab_freeze_benchmark` → `lab_export_questions` |
| 作答提交、解析與評分 | `doc-eval-answer-score` | `lab_export_questions` → `lab_get_submission_format` → `lab_submit_answers`（或 `lab_run_baseline` / `lab_run_answering_method`）→ `lab_start_judge_run` → `lab_get_run_results` → `lab_get_submission_details` → `lab_submit_run_reviews` |

---

## 五、延伸閱讀

- [Skills over MCP 架構與安全邊界說明](docs/MCP_AND_SKILLS.md)
- [開發與交付流程](docs/DEVELOPMENT.md)
- [測試與驗證指令](docs/TESTING.md)
- [規格書 SPEC v0.1](docs/document-seperater-playground_SPEC_v0.1.md)
