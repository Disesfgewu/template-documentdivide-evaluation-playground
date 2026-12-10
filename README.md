# 文件問答評測 Playground（Skills over MCP + Web 自動控制中心）

本專案已將 **PDF 文件問答出題、自動化驗證、外部系統作答提交、逐行引文查證與語義裁判評分** 完整封裝為 **Skills over MCP（Model Context Protocol `2025-03-26`）**：

- **不需要使用者手動撰寫或上傳 MCP / Skills**：專案內建 `scripts/mcp-server.sh`、`POST /api/v1/mcp`、35 個型別化 MCP 工具（附標準 `annotations`）與 3 套核心 Workflow Skills（[`doc-eval-question-gen`](skills/doc-eval-question-gen/SKILL.md)、[`doc-eval-answer-score`](skills/doc-eval-answer-score/SKILL.md)、[`doc-eval-workspace`](skills/doc-eval-workspace/SKILL.md)）。
- **整條流水線免後端 API Key、直接用本地 CLI Agent 執行**：從出題（`lab_get_generation_tasks` + `lab_submit_generated_questions`）、驗證（`lab_get_validation_tasks` + `lab_submit_validation_verdicts`）到 Judge 評分（`lab_get_judge_tasks` + `lab_submit_judge_verdicts`），預設皆可直接由本機登入的 **Claude Code / Codex / AGY** 完成（後端仍以確定性程式嚴格把關歸因、合約與分數推導），完全不需設定 `LAB_GEN_API_KEY`。
- **前端一鍵安裝、自動呼叫本地 CLI、自動產出報表**：使用者只需開啟 Web 前端的 **MCP & Skills** 控制中心，點選「**一鍵安裝 MCP**」自動註冊本機 **Claude Code / Codex / AGY** CLI，上傳 PDF 或答案檔即可由後端安全驅動本地 CLI 自動跑完整套出題與評分流水線，並在報表中心直接檢視或下載 Markdown / JSON 評分報告。

---

## 一、快速啟動（後端 API + Web 前端）

```bash
# 方式 1：啟動示範堆疊並取得 dev Bearer Token 與 Project UUID
scripts/demo.sh ui
```

或手動分別啟動 API 與前端（Vite dev server 會將 `/api/*` 代理至 `LAB_API_URL`，預設 `http://127.0.0.1:8000`）：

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

首頁提供系統與 Worker 就緒檢查、以及完整的步驟式評測介面：

![主工作流程介面](docs/images/ui-workflow.png)

### 2. 本地 CLI 偵測與一鍵安裝 MCP（Claude Code / Codex / AGY）

切換至 **MCP & Skills** 分頁後，系統會自動透過 `GET /api/v1/cli-runner/status` 偵測本機已安裝的 **Claude Code**、**Codex CLI**、**AGY CLI** 與其 MCP 註冊狀態，同時完成 `POST /api/v1/mcp` 交握。填入 `Bearer Token` 與 `Project ID (UUID)` 後，點擊各卡片的「**一鍵安裝 MCP**」即可將本專案封裝的 MCP Server 自動註冊進對應 CLI（設定檔只含環境變數佔位符，不寫入明文 Token）：

![本地 CLI 偵測與一鍵安裝 MCP](docs/images/ui-mcp-tools-clients.png)

### 3. 上傳檔案並一鍵自動呼叫本地 CLI 執行

選擇要驅動的本地 CLI（Claude Code / Codex / AGY）與工作流（**一條龍：PDF 上傳 → 出題 → 作答評分報告**、**產生題目流水線**、或**答案解析與評分**），選擇 PDF 或填入 `lab-submission-1` JSONL 答案內容後，點擊「**一鍵啟動本地 CLI 自動執行**」：

- 若附帶 PDF 或答案內容，前端會先透過 MCP（`lab_upload_document` / `lab_submit_answers`）上傳，再由後端 `POST /api/v1/cli-runner/runs` 以白名單 + env 隔離方式啟動本地 CLI，即時顯示經過 secret 遮罩的執行日誌，並支援隨時取消執行：

![上傳檔案並自動呼叫本地 CLI 執行](docs/images/ui-mcp-question-gen.png)

### 4. 評測報表與評分報告中心

