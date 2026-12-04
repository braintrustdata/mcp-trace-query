"""Expose the benchmark's read-only MCP tools and count their responses."""

import json
import secrets
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

from mcp_tools import rpc_response
from tau2_mcp_run import connection, payload_bytes, scope


@contextmanager
def measured_endpoint(source):
    upstream, names, credentials = connection(source)
    headers = {key: credentials[name] for key, name in names.items()}
    path = "/" + secrets.token_urlsafe(32)
    counts = {"discovered": False, "calls": 0, "bytes": 0, "incomplete": False}
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            if self.path != path:
                self.send_error(404)
                return
            try:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                method = body["method"]
                if method not in {"initialize", "notifications/initialized", "notifications/cancelled",
                                  "ping", "tools/list", "tools/call"}:
                    self.send_error(403)
                    return
                if method == "tools/call" and body["params"]["name"] not in scope[source]:
                    self.send_error(403)
                    return
                if method == "tools/call":
                    with lock:
                        counts["calls"] += 1
                extra = {key: self.headers[key] for key in ("Mcp-Session-Id", "Mcp-Protocol-Version")
                         if key in self.headers}
                response = requests.post(upstream, json=body, headers={
                    **headers, **extra, "Accept": "application/json, text/event-stream",
                }, timeout=180, allow_redirects=False)
                content = b""
                if method == "tools/call" and not 200 <= response.status_code < 300:
                    counts["incomplete"] = True
                if 200 <= response.status_code < 300 and "id" in body:
                    message = rpc_response(response, body["id"])
                    result = message.get("result", {})
                    if method == "initialize" and "capabilities" in result:
                        result["capabilities"] = {"tools": result["capabilities"].get("tools", {})}
                    if method == "tools/list" and "tools" in result:
                        counts["discovered"] = True
                        result["tools"] = [tool for tool in result["tools"] if tool["name"] in scope[source]]
                    if method == "tools/call":
                        with lock:
                            counts["bytes"] += payload_bytes(result.get("content", message.get("error")))
                    content = json.dumps(message, ensure_ascii=False).encode()
                self.send_response(502 if response.is_redirect else response.status_code)
                if session := response.headers.get("Mcp-Session-Id"):
                    self.send_header("Mcp-Session-Id", session)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
            except (KeyError, TypeError, ValueError, requests.RequestException):
                counts["incomplete"] = True
                self.send_error(502, "Invalid or unavailable upstream MCP response")

        def do_GET(self):
            self.send_error(405)

        def do_DELETE(self):
            if self.path != path:
                self.send_error(404)
                return
            extra = {key: self.headers[key] for key in ("Mcp-Session-Id", "Mcp-Protocol-Version") if key in self.headers}
            try:
                response = requests.delete(upstream, headers={**headers, **extra}, timeout=10, allow_redirects=False)
                self.send_response(response.status_code)
                self.end_headers()
            except requests.RequestException:
                self.send_error(502)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}{path}", counts
        finally:
            server.shutdown()
            thread.join()
