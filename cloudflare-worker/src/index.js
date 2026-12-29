const DEFAULT_MAX_REQUEST_BYTES = 8192;
const DEFAULT_MAX_RESPONSE_BYTES = 5 * 1024 * 1024;
const DEFAULT_MAX_REDIRECTS = 5;
const DEFAULT_UPSTREAM_TIMEOUT_MS = 15000;
const REDIRECT_STATUSES = new Set([301, 302, 303, 307, 308]);
const BLOCKED_HOST_SUFFIXES = [".localhost", ".local", ".internal", ".home.arpa"];
const BLOCKED_EXACT_HOSTS = new Set([
  "localhost",
  "ip6-localhost",
  "ip6-loopback",
  "metadata.google.internal",
  "metadata.goog",
]);

function jsonResponse(payload, status, extraHeaders = {}) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      ...extraHeaders,
    },
  });
}

function parsePositiveInt(value, fallback, min = 1, max = Number.MAX_SAFE_INTEGER) {
  const num = Number(value);
  if (!Number.isFinite(num) || !Number.isInteger(num)) {
    return fallback;
  }
  return Math.min(max, Math.max(min, num));
}

/**
 * Constant-time string comparison via UTF-8 byte XOR to avoid timing leaks.
 */
export function constantTimeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string") {
    return false;
  }
  const enc = new TextEncoder();
  const ab = enc.encode(a);
  const bb = enc.encode(b);
  const maxLen = Math.max(ab.length, bb.length);
  let diff = ab.length ^ bb.length;
  for (let i = 0; i < maxLen; i += 1) {
    diff |= (ab[i] ?? 0) ^ (bb[i] ?? 0);
  }
  return diff === 0;
}

export function parseAllowedDomains(rawValue) {
  if (!rawValue || typeof rawValue !== "string") {
    return [];
  }
  return rawValue
    .split(",")
    .map((item) => item.trim().toLowerCase().replace(/\.+$/, ""))
    .filter(Boolean);
}

export function isHostAllowed(hostname, allowedDomains) {
  const host = hostname.toLowerCase().replace(/\.+$/, "");
  for (const rule of allowedDomains) {
    if (rule.startsWith("*.")) {
      const base = rule.slice(2);
      const suffix = rule.slice(1);
      if (host === base || host.endsWith(suffix)) {
        return true;
      }
    } else if (rule.startsWith(".")) {
      const base = rule.slice(1);
      if (host === base || host.endsWith(rule)) {
        return true;
      }
    } else if (host === rule) {
      return true;
    }
  }
  return false;
}

function parseIPv4Part(part) {
  if (/^0x[0-9a-f]+$/i.test(part)) {
    return parseInt(part, 16);
  }
  if (/^0[0-7]+$/.test(part)) {
    return parseInt(part, 8);
  }
  if (/^(0|[1-9][0-9]*)$/.test(part)) {
    return parseInt(part, 10);
  }
  return NaN;
}

/**
 * Parse canonical, decimal, hex, octal, and shorthand IPv4 hostnames.
 */
function parseIPv4Octets(hostname) {
  const host = hostname.toLowerCase().replace(/\.+$/, "");
  if (!/^[0-9a-fx.]+$/i.test(host)) {
    return null;
  }
  const parts = host.split(".");
  if (parts.length < 1 || parts.length > 4) {
    return null;
  }
  const nums = parts.map(parseIPv4Part);
  if (nums.some((n) => !Number.isInteger(n) || n < 0)) {
    return null;
  }

  let value = 0;
  if (nums.length === 1) {
    if (nums[0] > 0xffffffff) return null;
    value = nums[0];
  } else if (nums.length === 2) {
    if (nums[0] > 0xff || nums[1] > 0xffffff) return null;
    value = nums[0] * 0x1000000 + nums[1];
  } else if (nums.length === 3) {
    if (nums[0] > 0xff || nums[1] > 0xff || nums[2] > 0xffff) return null;
    value = nums[0] * 0x1000000 + nums[1] * 0x10000 + nums[2];
  } else {
    if (nums.some((n) => n > 0xff)) return null;
    value = nums[0] * 0x1000000 + nums[1] * 0x10000 + nums[2] * 0x100 + nums[3];
  }

  return [
    (value >>> 24) & 0xff,
    (value >>> 16) & 0xff,
    (value >>> 8) & 0xff,
    value & 0xff,
  ];
}

