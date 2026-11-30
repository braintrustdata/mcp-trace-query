import { randomUUID } from "node:crypto";
import { z } from "zod";

export function requiredEnv(name: string): string {
  const value = process.env[name];
  if (!value) throw new Error(`Set ${name} before running this command`);
  return value;
}

export function serviceUrl(name: string, fallback: string): string {
  let url: URL;
  try {
    url = new URL(process.env[name] ?? fallback);
  } catch {
    throw new Error(`${name} must be a valid service URL`);
  }
  const local = ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname);
  if (
    url.username ||
    url.password ||
    url.hash ||
    url.search ||
    !(url.protocol === "https:" || (url.protocol === "http:" && local))
  ) {
    throw new Error(
      `${name} must use HTTPS (HTTP is allowed only on localhost), without embedded credentials or query parameters`,
    );
  }
  return url.toString().replace(/\/$/, "");
}

export async function postBraintrust(
  path: string,
  body: unknown,
): Promise<unknown> {
  const base = serviceUrl("BRAINTRUST_API_URL", "https://api.braintrust.dev");
  const response = await fetch(`${base}${path}`, {
    method: "POST",
    redirect: "error",
    headers: {
      Authorization: `Bearer ${requiredEnv("BRAINTRUST_API_KEY")}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify(body),
  });
  if (!response.ok)
    throw new Error(`${path}: ${response.status} ${await response.text()}`);
  return response.json();
}

export async function createProject(prefix: string): Promise<string> {
  const result = await postBraintrust("/v1/project", {
    name: `${prefix}-${randomUUID()}`,
    org_name: requiredEnv("BRAINTRUST_ORG_NAME"),
  });
  return z.object({ id: z.string().uuid() }).parse(result).id;
}
