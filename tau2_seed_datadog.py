import json
import os
import sys
import time
from datetime import UTC, datetime, timedelta
from itertools import islice
from pathlib import Path

import requests

from tau2_mcp_run import endpoint

root = Path(os.environ["TAU2_MCP_FIXTURE_DIR"]).expanduser().resolve()
fixture = json.loads((root / "fixture-info.json").read_text())
cohort = json.loads((root / "cohort.json").read_text())
app = os.environ.get("TAU2_DATADOG_APP") or f"tau2-mcp-efficiency-{fixture['cohortSha256'][:12]}-native"
site = os.environ.get("TAU2_DATADOG_SITE", "us5.datadoghq.com")
base = endpoint("TAU2_DATADOG_API_URL", f"https://api.{site}")
key = os.environ["TAU2_DATADOG_API_KEY"]
app_key = os.environ["TAU2_DATADOG_APP_KEY"]
epoch = datetime(1970, 1, 1, tzinfo=UTC)


def text_value(value):
    if value is None:
        return ""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def spans(trace):
    trace_id = trace["traceId"]
    parent = str(int(trace_id[:16], 16))
    start = (datetime.fromisoformat(trace["created"]) - epoch) // timedelta(microseconds=1) * 1000
    domain = trace["metadata"]["domain"]
    yield dict(
        trace_id=trace_id,
        span_id=parent,
        parent_id="undefined",
        name=trace["name"],
        start_ns=start,
        duration=max(1, trace["durationMs"] * 1_000_000),
        status="ok",
        tags=[f"domain:{domain}", f'task_id:{trace["metadata"]["task_id"]}'],
        meta=dict(
            kind="agent",
            input={"value": text_value(trace["input"].get("content"))},
            output={"value": text_value(trace["output"].get("content"))},
            metadata=trace["metadata"],
        ),
    )
    for child in trace["children"]:
        output = child["output"]
        kind = child["type"]
        metadata = child["metadata"]
        tags = [f"domain:{domain}", f'role:{metadata["role"]}']
        metrics = {}
        meta = dict(kind=kind, metadata=metadata)
        if kind == "llm":
            message = {"role": "assistant", "content": text_value(output.get("content"))}
            if calls := output.get("tool_calls"):
                message["tool_calls"] = [
                    {"name": c["name"], "tool_id": c["id"], "arguments": c["arguments"]} for c in calls
                ]
            meta.update(output={"messages": [message]}, model_name=metadata["model"])
            if usage := child.get("usage"):
                metrics.update(
                    input_tokens=usage["input"],
                    output_tokens=usage["output"],
                    total_tokens=usage["input"] + usage["output"],
                    total_cost=usage["cost"],
                )
        elif kind == "tool":
            tags.append(f'requestor:{metadata["requestor"]}')
            meta.update(input={"value": text_value(child["input"])}, output={"value": text_value(output["content"])})
            if child.get("error"):
                meta["error"] = {"message": child["error"]}
        else:
            meta["input"] = {"value": text_value(child["input"].get("content"))}
            if requests_to_tools := child["input"].get("tool_calls"):
                meta["input"]["parameters"] = {"tool_calls": requests_to_tools}
        yield dict(
            trace_id=trace_id,
            span_id=str(int(child["spanId"], 16)),
            parent_id=parent,
            name=child["name"],
            start_ns=start + child["offsetMs"] * 1_000_000,
            duration=max(1, child["durationMs"] * 1_000_000),
            status="error" if child.get("error") else "ok",
            tags=tags,
            meta=meta,
            **({"metrics": metrics} if metrics else {}),
        )


