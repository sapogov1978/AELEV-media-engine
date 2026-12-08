const encoder = new TextEncoder();
const emptyBodySha256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855";
const counterNames = ["claimed", "succeeded", "failed", "exhausted", "lost_lease"];
const timeoutMs = 150_000;
const retryDelaysMs = [2_000, 8_000];

function hex(bytes) {
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, "0")).join("");
}

function tickUrl(value) {
  let url;
  try {
    url = new URL(value);
  } catch {
    throw new Error("invalid_tick_url");
  }
  if (url.protocol !== "https:" || url.pathname !== "/internal/tick" ||
      url.username || url.password || url.search || url.hash) {
    throw new Error("invalid_tick_url");
  }
  return url.href;
}

async function tickId(url, scheduledTime) {
  const scope = encoder.encode(`aelev-media-tick\n${url}\n${scheduledTime}`);
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", scope));
  const bytes = digest.slice(0, 16);
  // RFC 9562 UUIDv8 for a stable identifier of this scheduled occurrence.
  bytes[6] = (bytes[6] & 0x0f) | 0x80;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const value = hex(bytes);
  return [value.slice(0, 8), value.slice(8, 12), value.slice(12, 16),
    value.slice(16, 20), value.slice(20)].join("-");
}

async function signTick(key, timestamp, id) {
  const message = encoder.encode(`v1\n${timestamp}\n${id}\n${emptyBodySha256}`);
  const signature = await crypto.subtle.sign("HMAC", key, message);
  return `sha256=${hex(new Uint8Array(signature))}`;
}

async function tickResult(response) {
  if (!response.ok) {
    throw new Error(`tick_http_${response.status}`);
  }
  const mediaType = response.headers.get("content-type")?.split(";", 1)[0].trim().toLowerCase();
  if (mediaType !== "application/json") {
    throw new Error("invalid_tick_result");
  }
  let payload;
  try {
    payload = await response.json();
  } catch {
    throw new Error("invalid_tick_result");
  }
  if (payload === null || typeof payload !== "object" ||
      (payload.status !== "processed" && payload.status !== "duplicate") ||
      typeof payload.timed_out !== "boolean" ||
      counterNames.some((name) => !Number.isSafeInteger(payload[name]) || payload[name] < 0)) {
    throw new Error("invalid_tick_result");
  }
  const counters = Object.fromEntries(counterNames.map((name) => [name, payload[name]]));
  return { status: payload.status, ...counters, timed_out: payload.timed_out };
}

export async function runTick(scheduledTime, env, {
  fetcher = fetch,
  now = Date.now,
  wait = (delayMs) => new Promise((resolve) => setTimeout(resolve, delayMs)),
} = {}) {
  const url = tickUrl(env.AELEV_MEDIA_TICK_URL ?? "");
  const secret = env.AELEV_MEDIA_TICK_SECRET;
  if (typeof secret !== "string" || secret.length === 0) {
    throw new Error("missing_tick_secret");
  }
  const scheduledAt = new Date(scheduledTime);
  if (!Number.isFinite(scheduledAt.getTime())) {
    throw new Error("invalid_scheduled_time");
  }
  const id = await tickId(url, scheduledAt.getTime());
  const key = await crypto.subtle.importKey(
    "raw", encoder.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"],
  );
  const requestStartedAt = now();
  const signal = AbortSignal.timeout(timeoutMs);
  let attempts = 0;
  let response;
  do {
    const startedAt = attempts === 0 ? requestStartedAt : now();
    const timestamp = String(Math.floor(startedAt / 1000));
    const signature = await signTick(key, timestamp, id);
    attempts++;
    try {
      response = await fetcher(url, {
        method: "POST",
        body: "",
        redirect: "manual",
        signal,
        headers: {
          "X-AELEV-Tick-ID": id,
          "X-AELEV-Tick-Timestamp": timestamp,
          "X-AELEV-Tick-Signature": signature,
        },
      });
    } catch {
      response = undefined;
    }
    const defaultDelayMs = retryDelaysMs[attempts - 1];
    if ((response && response.status !== 503) || defaultDelayMs === undefined || signal.aborted) {
      break;
    }
    const retryAfter = response?.headers.get("Retry-After") ?? "";
    const delayMs = /^[0-9]+$/.test(retryAfter)
      ? Math.max(defaultDelayMs, Number(retryAfter) * 1000)
      : defaultDelayMs;
    if (now() - requestStartedAt + delayMs >= timeoutMs) break;
    await response?.body?.cancel().catch(() => {});
    await wait(delayMs);
  } while (!signal.aborted && now() - requestStartedAt < timeoutMs);

  if (!response) throw new Error("tick_request_failed");
  const result = await tickResult(response);
  return {
    tick_id: id,
    scheduled_at: scheduledAt.toISOString(),
    request_started_at: new Date(requestStartedAt).toISOString(),
    response_received_at: new Date(now()).toISOString(),
    attempts,
    ...result,
  };
}

export default {
  async scheduled(controller, env) {
    const result = await runTick(controller.scheduledTime, env);
    console.log(JSON.stringify({ event: "aelev_tick", ...result }));
  },
};

if (import.meta.main && typeof process !== "undefined") {
  runTick(Date.now(), process.env)
    .then((result) => console.log(JSON.stringify({ event: "aelev_tick", ...result })))
    .catch((error) => {
      console.error(error.message);
      process.exitCode = 1;
    });
}
