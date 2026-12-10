---
id: doc-eval-answer-score
name: Document QA Answer Submission & Scoring (Skills over MCP)
description: Export frozen questions, generate or submit lab-submission-1 JSONL answers, verify quotes against the parsed PDF, run semantic judge and error-only re-judge, and record reviewed correctness.
category: scoring
mcp_tools:
  - lab_export_questions
  - lab_get_submission_format
  - lab_submit_answers
  - lab_list_submissions
  - lab_get_judge_tasks
  - lab_submit_judge_verdicts
  - lab_run_baseline
  - lab_run_answering_method
  - lab_estimate_run
  - lab_start_judge_run
  - lab_get_job
  - lab_get_run_results
  - lab_get_submission_details
  - lab_compare_runs
  - lab_submit_run_reviews
  - lab_get_run_reviews
guardrails:
  - Never expose gold reference answers to the answering agent; only read lab_export_questions (contains_gold=false) before generating answers.
  - Every answered item must cite 1-based original PDF page numbers and exact copied passage text (at least 6 non-space chars); unverified quotes are excluded from the judge and penalized in citation precision.
  - On HTTP 422 submission_rejected, inspect error.details.report.problems by line number and fix malformed lines before retrying (or pass accept_partial=true only when explicitly approved).
  - Never average metrics into a single weighted total or hide pending/error counts; use lab_compare_runs for side-by-side comparison.
  - Judge scores and reviewed correctness are stored separately; lab_submit_run_reviews is append-only and never mutates question_scores.
steps:
  - Export participant-safe questions via lab_export_questions and inspect format rules via lab_get_submission_format.
  - Produce or collect answers in lab-submission-1 JSONL (or structured answers array) and submit via lab_submit_answers.
  - Inspect rule-based retrieval scores and quote verification (source_checks) via lab_get_run_results.
  - Fetch judge tasks via lab_get_judge_tasks(run_id=...), evaluate each task using your own CLI model following system_prompt & verdict_schema, and submit via lab_submit_judge_verdicts(run_id=..., judge_model="cli:<your-cli>", verdicts=[...]) (ZERO LAB_GEN_API_KEY required).
  - If rejudge_eligible_errors > 0, retry only eligible errors via lab_get_judge_tasks(run_id=..., judge_errors_only=true) + lab_submit_judge_verdicts(..., judge_errors_only=true). (Only use lab_estimate_run + lab_start_judge_run if explicitly asked to run the backend API-key worker.)
  - Inspect per-question answers, quote matches, and downgrades via lab_get_submission_details, compare runs via lab_compare_runs, and optionally record append-only reviews via lab_submit_run_reviews.
---

# Document QA Answer Submission & Scoring (Skills over MCP)

This Skill orchestrates **answering, submission parsing, quote verification, semantic judging, and score reviewing** on top of the `document-eval-playground-mcp` server.

## When to Use

Use this Skill after a benchmark is `frozen` to evaluate either an external agent/method (e.g., Claude Code, Codex, AGY, or a developer RAG pipeline) or the built-in reference methods.

## Workflow Steps

1. **Fetch Questions Without Gold**:
   - Call `lab_export_questions(logical_id=..., revision=1, format="json")` (contains `question_id`, `ordinal`, `question_text`, `language` only).
   - Call `lab_get_submission_format` if you need the exact `lab-submission-1` JSON schema.
2. **Generate or Collect Answers**:
   - Answer each question from the PDF, recording 1-based `page` numbers and exact copied `text` passages in `sources`.
   - Use `status: "abstained"` with `reason` when the PDF does not contain the answer.
3. **Submit & Parse Answers**:
   - Call `lab_submit_answers` with either `file_content` (JSONL) or `answers` (structured list) plus `method_name`.
   - The backend validates every line, verifies quotes against the parsed PDF pages, and immediately computes `recall_at_k`, `complete_at_k`, and `localization_precision`.
   - Alternatively, run built-in methods via `lab_run_baseline` or `lab_run_answering_method`.
4. **Run CLI-Native Semantic Judge (Zero API Key) & Re-judge Errors**:
   - **Default (No `LAB_GEN_API_KEY` required)**: Call `lab_get_judge_tasks(run_id=...)` to fetch the fixed `system_prompt`, `verdict_schema`, and per-question `tasks` (`user_prompt` with gold facts, answer, claims, and verified cited hits). Evaluate each task directly with your CLI agent's own reasoning (copying verbatim `answer_span` substrings from `<answer>` when marking `"stated"` or `"contradicted"`), then submit via `lab_submit_judge_verdicts(run_id=..., judge_model="cli:<claude|codex|agy>", verdicts=[...])`. The backend deterministically verifies spans/numbers/fact-scopes and records official `question_scores`.
   - Call `lab_get_run_results(run_id=...)` to inspect `metrics`, `source_checks`, and `judge.rejudge_eligible_errors`.
   - If `rejudge_eligible_errors > 0`, call `lab_get_judge_tasks(run_id=..., judge_errors_only=true)` and submit fixes via `lab_submit_judge_verdicts(..., judge_model="cli:<same-cli>", judge_errors_only=true)`.
   - *(Optional backend worker fallback)*: Only use `lab_estimate_run(phase="judge")` + `lab_start_judge_run` + `lab_get_job` when the server has `LAB_GEN_API_KEY` configured and remote worker execution is desired.
5. **Inspect Details, Compare & Review**:
   - Inspect per-question answers, matched/unmatched quotes, and score downgrades with `lab_get_submission_details(run_id=...)`.
   - Compare multiple methods side by side using `lab_compare_runs(run_ids=[...])`.
   - Record human or model-assisted correctness reviews via `lab_submit_run_reviews` (stored in `run_score_reviews`, never mutating judge rows) and read summaries via `lab_get_run_reviews`.
