// TAMS Backend Relay — Cloudflare Worker (zero-dependency ES Module)
// Shares the /v1/* protocol with src/tams/relay_server.py and RelayProviderAdapter.
// All Discord webhooks, Telegram credentials, and R2 access stay strictly server-side.
//
// Bindings & Secrets (set via wrangler.toml / `wrangler secret put`):
//   env.TAMS_BUCKET             — Optional Cloudflare R2 bucket binding
//   env.DISCORD_WEBHOOKS_JSON   — Optional JSON array of Discord webhook URLs
//   env.TELEGRAM_TOKEN          — Optional Telegram API token
//   env.TELEGRAM_CHAT_IDS_JSON  — Optional JSON object { "tams-test-1": "<chat_id>" }
//   env.RELAY_ACCESS_TOKEN      — Optional shared token required via X-TAMS-Relay-Token
//   env.RELAY_MAX_CHUNK_BYTES   — Optional max chunk bytes (default 16777216)
//   env.RELAY_RATE_LIMIT_RPM    — Optional per-IP requests/min (default 120)

const HEADER_TOKEN = "x-tams-relay-token";
const DEFAULT_MAX_CHUNK_BYTES = 16 * 1024 * 1024;
const DEFAULT_RPM = 120;
const PROVIDER_LIMITS = {
  discord: 8 * 1024 * 1024,
  telegram: 15 * 1024 * 1024,
  r2: 16 * 1024 * 1024,
};

// Best-effort per-isolate sliding-window rate limiter (pair with Cloudflare WAF
// Rate Limiting Rules for global enforcement across edge PoPs).
const ipHits = new Map();

// Best-effort per-isolate idempotency receipt cache + singleflight coordinator.
// NOTE: Only R2 uploads (checked via env.TAMS_BUCKET.head()) survive Worker isolate restarts.
const MAX_OP_RECEIPTS = 2000;
const opReceipts = new Map();
const inFlightOps = new Map();

function rememberOpReceipt(opId, entry) {
  if (!opId) return;
  opReceipts.set(opId, entry);
  if (opReceipts.size > MAX_OP_RECEIPTS) {
    const oldest = opReceipts.keys().next().value;
    if (oldest !== undefined) opReceipts.delete(oldest);
  }
}

function timingHeaders(ctx, relayMs, upstreamMs, replayed = false) {
  const h = {};
  if (ctx.traceId) h["X-TAMS-Trace-Id"] = ctx.traceId;
  if (ctx.attemptId) h["X-TAMS-Attempt-Id"] = ctx.attemptId;
  if (relayMs != null) h["X-TAMS-Relay-Duration-Ms"] = relayMs.toFixed(3);
  if (upstreamMs != null) h["X-TAMS-Upstream-Duration-Ms"] = upstreamMs.toFixed(3);
  if (replayed) h["X-TAMS-Replay"] = "1";
  return h;
}

function opFingerprintMatches(stored, fp) {
  return (
    stored.provider === fp.provider &&
    stored.alias === fp.alias &&
    stored.chunkId === fp.chunkId &&
    stored.sizeBytes === fp.sizeBytes &&
    stored.digest === fp.digest
  );
}

function checkRateLimit(ip, rpm) {
  if (!rpm || rpm <= 0) return { allowed: true, retryAfter: 0 };
  const now = Date.now();
  const cutoff = now - 60_000;
  const arr = (ipHits.get(ip) || []).filter((t) => t > cutoff);
  if (arr.length >= rpm) {
    const retryAfter = Math.max(0.5, (60_000 - (now - arr[0])) / 1000);
    ipHits.set(ip, arr);
    return { allowed: false, retryAfter };
  }
  arr.push(now);
  ipHits.set(ip, arr);
  if (ipHits.size > 5000) {
    const firstKey = ipHits.keys().next().value;
    if (firstKey !== undefined) ipHits.delete(firstKey);
  }
  return { allowed: true, retryAfter: 0 };
}

function timingSafeEqual(a, b) {
  const ea = new TextEncoder().encode(String(a || ""));
  const eb = new TextEncoder().encode(String(b || ""));
  if (ea.length !== eb.length) return false;
  let diff = 0;
  for (let i = 0; i < ea.length; i += 1) diff |= ea[i] ^ eb[i];
  return diff === 0;
}

