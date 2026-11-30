import argparse
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from mcp_tools import exposed_tools
from tau2_cohort import load_fixtures
from tau2_investigation_cases import cases, default_case_ids
from tau2_mcp_run import effort, model, rates, run_case, scope, use_codex_defaults, write_direct_catalog


def main():
    parser = argparse.ArgumentParser(description="Run the pinned questions against native platform MCPs; save results locally.")
    parser.add_argument("agent", choices=["codex", "claude"])
    parser.add_argument("--fixture", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--sources", default="braintrust,langfuse,langsmith,datadog")
    parser.add_argument("--cases", default=",".join(default_case_ids))
    parser.add_argument("--direct", action="store_true", help="Disable Codex Code Mode for an ablation")
    parser.add_argument("--check", action="store_true", help="Check fixture manifests, CLI versions, credentials and MCP tools without running agents")
    args = parser.parse_args()
    if args.direct and args.agent != "codex":
        parser.error("--direct applies only to Codex; Claude Code already uses direct tools")
    if use_codex_defaults:
        parser.error("Unset TAU2_MCP_CODEX_DEFAULTS to use the documented pinned settings")
    sources = args.sources.split(",")
    selected = args.cases.split(",")
    if len(set(sources)) != len(sources) or set(sources) - scope.keys():
        parser.error("Choose distinct supported sources")
    if len(set(selected)) != len(selected) or set(selected) - cases.keys():
        parser.error("Choose distinct known case IDs")
    cohort, fixtures = load_fixtures(args.fixture.resolve(), sources)
    if cohort is None:
        parser.error("Generate cohort.json first")
    binary = "codex" if args.agent == "codex" else os.environ.get("TAU2_CLAUDE_BIN", "claude")
    version = subprocess.check_output([binary, "--version"], text=True).strip()
    if args.agent == "claude" and shutil.which("tmux") is None:
        raise RuntimeError("Install tmux to run the original Claude Code interactive benchmark")
    tools = {}
    for source in sources:
        tools[source] = sorted(exposed_tools(source))
        missing = set(scope[source]) - set(tools[source])
        if missing:
            raise RuntimeError(f"{source} MCP lacks benchmark tools: {sorted(missing)}. Check the endpoint and server version.")
    configuration = {
        "agent": args.agent, "cli_version": version,
        "model": model if args.agent == "codex" else "claude-opus-5-5",
        "effort": effort, "code_mode": args.agent == "codex" and not args.direct,
        "codex_usd_per_million_tokens": rates if args.agent == "codex" else None,
        "sources": sources, "cases": selected,
        "archive_sha256": cohort["archive_sha256"], "cohort_sha256": cohort["trace_ids_sha256"],
        "fixtures": fixtures, "available_tools": tools,
    }
    if args.check:
        print(json.dumps(configuration, indent=2))
        return
    os.umask(0o077)
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    metadata = output / "benchmark.json"
    if metadata.exists():
        previous = json.loads(metadata.read_text())
        if previous["configuration"] != configuration:
            raise ValueError("Run configuration changed; choose a fresh output directory")
    else:
        metadata.write_text(json.dumps({"started_at": datetime.now(timezone.utc).isoformat(), "configuration": configuration}, indent=2) + "\n")
    if args.agent == "claude":
        env = dict(os.environ, TAU2_MCP_RUN_DIR=str(output), TAU2_MCP_FIXTURE_DIR=str(args.fixture.resolve()),
                   TAU2_MCP_SOURCES=args.sources, TAU2_MCP_CASES=args.cases)
        subprocess.run([sys.executable, str(Path(__file__).with_name("tau2_claude_code.eval.py"))], env=env, check=True)
        return
    catalog = output / "direct-model-catalog.json" if args.direct else None
    if catalog is not None:
        write_direct_catalog(catalog)
    for source in sources:
        for case in selected:
            result = run_case(source, 1, case, fixtures[source], output / "runs", cohort["answer_key"], catalog)
            if result["firstCached"] != 0 or not result["modelRequests"]:
                raise ValueError(f"{source} {case}: telemetry cannot verify a cold first model request")
            if result["atLeastPartialCost"] or result["costUsd"] is None:
                raise ValueError(f"{source} {case}: missing complete model usage")
            if result["requestedCalls"] and not result["mcpResponseBytes"]:
                raise ValueError(f"{source} {case}: missing MCP payload accounting; check rollout telemetry")


if __name__ == "__main__":
    main()
