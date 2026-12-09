#!/usr/bin/env bash
# Launch the LAB MCP server over stdio for Claude Code, Codex, and AGY.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PYTHONPATH="${ROOT}/services/mcp:${ROOT}/services/api:${ROOT}/contracts:${ROOT}/db${PYTHONPATH:+:${PYTHONPATH}}"
exec python3 -m lab_mcp --transport stdio "$@"