function jsonResp(status, payload, extraHeaders = {}) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      ...extraHeaders,
    },
  });
}

function parseJsonSafe(raw, fallback) {
  if (!raw || typeof raw !== "string") return fallback;
  try {
    return JSON.parse(raw);
  } catch {
    return fallback;
  }
}

function safeSegment(raw, fallback = "item") {
  const cleaned = String(raw || "")
    .replace(/[^A-Za-z0-9._-]+/g, "_")
    .replace(/^\.+|\.+$/g, "")
    .slice(0, 120);
  return cleaned || fallback;
}

async function sha256Hex(bytes) {
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

function rateLimitHeaders(rl) {
  if (!rl) return {};
  const h = {};
  if (rl.retry_after != null) h["Retry-After"] = String(rl.retry_after);
  if (rl.remaining != null) h["X-RateLimit-Remaining"] = String(rl.remaining);
  if (rl.limit != null) h["X-RateLimit-Limit"] = String(rl.limit);
  if (rl.reset_after != null) h["X-RateLimit-Reset-After"] = String(rl.reset_after);
  return h;
}

function getDiscordWebhooks(env) {
  const list = parseJsonSafe(env.DISCORD_WEBHOOKS_JSON, []);
  const map = new Map();
  if (Array.isArray(list)) {
    list.forEach((url, idx) => {
      if (typeof url === "string" && url.trim().startsWith("https://")) {
        map.set(`tams-test-${idx + 1}`, url.trim());
      }
    });
  }
  return map;
}

function getTelegramConfig(env) {
  const token = typeof env.TELEGRAM_TOKEN === "string" ? env.TELEGRAM_TOKEN.trim() : "";
  const idsRaw = parseJsonSafe(env.TELEGRAM_CHAT_IDS_JSON, {});
  const chats = new Map();
  if (token && idsRaw && typeof idsRaw === "object") {
    for (const [alias, chatId] of Object.entries(idsRaw)) {
      if (chatId != null && String(chatId).trim()) {
        chats.set(String(alias), String(chatId).trim());
      }
    }
  }
  return { token, chats };
}

function listDestinations(env) {
  const out = [];
  for (const alias of getDiscordWebhooks(env).keys()) {
    out.push({
      provider: "discord",
      alias,
      configured: true,
      max_chunk_mib: 8,
      note: "Discord webhook via TAMS Relay",
      summary: "Discord channel webhook via TAMS Relay (up to 8 MiB per part)",
    });
  }
  const tg = getTelegramConfig(env);
  for (const alias of [...tg.chats.keys()].sort()) {
    out.push({
      provider: "telegram",
      alias,
      configured: true,
      max_chunk_mib: 15,
      note: "Telegram via TAMS Relay",
      summary: "Telegram channel via TAMS Relay (up to 15 MiB per part)",
    });
  }
  if (env.TAMS_BUCKET) {
    out.push({
      provider: "r2",
      alias: "tams-r2-1",
      configured: true,
      max_chunk_mib: 16,
      note: "Cloudflare R2 via TAMS Relay",
      summary: "Cloudflare R2 object storage via TAMS Relay (up to 16 MiB per part)",
    });
  }
  return out;
}

function buildR2Key(transferId, chunkId) {
  const tid = safeSegment(transferId || "unscoped", "unscoped");
  const idx = String(Math.max(0, Number(chunkId) || 0)).padStart(8, "0");
  return `transfers/${tid}/chunk_${idx}.bin`;
}

function extractDiscordRateLimit(resp) {
  const retryAfterRaw = resp.headers.get("retry-after");
  const remRaw = resp.headers.get("x-ratelimit-remaining");
  const limRaw = resp.headers.get("x-ratelimit-limit");
  const resetRaw = resp.headers.get("x-ratelimit-reset-after");
  const scopeRaw = (resp.headers.get("x-ratelimit-scope") || "").toLowerCase();
  const rl = {
    scope: scopeRaw === "global" ? "global" : "per_destination",
  };
  if (retryAfterRaw) rl.retry_after = Number(retryAfterRaw);
  if (remRaw) rl.remaining = Number(remRaw);
  if (limRaw) rl.limit = Number(limRaw);
  if (resetRaw) rl.reset_after = Number(resetRaw);
  return rl;
}

async function handleUpload(req, env, maxGlobal, ctx) {
  const provider = (req.headers.get("x-tams-provider") || "").trim().toLowerCase();
  const alias = (req.headers.get("x-tams-alias") || "").trim();
  const chunkId = Number.parseInt(req.headers.get("x-tams-chunk-id") || "0", 10);
  const transferId = (req.headers.get("x-tams-transfer-id") || "").trim();
  const filename = safeSegment(req.headers.get("x-tams-filename") || `chunk_${chunkId}.bin`, `chunk_${chunkId}.bin`);
  const operationId = (req.headers.get("x-tams-operation-id") || "").trim().slice(0, 120);
  const expectedSha = (req.headers.get("x-tams-content-sha256") || "").trim().toLowerCase();

  if (!provider || !alias || Number.isNaN(chunkId)) {
    return jsonResp(400, { ok: false, error: "Missing or invalid X-TAMS-* upload headers." });
  }
  const maxBytes = Math.min(maxGlobal, PROVIDER_LIMITS[provider] || maxGlobal);
  const lenHdr = Number.parseInt(req.headers.get("content-length") || "0", 10);
  if (lenHdr > maxBytes) {
    return jsonResp(413, { ok: false, code: "payload_too_large", error: `Payload exceeds ${maxBytes} B limit.` });
  }

  const data = new Uint8Array(await req.arrayBuffer());
  if (data.byteLength > maxBytes) {
    return jsonResp(413, { ok: false, code: "payload_too_large", error: `Payload exceeds ${maxBytes} B limit.` });
  }
  const digest = await sha256Hex(data);
  if (expectedSha && expectedSha !== digest) {
    const relayMs = performance.now() - ctx.startMs;
    return jsonResp(
      400,
      { ok: false, code: "checksum_mismatch", error: "Uploaded bytes did not match X-TAMS-Content-Sha256." },
      timingHeaders(ctx, relayMs, null, false)
    );
  }

  const fp = { provider, alias, chunkId, sizeBytes: data.byteLength, digest };

  if (operationId) {
    const existing = opReceipts.get(operationId);
    if (existing) {
      if (!opFingerprintMatches(existing, fp)) {
        const relayMs = performance.now() - ctx.startMs;
        return jsonResp(
          409,
          { ok: false, code: "conflict", error: "operation_id is already bound to a different destination, chunk, size, or digest.", timing: { relay_duration_ms: Number(relayMs.toFixed(3)), upstream_duration_ms: null } },
          timingHeaders(ctx, relayMs, null, false)
        );
      }
      if (existing.remoteRef) {
        const relayMs = performance.now() - ctx.startMs;
        return jsonResp(
          200,
          { ok: true, replayed: true, operation_id: operationId, remote_ref: existing.remoteRef, timing: { relay_duration_ms: Number(relayMs.toFixed(3)), upstream_duration_ms: null } },
          timingHeaders(ctx, relayMs, null, true)
        );
      }
    }
    const inflight = inFlightOps.get(operationId);
    if (inflight) {
      if (!opFingerprintMatches(inflight.fp, fp)) {
        const relayMs = performance.now() - ctx.startMs;
        return jsonResp(
          409,
          { ok: false, code: "conflict", error: "operation_id is already bound to a different in-flight request." },
          timingHeaders(ctx, relayMs, null, false)
        );
      }
      const shared = await inflight.promise;
      const relayMs = performance.now() - ctx.startMs;
      if (shared.ok) {
        return jsonResp(
          200,
          { ok: true, replayed: true, operation_id: operationId, remote_ref: shared.remoteRef, timing: { relay_duration_ms: Number(relayMs.toFixed(3)), upstream_duration_ms: null } },
          timingHeaders(ctx, relayMs, null, true)
        );
      }
      return jsonResp(shared.status || 502, shared.body, timingHeaders(ctx, relayMs, null, false));
    }
  }

  let resolveInFlight;
  if (operationId) {
    const p = new Promise((res) => { resolveInFlight = res; });
    inFlightOps.set(operationId, { fp, promise: p });
  }

  const finishOp = (outcome) => {
    if (operationId) {
      inFlightOps.delete(operationId);
      if (resolveInFlight) resolveInFlight(outcome);
    }
  };

  if (provider === "r2") {
    if (!env.TAMS_BUCKET) {
      finishOp({ ok: false, status: 404, body: { ok: false, code: "not_found", error: "R2 binding not configured." } });
      return jsonResp(404, { ok: false, code: "not_found", error: "R2 binding not configured." });
    }
    const key = buildR2Key(transferId, chunkId);
    const upStart = performance.now();
    if (operationId && typeof env.TAMS_BUCKET.head === "function") {
      const head = await env.TAMS_BUCKET.head(key);
      if (head && head.customMetadata && head.customMetadata.operation_id) {
        const metaSha = String(head.customMetadata.sha256 || "").toLowerCase();
        const metaOp = String(head.customMetadata.operation_id || "");
        if (metaOp === operationId) {
          if (metaSha === digest && Number(head.size) === data.byteLength) {
            const upMs = performance.now() - upStart;
            const relayMs = performance.now() - ctx.startMs;
            const ref = { provider: "r2", destination_alias: alias, remote_id: key, size_bytes: data.byteLength, checksum_sha256: digest, metadata: { operation_id: operationId } };
            rememberOpReceipt(operationId, { ...fp, remoteRef: ref });
            finishOp({ ok: true, remoteRef: ref });
            return jsonResp(
              200,
              { ok: true, replayed: true, operation_id: operationId, remote_ref: ref, timing: { relay_duration_ms: Number(relayMs.toFixed(3)), upstream_duration_ms: Number(upMs.toFixed(3)) } },
              timingHeaders(ctx, relayMs, upMs, true)
            );
          }
          const upMs = performance.now() - upStart;
          const relayMs = performance.now() - ctx.startMs;
          const conflictBody = { ok: false, code: "conflict", error: "R2 object metadata conflicts with operation_id." };
          finishOp({ ok: false, status: 409, body: conflictBody });
          return jsonResp(409, conflictBody, timingHeaders(ctx, relayMs, upMs, false));
        }
      }
    }
    const customMetadata = { sha256: digest, chunk_id: String(chunkId) };
    if (operationId) customMetadata.operation_id = operationId;
    await env.TAMS_BUCKET.put(key, data, {
      httpMetadata: { contentType: "application/octet-stream" },
      customMetadata,
    });
    const upMs = performance.now() - upStart;
    const relayMs = performance.now() - ctx.startMs;
    const ref = {
      provider: "r2",
      destination_alias: alias,
      remote_id: key,
      size_bytes: data.byteLength,
      checksum_sha256: digest,
      ...(operationId ? { metadata: { operation_id: operationId } } : {}),
    };
    rememberOpReceipt(operationId, { ...fp, remoteRef: ref });
    finishOp({ ok: true, remoteRef: ref });
    return jsonResp(
      200,
      {
        ok: true,
        replayed: false,
        operation_id: operationId || undefined,
        remote_ref: ref,
        timing: { relay_duration_ms: Number(relayMs.toFixed(3)), upstream_duration_ms: Number(upMs.toFixed(3)) },
      },
      timingHeaders(ctx, relayMs, upMs, false)
    );
  }

  if (provider === "discord") {
    const webhook = getDiscordWebhooks(env).get(alias);
    if (!webhook) {
      finishOp({ ok: false, status: 404, body: { ok: false, code: "not_found", error: `Unknown destination discord:${alias}.` } });
      return jsonResp(404, { ok: false, code: "not_found", error: `Unknown destination discord:${alias}.` });
    }
    const form = new FormData();
    form.append("payload_json", JSON.stringify({ content: "" }));
    form.append("files[0]", new Blob([data], { type: "application/octet-stream" }), filename);
    const url = webhook.includes("?") ? `${webhook}&wait=true` : `${webhook}?wait=true`;
    const upStart = performance.now();
    const up = await fetch(url, { method: "POST", body: form });
    const upMs = performance.now() - upStart;
    const rl = extractDiscordRateLimit(up);
    if (!up.ok) {
      if (up.status === 429) {
        const body = await up.json().catch(() => ({}));
        if (body && body.retry_after != null) rl.retry_after = Number(body.retry_after);
      }
      const relayMs = performance.now() - ctx.startMs;
      const errBody = { ok: false, code: up.status === 429 ? "rate_limited" : "server_error", error: `Discord upload returned HTTP ${up.status}.`, rate_limit: rl, timing: { relay_duration_ms: Number(relayMs.toFixed(3)), upstream_duration_ms: Number(upMs.toFixed(3)) } };
      finishOp({ ok: false, status: up.status, body: errBody });
      return jsonResp(up.status, errBody, { ...rateLimitHeaders(rl), ...timingHeaders(ctx, relayMs, upMs, false) });
    }
    const msg = await up.json();
    const att = Array.isArray(msg.attachments) ? msg.attachments[0] : null;
    const refMeta = {};
    if (att && att.id) refMeta.attachment_id = String(att.id);
    if (operationId) refMeta.operation_id = operationId;
    const ref = {
      provider: "discord",
      destination_alias: alias,
      remote_id: String(msg.id),
      container_id: msg.channel_id ? String(msg.channel_id) : undefined,
      size_bytes: data.byteLength,
      checksum_sha256: digest,
      metadata: refMeta,
    };
    const relayMs = performance.now() - ctx.startMs;
    rememberOpReceipt(operationId, { ...fp, remoteRef: ref });
    finishOp({ ok: true, remoteRef: ref });
    return jsonResp(
      200,
      {
        ok: true,
        replayed: false,
        operation_id: operationId || undefined,
        remote_ref: ref,
        rate_limit: rl,
        timing: { relay_duration_ms: Number(relayMs.toFixed(3)), upstream_duration_ms: Number(upMs.toFixed(3)) },
      },
      { ...rateLimitHeaders(rl), ...timingHeaders(ctx, relayMs, upMs, false) }
    );
  }

  if (provider === "telegram") {
    const tg = getTelegramConfig(env);
    const chatId = tg.chats.get(alias);
    if (!tg.token || !chatId) {
      finishOp({ ok: false, status: 404, body: { ok: false, code: "not_found", error: `Unknown destination telegram:${alias}.` } });
      return jsonResp(404, { ok: false, code: "not_found", error: `Unknown destination telegram:${alias}.` });
    }
    const form = new FormData();
    form.append("chat_id", chatId);
    form.append("document", new Blob([data], { type: "application/octet-stream" }), filename);
    const upStart = performance.now();
    const up = await fetch(`https://api.telegram.org/bot${tg.token}/sendDocument`, { method: "POST", body: form });
    const upMs = performance.now() - upStart;
    const body = await up.json().catch(() => ({}));
    if (!up.ok || !body.ok) {
      const retryAfter = body && body.parameters && body.parameters.retry_after ? Number(body.parameters.retry_after) : undefined;
      const rl = retryAfter ? { scope: "per_destination", retry_after: retryAfter } : undefined;
      const relayMs = performance.now() - ctx.startMs;
      const errBody = { ok: false, code: up.status === 429 ? "rate_limited" : "server_error", error: `Telegram upload returned HTTP ${up.status}.`, rate_limit: rl, timing: { relay_duration_ms: Number(relayMs.toFixed(3)), upstream_duration_ms: Number(upMs.toFixed(3)) } };
      finishOp({ ok: false, status: up.status === 429 ? 429 : up.status || 502, body: errBody });
      return jsonResp(up.status === 429 ? 429 : up.status || 502, errBody, { ...rateLimitHeaders(rl), ...timingHeaders(ctx, relayMs, upMs, false) });
    }
    const msg = body.result || {};
    const doc = msg.document || {};
    const ref = {
      provider: "telegram",
      destination_alias: alias,
      remote_id: String(doc.file_id || msg.message_id),
      container_id: msg.message_id ? String(msg.message_id) : undefined,
      size_bytes: data.byteLength,
      checksum_sha256: digest,
      ...(operationId ? { metadata: { operation_id: operationId } } : {}),
    };
    const relayMs = performance.now() - ctx.startMs;
    rememberOpReceipt(operationId, { ...fp, remoteRef: ref });
    finishOp({ ok: true, remoteRef: ref });
    return jsonResp(
      200,
      {
        ok: true,
        replayed: false,
        operation_id: operationId || undefined,
        remote_ref: ref,
        timing: { relay_duration_ms: Number(relayMs.toFixed(3)), upstream_duration_ms: Number(upMs.toFixed(3)) },
      },
      timingHeaders(ctx, relayMs, upMs, false)
    );
  }

  finishOp({ ok: false, status: 404, body: { ok: false, code: "not_found", error: `Unsupported provider: ${provider}.` } });
  return jsonResp(404, { ok: false, code: "not_found", error: `Unsupported provider: ${provider}.` });
}

async function handleDownload(ref, env) {
  const provider = String(ref.provider || "").toLowerCase();
  const alias = String(ref.destination_alias || "");
  const remoteId = String(ref.remote_id || "");

  if (provider === "r2") {
    if (!env.TAMS_BUCKET) return jsonResp(404, { ok: false, code: "not_found", error: "R2 binding not configured." });
    const obj = await env.TAMS_BUCKET.get(remoteId);
    if (!obj) return jsonResp(404, { ok: false, code: "not_found", error: "R2 object not found." });
    return new Response(obj.body, {
      status: 200,
      headers: { "Content-Type": "application/octet-stream", "Cache-Control": "no-store" },
    });
  }

  if (provider === "discord") {
    const webhook = getDiscordWebhooks(env).get(alias);
    if (!webhook) return jsonResp(404, { ok: false, code: "not_found", error: `Unknown destination discord:${alias}.` });
    const msgRes = await fetch(`${webhook}/messages/${encodeURIComponent(remoteId)}`);
    const rl = extractDiscordRateLimit(msgRes);
    if (!msgRes.ok) {
      return jsonResp(
        msgRes.status,
        { ok: false, code: msgRes.status === 404 ? "not_found" : msgRes.status === 429 ? "rate_limited" : "server_error", error: `Discord lookup returned HTTP ${msgRes.status}.`, rate_limit: rl },
        rateLimitHeaders(rl)
      );
    }
    const msg = await msgRes.json();
    const att = Array.isArray(msg.attachments) ? msg.attachments[0] : null;
    if (!att || !att.url) return jsonResp(404, { ok: false, code: "not_found", error: "Discord attachment missing." });
    const fileRes = await fetch(att.url);
    if (!fileRes.ok) return jsonResp(fileRes.status, { ok: false, code: "server_error", error: `Discord file fetch returned HTTP ${fileRes.status}.` });
    return new Response(fileRes.body, {
      status: 200,
      headers: { "Content-Type": "application/octet-stream", "Cache-Control": "no-store", ...rateLimitHeaders(rl) },
    });
  }

  if (provider === "telegram") {
    const tg = getTelegramConfig(env);
    if (!tg.token) return jsonResp(404, { ok: false, code: "not_found", error: "Telegram not configured." });
    const metaRes = await fetch(`https://api.telegram.org/bot${tg.token}/getFile?file_id=${encodeURIComponent(remoteId)}`);
    const meta = await metaRes.json().catch(() => ({}));
    if (!metaRes.ok || !meta.ok || !meta.result || !meta.result.file_path) {
      return jsonResp(metaRes.status === 429 ? 429 : 404, { ok: false, code: "not_found", error: "Telegram file lookup failed." });
    }
    const fileRes = await fetch(`https://api.telegram.org/file/bot${tg.token}/${meta.result.file_path}`);
    if (!fileRes.ok) return jsonResp(fileRes.status, { ok: false, code: "server_error", error: `Telegram file download returned HTTP ${fileRes.status}.` });
    return new Response(fileRes.body, {
      status: 200,
      headers: { "Content-Type": "application/octet-stream", "Cache-Control": "no-store" },
    });
  }

  return jsonResp(404, { ok: false, code: "not_found", error: `Unsupported provider: ${provider}.` });
}

async function handleLookup(body, env) {
  const provider = String(body.provider || "").toLowerCase();
  const alias = String(body.alias || "");
  const remoteId = String(body.remote_id || "");

  if (provider === "r2") {
    if (!env.TAMS_BUCKET) return jsonResp(404, { ok: false, code: "not_found", error: "R2 binding not configured." });
    const head = await env.TAMS_BUCKET.head(remoteId);
    if (!head) return jsonResp(404, { ok: false, code: "not_found", error: "R2 object not found." });
    return jsonResp(200, {
      ok: true,
      remote_ref: {
        provider: "r2",
        destination_alias: alias,
        remote_id: remoteId,
        size_bytes: head.size,
        checksum_sha256: head.customMetadata && head.customMetadata.sha256 ? head.customMetadata.sha256 : undefined,
      },
    });
  }

  if (provider === "discord") {
    const webhook = getDiscordWebhooks(env).get(alias);
    if (!webhook) return jsonResp(404, { ok: false, code: "not_found", error: `Unknown destination discord:${alias}.` });
    const res = await fetch(`${webhook}/messages/${encodeURIComponent(remoteId)}`);
    const rl = extractDiscordRateLimit(res);
    if (!res.ok) return jsonResp(res.status, { ok: false, code: res.status === 404 ? "not_found" : "server_error", error: `Discord lookup returned HTTP ${res.status}.`, rate_limit: rl }, rateLimitHeaders(rl));
    const msg = await res.json();
    const att = Array.isArray(msg.attachments) ? msg.attachments[0] : null;
    return jsonResp(200, {
      ok: true,
      remote_ref: {
        provider: "discord",
        destination_alias: alias,
        remote_id: String(msg.id),
        container_id: msg.channel_id ? String(msg.channel_id) : undefined,
        size_bytes: att && att.size != null ? Number(att.size) : undefined,
      },
      rate_limit: rl,
    }, rateLimitHeaders(rl));
  }

  if (provider === "telegram") {
    const tg = getTelegramConfig(env);
    if (!tg.token) return jsonResp(404, { ok: false, code: "not_found", error: "Telegram not configured." });
    const res = await fetch(`https://api.telegram.org/bot${tg.token}/getFile?file_id=${encodeURIComponent(remoteId)}`);
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok || !data.result) return jsonResp(404, { ok: false, code: "not_found", error: "Telegram object not found." });
    return jsonResp(200, {
      ok: true,
      remote_ref: {
        provider: "telegram",
        destination_alias: alias,
        remote_id: remoteId,
        size_bytes: data.result.file_size != null ? Number(data.result.file_size) : undefined,
      },
    });
  }

  return jsonResp(404, { ok: false, code: "not_found", error: `Unsupported provider: ${provider}.` });
}

