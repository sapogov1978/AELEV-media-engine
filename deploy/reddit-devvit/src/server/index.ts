import { context, createServer, getServerPort, reddit, redis } from '@devvit/web/server';
import type { UiResponse } from '@devvit/web/shared';
import { serve } from '@hono/node-server';
import { Hono } from 'hono';
import { bodyLimit } from 'hono/body-limit';

import {
  COMMUNITY, COMMUNITY_ID, PREFIX, decodeClaim, handle,
  type Dependencies, type Post,
} from '../bridge.ts';

function publicPost(item: Awaited<ReturnType<typeof reddit.getPostById>>): Post {
  return {
    id: item.id,
    communityId: item.subredditId,
    community: item.subredditName,
    authorId: item.authorId,
    title: item.title,
    body: item.body,
    createdAt: item.createdAt,
    visible: !item.removed && !item.spam && !item.removedByCategory &&
      !item.hidden && !item.quarantined,
    flairId: item.flair?.templateId,
    comments: item.numberOfComments,
  };
}

function claimKey(attempt: string): string {
  return `media-engine:v1:attempt:${attempt}`;
}

const dependencies: Dependencies = {
  async installation() {
    const id = context.subredditId;
    if (!id || !COMMUNITY_ID.test(id)) return undefined;
    const installed = await reddit.getSubredditInfoById(id);
    const community = installed.name?.toLowerCase();
    if (installed.id !== id || !community || !COMMUNITY.test(community)) return undefined;
    const subscribers = installed.subscribersCount;
    return {
      id,
      community,
      canPublish: !installed.isQuarantined &&
        (installed.allAllowedPostTypes?.includes('text') ?? true),
      subscribers: subscribers !== undefined && Number.isSafeInteger(subscribers) && subscribers >= 0
        ? subscribers : undefined,
    };
  },
  async appAuthor() {
    return (await reddit.getAppUser())?.id;
  },
  flairs(community) {
    return reddit.getPostFlairTemplates(community);
  },
  async claim(attempt) {
    const value = await redis.get(claimKey(attempt));
    return value === undefined ? undefined : decodeClaim(value);
  },
  async reserve(attempt, claim) {
    return await redis.set(claimKey(attempt), JSON.stringify(claim), { nx: true }) === 'OK';
  },
  async record(attempt, claim) {
    if (await redis.set(claimKey(attempt), JSON.stringify(claim), { xx: true }) !== 'OK') {
      throw new Error('claim_unavailable');
    }
  },
  async publish(subredditName, title, text, flairId) {
    const post = await reddit.submitPost({
      subredditName, title, text, flairId, runAs: 'APP', sendreplies: false,
    });
    return publicPost(post);
  },
  async post(id) {
    return publicPost(await reddit.getPostById(id));
  },
};

const app = new Hono();
const external = new Hono();
external.use('*', bodyLimit({ maxSize: 512 * 1024 }));

for (const operation of ['ready', 'publish', 'lookup'] as const) {
  external.post(`/${operation}`, async (ctx) => {
    ctx.header('Cache-Control', 'no-store');
    let data: unknown;
    try {
      data = await ctx.req.json<unknown>();
    } catch {
      return ctx.json({ state: 'refused', reason: 'invalid_post' }, 400);
    }
    return ctx.json(await handle(dependencies, operation, data));
  });
}

app.route(PREFIX, external);

app.post('/internal/menu/media-engine', (ctx) => {
  const id = context.subredditId;
  const appSlug = context.appSlug;
  if (!id || !COMMUNITY_ID.test(id) || !appSlug || !/^[a-z][a-z0-9-]{2,19}$/.test(appSlug)) {
    return ctx.json<UiResponse>({ showToast: 'Откройте меню из сообщества, где установлено приложение.' });
  }
  return ctx.json<UiResponse>({
    showForm: {
      name: 'mediaEngineAddress',
      form: {
        title: 'Подключение Media Engine',
        description: 'Скопируйте этот адрес в настройки сообщества в Media Engine.',
        fields: [
          { name: 'url', label: 'Адрес подключения', type: 'string' },
        ],
      },
      data: { url: `https://${appSlug}-${id.slice(3)}-external.devvit.net` },
    },
  });
});
app.post('/internal/form/media-engine', (ctx) => ctx.json({}));

serve({ fetch: app.fetch, createServer, port: getServerPort() });
