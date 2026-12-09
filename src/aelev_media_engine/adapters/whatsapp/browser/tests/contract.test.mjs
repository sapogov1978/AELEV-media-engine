import assert from 'node:assert/strict';
import { randomUUID } from 'node:crypto';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { once } from 'node:events';
import { channelAddress } from '../contract.mjs';
import { Delivery } from '../delivery.mjs';
import { gateway } from '../server.mjs';

const session = randomUUID(),
  address = channelAddress(
    'https://whatsapp.com/channel/0029VtestCHANNELAbCdEf01',
  );
const secret = 's'.repeat(40);
const input = () => ({
  channel_id: address.id,
  channel_url: address.url,
  request_id: randomUUID(),
  text: 'Test',
});

async function server(t, browser, filename = ':memory:') {
  const delivery = new Delivery(filename);
  const http = gateway({
    profiles: { get: async () => browser, close: async () => {} },
    delivery,
    secret,
  });
  http.listen(0, '127.0.0.1');
  await once(http, 'listening');
  t.after(async () => {
    await new Promise((resolve) => http.close(resolve));
    delivery.close();
  });
  return async (path, body, headers = {}) => {
    const response = await fetch(
      'http://127.0.0.1:' + http.address().port + path,
      {
        method: body ? 'POST' : 'GET',
        headers: {
          'X-WhatsApp-Session': session,
          Authorization: 'Bearer ' + secret,
          'Content-Type': 'application/json',
          ...headers,
        },
        body: body ? JSON.stringify(body) : undefined,
      },
    );
    return [
      response.status,
      await response.json(),
      response.headers.get('cache-control'),
    ];
  };
}

test('gateway protects QR, validates session and returns an uncached QR to the service', async (t) => {
  const call = await server(t, {
    state: async () => ({ status: 'qr', qr: 'data:image/png;base64,AA==' }),
  });
  assert.equal(
    (await call('/v1/session', null, { Authorization: 'Bearer nope' }))[0],
    401,
  );
  assert.equal(
    (await call('/v1/session', null, { 'X-WhatsApp-Session': '../other' }))[0],
    422,
  );
  const [status, result, cache] = await call('/v1/session');
  assert.equal(status, 200);
  assert.equal(result.status, 'qr');
  assert.equal(cache, 'no-store');
});

test('invalid target and image never reach the browser', async (t) => {
  const call = await server(t, {
    prepare: async () => assert.fail('unexpected'),
  });
  for (const item of [
    {
      ...input(),
      channel_url: 'https://example.org/channel/0029VtestCHANNELAbCdEf01',
    },
    { ...input(), channel_id: 'AnotherChannel' },
    { ...input(), image: { mime_type: 'image/png', data: 'bad' } },
  ]) {
    assert.equal((await call('/v1/messages', item))[0], 422);
  }
});

test('concurrent duplicate clicks publish once; attempt is bound to content, account and channel', async (t) => {
  let clicks = 0;
  const call = await server(t, {
    connected: async () => {},
    prepare: async () => ({
      send: async () => {
        clicks++;
        return 'true_server_12';
      },
    }),
    published: async () => true,
  });
  const item = input();
  assert.equal((await call('/v1/messages', item))[0], 409);
  assert.equal((await call('/v1/session/claim', {}))[1].status, 'claimed');
  const requests = await Promise.all([
    call('/v1/messages', item),
    call('/v1/messages', item),
  ]);
  assert.equal(clicks, 1);
  assert.ok(
    requests.every(
      ([s, r]) =>
        s === 200 &&
        r.status === 'published' &&
        r.message_id === 'true_server_12',
    ),
  );
  assert.equal(
    (await call('/v1/messages', { ...item, text: 'changed' }))[0],
    409,
  );
  const path =
    '/v1/messages/' +
    item.request_id +
    '?channel_id=' +
    address.id +
    '&channel_url=' +
    encodeURIComponent(address.url);
  const other = { 'X-WhatsApp-Session': randomUUID() };
  assert.equal(
    (await call('/v1/session/claim', {}, other))[1].status,
    'claimed',
  );
  assert.equal((await call(path, null, other))[1].status, 'unknown');
});

test('interrupted attempt survives a process restart and is never sent twice', async (t) => {
  const root = await mkdtemp(join(tmpdir(), 'aelev-wa-test-'));
  const filename = join(root, 'receipt.sqlite');
  try {
    const raw = input();
    const { post } = await import('../contract.mjs');
    const item = post(raw);
    let clicks = 0;
    const browser = {
      prepare: async () => ({
        send: async () => {
          clicks++;
          throw Error();
        },
      }),
    };
    const first = new Delivery(filename);
    assert.equal(
      (await first.publish(session, item, browser)).status,
      'unknown',
    );
    first.close();
    const second = new Delivery(filename);
    assert.equal(
      (await second.publish(session, item, browser)).status,
      'unknown',
    );
    second.close();
    assert.equal(clicks, 1);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
});

test('after restart cleanup removes expired pending profiles and retains claimed and recent profiles', async (t) => {
  const root = await mkdtemp(join(tmpdir(), 'aelev-wa-lifecycle-'));
  const filename = join(root, 'ledger.sqlite');
  const oldId = randomUUID(),
    currentId = randomUUID(),
    claimedId = randomUUID();
  const first = new Delivery(filename);
  first.touch(oldId, 0);
  first.touch(claimedId, 0);
  first.claim(claimedId);
  first.touch(currentId);
  first.close();
  const reopened = new Delivery(filename);
  const discarded = [];
  const http = gateway({
    secret,
    delivery: reopened,
    profiles: {
      discard: async (id) => {
        discarded.push(id);
      },
    },
  });
  http.listen(0, '127.0.0.1');
  await once(http, 'listening');
  try {
    await new Promise((resolve) => setImmediate(resolve));
    assert.deepEqual(discarded, [oldId]);
    assert.ok(reopened.claimed(claimedId));
    assert.ok(reopened.unclaimedBefore(currentId, Date.now() + 1));
  } finally {
    await new Promise((resolve) => http.close(resolve));
    reopened.close();
    await rm(root, { recursive: true, force: true });
  }
});

test('a proven delivery stays published after both process and browser become unavailable', async () => {
  const dir = await mkdtemp(join(tmpdir(), 'aelev-wa-confirmed-'));
  try {
    const filename = join(dir, 'receipt.sqlite'),
      raw = input();
    const { post } = await import('../contract.mjs');
    const request = post(raw);
    const first = new Delivery(filename);
    await first.publish(session, request, {
      prepare: async () => ({ send: async () => 'true_whatsapp_421' }),
      published: async () => true,
    });
    first.close();
    const second = new Delivery(filename);
    assert.equal(
      (await second.lookup(session, address, request.id, {})).status,
      'published',
    );
    second.close();
  } finally {
    await rm(dir, { recursive: true, force: true });
  }
});
