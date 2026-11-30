import collections
import json
import os
import time
from pathlib import Path

import requests

from tau2_mcp_run import endpoint

root = Path(os.environ["TAU2_MCP_FIXTURE_DIR"]).expanduser().resolve()
fixture = json.loads((root / "datadog-accepted.json").read_text())
headers = {
    "DD-API-KEY": os.environ["TAU2_DATADOG_API_KEY"],
    "DD-APPLICATION-KEY": os.environ["TAU2_DATADOG_APP_KEY"],
}
site = os.environ.get("TAU2_DATADOG_SITE", "us5.datadoghq.com")
api = endpoint("TAU2_DATADOG_API_URL", f"https://api.{site}") + "/api/v2/llm-obs/v1/spans/events"


def read(session, request, kind=None):
    query = {
        "filter[ml_app]": fixture["app"],
        "filter[from]": fixture["from"],
        "filter[to]": "now",
        "include_attachments": "false",
        "page[limit]": 1000,
    }
    if kind:
        query["filter[span_kind]"] = kind
    seen = set()
    while True:
        for attempt in range(5):
            response = session.get(api, params=query, timeout=(10, 70))
            if response.status_code not in (429, 502, 503):
                break
            time.sleep(min(2**attempt, 20))
        response.raise_for_status()
        body = response.json()
        for row in body["data"]:
            yield row["attributes"]
        cursor = (body.get("meta", {}).get("page") or {}).get("after")
        if not cursor:
            return
        if cursor in seen:
            raise RuntimeError(f"Cursors repeated during {request}")
        seen.add(cursor)
        query["page[cursor]"] = cursor


expected_roots = {}
expected_spans = {}
with (root / "fixture.jsonl").open() as stream:
    for line in stream:
        trace = json.loads(line)
        trace_id = trace["traceId"]
        root_id = str(int(trace_id[:16], 16))
        expected_roots[trace_id] = (trace["durationMs"] * 1_000_000, trace["metadata"]["agent_cost_usd"])
        expected_spans[trace_id, root_id] = ("agent", "ok", None)
        for child in trace["children"]:
            cost = child.get("usage", {}).get("cost")
            expected_spans[trace_id, str(int(child["spanId"], 16))] = (
                child["type"],
                "error" if child.get("error") else "ok",
                cost,
            )
assert len(expected_roots) == fixture["traces"] and len(expected_spans) == fixture["spans"]
with requests.Session() as session:
    session.max_redirects = 0
    session.headers.update(headers)
    for attempt in range(7):
        roots = {
            a["trace_id"]: (a["duration"], a["metadata"]["agent_cost_usd"])
            for a in read(session, "root check", "agent")
        }
        print("Datadog roots indexed:", len(roots), flush=True)
        if len(roots) == fixture["traces"]:
            break
        time.sleep(5)
    assert roots == expected_roots, (len(roots), len(expected_roots))
    indexed = collections.Counter()
    differing_child_costs = 0
    missing_child_costs = 0
    for a in read(session, "full index check"):
        span_key = (a["trace_id"], a["span_id"])
        assert span_key in expected_spans, (span_key, a.get("span_kind"))
        kind, status, cost = expected_spans.pop(span_key)
        assert (a["span_kind"], a["status"]) == (kind, status)
        indexed[kind] += 1
        if cost is not None:
            observed = (a.get("metrics") or {}).get("estimated_total_cost")
            if observed is None:
                missing_child_costs += 1
            elif abs(observed / 1e9 - cost) > 2e-9:
                differing_child_costs += 1
        if sum(indexed.values()) % 25000 == 0:
            print("Datadog verified spans:", sum(indexed.values()), flush=True)
    assert not expected_spans, (len(expected_spans), indexed)
if differing_child_costs or missing_child_costs:
    raise ValueError(f"Datadog has {differing_child_costs} changed costs and {missing_child_costs} missing costs")
summary = {
    **fixture,
    "indexed_traces": len(roots),
    "indexed_spans": sum(indexed.values()),
    "indexed_by_span_kind": dict(indexed),
    "child_cost_mismatches": differing_child_costs,
    "missing_costs": missing_child_costs,
}
(root / "datadog.json").write_text(json.dumps(summary, indent=2) + "\n")
print(json.dumps(summary), flush=True)
