import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

import { PREFIX, decodeClaim, handle, type Claim, type Dependencies, type Post } from './bridge.ts';

const attempt = {
  community: 'editorial_test',
  community_id: 't5_test1',
  attempt_id: '5a2b48f2-b055-4ac5-9b6a-eb233b5c04a4',
  title: 'Release notes',
  body: 'First line\n\nSecond line',
  flair: 'News',
};
const sent: Post = {
  id: 't3_post1',
  communityId: 't5_test1',
  community: 'Editorial_Test',
  authorId: 't2_app1',
  title: attempt.title,
  body: attempt.body,
  createdAt: new Date('2026-12-11T10:00:00Z'),
  visible: true,
  flairId: 'flair-fixture-1',
  comments: 3,
};

function fixture() {
  const claims = new Map<string, Claim>();
  const calls = { publishes: 0, lookups: 0 };
  const dependencies: Dependencies = {
    async installation() {
      return {
        id: 't5_test1', community: attempt.community, canPublish: true, subscribers: 11,
      };
    },
    async appAuthor() {
      return 't2_app1';
    },
    async flairs() {
      return [
        { id: 'flair-fixture-1', text: 'News', modOnly: false },
        { id: 'flair-fixture-2', text: 'Moderator', modOnly: true },
      ];
    },
    async claim(id) {
      return claims.get(id);
    },
    async reserve(id, claim) {
      if (claims.has(id)) return false;
      claims.set(id, claim);
      return true;
    },
    async record(id, claim) {
      claims.set(id, claim);
    },
    async publish(community, title, body, flairId) {
      calls.publishes++;
      assert.equal(community, attempt.community);
      assert.equal(title, attempt.title);
      assert.equal(body, attempt.body);
      assert.equal(flairId, sent.flairId);
      return sent;
    },
    async post(id) {
      calls.lookups++;
      assert.equal(id, sent.id);
      return sent;
    },
  };
  return { dependencies, claims, calls };
}

test('manifest exposes only the three managed-token operations', () => {
  const manifest = JSON.parse(readFileSync(new URL('../devvit.json', import.meta.url), 'utf8'));
  assert.deepEqual(manifest.server.externalEndpoints, {
    ready: { endpoint: PREFIX + '/ready', scopes: ['global'] },
    publish: { endpoint: PREFIX + '/publish', scopes: ['global'] },
    lookup: { endpoint: PREFIX + '/lookup', scopes: ['global'] },
  });
  assert.equal(manifest.permissions.http.enable, false);
  assert.equal(manifest.menu.items[0].forUserType, 'moderator');
});

test('ready checks installation, app identity, and a configured flair', async () => {
  const { dependencies, calls } = fixture();
  const data = { community: attempt.community, flair: 'News' };
  assert.deepEqual(await handle(dependencies, 'ready', data), {
    community: attempt.community, community_id: 't5_test1', state: 'ready', subscribers: 11,
  });
  const wrongCommunity = await handle(dependencies, 'ready', { ...data, community: 'other' });
  assert.equal(wrongCommunity.state, 'refused');
  assert.equal(wrongCommunity.reason, 'permission');
  const modFlair = await handle(dependencies, 'ready', { ...data, flair: 'Moderator' });
  assert.equal(modFlair.reason, 'invalid_post');
  dependencies.appAuthor = async () => undefined;
  assert.equal((await handle(dependencies, 'ready', data)).reason, 'permission');
  assert.deepEqual(calls, { publishes: 0, lookups: 0 });
});

test('invalid title, body, label, or community cannot reserve an attempt', async () => {
  const { dependencies, claims, calls } = fixture();
  for (const invalid of [
    { ...attempt, title: '😀'.repeat(301) },
    { ...attempt, title: 'Two\nTitles' },
    { ...attempt, body: '\u0000' + attempt.body },
    { ...attempt, body: ' ' },
    { ...attempt, flair: 'Missing label' },
    { ...attempt, community_id: 't5_another' },
    { ...attempt, post_id: 't3_post1' },
  ]) {
    assert.equal((await handle(dependencies, 'publish', invalid)).state, 'refused');
  }
  assert.equal(claims.size, 0);
  assert.equal(calls.publishes, 0);
});

