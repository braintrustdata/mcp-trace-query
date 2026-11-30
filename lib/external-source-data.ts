import { z } from "zod";
import { postBraintrust, requiredEnv, serviceUrl } from "./platform.js";

export interface ExternalSpan {
  spanId: string;
  name: string;
  type: "task" | "tool" | "llm";
  offsetMs: number;
  durationMs: number;
  input: Record<string, unknown>;
  output: Record<string, unknown>;
  error?: string;
  metadata: Record<string, unknown>;
  usage?: { input: number; output: number; cost: number };
}

export interface ExternalTrace {
  traceId: string;
  created: Date;
  name?: string;
  durationMs?: number;
  error?: string;
  input: Record<string, unknown>;
  output: Record<string, unknown>;
  metadata: Record<string, unknown>;
  tags?: string[];
  children?: ExternalSpan[];
}

const LANGFUSE_HOST_URL = serviceUrl(
  "LANGFUSE_HOST_URL",
  "https://cloud.langfuse.com",
);

async function seedBraintrust(
  projectId: string,
  traces: ExternalTrace[],
): Promise<void> {
  const rows = traces.flatMap((trace) => [
    {
      id: trace.traceId,
      span_id: trace.traceId,
      root_span_id: trace.traceId,
      project_id: projectId,
      log_id: "g",
      created: trace.created.toISOString(),
      span_attributes: {
        name: trace.name ?? "support-conversation",
        type: "task",
      },
      input: trace.input,
      output: trace.output,
      metadata: trace.metadata,
      ...(trace.tags === undefined ? {} : { tags: trace.tags }),
      ...(trace.error ? { error: trace.error } : {}),
      ...(trace.durationMs !== undefined
        ? {
            metrics: {
              start: trace.created.getTime() / 1000,
              end: (trace.created.getTime() + trace.durationMs) / 1000,
            },
          }
        : {}),
    },
    ...(trace.children ?? []).map((child) => ({
      id: child.spanId,
      span_id: child.spanId,
      root_span_id: trace.traceId,
      span_parents: [trace.traceId],
      project_id: projectId,
      log_id: "g",
      created: new Date(trace.created.getTime() + child.offsetMs).toISOString(),
      span_attributes: { name: child.name, type: child.type },
      input: child.input,
      output: child.output,
      metadata: child.metadata,
      ...(child.error ? { error: child.error } : {}),
      metrics: {
        start: (trace.created.getTime() + child.offsetMs) / 1000,
        end:
          (trace.created.getTime() + child.offsetMs + child.durationMs) / 1000,
        ...(child.usage
          ? {
              prompt_tokens: child.usage.input,
              completion_tokens: child.usage.output,
              estimated_cost: child.usage.cost,
            }
          : {}),
      },
    })),
  ]);
  for (let start = 0; start < rows.length; start += 200) {
    await postBraintrust(`/v1/project_logs/${projectId}/insert`, {
      events: rows.slice(start, start + 200),
    });
  }
}

function langfuseAuthHeader(): string {
  const credentials = `${requiredEnv("LANGFUSE_PUBLIC_KEY")}:${requiredEnv("LANGFUSE_SECRET_KEY")}`;
  return `Basic ${Buffer.from(credentials).toString("base64")}`;
}

function otelString(key: string, value: string) {
  return { key, value: { stringValue: value } };
}

function observationMetadata(metadata: Record<string, unknown>) {
  return [
    otelString("langfuse.observation.metadata", JSON.stringify(metadata)),
    ...[
      ["environment", "langfuse.environment"],
      ["release", "langfuse.release"],
      ["user_id", "user.id"],
    ].flatMap(([key, attribute]) =>
      typeof metadata[key] === "string"
        ? [otelString(attribute, metadata[key])]
        : [],
    ),
  ];
}

function langfuseSpan(trace: ExternalTrace) {
  const startNanos = BigInt(trace.created.getTime()) * 1_000_000n;
  const { session_id: sessionId, ...traceMetadata } = trace.metadata;
  const name = trace.name ?? "support-conversation";
  return {
    traceId: trace.traceId,
    spanId: trace.traceId.slice(0, 16),
    name,
    kind: 1,
    startTimeUnixNano: startNanos.toString(),
    endTimeUnixNano: (
      startNanos +
      BigInt(trace.durationMs ?? 800) * 1_000_000n
    ).toString(),
    ...(trace.error ? { status: { code: 2, message: trace.error } } : {}),
    attributes: [
      otelString("langfuse.trace.name", name),
      otelString("langfuse.trace.input", JSON.stringify(trace.input)),
      otelString("langfuse.trace.output", JSON.stringify(trace.output)),
      otelString("langfuse.observation.input", JSON.stringify(trace.input)),
      otelString("langfuse.observation.output", JSON.stringify(trace.output)),
      otelString("session.id", String(sessionId)),
      ...(trace.tags?.length
        ? [
            {
              key: "langfuse.trace.tags",
              value: {
                arrayValue: {
                  values: trace.tags.map((stringValue) => ({ stringValue })),
                },
              },
            },
          ]
        : []),
      ...observationMetadata(trace.metadata),
      ...(trace.error
        ? [
            otelString("langfuse.observation.level", "ERROR"),
            otelString("langfuse.observation.status_message", trace.error),
          ]
        : []),
      ...Object.entries(traceMetadata).map(([key, value]) =>
        otelString(`langfuse.trace.metadata.${key}`, String(value)),
      ),
    ],
  };
}