export function isBlockedIPv4(octets) {
  const [a, b, c] = octets;
  if (a === 0) return true; // 0.0.0.0/8
  if (a === 10) return true; // 10.0.0.0/8
  if (a === 100 && b >= 64 && b <= 127) return true; // CGNAT 100.64.0.0/10
  if (a === 127) return true; // Loopback 127.0.0.0/8
  if (a === 169 && b === 254) return true; // Link-local / cloud metadata 169.254.0.0/16
  if (a === 172 && b >= 16 && b <= 31) return true; // 172.16.0.0/12
  if (a === 192 && b === 0 && (c === 0 || c === 2)) return true; // 192.0.0.0/24, TEST-NET-1
  if (a === 192 && b === 168) return true; // 192.168.0.0/16
  if (a === 198 && (b === 18 || b === 19)) return true; // Benchmarking 198.18.0.0/15
  if (a === 198 && b === 51 && c === 100) return true; // TEST-NET-2
  if (a === 203 && b === 0 && c === 113) return true; // TEST-NET-3
  if (a >= 224) return true; // Multicast & reserved 224.0.0.0/4+
  return false;
}

function expandIPv6(rawHost) {
  let host = rawHost.toLowerCase();
  if (host.startsWith("[") && host.endsWith("]")) {
    host = host.slice(1, -1);
  }
  const zoneIdx = host.indexOf("%");
  if (zoneIdx !== -1) {
    host = host.slice(0, zoneIdx);
  }
  if (!host.includes(":")) {
    return null;
  }

  // Handle IPv4-embedded IPv6 suffix (e.g., ::ffff:127.0.0.1)
  const lastColon = host.lastIndexOf(":");
  const tail = host.slice(lastColon + 1);
  if (tail.includes(".")) {
    const octets = parseIPv4Octets(tail);
    if (!octets) return null;
    const h1 = ((octets[0] << 8) | octets[1]).toString(16);
    const h2 = ((octets[2] << 8) | octets[3]).toString(16);
    host = `${host.slice(0, lastColon + 1)}${h1}:${h2}`;
  }

  const sides = host.split("::");
  if (sides.length > 2) return null;
  const left = sides[0] ? sides[0].split(":") : [];
  const right = sides.length === 2 && sides[1] ? sides[1].split(":") : [];
  const missing = 8 - (left.length + right.length);
  if ((sides.length === 1 && missing !== 0) || (sides.length === 2 && missing < 1)) {
    return null;
  }
  const groups = sides.length === 2 ? [...left, ...Array(missing).fill("0"), ...right] : left;
  if (groups.length !== 8) return null;
  const values = groups.map((g) => (/^[0-9a-f]{1,4}$/i.test(g) ? parseInt(g, 16) : NaN));
  if (values.some((v) => Number.isNaN(v))) return null;
  return values;
}

export function isBlockedIPv6(rawHost) {
  const groups = expandIPv6(rawHost);
  if (!groups) return false;
  const allZero = groups.slice(0, 7).every((g) => g === 0);
  // Unspecified :: and loopback ::1
  if (allZero && (groups[7] === 0 || groups[7] === 1)) return true;
  // IPv4-mapped ::ffff:a.b.c.d
  if (groups.slice(0, 5).every((g) => g === 0) && groups[5] === 0xffff) {
    const octets = [
      (groups[6] >>> 8) & 0xff,
      groups[6] & 0xff,
      (groups[7] >>> 8) & 0xff,
      groups[7] & 0xff,
    ];
    return isBlockedIPv4(octets);
  }
  // Unique local fc00::/7
  if ((groups[0] & 0xfe00) === 0xfc00) return true;
  // Link-local fe80::/10
  if ((groups[0] & 0xffc0) === 0xfe80) return true;
  // Multicast ff00::/8
  if ((groups[0] & 0xff00) === 0xff00) return true;
  // Documentation 2001:db8::/32
  if (groups[0] === 0x2001 && groups[1] === 0x0db8) return true;
  // NAT64 64:ff9b::/96
  if (groups[0] === 0x0064 && groups[1] === 0xff9b && groups.slice(2, 6).every((g) => g === 0)) {
    return true;
  }
  return false;
}

