import test from "node:test";
import assert from "node:assert/strict";
import { handleRequest } from "../src/index.js";

const BASE_ENV = {
  WORKER_TOKEN: "super-secret-worker-token-2026",
  ALLOWED_DOMAINS: "sub.example.com,.allowed.net",
  REQUIRE_DOMAIN_WHITELIST: "true",
  MAX_REDIRECTS: "3",
  MAX_RESPONSE_BYTES: "2048",
  UPSTREAM_TIMEOUT_MS: "1000",
};

function makePost(body, headers = {}) {
  return new Request("https://worker.example.workers.dev/", {
    method: "POST",
    headers: {
      Authorization: `Bearer ${BASE_ENV.WORKER_TOKEN}`,
      "Content-Type": "application/json",
      ...headers,
    },
    body: JSON.stringify(body),
  });
}

test("rejects non-POST methods with 405", async () => {
  for (const method of ["GET", "OPTIONS", "PUT", "DELETE"]) {
    const req = new Request("https://worker.example.workers.dev/", { method });
    const res = await handleRequest(req, BASE_ENV);
    assert.equal(res.status, 405);
    assert.equal(res.headers.get("allow"), "POST");
  }
});

test("fails closed when WORKER_TOKEN secret is not configured", async () => {
  const res = await handleRequest(makePost({ url: "https://sub.example.com/a" }), {
    ...BASE_ENV,
    WORKER_TOKEN: "",
  });
  assert.equal(res.status, 500);
});

test("rejects missing and wrong bearer token", async () => {
  const reqNoAuth = new Request("https://worker.example.workers.dev/", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ url: "https://sub.example.com/a" }),
  });
  assert.equal((await handleRequest(reqNoAuth, BASE_ENV)).status, 401);

  const reqWrong = makePost(
    { url: "https://sub.example.com/a" },
    { Authorization: "Bearer wrong-token" }
  );
  assert.equal((await handleRequest(reqWrong, BASE_ENV)).status, 403);
});

test("rejects missing parameter, non-HTTPS, credentials, and non-443 port", async () => {
  assert.equal((await handleRequest(makePost({}), BASE_ENV)).status, 400);
  assert.equal(
    (await handleRequest(makePost({ url: "http://sub.example.com/a" }), BASE_ENV)).status,
    400
  );
  assert.equal(
    (await handleRequest(makePost({ url: "https://user:pass@sub.example.com/a" }), BASE_ENV)).status,
    400
  );
  assert.equal(
    (await handleRequest(makePost({ url: "https://sub.example.com:8443/a" }), BASE_ENV)).status,
    400
  );
});

test("blocks localhost, private IPs, obfuscated IPs, IPv6, and metadata targets", async () => {
  const targets = [
    "https://localhost/sub",
    "https://sub.local/sub",
    "https://metadata.google.internal/computeMetadata/v1/",
    "https://127.0.0.1/sub",
    "https://10.0.0.1/sub",
    "https://172.16.5.4/sub",
    "https://192.168.1.1/sub",
    "https://169.254.169.254/latest/meta-data/",
    "https://2130706433/sub", // decimal 127.0.0.1
    "https://0x7f000001/sub", // hex 127.0.0.1
    "https://[::1]/sub",
    "https://[fe80::1]/sub",
    "https://[::ffff:127.0.0.1]/sub",
  ];
  for (const url of targets) {
    const res = await handleRequest(makePost({ url }), {
      ...BASE_ENV,
      REQUIRE_DOMAIN_WHITELIST: "false",
      ALLOWED_DOMAINS: "",
    });
    assert.equal(res.status, 403, `Expected 403 for ${url}, got ${res.status}`);
  }
});

test("enforces domain allowlist by default", async () => {
  const emptyWhitelistRes = await handleRequest(makePost({ url: "https://sub.example.com/a" }), {
    ...BASE_ENV,
    ALLOWED_DOMAINS: "",
  });
  assert.equal(emptyWhitelistRes.status, 403);

  const disallowedRes = await handleRequest(makePost({ url: "https://evil.org/sub" }), BASE_ENV);
  assert.equal(disallowedRes.status, 403);
});

