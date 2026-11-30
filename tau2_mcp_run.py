import base64
import datetime
import json
import os
import re
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from tau2_investigation_cases import cases, score

model = "gpt-6.2-sol"
effort = "xhigh"
use_codex_defaults = os.environ.get("TAU2_MCP_CODEX_DEFAULTS") == "1"
benchmark_run_id = uuid.uuid4().hex if use_codex_defaults else None
deadline = 600
sources = ("braintrust", "langfuse")
rates = {"input": 2.0, "read": 0.1, "write": 2.5, "output": 10.0}
scope = {
    "braintrust": ["sql_query", "infer_schema", "search_docs", "resolve_object", "list_recent_objects"],
    "langfuse": [
        "listObservations",
        "getObservation",
        "getObservationFieldSchema",
        "getObservationFilterSchema",
        "getObservationFilterValues",
        "queryMetrics",
        "getMetricsSchema",
        "listModels",
    ],
    "langsmith": ["query_runs", "query_traces", "query_run_stats", "get_trace_messages", "list_projects"],
    "datadog": [
        "search_llmobs_spans",
        "get_llmobs_trace",
        "get_llmobs_span_details",
        "get_llmobs_span_content",
        "find_llmobs_error_spans",
        "expand_llmobs_spans",
        "get_llmobs_agent_loop",
    ],
}
usage_pattern = re.compile(
    r'codex_otel\.trace_safe:.*\bevent\.kind="?response\.completed"? input_token_count=(\d+) output_token_count=(\d+) cached_token_count=(\d+)(?: cache_write_token_count=(\d+))?'
)


def model_cost(i, c, w, o):
    return ((i - c - w) * rates["input"] + c * rates["read"] + w * rates["write"] + o * rates["output"]) / 1e6


def usage_from_telemetry(log):
    return [
        tuple(int(s or 0) for s in m.groups()) for m in usage_pattern.finditer(log) if int(m[1]) > 2 or int(m[2]) > 0
    ]


def write_direct_catalog(path):
    catalog = json.loads(subprocess.check_output(["codex", "debug", "models"], timeout=60))
    for entry in catalog["models"]:
        if entry["slug"] == model:
            entry["tool_mode"] = "direct"
            path.write_text(json.dumps(catalog))
            return
    raise ValueError(f"Model {model} is missing from the Codex catalog")


def endpoint(name, default):
    url = os.environ.get(name, default).rstrip("/")
    parsed = urlsplit(url)
    local = parsed.hostname in ("localhost", "127.0.0.1", "::1")
    if not parsed.hostname or parsed.username or parsed.password or parsed.fragment or not (
        parsed.scheme == "https" or parsed.scheme == "http" and local
    ):
        raise ValueError(f"{name} must use HTTPS (HTTP is allowed only on localhost), without embedded credentials")
    return url


def connection(source):
    if source == "langsmith":
        return (
            endpoint("TAU2_LANGSMITH_MCP_URL", os.environ.get("TAU2_LANGSMITH_API_URL", "https://api.smith.langchain.com") + "/mcp"),
            {"X-API-Key": "OBSERVABILITY_MCP_TOKEN"},
            {"OBSERVABILITY_MCP_TOKEN": os.environ["TAU2_LANGSMITH_API_KEY"]},
        )
    if source == "datadog":
        site = os.environ.get("TAU2_DATADOG_SITE", "us5.datadoghq.com")
        return (
            endpoint("TAU2_DATADOG_MCP_URL", f"https://mcp.{site}/v1/mcp?toolsets=llmobs,core"),
            {"DD-API-KEY": "OBSERVABILITY_MCP_TOKEN", "DD-APPLICATION-KEY": "OBSERVABILITY_MCP_APP_KEY"},
            {
                "OBSERVABILITY_MCP_TOKEN": os.environ["TAU2_DATADOG_API_KEY"],
                "OBSERVABILITY_MCP_APP_KEY": os.environ["TAU2_DATADOG_APP_KEY"],
            },
        )
    if source == "braintrust":
        url = endpoint("TAU2_BRAINTRUST_MCP_URL", "https://api.braintrust.dev/mcp")
        token = "Bearer " + os.environ["BRAINTRUST_API_KEY"]
    elif source == "langfuse":
        host = endpoint("LANGFUSE_HOST_URL", "https://cloud.langfuse.com")
        url = endpoint("TAU2_LANGFUSE_MCP_URL", host + "/api/public/mcp")
        authentication = os.environ.get("TAU2_LANGFUSE_AUTH", "basic")
        if authentication not in ("basic", "bearer"):
            raise ValueError("TAU2_LANGFUSE_AUTH must be basic or bearer")
        if authentication == "bearer":
            token = "Bearer " + os.environ["LANGFUSE_SECRET_KEY"]
        else:
            token = "Basic " + base64.b64encode(
                f"{os.environ['LANGFUSE_PUBLIC_KEY']}:{os.environ['LANGFUSE_SECRET_KEY']}".encode()
            ).decode()
    else:
        raise ValueError(f"Unknown source {source}")
    return url, {"Authorization": "OBSERVABILITY_MCP_TOKEN"}, {"OBSERVABILITY_MCP_TOKEN": token}


