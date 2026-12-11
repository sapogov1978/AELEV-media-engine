import { createHash } from 'node:crypto';

export const PREFIX = '/external/media-engine/v1';
export const COMMUNITY = /^[a-z0-9_]{2,21}$/;
export const COMMUNITY_ID = /^t5_[a-z0-9]{1,20}$/;
const ACCOUNT_ID = /^t2_[a-z0-9]{1,20}$/;
const POST_ID = /^t3_[a-z0-9]{1,20}$/;
const ATTEMPT_ID = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;

export type Operation = 'ready' | 'publish' | 'lookup';
type Reason = 'invalid_post' | 'permission' | 'temporary_failure' | 'rate_limited';
type State = 'ready' | 'accepted' | 'published' | 'unknown' | 'refused';
type CommunityId = `t5_${string}`;
type PostId = `t3_${string}`;

export interface Installation {
  id: CommunityId;
  community: string;
  canPublish: boolean;
  subscribers?: number;
}

interface Attempt {
  community: string;
  community_id: CommunityId;
  attempt_id: string;
  title: string;
  body: string;
  flair?: string;
  post_id?: PostId;
}

export interface Claim {
  fingerprint: string;
  authorId: string;
  flairId?: string;
  postId?: PostId;
}

export interface Post {
  id: PostId;
  communityId: CommunityId;
  community: string;
  authorId?: string;
  title: string;
  body?: string;
  createdAt: Date;
  visible: boolean;
  flairId?: string;
  comments: number;
}

export interface Dependencies {
  installation(): Promise<Installation | undefined>;
  appAuthor(): Promise<string | undefined>;
  flairs(community: string): Promise<readonly { id: string; text: string; modOnly: boolean }[]>;
  claim(attempt: string): Promise<Claim | undefined>;
  reserve(attempt: string, claim: Claim): Promise<boolean>;
  record(attempt: string, claim: Claim): Promise<void>;
  publish(community: string, title: string, body: string, flairId?: string): Promise<Post>;
  post(postId: PostId): Promise<Post>;
}

