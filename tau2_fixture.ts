import { createHash } from "node:crypto";
import { createWriteStream } from "node:fs";
import { readFile, writeFile } from "node:fs/promises";
import { once } from "node:events";
import { join } from "node:path";
import { finished } from "node:stream/promises";
import { z } from "zod";
import { loadTau2Fixture } from "./lib/tau2-fixture.js";
import { appendExternalTraces } from "./lib/external-source-data.js";
import { createProject } from "./lib/platform.js";

const cohortSchema = z.object({
  archive_sha256: z.string(),
  trace_ids_sha256: z.string(),
  trace_count: z.number(),
  span_count: z.number(),
  trace_ids: z.array(z.string().regex(/^[0-9a-f]{32}$/)),
});

const [archive, directory, anchorText, action = "prepare"] =
  process.argv.slice(2);
if (
  !archive ||
  !directory ||
  !anchorText ||
  !["prepare", "braintrust", "langfuse"].includes(action)
) {
  throw new Error(
    "Usage: tau2_fixture.ts <exports> <fixture-dir> <UTC anchor> [prepare|braintrust|langfuse]",
  );
}
const anchor = new Date(anchorText);
if (!Number.isFinite(anchor.getTime()))
  throw new Error("Expected a UTC fixture anchor");

const cohort = cohortSchema.parse(
  JSON.parse(await readFile(join(directory, "cohort.json"), "utf8")),
);
const { traces, sha256 } = await loadTau2Fixture(archive, anchor, true);
const ids = new Set(cohort.trace_ids);
const selected = traces
  .filter((trace) => ids.has(trace.traceId))
  .sort((a, b) => a.traceId.localeCompare(b.traceId));
const digest = createHash("sha256")
  .update(selected.map((trace) => trace.traceId).join("\n"))
  .digest("hex");
const spans = selected.reduce(
  (n, trace) => n + 1 + (trace.children?.length ?? 0),
  0,
);
if (
  sha256 !== cohort.archive_sha256 ||
  digest !== cohort.trace_ids_sha256 ||
  selected.length !== cohort.trace_count ||
  spans !== cohort.span_count
) {
  throw new Error("Fixture differs from the pinned cohort");
}
if (selected.length === 4000) {
  const end = anchor.getTime();
  const start = end - 8 * 60 * 60 * 1000;
  const earliest = Math.min(
    ...selected.map((trace) => trace.created.getTime()),
  );
  const latest = Math.max(...selected.map((trace) => trace.created.getTime()));
  for (const trace of selected) {
    const fraction = (trace.created.getTime() - earliest) / (latest - earliest);
    trace.created = new Date(start + Math.round(fraction * (end - start)));
  }
}
let first = Infinity;
let firstRoot = Infinity;
let last = -Infinity;
let lastRoot = -Infinity;
let maxDuration = 0;
for (const trace of selected) {
  const start = trace.created.getTime();
  first = Math.min(first, start);
  firstRoot = Math.min(firstRoot, start);
  last = Math.max(last, start + (trace.durationMs ?? 0));
  lastRoot = Math.max(lastRoot, start);
  maxDuration = Math.max(maxDuration, trace.durationMs ?? 0);
  for (const child of trace.children ?? []) {
    first = Math.min(first, start + child.offsetMs);
    last = Math.max(last, start + child.offsetMs + child.durationMs);
  }
}
const fixture = {
  from: new Date(
    selected.length === 4000
      ? Math.min(first - 1, anchor.getTime() - 8 * 60 * 60 * 1000 - 1000)
      : firstRoot - 1000,
  ).toISOString(),
  to: new Date(
    selected.length === 4000
      ? Math.max(last + 1, lastRoot + maxDuration + 1000)
      : anchor.getTime(),
  ).toISOString(),
  sha256,
  cohortSha256: digest,
  traces: selected.length,
  spans,
};
const manifest = JSON.stringify(fixture, null, 2) + "\n";
if (action === "prepare") {
  const stream = createWriteStream(join(directory, "fixture.jsonl"), {
    mode: 0o600,
    flags: "wx",
  });
  for (const trace of selected) {
    if (!stream.write(JSON.stringify(trace) + "\n"))
      await once(stream, "drain");
  }
  stream.end();
  await finished(stream);
  await writeFile(join(directory, "fixture-info.json"), manifest, {
    mode: 0o600,
  });
} else {
  if (
    (await readFile(join(directory, "fixture-info.json"), "utf8")) !== manifest
  ) {
    throw new Error("Use the same archive and anchor for each seed");
  }
  if (action === "braintrust") {
    const projectId = await createProject(
      `tau2-mcp-${selected.length}`,
    );
    await appendExternalTraces(
      { source: "braintrust", projectId },
      selected,
      0,
    );
    await writeFile(
      join(directory, "braintrust.json"),
      JSON.stringify({ ...fixture, projectId }),
      { mode: 0o600 },
    );
  } else {
    await appendExternalTraces({ source: "langfuse" }, selected, 0);
    await writeFile(join(directory, "langfuse.json"), manifest, {
      mode: 0o600,
    });
  }
}
console.log(JSON.stringify({ action, ...fixture }, null, 2));
