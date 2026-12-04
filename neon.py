import json
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

from neon_mcp import measured_endpoint
from tau2_investigation_cases import cases, parse_answer
from tau2_mcp_run import agent_env, question_prompt, scope

VERSIONS = {"pi": "1.7.0", "antigravity": "1.5.21"}
MODEL = "gemini-4-neon"
RATES = {"uncached_input": 3, "cached_input": 0.15, "output": 15}


def read_result(agent, path, required):
    if agent == "antigravity":
        result = json.loads(path.read_text())
        raw = result["usage"]
        usage = dict(uncached_input=raw["input_tokens"], cached_input=raw["cache_read_tokens"],
                     output=raw["output_tokens"])
        answer = result.get("structured_output") or result.get("response")
    else:
        usage = dict.fromkeys(RATES, 0)
        answer = None
        with path.open() as events:
            for line in events:
                event = json.loads(line)
                if event.get("type") != "message_end" or event["message"]["role"] != "assistant":
                    continue
                message = event["message"]
                if message["model"] != MODEL:
                    raise ValueError(f"Unexpected Pi model: {message['model']}")
                raw = message["usage"]
                if raw.get("cacheWrite", 0):
                    raise ValueError("No Gemini cache-write rate in the benchmark")
                usage["uncached_input"] += raw["input"]
                usage["cached_input"] += raw["cacheRead"]
                usage["output"] += raw["output"]
                answer = "".join(block["text"] for block in message["content"] if block["type"] == "text")
    if any(type(value) is not int or value < 0 for value in usage.values()) or not sum(usage.values()):
        raise ValueError("Missing or invalid model usage")
    if isinstance(answer, str):
        answer = parse_answer(answer, required)
    return answer if isinstance(answer, dict) else None, usage


def cli_version(agent):
    binary = "pi" if agent == "pi" else "agy"
    version = subprocess.check_output([binary, "--version"], text=True).strip()
    if not re.search(rf"(?<![\d.]){re.escape(VERSIONS[agent])}(?![\d.])", version):
        raise ValueError(f"Install {binary} {VERSIONS[agent]}, found {version}")
    return version


def run_neon_case(agent, source, case, fixture, output):
    destination = output / f"{case}-{source}.json"
    if destination.is_file():
        return
    prompt = question_prompt(source, fixture, cases[case]["question"])
    prompt += "\n\nGive the final answer as a single JSON object with these fields and types. Put any explanation in note.\n"
    prompt += json.dumps(cases[case]["schema"], separators=(",", ":"))
    env = {key: value for key, value in agent_env().items()
           if not key.startswith(("OPENAI_", "ANTHROPIC_", "CLAUDE_", "CODEX_"))}
    env["GEMINI_API_KEY"] = os.environ["GEMINI_API_KEY"]
    with tempfile.TemporaryDirectory() as directory, measured_endpoint(source) as (url, counts):
        workspace = Path(directory).resolve()
        if agent == "pi":
            profile = workspace / "profile"
            profile.mkdir()
            server = {"url": url, "exposure": "codemode"}
            (profile / "mcp.json").write_text(json.dumps({"mcpServers": {source: server}}))
            command = ["pi", "--agent-dir", str(profile), "--mode", "json", "--print", "--no-session",
                       "--no-context-files", "--no-extensions", "-e", "builtin:mcp", "--no-skills",
                       "--no-prompt-templates", "--tools", "codemode", "--provider", "google",
                       "--model", MODEL, "--thinking", "xhigh", prompt]
        else:
            config = workspace / ".agents"
            config.mkdir()
            server = {"serverUrl": url, "enabledTools": scope[source]}
            (config / "mcp_config.json").write_text(json.dumps({"mcpServers": {source: server}}))
            settings = {"modelProvider": "gemini", "trustedWorkspaces": [str(workspace)],
                        "permissions": {"allow": [f"mcp({source}/{name})" for name in scope[source]],
                                        "deny": ["command(*)", "read_url(*)", "write_file(*)"]}}
            env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
            command = ["agy", "--settings", json.dumps(settings), "--sandbox", "--disable-slash-commands",
                       "--model", MODEL + "-xhigh", "--effort", "xhigh", "--output-format", "json", "-p", prompt]
        raw_path = output / f"{case}-{source}.{agent}.out"
        started = time.monotonic()
        with raw_path.open("w") as stdout, raw_path.with_suffix(".err").open("w") as stderr:
            process = subprocess.run(command, cwd=workspace, env=env, stdout=stdout, stderr=stderr)
        seconds = time.monotonic() - started
        try:
            answer, usage = read_result(agent, raw_path, cases[case]["schema"]["required"])
        except (ValueError, KeyError, TypeError) as error:
            raise ValueError(f"{agent} produced incomplete usage; inspect {raw_path.name} and its .err file") from error
        if not counts["discovered"] or counts["incomplete"]:
            raise ValueError(f"Incomplete {source} MCP telemetry; check the CLI configuration and {raw_path.name}")
        row = {"case": case, "agent": agent, "model": MODEL, "answer": answer, "usage": usage,
               "cost": sum(usage[bucket] * rate for bucket, rate in RATES.items()) / 1_000_000,
               "mcp_calls": counts["calls"], "payload_bytes": counts["bytes"], "seconds": seconds,
               "exit_code": process.returncode}
        temporary = destination.with_suffix(".part")
        temporary.write_text(json.dumps(row) + "\n")
        temporary.replace(destination)