test("fetches allowed target without forwarding Authorization header", async () => {
  let seenHeaders = null;
  let seenRedirect = null;
  const mockFetch = async (_url, init) => {
    seenHeaders = init.headers;
    seenRedirect = init.redirect;
    return new Response("vmess://ok-content", { status: 200 });
  };
  const res = await handleRequest(makePost({ url: "https://sub.example.com/api?token=secret" }), BASE_ENV, mockFetch);
  assert.equal(res.status, 200);
  assert.equal(await res.text(), "vmess://ok-content");
  assert.equal(seenRedirect, "manual");
  assert.equal(seenHeaders.Authorization, undefined);
  assert.equal(seenHeaders.authorization, undefined);
});

test("validates redirects hop-by-hop and blocks unsafe or excessive redirects", async () => {
  // Safe redirect within allowlist succeeds
  let hop = 0;
  const safeRedirectFetch = async (url) => {
    hop += 1;
    if (hop === 1) {
      assert.equal(url, "https://sub.example.com/start");
      return new Response(null, {
        status: 302,
        headers: { Location: "https://cdn.allowed.net/final" },
      });
    }
    return new Response("final-nodes", { status: 200 });
  };
  const okRes = await handleRequest(makePost({ url: "https://sub.example.com/start" }), BASE_ENV, safeRedirectFetch);
  assert.equal(okRes.status, 200);
  assert.equal(await okRes.text(), "final-nodes");

  // Redirect to private IP blocked
  const ssrfRedirectFetch = async () =>
    new Response(null, { status: 302, headers: { Location: "https://127.0.0.1/secret" } });
  const blockedIpRes = await handleRequest(
    makePost({ url: "https://sub.example.com/start" }),
    BASE_ENV,
    ssrfRedirectFetch
  );
  assert.equal(blockedIpRes.status, 403);

  // Redirect to HTTP downgraded blocked
  const httpRedirectFetch = async () =>
    new Response(null, { status: 301, headers: { Location: "http://sub.example.com/insecure" } });
  const blockedHttpRes = await handleRequest(
    makePost({ url: "https://sub.example.com/start" }),
    BASE_ENV,
    httpRedirectFetch
  );
  assert.equal(blockedHttpRes.status, 403);

  // Too many redirects => 502
  const loopFetch = async () =>
    new Response(null, { status: 302, headers: { Location: "https://sub.example.com/loop" } });
  const loopRes = await handleRequest(makePost({ url: "https://sub.example.com/loop" }), BASE_ENV, loopFetch);
  assert.equal(loopRes.status, 502);
});

test("handles upstream timeout (504), oversized streaming body (413), and upstream error (502)", async () => {
  // Timeout
  const slowFetch = async (_url, init) =>
    new Promise((_resolve, reject) => {
      init.signal.addEventListener("abort", () => {
        const err = new Error("Aborted");
        err.name = "AbortError";
        reject(err);
      });
    });
  const timeoutRes = await handleRequest(
    makePost({ url: "https://sub.example.com/slow" }),
    { ...BASE_ENV, UPSTREAM_TIMEOUT_MS: "50" },
    slowFetch
  );
  assert.equal(timeoutRes.status, 504);

  // Oversized streaming body
  const bigStreamFetch = async () => {
    const stream = new ReadableStream({
      start(controller) {
        controller.enqueue(new Uint8Array(1500));
        controller.enqueue(new Uint8Array(1500));
        controller.close();
      },
    });
    return new Response(stream, { status: 200 });
  };
  const bigRes = await handleRequest(
    makePost({ url: "https://sub.example.com/big" }),
    BASE_ENV,
    bigStreamFetch
  );
  assert.equal(bigRes.status, 413);

  // Upstream 404 => 502 with upstream_status and without leaking full URL
  const errFetch = async () => new Response("Not Found", { status: 404 });
  const errRes = await handleRequest(
    makePost({ url: "https://sub.example.com/missing?token=PRIVATE_TOKEN" }),
    BASE_ENV,
    errFetch
  );
  assert.equal(errRes.status, 502);
  const errBody = await errRes.json();
  assert.equal(errBody.upstream_status, 404);
  assert.equal(JSON.stringify(errBody).includes("PRIVATE_TOKEN"), false);
});