interface Result {
  state: State;
  community?: string;
  community_id?: CommunityId;
  reason?: Reason;
  subscribers?: number;
  post_id?: PostId;
  published_at?: string;
  comments?: number;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function validText(value: unknown, max: number, multiline = false): value is string {
  if (typeof value !== 'string' || !value.trim() || Array.from(value).length > max) return false;
  const forbidden = multiline
    ? /[\u0000-\u0008\u000b-\u001f\u007f]|[\ud800-\udfff]/u
    : /[\u0000-\u001f\u007f]|[\ud800-\udfff]/u;
  return !forbidden.test(value);
}

function communityId(value: unknown): value is CommunityId {
  return typeof value === 'string' && COMMUNITY_ID.test(value);
}

function postId(value: unknown): value is PostId {
  return typeof value === 'string' && POST_ID.test(value);
}

function parseAttempt(data: Record<string, unknown>, operation: Operation): Attempt | undefined {
  const { community, community_id, attempt_id, title, body, flair, post_id, reserved_at } = data;
  if (
    typeof community !== 'string' || !communityId(community_id) ||
    typeof attempt_id !== 'string' || !ATTEMPT_ID.test(attempt_id) ||
    !validText(title, 300) || !validText(body, 40_000, true) ||
    (flair !== undefined && !validText(flair, 64)) ||
    (post_id !== undefined && (operation !== 'lookup' || !postId(post_id))) ||
    (reserved_at !== undefined && (
      operation !== 'lookup' || typeof reserved_at !== 'string' ||
      !Number.isFinite(Date.parse(reserved_at))
    ))
  ) return undefined;
  return { community, community_id, attempt_id, title, body, flair, post_id };
}

function fingerprint(attempt: Attempt): string {
  const { community, community_id, title, body, flair } = attempt;
  return createHash('sha256')
    .update(JSON.stringify([community, community_id, title, body, flair ?? null]))
    .digest('hex');
}

export function decodeClaim(raw: string): Claim {
  const data: unknown = JSON.parse(raw);
  if (
    !isRecord(data) ||
    typeof data.fingerprint !== 'string' || !/^[a-f0-9]{64}$/.test(data.fingerprint) ||
    typeof data.authorId !== 'string' || !ACCOUNT_ID.test(data.authorId) ||
    (data.flairId !== undefined && typeof data.flairId !== 'string') ||
    (data.postId !== undefined && !postId(data.postId))
  ) throw new Error('invalid_claim');
  return {
    fingerprint: data.fingerprint,
    authorId: data.authorId,
    flairId: data.flairId,
    postId: data.postId,
  };
}

function postMatches(post: Post, attempt: Attempt, claim: Claim): boolean {
  return post.community.toLowerCase() === attempt.community &&
    post.communityId === attempt.community_id &&
    post.authorId === claim.authorId &&
    post.title === attempt.title && post.body === attempt.body &&
    (!claim.flairId || post.flairId === claim.flairId);
}

async function flairId(
  deps: Dependencies, community: string, flair: string | undefined,
): Promise<string | undefined> {
  if (flair === undefined) return undefined;
  const label = flair.normalize('NFC');
  const allowed = (await deps.flairs(community))
    .filter((item) => !item.modOnly && item.text.normalize('NFC') === label);
  return allowed.length === 1 && allowed[0].id ? allowed[0].id : undefined;
}

function refused(result: Result, reason: Reason): Result {
  return { ...result, state: 'refused', reason };
}

function existing(result: Result, attempt: Attempt, claim: Claim | undefined): Result {
  if (!claim || claim.fingerprint !== fingerprint(attempt)) return result;
  return claim.postId ? { ...result, state: 'accepted', post_id: claim.postId } : result;
}

async function publish(
  deps: Dependencies, result: Result, attempt: Attempt, canPublish: boolean, before: Claim | undefined,
): Promise<Result> {
  if (before) return existing(result, attempt, before);
  if (!canPublish) return refused(result, 'permission');

  const flair = await flairId(deps, attempt.community, attempt.flair);
  if (attempt.flair !== undefined && !flair) return refused(result, 'invalid_post');
  const authorId = await deps.appAuthor();
  if (!authorId || !ACCOUNT_ID.test(authorId)) return refused(result, 'permission');
  const claim = { fingerprint: fingerprint(attempt), authorId, flairId: flair };
  if (!(await deps.reserve(attempt.attempt_id, claim))) {
    return existing(result, attempt, await deps.claim(attempt.attempt_id));
  }

  const post = await deps.publish(attempt.community, attempt.title, attempt.body, flair);
  if (
    !postId(post.id) || post.communityId !== attempt.community_id ||
    post.community.toLowerCase() !== attempt.community
  ) return result;
  await deps.record(attempt.attempt_id, { ...claim, postId: post.id });
  return { ...result, state: 'accepted', post_id: post.id };
}

async function lookup(deps: Dependencies, result: Result, attempt: Attempt): Promise<Result> {
  const claim = await deps.claim(attempt.attempt_id);
  if (
    !claim?.postId || claim.fingerprint !== fingerprint(attempt) ||
    (attempt.post_id !== undefined && claim.postId !== attempt.post_id)
  ) return result;
  const post = await deps.post(claim.postId);
  if (
    post.id !== claim.postId || !post.visible ||
    !postMatches(post, attempt, claim) || !Number.isFinite(post.createdAt.getTime())
  ) return result;
  return {
    ...result,
    state: 'published',
    post_id: post.id,
    published_at: post.createdAt.toISOString(),
    comments: Number.isSafeInteger(post.comments) && post.comments >= 0 ? post.comments : undefined,
  };
}

export async function handle(deps: Dependencies, operation: Operation, input: unknown): Promise<Result> {
  if (!isRecord(input) || typeof input.community !== 'string' || !COMMUNITY.test(input.community)) {
    return { state: 'refused', reason: 'invalid_post' };
  }
  let result: Result = { community: input.community, state: 'unknown' };
  try {
    const installation = await deps.installation();
    if (!installation || installation.community !== input.community) {
      return refused(result, 'permission');
    }
    result = { ...result, community_id: installation.id };
    if (operation === 'ready') {
      if (!installation.canPublish) return refused(result, 'permission');
      if (input.flair !== undefined && (
        !validText(input.flair, 64) || !(await flairId(deps, input.community, input.flair))
      )) return refused(result, 'invalid_post');
      const authorId = await deps.appAuthor();
      if (!authorId || !ACCOUNT_ID.test(authorId)) return refused(result, 'permission');
      return { ...result, state: 'ready', subscribers: installation.subscribers };
    }
    const before = operation === 'publish' && typeof input.attempt_id === 'string' &&
      ATTEMPT_ID.test(input.attempt_id) ? await deps.claim(input.attempt_id) : undefined;
    const attempt = parseAttempt(input, operation);
    if (!attempt) return before ? result : refused(result, 'invalid_post');
    if (attempt.community_id !== installation.id) return before ? result : refused(result, 'permission');
    if (operation === 'publish') {
      return await publish(deps, result, attempt, installation.canPublish, before);
    }
    return await lookup(deps, result, attempt);
  } catch {
    return operation === 'ready' ? refused(result, 'temporary_failure') : result;
  }
}