export function validateTargetUrl(rawUrl, env = {}) {
  if (typeof rawUrl !== "string" || !rawUrl.trim()) {
    return { ok: false, status: 400, error: "missing_url", message: "请求体必须包含非空 url 字段" };
  }
  let parsed;
  try {
    parsed = new URL(rawUrl.trim());
  } catch {
    return { ok: false, status: 400, error: "invalid_url", message: "目标 URL 格式无效" };
  }

  if (parsed.protocol !== "https:") {
    return { ok: false, status: 400, error: "https_required", message: "仅允许 HTTPS 目标地址" };
  }
  if (parsed.username || parsed.password) {
    return { ok: false, status: 400, error: "credentials_not_allowed", message: "禁止在 URL 中包含用户名或密码" };
  }
  if (parsed.port !== "" && parsed.port !== "443") {
    return { ok: false, status: 400, error: "port_not_allowed", message: "禁止使用非标准端口" };
  }

  const hostname = parsed.hostname.toLowerCase().replace(/\.+$/, "");
  if (!hostname) {
    return { ok: false, status: 400, error: "invalid_host", message: "目标主机名为空" };
  }
  if (
    BLOCKED_EXACT_HOSTS.has(hostname) ||
    BLOCKED_HOST_SUFFIXES.some((suffix) => hostname.endsWith(suffix))
  ) {
    return { ok: false, status: 403, error: "blocked_host", message: "目标主机名被安全策略禁止" };
  }

  // IPv6 check (Node/Workers preserve brackets in URL.hostname)
  if (hostname.includes(":")) {
    if (isBlockedIPv6(hostname)) {
      return { ok: false, status: 403, error: "blocked_ip", message: "禁止访问私有或保留 IPv6 地址" };
    }
    return { ok: false, status: 403, error: "ip_literal_blocked", message: "禁止直接访问 IPv6 字面量地址" };
  }

  // IPv4 check (including obfuscated decimal/hex/octal forms)
  const ipv4Octets = parseIPv4Octets(hostname);
  if (ipv4Octets) {
    if (isBlockedIPv4(ipv4Octets)) {
      return { ok: false, status: 403, error: "blocked_ip", message: "禁止访问私有、环回或保留 IP 地址" };
    }
    return { ok: false, status: 403, error: "ip_literal_blocked", message: "禁止直接访问 IPv4 字面量地址" };
  }

  if (!hostname.includes(".") || hostname.includes("..") || hostname.startsWith("-")) {
    return { ok: false, status: 403, error: "blocked_host", message: "目标域名不符合公网 FQDN 要求" };
  }

  // Domain allowlist enforcement (enabled by default to prevent open-proxy and DNS rebinding SSRF).
  const requireWhitelist = String(env.REQUIRE_DOMAIN_WHITELIST ?? "true").toLowerCase() !== "false";
  const allowedDomains = parseAllowedDomains(env.ALLOWED_DOMAINS);

  if (requireWhitelist) {
    if (allowedDomains.length === 0) {
      return {
        ok: false,
        status: 403,
        error: "domain_whitelist_empty",
        message: "未配置 ALLOWED_DOMAINS 白名单；为防止开放代理与 DNS 重绑定风险，请先配置允许访问的订阅域名",
      };
    }
    if (!isHostAllowed(hostname, allowedDomains)) {
      return {
        ok: false,
        status: 403,
        error: "domain_not_allowed",
        message: "目标域名不在 ALLOWED_DOMAINS 白名单中",
      };
    }
  } else if (allowedDomains.length > 0 && !isHostAllowed(hostname, allowedDomains)) {
    return {
      ok: false,
      status: 403,
      error: "domain_not_allowed",
      message: "目标域名不在 ALLOWED_DOMAINS 白名单中",
    };
  }

  return { ok: true, url: parsed };
}

