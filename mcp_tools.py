import json

import requests

from tau2_mcp_run import connection


def rpc_response(response, sequence):
    if "text/event-stream" not in response.headers.get("Content-Type", ""):
        message = response.json()
        if message.get("id") != sequence:
            raise ValueError("MCP returned a different request ID")
        return message
    data = []
    matches = []
    for line in [*response.text.splitlines(), ""]:
        if line.startswith("data:"):
            data.append(line[5:].lstrip(" "))
        elif not line and data:
            message = json.loads("\n".join(data))
            if message.get("id") == sequence:
                matches.append(message)
            data.clear()
    if len(matches) != 1:
        raise ValueError("MCP returned no unique response to the request")
    return matches[0]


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
            result = rpc_response(response, sequence)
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
