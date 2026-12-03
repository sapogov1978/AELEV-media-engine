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
    attempts: 1,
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

test("повторяет 503 с тем же ID, свежей подписью и общим таймаутом", async () => {
  let invoked = scheduled + 2113;
  const ids = [];
  const delays = [];
  const signals = [];
  const result = await runTick(scheduled, env, {
    now: () => invoked,
    wait: async (delay) => {
      delays.push(delay);
      invoked += delay;
    },
    fetcher: async (url, options) => {
      ids.push(verifyRequest(url, options, invoked));
      signals.push(options.signal);
      if (ids.length < 3) return new Response(null, { status: 503 });
      return Response.json({ status: "processed", ...counters, timed_out: false });
    },
  });
  assert.equal(result.attempts, 3);
  assert.equal(result.succeeded, 1);
  assert.equal(result.request_started_at, new Date(scheduled + 2113).toISOString());
  assert.deepEqual(ids, [result.tick_id, result.tick_id, result.tick_id]);
  assert.ok(signals.every((signal) => signal === signals[0]));
  assert.deepEqual(delays, [2000, 8000]);
});

test("ограничивает число попыток при повторяющемся 503", async () => {
  let calls = 0;
  await assert.rejects(runTick(scheduled, env, {
    wait: async () => {},
    fetcher: async () => {
      calls++;
      return new Response(null, { status: 503 });
    },
  }), { message: "tick_http_503" });
  assert.equal(calls, 3);
});

test("после обрыва соединения дожидается аренды с тем же ID", async () => {
  let invoked = scheduled;
  const ids = [];
  const delays = [];
  const result = await runTick(scheduled, env, {
    now: () => invoked,
    wait: async (delay) => {
      delays.push(delay);
      invoked += delay;
    },
    fetcher: async (url, options) => {
      ids.push(verifyRequest(url, options, invoked));
      if (ids.length === 1) throw new Error("неопределённый результат соединения");
      if (ids.length === 2) {
        return new Response(null, { status: 503, headers: { "Retry-After": "58" } });
      }
      return Response.json({ status: "processed", ...counters, timed_out: false });
    },
  });
  assert.deepEqual(delays, [2000, 58000]);
  assert.deepEqual(ids, [result.tick_id, result.tick_id, result.tick_id]);
  assert.equal(result.attempts, 3);
  assert.equal(result.succeeded, 1);
});

test("не ждёт Retry-After, который исчерпал бы общий таймаут", async () => {
  let invoked = scheduled;
  let calls = 0;
  await assert.rejects(runTick(scheduled, env, {
    now: () => invoked,
    wait: async () => assert.fail("аренда не помещается в общий таймаут"),
    fetcher: async () => {
      calls++;
      invoked += 100_000;
      return new Response(null, { status: 503, headers: { "Retry-After": "50" } });
    },
  }), { message: "tick_http_503" });
  assert.equal(calls, 1);
});

test("игнорирует неоднозначное Retry-After и сохраняет обычную задержку", async () => {
  let calls = 0;
  const result = await runTick(scheduled, env, {
    wait: async (delay) => assert.equal(delay, 2000),
    fetcher: async () => {
      calls++;
      if (calls === 1) {
        return new Response(null, { status: 503, headers: { "Retry-After": "60, 30" } });
      }
      return Response.json({ status: "processed", ...counters, timed_out: false });
    },
  });
  assert.equal(result.attempts, 2);
});

test("завершает повтор на duplicate и сохраняет нулевые счётчики сервера", async () => {
  const none = { claimed: 0, succeeded: 0, failed: 0, exhausted: 0, lost_lease: 0 };
  let calls = 0;
  const result = await runTick(scheduled, env, {
    wait: async () => {},
    fetcher: async () => {
      calls++;
      if (calls === 1) return new Response(null, { status: 503 });
      return Response.json({ status: "duplicate", ...none, timed_out: false });
    },
  });
  assert.equal(result.attempts, 2);
  assert.equal(result.status, "duplicate");
  assert.equal(result.claimed, 0);
});

test("сохраняет исходный 503, если время ожидания превышает остаток таймаута", async () => {
  let invoked = scheduled;
  let calls = 0;
  await assert.rejects(runTick(scheduled, env, {
    now: () => invoked,
    wait: async () => assert.fail("пауза не помещается в общий таймаут"),
    fetcher: async () => {
      invoked += 149000;
      calls++;
      return new Response(null, { status: 503 });
    },
  }), { message: "tick_http_503" });
  assert.equal(calls, 1);
});

test("отклоняет HTML при пробуждении, ошибку HTTP и неполные прикладные ответы", async () => {
  const cases = [
    [new Response("loading", { headers: { "content-type": "text/html" } }), "invalid_tick_result"],
    [Response.redirect("https://redirect.invalid/internal/tick", 302), "tick_http_302"],
    [new Response("unauthorized", { status: 401 }), "tick_http_401"],
    [new Response("{ malformed", { headers: { "content-type": "application/json" } }), "invalid_tick_result"],
    [Response.json({ status: "processed", timed_out: false }), "invalid_tick_result"],
    [Response.json({ status: "processed", ...counters, claimed: -1, timed_out: false }), "invalid_tick_result"],
    [Response.json({ status: "ready", ...counters, timed_out: false }), "invalid_tick_result"],
  ];
  for (const [response, message] of cases) {
    let calls = 0;
    await assert.rejects(runTick(scheduled, env, {
      fetcher: async () => { calls++; return response; },
    }), { message });
    assert.equal(calls, 1);
  }
});

test("скрывает детали сетевой ошибки и отклоняет ненастроенный адрес до запроса", async () => {
  let networkCalls = 0;
  await assert.rejects(runTick(scheduled, env, {
    wait: async () => {},
    fetcher: async () => {
      networkCalls++;
      throw new Error("details from transport");
    },
  }), { message: "tick_request_failed" });
  assert.equal(networkCalls, 3);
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
  assert.equal(result.attempts, 1);
  assert.equal(result.succeeded, 1);
});