def verify_probe():
    trace = json.loads(next((root / "fixture.jsonl").open()))
    expected = {r["span_id"]: r for r in spans(trace)}
    with requests.Session() as session:
        session.max_redirects = 0
        session.headers.update({"DD-API-KEY": key, "DD-APPLICATION-KEY": app_key})
        params = {
            "filter[ml_app]": app,
            "filter[from]": fixture["from"],
            "filter[to]": "now",
            "filter[trace_id]": trace["traceId"],
            "page[limit]": len(expected) + 1,
            "include_attachments": "true",
        }
        for _ in range(15):
            r = session.get(base + "/api/v2/llm-obs/v1/spans/events", params=params, timeout=15)
            r.raise_for_status()
            found = {x["attributes"]["span_id"]: x["attributes"] for x in r.json()["data"]}
            if len(found) == len(expected):
                break
            time.sleep(3)
        else:
            raise RuntimeError(
                f"Agent Observability search for the smoke trace returned {len(found)} of {len(expected)} spans"
            )
    assert found.keys() == expected.keys()
    for span_id, span in expected.items():
        got = found[span_id]
        assert got["trace_id"] == span["trace_id"]
        assert got["span_kind"] == span["meta"]["kind"]
        assert got["status"] == span["status"]
        assert abs(got["duration"] - span["duration"]) < 1
        if span.get("metrics"):
            seen = got.get("metrics", {})
            assert seen["input_tokens"] == span["metrics"]["input_tokens"]
            cost = seen.get("total_cost", seen.get("estimated_total_cost", -1) / 1e9)
            assert abs(cost - span["metrics"]["total_cost"]) < 0.000000002
        if span["meta"]["kind"] == "agent":
            assert got["metadata"]["agent_cost_usd"] == span["meta"]["metadata"]["agent_cost_usd"]
    print(
        f"Agent Observability indexed {len(found)} spans with the original trace ID, status, duration, and costs.",
        flush=True,
    )


mode = sys.argv[1]
assert mode in {"smoke", "full", "verify-probe"}
if mode == "verify-probe":
    verify_probe()
    raise SystemExit(0)
destination_file = root / "datadog-destination.json"
destination = {"endpoint": base, "app": app, "cohort_sha256": fixture["cohortSha256"]}
if destination_file.exists() and json.loads(destination_file.read_text()) != destination:
    raise ValueError("Import destination changed; use a fresh fixture directory for a new import")
if not destination_file.exists():
    if (root / "datadog-native-progress.jsonl").exists():
        raise ValueError("Saved import progress has no destination record; use a fresh fixture directory")
    destination_file.write_text(json.dumps(destination))

progress = root / "datadog-native-progress.jsonl"
accepted = {}
if progress.exists():
    for line in progress.open():
        for trace_id, count in json.loads(line).items():
            assert trace_id not in accepted
            accepted[trace_id] = count
if mode == "smoke" and accepted:
    verify_probe()
    raise SystemExit(0)
with requests.Session() as session:
    session.max_redirects = 0
    session.headers.update({"DD-API-KEY": key})
    validation = session.get(base + "/api/v1/validate", timeout=15)
    validation.raise_for_status()
    assert validation.json()["valid"] is True
    with (root / "fixture.jsonl").open() as stream, progress.open("a") as ledger:
        pending = (trace for line in stream if (trace := json.loads(line))["traceId"] not in accepted)
        if mode == "smoke":
            pending = islice(pending, 1)
        while batch := list(islice(pending, 16)):
            spans_to_send = [span for trace in batch for span in spans(trace)]
            body = {
                "data": {
                    "type": "span",
                    "attributes": {"ml_app": app, "tags": ["env:benchmark"], "spans": spans_to_send},
                }
            }
            encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
            assert len(encoded) < 6 * 1024 * 1024
            for attempt in range(4):
                response = session.post(
                    base + "/api/intake/llm-obs/v1/trace/spans",
                    data=encoded,
                    headers={"Content-Type": "application/json"},
                    timeout=(10, 45),
                    allow_redirects=False,
                )
                if response.status_code != 429:
                    break
                time.sleep(2**attempt)
            if response.status_code != 202:
                raise RuntimeError(f"Native Datadog intake returned {response.status_code}: {response.text[:310]}")
            sizes = {r["traceId"]: len(r["children"]) + 1 for r in batch}
            assert sum(sizes.values()) == len(spans_to_send)
            ledger.write(json.dumps(sizes) + "\n")
            ledger.flush()
            accepted.update(sizes)
            if mode == "smoke" or len(accepted) % 256 < 16:
                print(f"Native intake accepted {len(accepted)} traces and {sum(accepted.values())} spans", flush=True)
if mode == "smoke":
    verify_probe()
else:
    assert set(accepted) == set(cohort["trace_ids"]) and sum(accepted.values()) == fixture["spans"]
    print(f'Native intake accepted all {len(accepted)} traces and {fixture["spans"]} spans in {app}', flush=True)
    (root / "datadog-accepted.json").write_text(json.dumps({**fixture, "app": app, "site": site}))
