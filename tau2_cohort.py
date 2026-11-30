import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path

from tau2_investigation_cases import ARCHIVE_SHA256, build, cases, default_case_ids


def prepare(archive, size):
    rows = {}
    for path in sorted(archive.glob("*.json")):
        domain = path.name.split("_")[1].split("-")[0]
        for trace in json.loads(path.read_bytes())["simulations"]:
            trace_id = trace["id"].replace("-", "").lower()
            if trace_id in rows:
                raise ValueError(f"Duplicate simulation ID: {trace_id}")
            rows[trace_id] = (domain, len(trace["messages"]) + 1)

    if size == 4000:
        selected = {trace_id for trace_id, (domain, _) in rows.items() if domain != "telecom"}
        telecom = sorted(
            (trace_id for trace_id, (domain, _) in rows.items() if domain == "telecom"),
            key=lambda trace_id: hashlib.sha256(f"langsmith-pilot-v1:{trace_id}".encode()).digest(),
        )
        selected.update(telecom[: size - len(selected)])
    else:
        selected = set(rows)
    trace_ids = sorted(selected)
    span_count = sum(rows[trace_id][1] for trace_id in trace_ids)
    if (len(trace_ids), span_count) != (size, {4000: 133062, 10832: 430736}[size]):
        raise ValueError("Unexpected cohort size")
    oracle = build(archive, selected)
    return {
        "archive_sha256": ARCHIVE_SHA256,
        "trace_ids_sha256": hashlib.sha256("\n".join(trace_ids).encode()).hexdigest(),
        "trace_count": size,
        "span_count": span_count,
        "trace_counts_by_domain": dict(Counter(rows[trace_id][0] for trace_id in trace_ids)),
        "trace_ids": trace_ids,
        "questions": {key: cases[key] for key in default_case_ids},
        "answer_key": oracle,
    }


def load_fixtures(directory, sources):
    cohort_path = directory / "cohort.json"
    cohort = json.loads(cohort_path.read_text()) if cohort_path.is_file() else None
    manifests = {source: json.loads((directory / f"{source}.json").read_text()) for source in sources}
    expected = (10832, 430736) if cohort is None else (cohort["trace_count"], cohort["span_count"])
    for source, fixture in manifests.items():
        if (fixture["sha256"], fixture["traces"], fixture["spans"]) != (ARCHIVE_SHA256, *expected):
            raise ValueError(f"{source} fixture differs from the pinned cohort")
        if cohort is not None and fixture["cohortSha256"] != cohort["trace_ids_sha256"]:
            raise ValueError(f"{source} has a different set of trace IDs")
    if len({(fixture["from"], fixture["to"]) for fixture in manifests.values()}) != 1:
        raise ValueError("Every fixture must cover the same time window")
    return cohort, manifests


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Generate an exact τ²-bench benchmark cohort and answer key.")
    parser.add_argument("archive", type=Path)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--traces", type=int, choices=[4000, 10832], required=True)
    args = parser.parse_args()
    args.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    cohort = prepare(args.archive, args.traces)
    (args.directory / "cohort.json").write_text(json.dumps(cohort, indent=2) + "\n")
    print(cohort["trace_count"], "traces,", cohort["span_count"], "spans,", cohort["trace_ids_sha256"])
