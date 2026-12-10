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
  - lab_get_generation_tasks
  - lab_submit_generated_questions
  - lab_get_validation_tasks
  - lab_submit_validation_verdicts
  - lab_review_questions
  - lab_exclude_question
  - lab_freeze_benchmark
  - lab_export_questions
  - lab_estimate_run
  - lab_generate_questions
  - lab_get_generation_progress
  - lab_validate_questions
guardrails:
  - Never fabricate evidence units, PDF hashes, or skip contract checks; CLI-generated questions MUST be submitted via lab_submit_generated_questions so PostgreSQL stores validated contracts, attribution, and gold answers.
  - Prefer CLI-native generation & validation (lab_get_generation_tasks -> lab_submit_generated_questions -> lab_get_validation_tasks -> lab_submit_validation_verdicts) so ZERO LAB_GEN_API_KEY is needed; only use lab_estimate_run + lab_generate_questions/lab_validate_questions when using the server-side worker.
  - Never delete failed questions; record exclusions via lab_exclude_question with an explicit reason while validating.
  - Never share gold exports; use lab_export_questions (contains_gold=false) for answering methods and participants.
steps:
  - Inspect existing documents and benchmarks via lab_get_workspace.
  - Upload a text-based PDF via lab_upload_document and queue parsing via lab_parse_document, polling lab_get_job until succeeded.
  - Create a benchmark revision via lab_create_benchmark and pin the parse job via lab_plan_benchmark.
  - Fetch prompts via lab_get_generation_tasks, generate faithful questions & facts strictly grounded in each prompt's shown units, and submit via lab_submit_generated_questions(generator_model="cli:<your-cli>", replies=[...]) (ZERO LAB_GEN_API_KEY required).
  - Fetch validation prompts via lab_get_validation_tasks, verify supported/answerable_from_evidence/needs_outside_context, submit via lab_submit_validation_verdicts(validator_model="cli:<your-cli>", verdicts=[...]), and inspect via lab_review_questions.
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
4. **CLI-Native Question Generation (Zero API Key)**:
   - **Default (No `LAB_GEN_API_KEY` required)**: Call `lab_get_generation_tasks(logical_id=..., revision=1, question_count=...)` to obtain `system_prompts`, `reply_schemas`, and per-task `user_prompt` blocks containing promoted clean units.
   - Generate faithful JSON replies grounded strictly in each task's `<unit>` blocks (never mention page numbers in question text) and submit via `lab_submit_generated_questions(logical_id=..., generator_model="cli:<claude|codex|agy>", replies=[...])`. You can call `lab_get_generation_tasks` + `lab_submit_generated_questions` again on a `validating` benchmark to top up remaining shortfall.
   - *(Optional server-worker fallback)*: Only call `lab_estimate_run(phase="generate")` + `lab_generate_questions` and poll `lab_get_generation_progress` until `job.status == "succeeded"` or `"failed"` if `LAB_GEN_API_KEY` is configured on a running worker.
5. **CLI-Native Validation, Review & Exclude**:
   - **Default (Zero API Key)**: Call `lab_get_validation_tasks(logical_id=..., revision=1)`, evaluate each question (`supported`, `answerable_from_evidence`, `needs_outside_context`), submit via `lab_submit_validation_verdicts(logical_id=..., validator_model="cli:<claude|codex|agy>", verdicts=[...])`, and inspect verdicts via `lab_review_questions(logical_id=...)`.
   - If any question fails automated grounding checks, record an exclusion via `lab_exclude_question(logical_id=..., question_id=..., excluded=true, reason="...")`.
   - *(Optional server-worker fallback)*: `lab_estimate_run(phase="validate")` + `lab_validate_questions`.
6. **Freeze & Export Questions-Only Package**:
   - Call `lab_freeze_benchmark(logical_id=..., compliance="partial")`.
   - Export questions without gold via `lab_export_questions(logical_id=..., format="jsonl")`.
