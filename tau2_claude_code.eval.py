import collections
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mcp_tools import exposed_tools
from tau2_cohort import load_fixtures
from tau2_investigation_cases import cases, default_case_ids, score
from tau2_mcp_run import agent_env, connection, payload_bytes, question_prompt, read_events, scope

os.umask(0o077)
run = Path(os.environ["TAU2_MCP_RUN_DIR"]).expanduser().resolve()
run.mkdir(mode=0o700, parents=True, exist_ok=True)
fixture_dir = Path(os.environ["TAU2_MCP_FIXTURE_DIR"]).expanduser().resolve()
selected_sources = os.environ["TAU2_MCP_SOURCES"].split(",")
selected_cases = os.environ.get("TAU2_MCP_CASES", ",".join(default_case_ids)).split(",")
if set(selected_sources) - scope.keys() or len(selected_sources) != len(set(selected_sources)):
    raise ValueError("Choose distinct supported MCP sources")
cohort, fixtures = load_fixtures(fixture_dir, selected_sources)
if cohort is None:
    raise ValueError("Generate a cohort before running Claude Code")
binary = os.environ.get("TAU2_CLAUDE_BIN", "claude")
version = subprocess.check_output([binary, "--version"], text=True).split()[0]
rates = {"claude-opus-5-5": (4, 0.2, 5, 8, 20)}
ids_file = run / "benchmark-ids.json"
if ids_file.exists():
    benchmark_ids = json.loads(ids_file.read_text())
else:
    benchmark_ids = {source: str(uuid.uuid4()) for source in selected_sources}
    ids_file.write_text(json.dumps(benchmark_ids))
if set(selected_sources) != benchmark_ids.keys():
    raise ValueError("Use a fresh run directory when changing sources")
warmups = run / "warmups"
warmups.mkdir(mode=0o700, exist_ok=True)
workdir = run / "agent-workdir"
workdir.mkdir(mode=0o700, exist_ok=True)
socket_dir = tempfile.TemporaryDirectory(prefix="tau2-")
claude_projects = Path.home() / ".claude" / "projects"
settings = {
    "disableAllHooks": True,
    "disableClaudeAiConnectors": True,
    "syncClaudeAiSkills": False,
    "syncClaudeAiPlugins": False,
    "autoUpdates": False,
}


scope_deny = {}
for source in selected_sources:
    available = exposed_tools(source)
    selected = set(scope[source])
    assert selected <= available, (source, sorted(selected - available))
    scope_deny[source] = sorted(available - selected)
    print(
        f"{source} native MCP verified {len(selected)} permitted and {len(scope_deny[source])} excluded tools",
        flush=True,
    )


def summarize_usage(rows):
    requests = {}
    for event in rows:
        message = event.get("message", {})
        if (
            event["type"] == "assistant"
            and message.get("model") not in (None, "<synthetic>")
            and message.get("usage")
            and message.get("id")
        ):
            if event.get("perTurnEffort") != "xhigh":
                raise ValueError("Claude transcript does not record xhigh reasoning effort")
            requests[message["id"]] = (message["model"], message["usage"])
    fields = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
    usage = {f: sum(u.get(f, 0) for _, u in requests.values()) for f in fields}
    cost = 0
    for model, u in requests.values():
        rate_input, rate_read, rate_short, rate_hour, rate_output = rates[model]
        hour = (u.get("cache_creation") or {}).get("ephemeral_1h_input_tokens", 0)
        cost += (
            rate_input * u.get("input_tokens", 0)
            + rate_read * u.get("cache_read_input_tokens", 0)
            + rate_short * (u.get("cache_creation_input_tokens", 0) - hour)
            + rate_hour * hour
            + rate_output * u.get("output_tokens", 0)
        ) / 1e6
    first = next(iter(requests.values()), (None, {}))[1]
    return (
        usage,
        cost,
        len(requests),
        first.get("cache_read_input_tokens"),
        list(dict.fromkeys(m for m, _ in requests.values())),
    )