輸入或自動帶入 `Run ID (UUID)`，點擊「**載入評分報告**」（`GET /api/v1/runs/{run_id}/report`）即可檢視各指標獨立 0–100 分數卡片（不將多指標平均為單一假總分）、引文查證統計、語義裁判摘要與人工覆核對照，並支援一鍵下載 **Markdown 報表**（`?format=markdown`）或 **JSON 報告**：

![評測報表與評分報告中心](docs/images/ui-mcp-answer-score.png)

### 5. 進階開發者模式（可折疊）

最下方的折疊區塊保留了手動 CLI 設定範本、單步 Skills 按鈕與 **MCP Tool Explorer**（例如直接執行 `lab_get_skill` 查看 `SKILL.md` 內容與工具呼叫追蹤紀錄）：

![進階 MCP Tool Explorer 與執行結果](docs/images/ui-mcp-explorer.png)

---

## 三、本機 CLI 直接使用說明（非前端模式）

若想直接在終端機與本專案 MCP Server 互動，可先設定環境變數（由 `scripts/demo.sh ui` 取得）：

```bash
export LAB_API_URL="http://127.0.0.1:8000"
export LAB_API_TOKEN="<your-lab_act-token>"
export LAB_PROJECT_ID="<your-project-uuid>"
```

- **Claude Code CLI**（自動讀取根目錄 [`.mcp.json`](.mcp.json)）：
  ```bash
  claude -p --mcp-config .mcp.json --strict-mcp-config \
    --allowedTools "mcp__document-eval-playground__*" \
    -- "呼叫 lab_get_skill(skill_id='doc-eval-question-gen') 並執行出題與評分流程。"
  ```
- **Codex CLI**（可直接由前端「一鍵安裝 MCP」，或執行以下指令）：
  ```bash
  codex mcp add document_eval_playground \
    --env LAB_API_URL=http://127.0.0.1:8000 \
    --env LAB_API_TOKEN="$LAB_API_TOKEN" \
    --env LAB_PROJECT_ID="$LAB_PROJECT_ID" \
    -- /path/to/repo/scripts/mcp-server.sh
  ```
  > 本專案 29 個 MCP 工具皆附 MCP `2025-03-26` `annotations`；唯讀工具標記 `readOnlyHint: true`，因此 Codex CLI 即使於 `approval=never` 模式亦可免確認呼叫 `lab_list_skills`、`lab_get_skill`、`lab_estimate_run`、`lab_get_run_results` 等唯讀工具。
- **AGY CLI**：
  ```bash
  agy mcp add --env LAB_API_URL=http://127.0.0.1:8000 --env LAB_API_TOKEN="$LAB_API_TOKEN" --env LAB_PROJECT_ID="$LAB_PROJECT_ID" document_eval_playground -- /path/to/repo/scripts/mcp-server.sh
  ```

---

## 四、標準工作流對照表

| 任務目標 | 對應 Skill | 關鍵 MCP 工具與 API |
|---|---|---|
| 本地 CLI 安裝與執行 | `cli_runner` | `GET /api/v1/cli-runner/status` → `POST /api/v1/cli-runner/install-mcp` → `POST /api/v1/cli-runner/runs` |
| PDF 解析與產生題目 | `doc-eval-question-gen` | `lab_upload_document` → `lab_parse_document` → `lab_create_benchmark` → `lab_plan_benchmark` → `lab_estimate_run` → `lab_generate_questions` → `lab_validate_questions` → `lab_freeze_benchmark` → `lab_export_questions` |
| 作答提交、解析與評分 | `doc-eval-answer-score` | `lab_export_questions` → `lab_get_submission_format` → `lab_submit_answers`（或 `lab_run_baseline` / `lab_run_answering_method`）→ `lab_start_judge_run` → `lab_get_run_results` → `GET /api/v1/runs/{run_id}/report` |

---

## 五、延伸閱讀

- [Skills over MCP 架構與安全邊界說明](docs/MCP_AND_SKILLS.md)
- [開發與交付流程](docs/DEVELOPMENT.md)
- [測試與驗證指令](docs/TESTING.md)
- [規格書 SPEC v0.1](docs/document-seperater-playground_SPEC_v0.1.md)