def agent_env():
    allowed = {
        "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "TMP", "TEMP", "LANG", "TERM", "COLORTERM", "TZ",
        "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_RUNTIME_DIR",
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy",
        "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
        "OPENAI_API_KEY", "OPENAI_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN",
        "CODEX_API_KEY", "CODEX_HOME", "CODEX_ROLLOUT_TRACE_ROOT",
    }
    return {name: value for name, value in os.environ.items() if name in allowed or name.startswith("LC_")}


def question_prompt(source, fixture, question):
    if source == "braintrust":
        location = f"The support data is in Braintrust project {fixture['projectId']}."
    elif source == "langfuse":
        location = "The connected Langfuse project contains the support data."
    elif source == "langsmith":
        location = (
            f"The support data is in LangSmith project {fixture['projectName']} ({fixture['projectId']}), "
            f"in workspace {fixture['workspaceId']}. Use only this project."
        )
    else:
        location = f"The support data is in the Datadog Agent Observability application {fixture['app']}. Use only this application."
    return (
        f"{location}\nUse the connected observability tools. The archive window is "
        f"[{fixture['from']}, {fixture['to']}) in UTC. The support areas are airline, retail, and telecom. "
        "Costs refer to recorded spend by the support agent, in USD. Use original full trace IDs. "
        f"If a requested result is unavailable, say so in note.\n\n{question}"
    )


def codex(source, schema_path, prefix, prompt, workdir, model_catalog):
    url, headers, credentials = connection(source)
    env = agent_env()
    env.update(credentials, RUST_LOG="error,codex_otel.trace_safe=info")
    start = time.monotonic()
    started_at = datetime.datetime.now(datetime.UTC).isoformat()
    args = [
        "codex",
        "exec",
        "--ignore-user-config",
        "--ignore-rules",
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
        "--disable",
        "shell_tool",
        "--disable",
        "unified_exec",
        "--disable",
        "multi_agent_v2",
        "-c",
        'web_search="disabled"',
        "-c",
        'approval_policy="never"',
    ]
    if not use_codex_defaults:
        args += ["-m", model, "-c", f'model_reasoning_effort="{effort}"']
    if model_catalog is not None:
        args += ["-c", f"model_catalog_json={json.dumps(str(model_catalog))}"]
    args += ["-c", f"mcp_servers.observability.url={json.dumps(url)}"]
    env_headers = ",".join(f"{json.dumps(k)}={json.dumps(v)}" for k, v in headers.items())
    args += ["-c", f"mcp_servers.observability.env_http_headers={{{env_headers}}}"]
    if source == "langsmith":
        for tool in scope[source]:
            args += ["-c", f'mcp_servers.observability.tools.{tool}.approval_mode="approve"']
    args += [
        "-c",
        f"mcp_servers.observability.enabled_tools={json.dumps(scope[source])}",
        "-c",
        "mcp_servers.observability.required=true",
        "--output-schema",
        str(schema_path),
        "--json",
        "-",
    ]
    warm = 0
    timed_out = False
    with prefix.with_suffix(".jsonl").open("w") as out, prefix.with_suffix(".stderr").open("w") as err:
        process = subprocess.Popen(
            args,
            cwd=workdir,
            env=env,
            text=True,
            stdin=subprocess.PIPE,
            stdout=out,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )

        def pipe_errors():
            nonlocal warm
            first = True
            for line in process.stderr:
                err.write(line)
                match = usage_pattern.search(line)
                if first and match and (int(match[1]) > 2 or int(match[2]) > 0):
                    first = False
                    if not use_codex_defaults and int(match[3]) > 0:
                        warm = int(match[3])
                        try:
                            os.killpg(process.pid, signal.SIGTERM)
                        except ProcessLookupError:
                            pass
            err.flush()

        thread = threading.Thread(target=pipe_errors, daemon=True)
        thread.start()
        try:
            process.stdin.write(prompt)
            process.stdin.close()
        except BrokenPipeError:
            pass
        try:
            status = process.wait(timeout=deadline)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                status = process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                status = process.wait(timeout=3)
        thread.join(timeout=8)
    return status, time.monotonic() - start, started_at, warm, timed_out