async function readBodyWithLimit(response, maxBytes) {
  const contentLengthHeader = response.headers?.get("content-length");
  if (contentLengthHeader) {
    const declaredLength = Number(contentLengthHeader);
    if (Number.isFinite(declaredLength) && declaredLength > maxBytes) {
      try {
        await response.body?.cancel();
      } catch {
        // Ignore cancel errors
      }
      return { tooLarge: true, bytes: null };
    }
  }

  if (!response.body) {
    return { tooLarge: false, bytes: new Uint8Array(0) };
  }

  const reader = response.body.getReader();
  const chunks = [];
  let total = 0;

  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      if (!value) continue;
      total += value.byteLength;
      if (total > maxBytes) {
        try {
          await reader.cancel();
        } catch {
          // Ignore cancel errors
        }
        return { tooLarge: true, bytes: null };
      }
      chunks.push(value);
    }
  } finally {
    try {
      reader.releaseLock();
    } catch {
      // Ignore release errors
    }
  }

  const merged = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    merged.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return { tooLarge: false, bytes: merged };
}

async function readJsonRequest(request, maxBytes) {
  const limited = await readBodyWithLimit(request, maxBytes);
  if (limited.tooLarge) {
    return { ok: false, status: 413, error: "request_too_large", message: "请求体过大" };
  }
  try {
    const text = new TextDecoder("utf-8", { fatal: true }).decode(limited.bytes);
    const data = JSON.parse(text);
    if (!data || typeof data !== "object" || Array.isArray(data)) {
      return { ok: false, status: 400, error: "invalid_json", message: "请求体必须是 JSON 对象" };
    }
    return { ok: true, data };
  } catch {
    return { ok: false, status: 400, error: "invalid_json", message: "请求体不是有效的 UTF-8 JSON" };
  }
}