function langfuseChild(trace: ExternalTrace, child: ExternalSpan) {
  const startNanos =
    BigInt(trace.created.getTime() + child.offsetMs) * 1_000_000n;
  return {
    traceId: trace.traceId,
    spanId: child.spanId,
    parentSpanId: trace.traceId.slice(0, 16),
    name: child.name,
    kind: 1,
    startTimeUnixNano: startNanos.toString(),
    endTimeUnixNano: (
      startNanos +
      BigInt(child.durationMs) * 1_000_000n
    ).toString(),
    ...(child.error ? { status: { code: 2, message: child.error } } : {}),
    attributes: [
      otelString(
        "langfuse.observation.type",
        child.type === "llm"
          ? "generation"
          : child.type === "tool"
            ? "tool"
            : "span",
      ),
      otelString("langfuse.observation.input", JSON.stringify(child.input)),
      otelString("langfuse.observation.output", JSON.stringify(child.output)),
      ...observationMetadata(child.metadata),
      ...(child.error
        ? [
            otelString("langfuse.observation.level", "ERROR"),
            otelString("langfuse.observation.status_message", child.error),
          ]
        : []),
      ...(child.usage
        ? [
            otelString(
              "langfuse.observation.model.name",
              String(child.metadata.model),
            ),
            otelString(
              "langfuse.observation.usage_details",
              JSON.stringify({
                input: child.usage.input,
                output: child.usage.output,
                total: child.usage.input + child.usage.output,
              }),
            ),
            otelString(
              "langfuse.observation.cost_details",
              JSON.stringify({ total: child.usage.cost }),
            ),
          ]
        : []),
    ],
  };
}

async function seedLangfuse(traces: ExternalTrace[]): Promise<void> {
  const allSpans = traces.flatMap((trace) => [
    langfuseSpan(trace),
    ...(trace.children ?? []).map((child) => langfuseChild(trace, child)),
  ]);
  for (let start = 0; start < allSpans.length; start += 200) {
    const spans = allSpans.slice(start, start + 200);
    const response = await fetch(
      `${LANGFUSE_HOST_URL}/api/public/otel/v1/traces`,
      {
        method: "POST",
        redirect: "error",
        headers: {
          Authorization: langfuseAuthHeader(),
          "Content-Type": "application/json",
        },
        body: JSON.stringify({
          resourceSpans: [
            {
              resource: {
                attributes: [otelString("service.name", "tau2-benchmark")],
              },
              scopeSpans: [{ scope: { name: "tau2-benchmark" }, spans }],
            },
          ],
        }),
      },
    );
    if (!response.ok) {
      throw new Error(
        `Failed to seed Langfuse (${response.status}): ${await response.text()}`,
      );
    }
  }
}

async function langfuseTraceCount(from: Date, to: Date): Promise<number> {
  const query = {
    view: "observations",
    metrics: [{ measure: "count", aggregation: "count" }],
    dimensions: [],
    filters: [],
    fromTimestamp: from.toISOString(),
    toTimestamp: to.toISOString(),
  };
  const response = await fetch(
    `${LANGFUSE_HOST_URL}/api/public/v2/metrics?query=${encodeURIComponent(JSON.stringify(query))}`,
    { headers: { Authorization: langfuseAuthHeader() }, redirect: "error" },
  );
  if (!response.ok) {
    throw new Error(
      `Failed to count Langfuse traces (${response.status}): ${await response.text()}`,
    );
  }
  const parsed = z
    .object({ data: z.array(z.object({ count_count: z.coerce.number() })) })
    .parse(await response.json());
  return parsed.data[0]?.count_count ?? 0;
}

async function braintrustTraceCount(projectId: string): Promise<number> {
  const result = z.object({ data: z.array(z.object({ n: z.number() })) }).parse(
    await postBraintrust("/btql", {
      query: `SELECT count(*) AS n FROM project_logs('${projectId}')`,
    }),
  );
  return result.data[0]?.n ?? 0;
}

async function waitForCount(
  label: string,
  expected: number,
  count: () => Promise<number>,
): Promise<void> {
  let observed = 0;
  for (let attempt = 0; attempt < 240; attempt += 1) {
    observed = await count();
    if (observed > expected)
      throw new Error(`${label} contains more spans than the fixture`);
    if (observed === expected) {
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, 500));
  }
  throw new Error(
    `Expected ${expected} ${label} traces to become queryable, saw ${observed}`,
  );
}

export async function appendExternalTraces(
  target: { source: "braintrust"; projectId: string } | { source: "langfuse" },
  traces: ExternalTrace[],
  existingSpans: number,
): Promise<void> {
  if (!traces.length) throw new Error("Cannot seed an empty fixture");
  let from = Infinity;
  let to = -Infinity;
  for (const trace of traces) {
    from = Math.min(from, trace.created.getTime());
    to = Math.max(to, trace.created.getTime() + (trace.durationMs ?? 0));
    for (const child of trace.children ?? []) {
      from = Math.min(from, trace.created.getTime() + child.offsetMs);
      to = Math.max(
        to,
        trace.created.getTime() + child.offsetMs + child.durationMs,
      );
    }
  }
  const count =
    target.source === "braintrust"
      ? () => braintrustTraceCount(target.projectId)
      : () => langfuseTraceCount(new Date(from - 1000), new Date(to + 1000));
  const existing = await count();
  if (existing !== existingSpans) {
    throw new Error(
      `${target.source} fixture expected ${existingSpans} existing spans, found ${existing}`,
    );
  }
  for (let start = 0; start < traces.length; start += 200) {
    const batch = traces.slice(start, start + 200);
    if (target.source === "braintrust") {
      await seedBraintrust(target.projectId, batch);
    } else {
      await seedLangfuse(batch);
    }
  }
  await waitForCount(
    target.source,
    traces.reduce(
      (n, trace) => n + 1 + (trace.children?.length ?? 0),
      existing,
    ),
    count,
  );
}
