import json

import requests

from tau2_mcp_run import connection


def exposed_tools(source):
    url, headers, credentials = connection(source)
    with requests.Session() as session:
        session.headers.update({key: credentials[value] for key, value in headers.items()})
        session.headers["Accept"] = "application/json, text/event-stream"

        def rpc(method, sequence=None, params=None):
            body = {"jsonrpc": "2.0", "method": method}
            if sequence is not None:
                body["id"] = sequence
            if params is not None:
                body["params"] = params
            response = session.post(url, json=body, timeout=30, allow_redirects=False)
            response.raise_for_status()
            if not response.ok or response.is_redirect:
                raise RuntimeError(f"{source} MCP returned HTTP {response.status_code}")
            if session_id := response.headers.get("Mcp-Session-Id"):
                session.headers["Mcp-Session-Id"] = session_id
            if sequence is None:
                return None
            if "text/event-stream" in response.headers.get("Content-Type", ""):
                messages = [json.loads(line[5:]) for line in response.text.splitlines() if line.startswith("data:")]
                matches = [message for message in messages if message.get("id") == sequence]
                if len(matches) != 1:
                    raise ValueError(f"{source} MCP returned no unique response to {method}")
                result = matches[0]
            else:
                result = response.json()
            if "error" in result:
                raise RuntimeError(f"{source} MCP {method}: {result['error']}")
            return result["result"]

        initialized = rpc("initialize", 1, {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "mcp-trace-query", "version": "0.1.0"},
        })
        session.headers["Mcp-Protocol-Version"] = initialized["protocolVersion"]
        rpc("notifications/initialized")
        tools = set()
        cursor = None
        seen = set()
        while True:
            page = rpc("tools/list", 2, {"cursor": cursor} if cursor else {})
            tools.update(tool["name"] for tool in page["tools"])
            cursor = page.get("nextCursor")
            if not cursor:
                return tools
            if cursor in seen:
                raise ValueError(f"{source} MCP repeated a tools/list cursor")
            seen.add(cursor)