export async function handleRequest(request, env = {}, fetchFn = fetch) {
  // 1. Only POST is allowed.
  if (request.method !== "POST") {
    return jsonResponse(
      { error: "method_not_allowed", message: "仅允许 POST 请求" },
      405,
      { Allow: "POST" }
    );
  }

  // 2. Fail closed if server token secret is missing.
  const expectedToken = typeof env.WORKER_TOKEN === "string" ? env.WORKER_TOKEN.trim() : "";
  if (!expectedToken) {
    return jsonResponse(
      { error: "server_misconfigured", message: "Worker 未配置 WORKER_TOKEN Secret" },
      500
    );
  }

  // 3. Validate Authorization: Bearer <token>
  const authHeader = request.headers.get("authorization") || "";
  const match = /^Bearer\s+(.+)$/i.exec(authHeader.trim());
  if (!match) {
    return jsonResponse(
      { error: "unauthorized", message: "缺少 Bearer 鉴权头" },
      401
    );
  }
  const providedToken = match[1].trim();
  if (!constantTimeEqual(providedToken, expectedToken)) {
    return jsonResponse(
      { error: "forbidden", message: "鉴权 Token 无效" },
      403
    );
  }

  // 4. Parse and validate request body.
  const parsedBody = await readJsonRequest(request, DEFAULT_MAX_REQUEST_BYTES);
  if (!parsedBody.ok) {
    return jsonResponse(
      { error: parsedBody.error, message: parsedBody.message },
      parsedBody.status
    );
  }

  const initialValidation = validateTargetUrl(parsedBody.data.url, env);
  if (!initialValidation.ok) {
    return jsonResponse(
      { error: initialValidation.error, message: initialValidation.message },
      initialValidation.status
    );
  }

  const maxRedirects = parsePositiveInt(env.MAX_REDIRECTS, DEFAULT_MAX_REDIRECTS, 0, 10);
  const maxResponseBytes = parsePositiveInt(
    env.MAX_RESPONSE_BYTES,
    DEFAULT_MAX_RESPONSE_BYTES,
    1024,
    20 * 1024 * 1024
  );
  const timeoutMs = parsePositiveInt(
    env.UPSTREAM_TIMEOUT_MS,
    DEFAULT_UPSTREAM_TIMEOUT_MS,
    1000,
    60000
  );

  // 5. Fetch upstream with manual hop-by-hop redirect validation, timeout, and streaming cap.
  let currentUrl = initialValidation.url;
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);

  try {
    for (let redirectCount = 0; redirectCount <= maxRedirects; redirectCount += 1) {
      let response;
      try {
        response = await fetchFn(currentUrl.toString(), {
          method: "GET",
          redirect: "manual",
          signal: controller.signal,
          // Never forward Authorization or WORKER_TOKEN to upstream servers.
          headers: {
            "User-Agent": "Mozilla/5.0 (compatible; SubscriptionFetcher/2.0)",
            Accept: "text/plain,application/octet-stream,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
          },
        });
      } catch (err) {
        if (err && (err.name === "AbortError" || controller.signal.aborted)) {
          return jsonResponse(
            { error: "upstream_timeout", message: "请求上游订阅源超时" },
            504
          );
        }
        return jsonResponse(
          { error: "upstream_fetch_failed", message: "无法连接上游订阅源" },
          502
        );
      }

      if (REDIRECT_STATUSES.has(response.status)) {
        const location = response.headers.get("location");
        try {
          await response.body?.cancel();
        } catch {
          // Ignore cancel errors
        }
        if (!location) {
          return jsonResponse(
            { error: "invalid_redirect", message: "上游重定向缺少 Location 响应头" },
            502
          );
        }
        if (redirectCount >= maxRedirects) {
          return jsonResponse(
            { error: "too_many_redirects", message: "上游重定向次数超过限制" },
            502
          );
        }
        let nextRawUrl;
        try {
          nextRawUrl = new URL(location, currentUrl).toString();
        } catch {
          return jsonResponse(
            { error: "invalid_redirect", message: "上游重定向地址无效" },
            502
          );
        }
        const nextValidation = validateTargetUrl(nextRawUrl, env);
        if (!nextValidation.ok) {
          return jsonResponse(
            {
              error: "redirect_blocked",
              message: `重定向目标被安全策略拒绝: ${nextValidation.error}`,
            },
            403
          );
        }
        currentUrl = nextValidation.url;
        continue;
      }

      if (response.status < 200 || response.status >= 300) {
        try {
          await response.body?.cancel();
        } catch {
          // Ignore cancel errors
        }
        return jsonResponse(
          {
            error: "upstream_error",
            upstream_status: response.status,
            message: `上游订阅源返回异常状态码 ${response.status}`,
          },
          502
        );
      }

      let limited;
      try {
        limited = await readBodyWithLimit(response, maxResponseBytes);
      } catch (err) {
        if (err && (err.name === "AbortError" || controller.signal.aborted)) {
          return jsonResponse(
            { error: "upstream_timeout", message: "读取上游响应超时" },
            504
          );
        }
        return jsonResponse(
          { error: "upstream_read_failed", message: "读取上游响应失败" },
          502
        );
      }

      if (limited.tooLarge) {
        return jsonResponse(
          { error: "response_too_large", message: "上游订阅内容超过大小限制" },
          413
        );
      }

      return new Response(limited.bytes, {
        status: 200,
        headers: {
          "Content-Type": "text/plain; charset=utf-8",
          "Cache-Control": "no-store",
        },
      });
    }

    return jsonResponse(
      { error: "too_many_redirects", message: "上游重定向次数超过限制" },
      502
    );
  } finally {
    clearTimeout(timer);
  }
}

export default {
  async fetch(request, env) {
    return handleRequest(request, env, fetch);
  },
};
