"""Stdio and standalone HTTP runners for the LAB MCP server."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional, TextIO

from .client import LabApiClient
from .protocol import McpServer, is_allowed_origin
from .skills_registry import SkillRegistry

MAX_HTTP_BODY_BYTES = 32 * 1024 * 1024


async def run_stdio_stream(
    server: McpServer,
    stdin: TextIO = sys.stdin,
    stdout: TextIO = sys.stdout,
) -> int:
    """Read newline-delimited JSON-RPC 2.0 requests from stdin and write responses to stdout."""
    for raw_line in stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            err = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
            stdout.write(json.dumps(err, ensure_ascii=False) + "\n")
            stdout.flush()
            continue
        response = await server.handle_request(payload)
        if response is not None:
            stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            stdout.flush()
    return 0


def _extract_bearer(header_value: Optional[str]) -> Optional[str]:
    if not header_value:
        return None
    parts = header_value.strip().split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
        return parts[1].strip()
    return None


def run_http_server(server: McpServer, host: str, port: int) -> int:
    """Serve MCP JSON-RPC 2.0 over HTTP POST /mcp (and /api/v1/mcp)."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            sys.stderr.write("[lab-mcp] " + (format % args) + "\n")

        def _send_json(self, status: int, body: Optional[dict | list], extra_headers: Optional[dict[str, str]] = None) -> None:
            if body is None:
                self.send_response(status)
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                return
            encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(encoded)

        def _check_origin(self) -> bool:
            if is_allowed_origin(self.headers.get("Origin"), self.headers.get("Host")):
                return True
            self._send_json(403, {"jsonrpc": "2.0", "id": None, "error": {"code": -32000, "message": "Forbidden Origin"}})
            return False

        def do_GET(self) -> None:  # noqa: N802
            if not self._check_origin():
                return
            path = self.path.split("?", 1)[0].rstrip("/")
            if path == "/healthz":
                self._send_json(200, {"status": "ok"})
            elif path in ("/mcp", "/api/v1/mcp"):
                self._send_json(405, {"error": "method_not_allowed", "message": "SSE stream not supported; use POST"}, extra_headers={"Allow": "POST"})
            else:
                self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:  # noqa: N802
            if not self._check_origin():
                return
            if self.path.split("?", 1)[0].rstrip("/") not in ("/mcp", "/api/v1/mcp"):
                self._send_json(404, {"error": "not_found"})
                return
            raw_len = self.headers.get("Content-Length", "0")
            if not raw_len.isdigit():
                self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Missing Content-Length"}})
                return
            length = int(raw_len)
            if length <= 0 or length > MAX_HTTP_BODY_BYTES:
                self._send_json(413, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Payload too large"}})
                return
            raw_body = self.rfile.read(length)
            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                return
            token = _extract_bearer(self.headers.get("Authorization"))
            proj = (self.headers.get("X-Project-Id") or self.headers.get("X-Lab-Project-Id") or "").strip() or None
            response = asyncio.run(server.handle_request(payload, token=token, default_project_id=proj))
            if response is None:
                self._send_json(202, None)
            else:
                self._send_json(200, response)

    httpd = ThreadingHTTPServer((host, port), Handler)
    sys.stderr.write(f"[lab-mcp] HTTP MCP server listening on http://{host}:{port}/mcp\n")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="lab_mcp", description="MCP server for document-seperater-playground")
    parser.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--api-url", default=None, help="LAB API base URL (default: LAB_API_URL or http://127.0.0.1:8000)")
    parser.add_argument("--skills-dir", default=None, help="Directory containing <skill>/SKILL.md packages")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    is_stdio = args.transport == "stdio"
    client = LabApiClient(
        base_url=args.api_url,
        allow_local_files=is_stdio,
        allow_env_token=is_stdio,
    )
    skills = SkillRegistry(skills_dir=args.skills_dir)
    server = McpServer(client=client, skills=skills)
    if args.transport == "stdio":
        return asyncio.run(run_stdio_stream(server))
    return run_http_server(server, args.host, args.port)
