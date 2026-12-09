---
id: doc-eval-workspace
name: Document QA Workspace & Diagnostics (Skills over MCP)
description: Check API/worker health, resume existing documents/benchmarks/uploads, inspect background jobs, and cancel stalled jobs via LAB MCP tools.
category: workspace
mcp_tools:
  - lab_health_status
  - lab_get_workspace
  - lab_list_skills
  - lab_get_skill
  - lab_list_submissions
  - lab_get_job
  - lab_cancel_job
guardrails:
  - Always check lab_health_status before queueing model jobs so missing worker or database issues are surfaced honestly.
  - Never assume a queued job succeeded; poll lab_get_job until status is succeeded, failed, or cancelled.
steps:
  - Call lab_health_status to verify API readiness, database status, and generation-worker availability.
  - Call lab_get_workspace to list existing documents, parse jobs, benchmark revisions, and upload counts.
  - Use lab_get_job to inspect active or failed job transitions and parse progress, or lab_cancel_job to stop an active job.
---

# Document QA Workspace & Diagnostics (Skills over MCP)

Use this Skill to orient an agent or operator at the start of a session, recover in-progress work across restarts, or troubleshoot stalled background jobs.

## Workflow Steps

1. Call `lab_health_status` to check `/readyz` and generation-worker status.
2. Call `lab_get_workspace` to inspect the latest 200 documents and benchmarks in the project.
3. For any frozen benchmark, call `lab_list_submissions` to view existing runs and judge states.
4. For any active `job_id`, call `lab_get_job` to inspect stage, attempt, and transitions (or `lab_cancel_job` to cancel).