async function handleDelete(ref, env) {
  const provider = String(ref.provider || "").toLowerCase();
  const alias = String(ref.destination_alias || "");
  const remoteId = String(ref.remote_id || "");

  if (provider === "r2") {
    if (!env.TAMS_BUCKET) return jsonResp(404, { ok: false, code: "not_found", error: "R2 binding not configured." });
    await env.TAMS_BUCKET.delete(remoteId);
    return jsonResp(200, { ok: true });
  }

  if (provider === "discord") {
    const webhook = getDiscordWebhooks(env).get(alias);
    if (!webhook) return jsonResp(404, { ok: false, code: "not_found", error: `Unknown destination discord:${alias}.` });
    const res = await fetch(`${webhook}/messages/${encodeURIComponent(remoteId)}`, { method: "DELETE" });
    if (res.status === 204 || res.status === 200 || res.status === 404) return jsonResp(200, { ok: true });
    return jsonResp(res.status, { ok: false, code: "server_error", error: `Discord delete returned HTTP ${res.status}.` });
  }

  if (provider === "telegram") {
    const tg = getTelegramConfig(env);
    const chatId = tg.chats.get(alias);
    if (!tg.token || !chatId || !ref.container_id) return jsonResp(400, { ok: false, error: "Telegram message reference incomplete." });
    const res = await fetch(`https://api.telegram.org/bot${tg.token}/deleteMessage`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ chat_id: chatId, message_id: Number(ref.container_id) }),
    });
    const data = await res.json().catch(() => ({}));
    if (res.ok && data.ok) return jsonResp(200, { ok: true });
    return jsonResp(res.status || 502, { ok: false, code: "server_error", error: "Telegram delete failed." });
  }

  return jsonResp(404, { ok: false, code: "not_found", error: `Unsupported provider: ${provider}.` });
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const maxGlobal = Number.parseInt(env.RELAY_MAX_CHUNK_BYTES || String(DEFAULT_MAX_CHUNK_BYTES), 10) || DEFAULT_MAX_CHUNK_BYTES;
    const rpm = Number.parseInt(env.RELAY_RATE_LIMIT_RPM || String(DEFAULT_RPM), 10) || DEFAULT_RPM;

    if (request.method === "GET" && url.pathname === "/v1/health") {
      return jsonResp(200, {
        ok: true,
        service: "tams-relay",
        protocol: "v1",
        auth_required: Boolean(env.RELAY_ACCESS_TOKEN && String(env.RELAY_ACCESS_TOKEN).trim()),
      });
    }

    // Optional access token guard
    if (env.RELAY_ACCESS_TOKEN && String(env.RELAY_ACCESS_TOKEN).trim()) {
      const presented = request.headers.get(HEADER_TOKEN) || "";
      if (!presented || !timingSafeEqual(presented.trim(), String(env.RELAY_ACCESS_TOKEN).trim())) {
        return jsonResp(401, { ok: false, code: "auth_error", error: "Invalid or missing relay access token." });
      }
    }

    const clientIp = request.headers.get("cf-connecting-ip") || "unknown";
    const rl = checkRateLimit(clientIp, rpm);
    if (!rl.allowed) {
      return jsonResp(
        429,
        {
          ok: false,
          code: "rate_limited",
          error: "Relay per-IP rate limit exceeded.",
          rate_limit: { scope: "per_destination", retry_after: Number(rl.retryAfter.toFixed(2)) },
        },
        { "Retry-After": rl.retryAfter.toFixed(2) }
      );
    }

    const ctx = {
      startMs: performance.now(),
      traceId: (request.headers.get("x-tams-trace-id") || "").trim().slice(0, 120),
      attemptId: (request.headers.get("x-tams-attempt-id") || "").trim().slice(0, 120),
    };

    try {
      if (request.method === "GET" && url.pathname === "/v1/destinations") {
        return jsonResp(200, {
          ok: true,
          destinations: listDestinations(env),
          limits: { max_chunk_bytes: maxGlobal, rate_limit_rpm: rpm },
        });
      }
      if (request.method === "POST" && url.pathname === "/v1/chunks/upload") {
        return await handleUpload(request, env, maxGlobal, ctx);
      }
      if (request.method === "POST" && url.pathname === "/v1/chunks/download") {
        const body = await request.json().catch(() => null);
        if (!body || !body.remote_ref) return jsonResp(400, { ok: false, error: "Missing remote_ref." });
        const upStart = performance.now();
        const dlResp = await handleDownload(body.remote_ref, env);
        const upMs = performance.now() - upStart;
        const relayMs = performance.now() - ctx.startMs;
        const th = timingHeaders(ctx, relayMs, upMs, false);
        for (const [k, v] of Object.entries(th)) dlResp.headers.set(k, v);
        return dlResp;
      }
      if (request.method === "POST" && url.pathname === "/v1/chunks/lookup") {
        const body = await request.json().catch(() => null);
        if (!body || !body.provider || !body.alias || !body.remote_id) return jsonResp(400, { ok: false, error: "Missing lookup fields." });
        return await handleLookup(body, env);
      }
      if (request.method === "POST" && url.pathname === "/v1/chunks/delete") {
        const body = await request.json().catch(() => null);
        if (!body || !body.remote_ref) return jsonResp(400, { ok: false, error: "Missing remote_ref." });
        return await handleDelete(body.remote_ref, env);
      }
      return jsonResp(404, { ok: false, error: "Not found." });
    } catch (err) {
      return jsonResp(502, { ok: false, code: "server_error", error: `Relay error: ${err && err.name ? err.name : "Error"}.` });
    }
  },
};
