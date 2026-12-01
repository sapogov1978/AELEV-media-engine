import assert from "node:assert/strict";
import { createHash, createHmac } from "node:crypto";
import test from "node:test";
import worker, { runTick } from "./worker.mjs";

const scheduled = Date.parse("2026-12-01T08:20:00.000Z");
const env = {
  AELEV_MEDIA_TICK_URL: "https://pilot.invalid/internal/tick",
  AELEV_MEDIA_TICK_SECRET: "локальное-значение-для-теста",
};
const counters = { claimed: 1, succeeded: 1, failed: 0, exhausted: 0, lost_lease: 0 };

function verifyRequest(url, options, invoked) {
  assert.equal(url, env.AELEV_MEDIA_TICK_URL);
  assert.equal(options.method, "POST");
  assert.equal(options.body, "");
  assert.equal(options.redirect, "manual");
  assert.ok(options.signal instanceof AbortSignal);
  const id = options.headers["X-AELEV-Tick-ID"];
  const timestamp = options.headers["X-AELEV-Tick-Timestamp"];
  assert.match(id, /^[a-f0-9]{8}-[a-f0-9]{4}-8[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/);
  assert.equal(timestamp, String(Math.floor(invoked / 1000)));
  const bodyDigest = createHash("sha256").update(options.body).digest("hex");
  const expected = createHmac("sha256", Buffer.from(env.AELEV_MEDIA_TICK_SECRET, "utf8"))
    .update(`v1\n${timestamp}\n${id}\n${bodyDigest}`).digest("hex");
  assert.equal(options.headers["X-AELEV-Tick-Signature"], `sha256=${expected}`);
  return id;
}

test("подписывает пустой POST с фактическим временем и учитывает подтверждённый результат", async () => {
  const invoked = scheduled + 2113;
  let id;
  const result = await runTick(scheduled, env, {
    now: () => invoked,
    fetcher: async (url, options) => {
      id = verifyRequest(url, options, invoked);
      return Response.json({ status: "processed", ...counters, timed_out: false, extra: "ignore" });
    },
  });
  assert.deepEqual(result, {
    tick_id: id, scheduled_at: new Date(scheduled).toISOString(),
    request_started_at: new Date(invoked).toISOString(),
    response_received_at: new Date(invoked).toISOString(),
    status: "processed", ...counters, timed_out: false,
  });
});

test("один плановый момент имеет устойчивый идентификатор при повторе сигнала", async () => {
  const ids = [];
  const repeat = async (slot, invoked) => runTick(slot, env, {
    now: () => invoked,
    fetcher: async (url, options) => {
      ids.push(verifyRequest(url, options, invoked));
      return Response.json({
        status: "duplicate", claimed: 0, succeeded: 0, failed: 0, exhausted: 0,
        lost_lease: 0, timed_out: false,
      });
    },
  });
  assert.equal((await repeat(scheduled, scheduled + 1000)).status, "duplicate");
  await repeat(scheduled, scheduled + 7000);
  await repeat(scheduled + 20 * 60 * 1000, scheduled + 20 * 60 * 1000);
  assert.equal(ids[0], ids[1]);
  assert.notEqual(ids[0], ids[2]);
});

test("отклоняет HTML при пробуждении, ошибку HTTP и неполные прикладные ответы", async () => {
  const cases = [
    [new Response("loading", { headers: { "content-type": "text/html" } }), "invalid_tick_result"],
    [Response.redirect("https://redirect.invalid/internal/tick", 302), "tick_http_302"],
    [new Response("unavailable", { status: 503 }), "tick_http_503"],
    [new Response("{ malformed", { headers: { "content-type": "application/json" } }), "invalid_tick_result"],
    [Response.json({ status: "processed", timed_out: false }), "invalid_tick_result"],
    [Response.json({ status: "processed", ...counters, claimed: -1, timed_out: false }), "invalid_tick_result"],
    [Response.json({ status: "ready", ...counters, timed_out: false }), "invalid_tick_result"],
  ];
  for (const [response, message] of cases) {
    await assert.rejects(runTick(scheduled, env, { fetcher: async () => response }), { message });
  }
});

test("скрывает детали сетевой ошибки и отклоняет ненастроенный адрес до запроса", async () => {
  await assert.rejects(runTick(scheduled, env, { fetcher: async () => {
    throw new Error("details from transport");
  } }), { message: "tick_request_failed" });
  let calls = 0;
  const fetcher = async () => { calls += 1; };
  for (const url of ["", "http://pilot.invalid/internal/tick",
    "https://pilot.invalid/healthz", "https://owner:key@pilot.invalid/internal/tick",
    "https://pilot.invalid/internal/tick?secret=untrusted"]) {
    await assert.rejects(runTick(scheduled, { ...env, AELEV_MEDIA_TICK_URL: url }, { fetcher }),
      { message: "invalid_tick_url" });
  }
  await assert.rejects(runTick(scheduled, { ...env, AELEV_MEDIA_TICK_SECRET: "" }, { fetcher }),
    { message: "missing_tick_secret" });
  assert.equal(calls, 0);
});

test("обработчик расписания пишет результат полезного запроса без реквизитов", async (context) => {
  const fetchMock = context.mock.method(globalThis, "fetch", async (_url, options) => {
    assert.equal(options.method, "POST");
    return Response.json({ status: "processed", ...counters, timed_out: false });
  });
  const logs = context.mock.method(console, "log", () => {});
  await worker.scheduled({ scheduledTime: scheduled }, env);
  assert.equal(fetchMock.mock.callCount(), 1);
  const line = logs.mock.calls[0].arguments[0];
  assert.ok(!line.includes(env.AELEV_MEDIA_TICK_SECRET));
  const result = JSON.parse(line);
  assert.equal(result.event, "aelev_tick");
  assert.equal(result.succeeded, 1);
});