test('concurrent sends and retries publish exactly once and require the same fields', async () => {
  const { dependencies, claims, calls } = fixture();
  const attempts = await Promise.all([
    handle(dependencies, 'publish', attempt),
    handle(dependencies, 'publish', attempt),
  ]);
  assert.ok(attempts.some((reply) => reply.state === 'accepted'));
  assert.ok(attempts.every((reply) => ['accepted', 'unknown'].includes(reply.state)));
  assert.equal(calls.publishes, 1);
  const receipt = await handle(dependencies, 'publish', attempt);
  assert.equal(receipt.post_id, sent.id);
  assert.equal(calls.publishes, 1);
  const conflicting = await handle(dependencies, 'publish', { ...attempt, body: 'Edited' });
  assert.equal(conflicting.state, 'unknown');
  assert.equal((await handle(dependencies, 'publish', { ...attempt, body: '' })).state, 'unknown');
  assert.equal(calls.publishes, 1);
  assert.equal(claims.size, 1);
  const stored = JSON.stringify(claims.get(attempt.attempt_id));
  assert.ok(!stored.includes(attempt.title) && !stored.includes(attempt.body));
  assert.equal(decodeClaim(stored).postId, sent.id);
});

test('lookup confirms the exact visible Reddit post and stores no draft text', async () => {
  const { dependencies, calls } = fixture();
  const result = await handle(dependencies, 'publish', attempt);
  assert.equal(result.state, 'accepted');
  assert.equal(result.published_at, undefined);
  assert.deepEqual(await handle(dependencies, 'lookup', attempt), {
    community: attempt.community, community_id: 't5_test1', state: 'published',
    post_id: sent.id, published_at: sent.createdAt.toISOString(), comments: 3,
  });
  assert.equal((await handle(dependencies, 'lookup', {
    ...attempt, post_id: 't3_another',
  })).state, 'unknown');
  assert.equal(calls.lookups, 1);
  for (const state of [
    { ...sent, visible: false },
    { ...sent, authorId: 't2_other' },
    { ...sent, communityId: 't5_other' as const },
    { ...sent, title: 'Different title' },
    { ...sent, body: 'Different body' },
    { ...sent, flairId: 'flair-fixture-2' },
  ]) {
    dependencies.post = async () => state;
    assert.equal((await handle(dependencies, 'lookup', attempt)).state, 'unknown');
  }
  assert.equal(calls.publishes, 1);
});

test('a provider response keeps its valid receipt when the returned body differs', async () => {
  const { dependencies } = fixture();
  dependencies.publish = async () => ({ ...sent, body: undefined });
  const accepted = await handle(dependencies, 'publish', attempt);
  assert.equal(accepted.state, 'accepted');
  assert.equal(accepted.post_id, sent.id);
  assert.equal((await handle(dependencies, 'lookup', attempt)).state, 'published');
});

test('lookup still confirms an existing post after the community restricts new posts', async () => {
  const { dependencies } = fixture();
  assert.equal((await handle(dependencies, 'publish', attempt)).state, 'accepted');
  dependencies.installation = async () => ({
    id: 't5_test1', community: attempt.community, canPublish: false,
  });
  assert.equal((await handle(dependencies, 'ready', { community: attempt.community })).state, 'refused');
  assert.equal((await handle(dependencies, 'publish', attempt)).state, 'accepted');
  assert.equal((await handle(dependencies, 'lookup', attempt)).state, 'published');
});

test('timeout or a failed receipt write leaves one unresolved reservation', async () => {
  for (const failure of ['submit', 'record']) {
    const { dependencies, calls, claims } = fixture();
    const publish = dependencies.publish;
    if (failure === 'submit') {
      dependencies.publish = async (...data) => {
        await publish(...data);
        throw new Error('timeout');
      };
    } else {
      dependencies.record = async () => { throw new Error('storage'); };
    }
    assert.equal((await handle(dependencies, 'publish', attempt)).state, 'unknown');
    assert.equal((await handle(dependencies, 'publish', attempt)).state, 'unknown');
    assert.equal((await handle(dependencies, 'lookup', {
      ...attempt, post_id: sent.id, reserved_at: sent.createdAt.toISOString(),
    })).state, 'unknown');
    assert.equal(calls.publishes, 1);
    assert.equal(calls.lookups, 0);
    assert.equal(claims.size, 1);
  }
});