def read_events(path):
    with path.open() as fd:
        for line in fd:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict):
                yield e


def payload_bytes(content):
    if content is None:
        return 0
    if isinstance(content, str):
        return len(content.encode())
    if isinstance(content, list):
        return sum(payload_bytes(block["text"]) for block in content)
    return len(json.dumps(content, ensure_ascii=False, separators=(",", ":")).encode())


def codex_mcp_payload_bytes(directory, session, request_count):
    [rollout] = Path(directory).glob(f"trace-*-{session}")
    calls = set()
    by_call = {}
    for row in read_events(rollout / "trace.jsonl"):
        event = row["payload"]
        if event["type"] == "tool_call_runtime_started" and event.get("kind", {}).get("server") == "observability":
            calls.add(event["tool_call_id"])
        if event["type"] == "tool_call_runtime_ended" and event["tool_call_id"] in calls:
            result = json.loads((rollout / event["runtime_payload"]["path"]).read_text())["result"]
            by_call[event["tool_call_id"]] = payload_bytes(
                result["Ok"]["content"] if "Ok" in result else result["Err"]
            )
    if calls != by_call.keys():
        raise ValueError(f"Missing MCP response payloads in rollout for {session}")
    if len(calls) != request_count:
        raise ValueError(f"Codex event stream and rollout disagree on request count for {session}")
    return sum(by_call.values())


