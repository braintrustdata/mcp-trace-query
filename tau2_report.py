import argparse
import json
import statistics
from pathlib import Path

from tau2_investigation_cases import default_case_ids, score
from tau2_mcp_run import codex_mcp_payload_bytes


def summarize(agent, source, rows, oracle, rollout_dir):
    spend, passed, tokens, calls, payload = 0.0, 0, 0, 0, 0
    for row in rows:
        if agent == "codex":
            complete = row["usage"] and not row["atLeastPartialCost"]
            actual_calls = row["requestedCalls"]
            valid = row["status"] == 0 and not row.get("timedOut") and not row["outOfScope"]
            cost = row["costUsd"]
            fields = ("input_tokens", "output_tokens")
            if rollout_dir is not None:
                size = codex_mcp_payload_bytes(rollout_dir, row["codexSessionId"], actual_calls)
            else:
                size = row["mcpResponseBytes"]
        else:
            complete = row["usage"] and row.get("model_requests", 0) > 0 and not row.get("terminal_failure") and not row["timed_out"]
            actual_calls = row["mcp_calls"]
            valid = not (row["code_mode"] or row["repl_count"] or row["inner_calls"] or row["out_of_scope"])
            cost = row["cost"]
            fields = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
            size = row["payload_bytes"]
        if actual_calls and not size:
            raise ValueError(f"Missing MCP response bytes for {agent} {source} {row['case']}")
        if agent == "codex" and (row.get("firstCached") is None or not row.get("modelRequests")):
            raise ValueError(f"Missing model telemetry for {source} {row['case']}")
        if not complete or cost is None:
            raise ValueError(f"Missing complete {agent} model usage for {source} {row['case']}")
        passed += bool(valid and actual_calls and row["answer"] and score(row["case"], row["answer"], oracle))
        spend += cost
        tokens += sum(row["usage"].get(field, 0) for field in fields)
        calls += actual_calls
        payload += size
    return {
        "agent": agent,
        "models": sorted({model for row in rows for model in ([row.get("model")] if agent == "codex" else row.get("models", [])) if model}),
        "code_mode": "on" if agent == "codex" and all(row.get("codeMode", "default") != "disabled" for row in rows) else "off",
        "source": source,
        "correct": passed,
        "attempts": len(rows),
        "model_tokens": tokens,
        "model_spend_usd": spend,
        "spend_per_correct_usd": spend / passed if passed else None,
        "mcp_calls": calls,
        "mcp_response_bytes": payload,
        "median_seconds": statistics.median(row["seconds"] for row in rows),
    }


def main():
    parser = argparse.ArgumentParser(
        description="Summarize τ²-bench attempts, including failed answers in total spend."
    )
    parser.add_argument("agent", choices=["codex", "claude"])
    parser.add_argument("cohort", type=Path)
    parser.add_argument("run_dirs", nargs="+", type=Path)
    parser.add_argument("--sources", required=True)
    parser.add_argument("--cases", default=",".join(default_case_ids))
    parser.add_argument("--codex-rollouts", type=Path)
    args = parser.parse_args()
    oracle = json.loads(args.cohort.read_text())["answer_key"]
    selected = set(args.cases.split(","))
    for source in args.sources.split(","):
        rows = {}
        for directory in args.run_dirs:
            if args.agent == "codex":
                directory = directory / "runs"
            for path in directory.glob(f"*-{source}.json"):
                row = json.loads(path.read_text())
                if row["case"] not in selected:
                    continue
                if row["case"] in rows:
                    raise ValueError(f"Multiple attempts for {source} {row['case']}")
                rows[row["case"]] = row
        if rows.keys() != selected:
            raise ValueError(f"Missing questions for {source}: {sorted(selected - rows.keys())}")
        print(json.dumps(summarize(args.agent, source, list(rows.values()), oracle, args.codex_rollouts)))


if __name__ == "__main__":
    main()
