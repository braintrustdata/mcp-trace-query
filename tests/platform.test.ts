import assert from "node:assert/strict";
import { randomUUID } from "node:crypto";
import { createServer } from "node:http";
import { test } from "node:test";
import { postBraintrust, serviceUrl } from "../lib/platform.js";

// Credentials must never be sent to an insecure remote host or accepted inside a URL.
test("rejects unsafe service URLs", () => {
  const credentialUrl = new URL("https://example.com");
  credentialUrl.username = randomUUID();
  credentialUrl.password = randomUUID();
  for (const url of [
    "http://example.com",
    credentialUrl.toString(),
    "https://example.com?key=value",
  ]) {
    assert.throws(() => serviceUrl("TEST_UNUSED_SERVICE_URL", url));
  }
  assert.equal(
    serviceUrl("TEST_UNUSED_SERVICE_URL", "https://example.com/"),
    "https://example.com",
  );
  assert.equal(
    serviceUrl("TEST_UNUSED_SERVICE_URL", "http://127.0.0.1:8000"),
    "http://127.0.0.1:8000",
  );
});

// A redirect from a credentialed service must fail before another destination receives the request.
test("does not follow service redirects", async () => {
  let destinationRequests = 0;
  const server = createServer((request, response) => {
    if (request.url === "/redirected") {
      destinationRequests += 1;
      response.end("unexpected redirect");
      return;
    }
    response.writeHead(307, { Location: "/redirected" });
    response.end();
  });
  const previousUrl = process.env.BRAINTRUST_API_URL;
  const previousKey = process.env.BRAINTRUST_API_KEY;
  try {
    await new Promise<void>((resolve) =>
      server.listen(0, "127.0.0.1", resolve),
    );
    const address = server.address();
    if (!address || typeof address === "string")
      throw new Error("Expected a TCP test server");
    process.env.BRAINTRUST_API_URL = `http://127.0.0.1:${address.port}`;
    process.env.BRAINTRUST_API_KEY = randomUUID();
    await assert.rejects(postBraintrust("/source", {}));
    assert.equal(destinationRequests, 0);
  } finally {
    if (previousUrl === undefined) delete process.env.BRAINTRUST_API_URL;
    else process.env.BRAINTRUST_API_URL = previousUrl;
    if (previousKey === undefined) delete process.env.BRAINTRUST_API_KEY;
    else process.env.BRAINTRUST_API_KEY = previousKey;
    server.closeAllConnections();
    await new Promise<void>((resolve, reject) =>
      server.close((error) => (error ? reject(error) : resolve())),
    );
  }
});