def run_case(source, trial, item, fixture, run_root, oracle, model_catalog):
    output = run_root / f"{trial}-{item}-{source}.json"
    if output.exists():
        return json.loads(output.read_text())
    design = cases[item]
    workdir = run_root / "agent-workdir"
    workdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    context = question_prompt(source, fixture, design["question"])
    warm_starts = []
    for attempt in range(1, 9):
        nonce = uuid.uuid4().hex
        schema_path = workdir / f"answer-{nonce}.json"
        schema_path.write_text(
            json.dumps({**design["schema"], "description": f"Trial answer {benchmark_run_id or nonce}"})
        )
        prefix = run_root / f"{trial}-{item}-{source}-{attempt}"
        try:
            status, seconds, started_at, warm, timed_out = codex(
                source, schema_path, prefix, context, workdir, model_catalog
            )
        finally:
            schema_path.unlink()
        if warm:
            warm_starts.append(warm)
            continue
        break
    else:
        raise RuntimeError(f"{source} {item} {trial} never started cold: {warm_starts}")
    events = list(read_events(prefix.with_suffix(".jsonl")))
    telemetry = prefix.with_suffix(".stderr").read_text(errors="replace")
    if model_catalog is not None and re.search(
        r'event\.name="codex\.tool_call_received"[^\n]*\btool_name="(?:exec|wait)"', telemetry
    ):
        raise ValueError(f"Codex used Code Mode during the direct-tool attempt for {source} {item}")
    responses = usage_from_telemetry(telemetry)
    completed = [e["item"] for e in events if e.get("type") == "item.completed" and e.get("item")]
    mcp_results = [e for e in completed if e.get("type") == "mcp_tool_call"]
    response_bytes = sum(
        len(json.dumps(e["result"], ensure_ascii=False, separators=(",", ":")).encode())
        for e in mcp_results
        if e.get("result") is not None
    )
    calls = [
        {
            "tool": e.get("tool"),
            "server": e.get("server"),
            "failed": bool(e.get("error")) or e.get("status") == "failed",
        }
        for e in mcp_results
    ]
    requested = {
        e["item"]["id"]
        for e in events
        if e.get("type") in ("item.started", "item.completed") and e.get("item", {}).get("type") == "mcp_tool_call"
    }
    session = next((e["thread_id"] for e in events if e.get("type") == "thread.started"), None)
    if rollout_directory := os.environ.get("CODEX_ROLLOUT_TRACE_ROOT"):
        response_bytes = codex_mcp_payload_bytes(rollout_directory, session, len(requested))
    unexpected = [
        e["type"]
        for e in completed
        if e.get("type") in ("file_change", "web_search", "command_execution", "collab_tool_call")
    ]
    out_of_scope = bool(unexpected or any(c["server"] != "observability" or c["tool"] not in scope[source] for c in calls))
    usage = next((e.get("usage") for e in reversed(events) if e.get("type") == "turn.completed"), None)
    effective_model = model
    if use_codex_defaults:
        match = re.search(r'event\.kind="?response\.completed"?[^\n]*\bmodel="?([\w.-]+)', telemetry)
        effective_model = match[1] if match else None
    cost = None
    cache_first = responses[0][2] if responses else None
    if effective_model == model and usage:
        it, ot, ct, wt = [
            usage.get(k, 0)
            for k in ("input_tokens", "output_tokens", "cached_input_tokens", "cache_write_input_tokens")
        ]
        cost = model_cost(it, ct, wt, ot)
    elif effective_model == model and responses:
        it = sum(t[0] for t in responses)
        ot = sum(t[1] for t in responses)
        ct = sum(t[2] for t in responses)
        wt = sum(t[3] for t in responses)
        cost = model_cost(it, ct, wt, ot)
    final = next((e.get("text", "") for e in reversed(completed) if e.get("type") == "agent_message"), "")
    try:
        answer = json.loads(final)
    except ValueError:
        answer = None
    passed = bool(status == 0 and not out_of_scope and calls and answer and score(item, answer, oracle))
    result = {
        "source": source,
        "trial": trial,
        "case": item,
        "codexSessionId": session,
        "codeMode": "disabled" if model_catalog is not None else "default",
        "codexDefaults": use_codex_defaults,
        "model": effective_model,
        "benchmarkRunId": benchmark_run_id,
        "codeModeExecs": len(
            re.findall(r'event\.name="codex\.tool_call_received"[^\n]*\btool_name="exec"', telemetry)
        ),
        "prompt": context,
        "answer": answer,
        "final": final,
        "passed": passed,
        "status": status,
        "timedOut": timed_out,
        "firstCached": cache_first,
        "warmStarts": warm_starts,
        "costUsd": cost,
        "atLeastPartialCost": usage is None,
        "startedAt": started_at,
        "seconds": seconds,
        "calls": calls,
        "requestedCalls": len(requested),
        "mcpResponseBytes": response_bytes,
        "usage": usage,
        "modelRequests": len(responses),
        "outOfScope": out_of_scope,
        "nonMcpEvents": unexpected,
    }
    temporary = output.with_suffix(".json.part")
    temporary.write_text(json.dumps(result, indent=2) + "\n")
    temporary.replace(output)
    print(
        f"{item} {source} {trial} {'PASS' if passed else 'FAIL'} {cost} USD {len(requested)} calls {seconds:.1f}s cold={cache_first}",
        flush=True,
    )

    return result