def parse_answer(text, required):
    decoder = json.JSONDecoder()
    for match in re.finditer(r"\{", text):
        try:
            value, _ = decoder.raw_decode(text[match.start() :])
        except ValueError:
            continue
        if isinstance(value, dict) and set(required) <= value.keys():
            return value
    return None


def result_bytes(content, transcript):
    if isinstance(content, str) and (match := re.search(r"Output has been saved to ([^\n]+)", content)):
        spills = transcript.with_suffix("") / "tool-results"
        path = Path(match[1].strip().removesuffix(".")).resolve()
        if path.parent != spills.resolve():
            raise ValueError("Claude spill path is outside the session's tool-results directory")
        saved = path.read_text()
        return payload_bytes(json.loads(saved) if "Format: JSON" in content else saved)
    return payload_bytes(content)


def task(source, case, *, warmup=False):
    fixture = fixtures[source]
    item = None if warmup else cases[case]
    output_dir = warmups if warmup else run
    existing = output_dir / f"{case}-{source}.json"
    if existing.exists():
        return json.loads(existing.read_text())
    if warmup:
        prompt = 'Reply directly with this JSON object {"ready":true}.'
        required = ["ready"]
    else:
        prompt = question_prompt(source, fixture, item["question"])
        prompt += "\n\nReturn one JSON object matching this exact schema. " + json.dumps(
            item["schema"], separators=(",", ":")
        )
        required = item["schema"]["required"]
    session = str(uuid.uuid4())
    transcript = None
    url, headers, credentials = connection(source)
    env = agent_env()
    for name in ("CLAUDECODE", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_EFFORT_LEVEL"):
        env.pop(name, None)
    env.update(
        credentials, CLAUDE_CODE_EXPERIMENTAL_CODE_MODE="0", ENABLE_CLAUDEAI_MCP_SERVERS="false", TERM="xterm-256color"
    )
    configured = {
        key: "${" + value + "}" for key, value in headers.items()
    }
    mcp = {"mcpServers": {"observability": {"type": "http", "url": url, "headers": configured}}}
    visible = {f"mcp__observability__{name}" for name in scope[source]}
    args = [
        binary,
        "--disable-slash-commands",
        "--no-chrome",
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--mcp-config",
        json.dumps(mcp),
        "--settings",
        json.dumps(settings),
        "--permission-mode",
        "dontAsk",
        "--allowedTools",
        ",".join(sorted(visible)),
        "--disallowedTools",
        ",".join("mcp__observability__" + n for n in scope_deny[source]),
        "--tools",
        "ToolSearch",
        "--model",
        "claude-opus-5-5",
        "--effort",
        "xhigh",
        "--session-id",
        session,
        "--append-system-prompt",
        f"Benchmark run identifier {benchmark_ids[source]}.",
        prompt,
    ]
    args = [
        arg
        for i, arg in enumerate(args)
        if scope_deny[source] or arg != "--disallowedTools" and (i == 0 or args[i - 1] != "--disallowedTools")
    ]
    tmux = ["tmux", "-S", str(Path(socket_dir.name) / session[:8]), "-f", "/dev/null"]
    started = time.monotonic()
    subprocess.run(
        [*tmux, "new-session", "-d", "-s", "trial", "-x", "135", "-y", "35", "-c", str(workdir), "--", *args],
        env=env,
        check=True,
        timeout=20,
    )
    completed = False
    terminal_failure = None
    offset = 0
    next_status_check = started
    last_event_at = started
    terminal_args = [*tmux, "capture-pane", "-p", "-t", "trial"]
    try:
        while True:
            time.sleep(1.5)
            if transcript is None:
                transcript = next(claude_projects.glob(f"*/{session}.jsonl"), None)
            if transcript is not None:
                with transcript.open("rb") as events:
                    events.seek(offset)
                    while (line := events.readline()) and line.endswith(b"\n"):
                        offset = events.tell()
                        event = json.loads(line)
                        last_event_at = time.monotonic()
                        if event["type"] == "system" and event.get("subtype") == "turn_duration":
                            completed = True
                            break
            if completed:
                break
            now = time.monotonic()
            if now >= next_status_check:
                next_status_check = now + 15
                status = subprocess.run([*tmux, "has-session", "-t", "trial"], capture_output=True, timeout=10)
                if status.returncode:
                    terminal_failure = "session exited before completing the question"
                    break
                if now - last_event_at >= 25:
                    view = subprocess.run(terminal_args, capture_output=True, text=True, timeout=10).stdout
                    if re.search(
                        r"(You.ve hit your (?:session |weekly |usage )?limit|Usage limit reached|You.re out of extra usage|Credit balance is too low)",
                        view,
                        re.I,
                    ):
                        terminal_failure = "provider usage limit"
                        break
        terminal = subprocess.run(terminal_args, capture_output=True, text=True, timeout=10)
        (output_dir / f"{case}-{source}.terminal").write_text(terminal.stdout)
    finally:
        subprocess.run([*tmux, "kill-server"], capture_output=True, timeout=10)
    seconds = time.monotonic() - started
    rows = list(read_events(transcript)) if transcript is not None else []
    calls = {}
    repl = set()
    texts = []
    for event in rows:
        if event["type"] != "assistant":
            continue
        message = event.get("message", {})
        for block in message.get("content") or []:
            if block.get("type") == "tool_use":
                if block["name"] == "REPL":
                    repl.add(block["id"])
                elif block["name"].startswith("mcp__"):
                    calls[block["id"]] = block["name"]
            elif (
                block.get("type") == "text"
                and message.get("model") not in (None, "<synthetic>")
                and message.get("stop_reason") == "end_turn"
            ):
                texts.append(block["text"])
    results = {
        block["tool_use_id"]: block
        for e in rows
        if e["type"] == "user"
        for block in e.get("message", {}).get("content", [])
        if isinstance(block, dict) and block.get("type") == "tool_result"
    }
    out_of_scope = sorted(set(calls.values()) - visible)
    inner = {i: n for i, n in calls.items() if i.startswith(("repl_", "toolu_cc_"))}
    mode_on = any(e["type"] == "repl-mode" and e.get("replMode") is True for e in rows)
    answer = parse_answer("\n".join(texts), required) if completed else None
    usage, cost, requests_count, first_cached, models = summarize_usage(rows)
    all_by_tool = collections.Counter(calls.values())
    transferred = sum(result_bytes(results[call].get("content"), transcript) for call in calls.keys() & results.keys())
    result = dict(
        payload_bytes=transferred,
        source=source,
        case=case,
        session=session,
        benchmark_run_id=benchmark_ids[source],
        seconds=seconds,
        models=models,
        code_mode=mode_on,
        repl_count=len(repl),
        mcp_calls=len(calls),
        inner_calls=len(inner),
        mcp_calls_by_tool=dict(all_by_tool),
        failed_calls=sum(bool(results.get(i, {}).get("is_error")) for i in calls),
        out_of_scope=out_of_scope,
        first_cached=first_cached,
        answer=answer,
        usage=usage,
        cost=cost,
        model_requests=requests_count,
        timed_out=False,
        terminal_failure=terminal_failure,
    )
    if warmup:
        result["passed"] = bool(completed and requests_count and answer == {"ready": True} and not calls)
    else:
        result["passed"] = bool(
            not mode_on
            and not repl
            and not inner
            and calls
            and not out_of_scope
            and answer
            and score(case, answer, cohort["answer_key"])
        )
    existing.write_text(json.dumps(result, indent=2) + "\n")
    print(
        f'{source} {case} {"PASS" if result["passed"] else "FAIL"} cells={len(repl)} inner={len(inner)} calls={len(calls)} mode={mode_on} models={models} cost={cost:.4f} time={seconds:.1f} first_cached={first_cached} out_of_scope={out_of_scope}',
        flush=True,
    )
    return result


for source in selected_sources:
    warmup = task(source, "cache-warmup", warmup=True)
    if not warmup["passed"]:
        raise RuntimeError(f"Warm-up failed for {source}")
    for case in selected_cases:
        task(source, case)
