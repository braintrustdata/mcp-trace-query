import json
import os
import sys
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import islice
from pathlib import Path
from uuid import UUID, uuid5

import requests
from langsmith import Client
from langsmith.utils import LangSmithNotFoundError

from tau2_mcp_run import endpoint as checked_endpoint

stage = sys.argv[1] if len(sys.argv) == 2 else None
if stage not in {"probe", "full"}:
    raise ValueError("Usage: tau2_seed_langsmith.py [probe|full]")

root = Path(os.environ["TAU2_MCP_FIXTURE_DIR"]).expanduser().resolve()
fixture = json.loads((root / "fixture-info.json").read_text())
name = os.environ.get("TAU2_LANGSMITH_PROJECT") or f'tau2-mcp-efficiency-{fixture["cohortSha256"][:12]}'
endpoint = checked_endpoint("TAU2_LANGSMITH_API_URL", "https://api.smith.langchain.com")
key = os.environ["TAU2_LANGSMITH_API_KEY"]
rest = requests.Session()
rest.max_redirects = 0
rest.headers.update({"X-API-Key": key})
workspaces = rest.get(endpoint + "/api/v1/workspaces", timeout=15)
workspaces.raise_for_status()
workspace_ids = [row["id"] for row in workspaces.json()]
if workspace := os.environ.get("TAU2_LANGSMITH_WORKSPACE_ID"):
    if workspace not in workspace_ids:
        raise ValueError("LangSmith key cannot access the requested workspace")
else:
    if len(workspace_ids) != 1:
        raise ValueError("Set TAU2_LANGSMITH_WORKSPACE_ID to one workspace accessible to this key")
    [workspace] = workspace_ids
workspace_ids = [workspace]
write_errors = []
client = Client(
    api_url=endpoint,
    api_key=key,
    workspace_id=workspace_ids[0],
    timeout_ms=90_000,
    auto_batch_tracing=False,
    tracing_sampling_rate=1.0,
    tracing_error_callback=write_errors.append,
)


def runs_for(trace):
    trace_id = str(UUID(trace["traceId"]))
    start = datetime.fromisoformat(trace["created"])
    order = start.strftime("%Y%m%dT%H%M%S%fZ") + trace_id
    yield dict(
        id=trace_id,
        trace_id=trace_id,
        dotted_order=order,
        session_name=name,
        name=trace["name"],
        run_type="chain",
        start_time=start.isoformat(),
        end_time=(start + timedelta(milliseconds=trace["durationMs"])).isoformat(),
        inputs=trace["input"],
        outputs=trace["output"],
        extra={"metadata": trace["metadata"]},
    )
    for child in trace["children"]:
        child_id = str(uuid5(UUID(trace_id), child["spanId"]))
        span_start = start + timedelta(milliseconds=child["offsetMs"])
        metadata = dict(child["metadata"])
        if usage := child.get("usage"):
            metadata.update(
                ls_model_name=child["metadata"]["model"],
                usage_metadata=dict(
                    input_tokens=usage["input"],
                    output_tokens=usage["output"],
                    total_tokens=usage["input"] + usage["output"],
                    total_cost=usage["cost"],
                ),
            )
        yield dict(
            id=child_id,
            trace_id=trace_id,
            parent_run_id=trace_id,
            dotted_order=order + "." + span_start.strftime("%Y%m%dT%H%M%S%fZ") + child_id,
            session_name=name,
            name=child["name"],
            run_type={"llm": "llm", "tool": "tool", "task": "chain"}[child["type"]],
            start_time=span_start.isoformat(),
            end_time=(span_start + timedelta(milliseconds=child["durationMs"])).isoformat(),
            inputs=child["input"],
            outputs=child["output"],
            error=child.get("error"),
            extra={"metadata": metadata},
        )


def upload(traces):
    runs = [run for trace in traces for run in runs_for(trace)]
    client.multipart_ingest(create=runs)
    if write_errors:
        raise RuntimeError("LangSmith rejected a batch") from write_errors[0]
    return len(runs)


def existing_trace():
    with (root / "fixture.jsonl").open() as stream:
        return json.loads(next(stream))


