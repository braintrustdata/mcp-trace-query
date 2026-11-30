import { createHash } from "node:crypto";
import { readFile, readdir } from "node:fs/promises";
import { join } from "node:path";
import { z } from "zod";
import {
  type ExternalSpan,
  type ExternalTrace,
} from "./external-source-data.js";

const dialogMessage = z.object({
  timestamp: z.string(),
  content: z.string().nullable(),
  tool_calls: z
    .array(
      z.object({
        id: z.string(),
        name: z.string(),
        arguments: z.record(z.string(), z.unknown()),
      }),
    )
    .nullish(),
});
const messages = z.discriminatedUnion("role", [
  dialogMessage.extend({ role: z.literal("user") }),
  dialogMessage.extend({
    role: z.literal("assistant"),
    cost: z.number().nonnegative(),
    usage: z
      .object({
        prompt_tokens: z.number().int().nonnegative(),
        completion_tokens: z.number().int().nonnegative(),
      })
      .nullable(),
  }),
  z.object({
    role: z.literal("tool"),
    timestamp: z.string(),
    id: z.string(),
    content: z.string(),
    error: z.boolean(),
  }),
]);

const exportSchema = z.object({
  info: z.object({ agent_info: z.object({ llm: z.string().min(1) }) }),
  simulations: z
    .array(
      z.object({
        id: z.string().uuid(),
        task_id: z.string(),
        trial: z.number().int(),
        start_time: z.string(),
        duration: z.number().nonnegative(),
        agent_cost: z.number().nonnegative(),
        messages: z.array(messages).min(1),
      }),
    )
    .min(1),
});

const domainSchema = z.enum(["airline", "retail", "telecom"]);
type Domain = z.infer<typeof domainSchema>;
type Simulation = z.infer<typeof exportSchema>["simulations"][number];

function timestamp(value: string): number {
  const parsed = Date.parse(
    /[zZ]|[+-]\d\d:\d\d$/.test(value) ? value : `${value}Z`,
  );
  if (!Number.isFinite(parsed))
    throw new Error(`Invalid τ²-bench timestamp ${value}`);
  return parsed;
}

function normalizeRun(run: Simulation, domain: Domain, model: string) {
  const traceId = run.id.replaceAll("-", "");
  const started = timestamp(run.start_time);
  const calls = new Map<
    string,
    {
      name: string;
      arguments: Record<string, unknown>;
      requestor: "assistant" | "user";
    }
  >();
  const unresolved = new Set<string>();
  const children: ExternalSpan[] = run.messages.map((message, index) => {
    const span = {
      spanId: createHash("sha256")
        .update(`${run.id}:${index}`)
        .digest("hex")
        .slice(0, 16),
      offsetMs: timestamp(message.timestamp) - started,
      durationMs: 0,
      metadata: { domain, message_index: index, role: message.role },
    };
    if (message.role === "tool") {
      const call = calls.get(message.id);
      if (!call)
        throw new Error(`Missing tool request ${message.id} in ${run.id}`);
      if (
        domain === "retail" &&
        call.name === "exchange_delivered_order_items"
      ) {
        const order = z.string().parse(call.arguments.order_id);
        if (message.error) unresolved.add(order);
        else unresolved.delete(order);
      }
      return {
        ...span,
        name: call.name,
        type: "tool",
        input: call.arguments,
        output: { content: message.content, is_error: message.error },
        metadata: { ...span.metadata, requestor: call.requestor },
        ...(message.error ? { error: message.content } : {}),
      };
    }
    for (const call of message.tool_calls ?? []) {
      calls.set(call.id, { ...call, requestor: message.role });
    }
    if (message.role === "assistant") {
      if (message.usage === null && message.cost > 0) {
        throw new Error(`Missing token usage for paid message in ${run.id}`);
      }
      return {
        ...span,
        name: "assistant-message",
        type: "llm",
        input: {},
        output: { content: message.content, tool_calls: message.tool_calls },
        metadata: { ...span.metadata, model },
        ...(message.usage === null
          ? {}
          : {
              usage: {
                input: message.usage.prompt_tokens,
                output: message.usage.completion_tokens,
                cost: message.cost,
              },
            }),
      };
    }
    return {
      ...span,
      name: "user-message",
      type: "task",
      input: {
        content: message.content,
        ...(message.tool_calls?.length
          ? { tool_calls: message.tool_calls }
          : {}),
      },
      output: {},
    };
  });
  const initial = run.messages.find(
    (message) => message.role === "user" && message.content,
  );
  const final = run.messages.findLast(
    (message) => message.role === "assistant" && message.content,
  );
  const trace: ExternalTrace = {
    traceId,
    name: `${domain}-support-conversation`,
    created: new Date(started),
    durationMs: Math.ceil(run.duration * 1000),
    input: { content: initial?.content },
    output: { content: final?.content },
    metadata: {
      domain,
      task_id: run.task_id,
      trial: run.trial,
      agent_cost_usd: run.agent_cost,
    },
    children,
  };
  return { trace, affected: unresolved.size > 0 };
}

export async function loadTau2Fixture(
  path: string,
  anchor: Date,
  archive: boolean,
) {
  const files = archive
    ? (await readdir(path)).filter((name) => name.endsWith(".json")).sort()
    : [path];
  if (archive && files.length !== 26)
    throw new Error(`Expected 26 Tau2-bench exports, found ${files.length}`);
  const traces: ExternalTrace[] = [];
  const expectedIds: string[] = [];
  const traceIds = new Set<string>();
  const byDomain = { airline: 0, retail: 0, telecom: 0 };
  const digest = createHash("sha256");
  let latest = 0;
  for (const file of files) {
    const domain = archive
      ? domainSchema.parse(file.split("_")[1]?.split("-")[0])
      : "retail";
    const raw = await readFile(archive ? join(path, file) : file);
    if (archive) digest.update(file).update("\0");
    digest.update(raw);
    const { info, simulations } = exportSchema.parse(
      JSON.parse(raw.toString("utf8")),
    );
    byDomain[domain] += simulations.length;
    for (const run of simulations) {
      const { trace, affected } = normalizeRun(
        run,
        domain,
        info.agent_info.llm,
      );
      if (traceIds.has(trace.traceId))
        throw new Error(`Duplicate simulation ID ${run.id}`);
      traceIds.add(trace.traceId);
      traces.push(trace);
      if (affected) expectedIds.push(trace.traceId);
      latest = Math.max(
        latest,
        trace.created.getTime() + Math.ceil(run.duration * 1000),
      );
    }
  }
  if (archive && traceIds.size !== 10_832)
    throw new Error(
      `Expected 10,832 Tau2-bench traces, found ${traceIds.size}`,
    );
  const shift = anchor.getTime() - 24 * 60 * 60 * 1000 - latest;
  for (const trace of traces)
    trace.created.setTime(trace.created.getTime() + shift);
  return {
    traces,
    byDomain,
    expectedIds: expectedIds.sort(),
    sha256: digest.digest("hex"),
  };
}
