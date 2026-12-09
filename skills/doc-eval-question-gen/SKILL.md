---
id: doc-eval-question-gen
name: Document QA Question Generation (Skills over MCP)
description: End-to-end PDF question generation, automated validation, owner review, freeze, and participant-safe export via LAB MCP tools.
category: generation
mcp_tools:
  - lab_get_workspace
  - lab_upload_document
  - lab_parse_document
  - lab_get_job
  - lab_create_benchmark
  - lab_plan_benchmark
  - lab_estimate_run
  - lab_generate_questions
  - lab_get_generation_progress
  - lab_validate_questions
  - lab_review_questions
  - lab_exclude_question
  - lab_freeze_benchmark
  - lab_export_questions
guardrails:
  - Never fabricate questions, answers, or evidence units; all artifacts are produced by the backend worker and stored in PostgreSQL.
  - Always run lab_estimate_run before lab_generate_questions or lab_validate_questions to confirm worst-case USD cost.
  - Never delete failed questions; record exclusions via lab_exclude_question with an explicit reason while validating.
  - Never share gold exports; use lab_export_questions (contains_gold=false) for answering methods and participants.
steps:
  - Inspect existing documents and benchmarks via lab_get_workspace.
  - Upload a text-based PDF via lab_upload_document and queue parsing via lab_parse_document, polling lab_get_job until succeeded.
  - Create a benchmark revision via lab_create_benchmark and pin the parse job via lab_plan_benchmark.
  - Estimate generation cost with lab_estimate_run(phase="generate"), then start lab_generate_questions and poll lab_get_generation_progress until job.status is succeeded or failed.
  - Estimate validation cost with lab_estimate_run(phase="validate"), run lab_validate_questions, and review verdicts with lab_review_questions.
  - Optionally exclude failing questions with lab_exclude_question, then freeze with lab_freeze_benchmark(compliance="partial").
  - Export participant-safe questions with lab_export_questions(format="json"|"jsonl").
---

# Document QA Question Generation (Skills over MCP)

This Skill orchestrates **question generation** on top of the `document-eval-playground-mcp` server.

## When to Use

Use this Skill when Claude Code, Codex, AGY, or the React Web Frontend needs to turn a text-based PDF into a frozen, participant-safe QA benchmark.

## Workflow Steps

1. **Check Workspace**: Call `lab_get_workspace` to avoid re-uploading or re-parsing an existing PDF.
2. **Upload & Parse PDF**:
   - In local stdio MCP (`Claude Code`, `Codex`, `AGY`), pass `file_path` to `lab_upload_document`.
   - Over HTTP MCP (`Web Frontend`), pass `pdf_base64` to `lab_upload_document`.
   - Queue `lab_parse_document(document_id=...)` and poll `lab_get_job(job_id=...)` until `status == "succeeded"`.
3. **Create & Plan Benchmark**:
   - Call `lab_create_benchmark(document_version_id=...)`.
   - Call `lab_plan_benchmark(logical_id=..., revision=1)` to promote clean pages and build the material plan.
4. **Estimate & Generate Questions**:
   - Call `lab_estimate_run(logical_id=..., phase="generate", question_count=...)`.
   - Call `lab_generate_questions(logical_id=..., model=..., question_count=...)`.
   - Poll `lab_get_generation_progress(logical_id=...)` until `job.status == "succeeded"` or `"failed"` (note: the job state is nested under `job.status`, and the benchmark state is `benchmark_status`).
   - You can call `lab_generate_questions` again on a `validating` benchmark to top up to a higher `question_count`.
5. **Validate, Review & Exclude**:
   - Call `lab_estimate_run(logical_id=..., phase="validate")`, then `lab_validate_questions(logical_id=...)`.
   - Poll `lab_get_generation_progress(logical_id=...)` and inspect details via `lab_review_questions(logical_id=...)`.
   - If any question fails automated grounding checks, record an exclusion via `lab_exclude_question(logical_id=..., question_id=..., excluded=true, reason="...")`.
6. **Freeze & Export Questions-Only Package**:
   - Call `lab_freeze_benchmark(logical_id=..., compliance="partial")`.
   - Export questions without gold via `lab_export_questions(logical_id=..., format="jsonl")`.
