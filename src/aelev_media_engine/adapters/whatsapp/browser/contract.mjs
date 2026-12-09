import { createHash } from 'node:crypto';

export const uuid =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const invite = /^\/channel\/([A-Za-z0-9]{24})\/?$/;
const maxImageBytes = 5 * 1024 * 1024;

export class Refusal extends Error {
  constructor(reason, status = 409) {
    super(reason);
    this.reason = reason;
    this.status = status;
  }
}

export class BeforeClick extends Refusal {}

export function channelAddress(input) {
  let url;
  try {
    url = new URL(input);
  } catch {
    throw new Refusal('invalid_channel', 422);
  }
  const match = invite.exec(url.pathname);
  if (
    !['whatsapp.com', 'www.whatsapp.com'].includes(url.hostname) ||
    url.protocol !== 'https:' ||
    url.port ||
    url.username ||
    url.password ||
    !match
  ) {
    throw new Refusal('invalid_channel', 422);
  }
  return { id: match[1], url: 'https://whatsapp.com/channel/' + match[1] };
}

export function target(id, url) {
  const address = channelAddress(url);
  if (address.id !== id) throw new Refusal('invalid_channel', 422);
  return address;
}

export function post(body) {
  if (
    !body ||
    typeof body.request_id !== 'string' ||
    !uuid.test(body.request_id) ||
    typeof body.text !== 'string' ||
    !body.text.trim() ||
    [...body.text].length > 100000
  )
    throw new Refusal('invalid_post', 422);
  const address = target(body.channel_id, body.channel_url);
  let image;
  if (body.image != null) {
    const { mime_type: mimeType, data } = body.image;
    if (
      !['image/jpeg', 'image/png'].includes(mimeType) ||
      typeof data !== 'string' ||
      !data.length ||
      data.length > 4 * Math.ceil(maxImageBytes / 3)
    ) {
      throw new Refusal('invalid_post', 422);
    }
    const buffer = Buffer.from(data, 'base64');
    if (buffer.length > maxImageBytes || buffer.toString('base64') !== data) {
      throw new Refusal('invalid_post', 422);
    }
    image = {
      mimeType,
      buffer,
      name: mimeType === 'image/png' ? 'photo.png' : 'photo.jpg',
    };
  }
  const hash = createHash('sha256').update(
    JSON.stringify([body.text, image?.mimeType ?? null]),
  );
  if (image) hash.update(image.buffer);
  return {
    address,
    id: body.request_id,
    text: body.text,
    image,
    digest: hash.digest('hex'),
  };
}

// Serialize browser actions on the same phone number, including crash recovery lookups.
export class SessionLocks {
  tails = new Map();
  async run(id, operation) {
    const previous = this.tails.get(id) ?? Promise.resolve();
    const next = previous.then(operation);
    const tail = next.catch(() => {});
    this.tails.set(id, tail);
    try {
      return await next;
    } finally {
      if (this.tails.get(id) === tail) this.tails.delete(id);
    }
  }
}