def verify_one(trace):
    trace_id = UUID(trace["traceId"])
    expected = list(runs_for(trace))
    for _ in range(30):
        try:
            found = client.read_run(trace_id, load_child_runs=True)
            if len(found.child_runs or []) == len(expected) - 1:
                break
        except LangSmithNotFoundError:
            pass
        time.sleep(2)
    else:
        raise RuntimeError("Timed out waiting for probe trace and all children")
    assert found.extra["metadata"]["agent_cost_usd"] == trace["metadata"]["agent_cost_usd"]
    assert found.inputs == trace["input"] and found.outputs == trace["output"]
    actual = {str(run.id): run for run in found.child_runs}
    for run in expected[1:]:
        current = actual[run["id"]]
        assert str(current.parent_run_id) == str(trace_id)
        assert (current.inputs or {}) == run["inputs"] and (current.outputs or {}) == run["outputs"]
        usage = run["extra"]["metadata"].get("usage_metadata")
        if usage and abs(Decimal(str(usage["total_cost"])) - (current.total_cost or Decimal(0))) > Decimal(
            "0.000000001"
        ):
            raise ValueError(f'LangSmith returned cost {current.total_cost}; expected {usage["total_cost"]}')
    print(
        f"Verified probe trace with {len(actual)} children, native costs, and preserved inputs and outputs", flush=True
    )


progress_file = root / "langsmith-progress.json"
progress = json.loads(progress_file.read_text()) if progress_file.exists() else {"traces": 0, "spans": 0}
if limit := os.environ.get("TAU2_LANGSMITH_MAX_IMPORT_TRACES"):
    if fixture["traces"] > int(limit):
        raise ValueError(f"Fixture exceeds TAU2_LANGSMITH_MAX_IMPORT_TRACES={limit}")

destination = {"endpoint": endpoint, "workspace": workspace, "project": name, "cohort_sha256": fixture["cohortSha256"]}
if progress_file.exists() and progress.get("destination") != destination:
    raise ValueError("Import destination changed; use a fresh fixture directory for a new import")
progress["destination"] = destination

try:
    project = client.read_project(project_name=name)
    if not progress_file.exists():
        raise ValueError("Choose a new benchmark project name; this project already exists")
except LangSmithNotFoundError:
    project = client.create_project(
        name,
        description="Directional MCP benchmark on the pinned public τ²-bench subset.",
        metadata={"cohort_sha256": fixture["cohortSha256"]},
    )
response = rest.get(endpoint + f"/api/v1/sessions/{project.id}", timeout=15)
response.raise_for_status()
if response.json()["trace_tier"] != "shortlived":
    assert not progress["traces"], "Project retention changed after ingest"
    patch = rest.patch(endpoint + f"/api/v1/sessions/{project.id}", json={"trace_tier": "shortlived"}, timeout=15)
    patch.raise_for_status()
    response = rest.get(endpoint + f"/api/v1/sessions/{project.id}", timeout=15)
    response.raise_for_status()
assert response.json()["trace_tier"] == "shortlived", "Project must use base retention"
trace = existing_trace()
if not progress["traces"]:
    progress["spans"] = upload([trace])
    progress["traces"] = 1
    progress_file.write_text(json.dumps(progress))
verify_one(trace)
if stage == "probe":
    raise SystemExit(0)
assert stage == "full"
with (root / "fixture.jsonl").open() as stream:
    for _ in range(progress["traces"]):
        next(stream)
    while batch := list(islice((json.loads(line) for line in stream), 16)):
        progress["spans"] += upload(batch)
        progress["traces"] += len(batch)
        progress_file.write_text(json.dumps(progress))
        if progress["traces"] % 256 == 1 or progress["traces"] == fixture["traces"]:
            print("LangSmith accepted", progress, flush=True)
assert (progress["traces"], progress["spans"]) == (fixture["traces"], fixture["spans"])
for _ in range(60):
    stats = client.get_run_stats(project_ids=[project.id])
    if int(stats["run_count"]) == fixture["spans"]:
        break
    time.sleep(3)
else:
    raise RuntimeError(f'LangSmith indexed {stats["run_count"]} of {fixture["spans"]} runs')
roots = client.list_runs(project_id=project.id, is_root=True, select=["id"], limit=fixture["traces"] + 1)
assert {run.id.hex for run in roots} == set(json.loads((root / "cohort.json").read_text())["trace_ids"])
(root / "langsmith.json").write_text(
    json.dumps({**fixture, "projectId": str(project.id), "projectName": name, "workspaceId": workspace})
)
print(f'LangSmith indexed all {fixture["traces"]} root IDs and {fixture["spans"]} total runs', flush=True)
