import { createServer } from 'node:http';
import { createHash, timingSafeEqual } from 'node:crypto';
import { join } from 'node:path';
import { mkdir, readFile } from 'node:fs/promises';
import { pathToFileURL } from 'node:url';
import { Profiles } from './browser.mjs';
import { Delivery } from './delivery.mjs';
import { post, Refusal, SessionLocks, target, uuid } from './contract.mjs';

function secretHash(value) {
  return createHash('sha256').update(value).digest();
}

async function jsonBody(req) {
  if (req.headers['content-type']?.split(';')[0] !== 'application/json')
    throw new Refusal('invalid_post', 415);
  let length = 0;
  const chunks = [];
  for await (const chunk of req) {
    length += chunk.length;
    if (length > 8 * 1024 * 1024) throw new Refusal('invalid_post', 413);
    chunks.push(chunk);
  }
  try {
    return JSON.parse(Buffer.concat(chunks));
  } catch {
    throw new Refusal('invalid_post', 422);
  }
}

export function gateway({
  secret,
  profiles,
  delivery,
  idleMs = 3 * 60 * 1000,
  pairingTtlMs = 15 * 60 * 1000,
}) {
  if (typeof secret !== 'string' || secret.length < 32)
    throw new Error(
      'Set AELEV_MEDIA_WHATSAPP_WEB_SECRET (at least 32 characters)',
    );
  const key = secretHash('Bearer ' + secret);
  const locks = new SessionLocks();
  const timers = new Map();
  const http = createServer(async (req, res) => {
    const response = (code, data) => {
      res.writeHead(code, {
        'Content-Type': 'application/json',
        'Cache-Control': 'no-store',
        'X-Content-Type-Options': 'nosniff',
      });
      res.end(JSON.stringify(data));
    };
    try {
      const url = new URL(req.url, 'http://localhost');
      if (req.method === 'GET' && url.pathname === '/healthz')
        return response(200, { status: 'ok' });
      if (!timingSafeEqual(secretHash(req.headers.authorization || ''), key))
        throw new Refusal('authentication', 401);
      const session = req.headers['x-whatsapp-session'];
      if (typeof session !== 'string' || !uuid.test(session))
        throw new Refusal('invalid_session', 422);
      const state = req.method === 'GET' && url.pathname === '/v1/session';
      const claim =
        req.method === 'POST' && url.pathname === '/v1/session/claim';
      const channels = req.method === 'GET' && url.pathname === '/v1/channels';
      const message = req.method === 'POST' && url.pathname === '/v1/messages';
      const lookup =
        req.method === 'GET' &&
        url.pathname.match(/^\/v1\/messages\/([0-9a-f-]+)$/);
      if (
        !state &&
        !claim &&
        !channels &&
        !message &&
        !(lookup && uuid.test(lookup[1]))
      )
        throw new Refusal('not_found', 404);
      const input = message ? post(await jsonBody(req)) : null;
      const address = lookup
        ? target(
            url.searchParams.get('channel_id'),
            url.searchParams.get('channel_url'),
          )
        : null;
      const result = await locks.run(session, async () => {
        delivery.touch(session);
        clearTimeout(timers.get(session));
        try {
          if ((message || lookup) && !delivery.claimed(session))
            throw new Refusal('authentication');
          if (input || lookup) {
            const confirmed = delivery.confirmed(
              session,
              input?.address ?? address,
              input?.id ?? lookup[1],
              input?.digest,
            );
            if (confirmed) return confirmed;
          }
          const browser = await profiles.get(session);
          if (state) return await browser.state();
          if (claim) {
            await browser.connected();
            delivery.claim(session);
            return { status: 'claimed' };
          }
          if (channels)
            return {
              channels: await browser.channels(url.searchParams.get('url')),
            };
          if (input) return await delivery.publish(session, input, browser);
          return await delivery.lookup(session, address, lookup[1], browser);
        } finally {
          const timer = setTimeout(
            () =>
              locks
                .run(session, async () => {
                  if (timers.get(session) === timer) {
                    timers.delete(session);
                    await profiles.close(session);
                  }
                })
                .catch(() => {}),
            idleMs,
          );
          timers.set(session, timer.unref());
        }
      });
      response(result.status === 'unknown' && message ? 202 : 200, result);
    } catch (error) {
      if (error instanceof Refusal)
        response(error.status, { status: 'absent', reason: error.reason });
      else
        response(503, { status: 'unknown', reason: 'interface_unavailable' });
    }
  });
  http.requestTimeout = 30000;
  http.headersTimeout = 15000;
  const cleanup = async () => {
    const cutoff = Date.now() - pairingTtlMs;
    for (const id of delivery.expired(cutoff)) {
      if (!uuid.test(id)) continue;
      await locks.run(id, async () => {
        if (!delivery.unclaimedBefore(id, cutoff)) return;
        await profiles.discard(id);
        delivery.forget(id, cutoff);
      });
    }
  };
  const cleanupTimer = setInterval(
    () => cleanup().catch(() => {}),
    60000,
  ).unref();
  http.once('listening', () => cleanup().catch(() => {}));
  http.on('close', () => {
    clearInterval(cleanupTimer);
    for (const timer of timers.values()) clearTimeout(timer);
  });
  return http;
}

async function main() {
  process.umask(0o077);
  const root = process.env.AELEV_MEDIA_WHATSAPP_WEB_DATA_DIR || '/data';
  await mkdir(root, { recursive: true, mode: 0o700 });
  const profiles = new Profiles(join(root, 'profiles'));
  const delivery = new Delivery(join(root, 'receipts.sqlite'));
  const secret =
    process.env.AELEV_MEDIA_WHATSAPP_WEB_SECRET ||
    (process.env.AELEV_MEDIA_WHATSAPP_WEB_SECRET_FILE &&
      (
        await readFile(process.env.AELEV_MEDIA_WHATSAPP_WEB_SECRET_FILE, 'utf8')
      ).trim());
  const http = gateway({ secret, profiles, delivery });
  const port = Number(process.env.AELEV_MEDIA_WHATSAPP_WEB_PORT || 8080);
  http.listen(port, '0.0.0.0');
  const stop = () =>
    http.close(async () => {
      try {
        await Promise.all(
          [...profiles.sessions.keys()].map((id) => profiles.close(id)),
        );
      } finally {
        delivery.close();
      }
    });
  process.once('SIGTERM', stop);
  process.once('SIGINT', stop);
}
if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url)
  await main();
