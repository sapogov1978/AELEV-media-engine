import { DatabaseSync } from 'node:sqlite';
import { BeforeClick, Refusal } from './contract.mjs';

export class Delivery {
  constructor(filename) {
    this.db = new DatabaseSync(filename);
    this.db.exec(`
      PRAGMA journal_mode = WAL;
      PRAGMA synchronous = FULL;
      PRAGMA busy_timeout = 3000;
      CREATE TABLE IF NOT EXISTS receipt (
        session TEXT NOT NULL, request_id TEXT NOT NULL, channel TEXT NOT NULL,
        digest TEXT NOT NULL, message_id TEXT, PRIMARY KEY(session, request_id)
      ) STRICT;
      CREATE TABLE IF NOT EXISTS confirmation (
        session TEXT NOT NULL, request_id TEXT NOT NULL, PRIMARY KEY(session, request_id)
      ) STRICT;
      CREATE TABLE IF NOT EXISTS profile (
        session TEXT PRIMARY KEY, seen INTEGER NOT NULL, claimed INTEGER NOT NULL DEFAULT 0
      ) STRICT;
    `);
  }

  touch(session, now = Date.now()) {
    this.db
      .prepare(
        'INSERT INTO profile(session,seen) VALUES (?,?) ON CONFLICT(session) DO UPDATE SET seen=excluded.seen',
      )
      .run(session, now);
  }

  claim(session) {
    this.db
      .prepare('UPDATE profile SET claimed=1 WHERE session=?')
      .run(session);
  }

  claimed(session) {
    return !!this.db
      .prepare('SELECT 1 FROM profile WHERE session=? AND claimed=1')
      .get(session);
  }

  expired(cutoff) {
    return this.db
      .prepare('SELECT session FROM profile WHERE claimed=0 AND seen<?')
      .all(cutoff)
      .map((row) => row.session);
  }

  unclaimedBefore(session, cutoff) {
    return !!this.db
      .prepare('SELECT 1 FROM profile WHERE session=? AND claimed=0 AND seen<?')
      .get(session, cutoff);
  }

  forget(session, cutoff) {
    this.db
      .prepare('DELETE FROM profile WHERE session=? AND claimed=0 AND seen<?')
      .run(session, cutoff);
  }

  record(session, id) {
    return this.db
      .prepare('SELECT * FROM receipt WHERE session=? AND request_id=?')
      .get(session, id);
  }

  confirmed(session, address, id, digest) {
    const row = this.db
      .prepare(
        `SELECT r.* FROM receipt r JOIN confirmation c
      USING (session, request_id) WHERE r.session=? AND r.request_id=? AND r.channel=?`,
      )
      .get(session, id, address.id);
    if (!row) return null;
    if (digest && row.digest !== digest) throw new Refusal('request_conflict');
    return {
      id,
      channel_id: address.id,
      status: 'published',
      message_id: row.message_id,
    };
  }

  async publish(session, input, browser) {
    const { address, id, digest } = input;
    const existing = this.record(session, id);
    if (existing) {
      if (existing.channel !== address.id || existing.digest !== digest)
        throw new Refusal('request_conflict');
      return this.lookup(session, address, id, browser);
    }
    // Opening the editor and filling the form cannot send a post. Reserve the attempt on disk
    // immediately before the only send click. Every subsequent failure has unknown outcome.
    let prepared;
    try {
      prepared = await browser.prepare(input);
    } catch (error) {
      if (error instanceof Refusal) throw error;
      throw new Refusal('temporary_failure', 503);
    }
    const inserted = this.db
      .prepare(
        'INSERT OR IGNORE INTO receipt (session, request_id, channel, digest) VALUES (?,?,?,?)',
      )
      .run(session, id, address.id, digest);
    if (!inserted.changes) return this.publish(session, input, browser);
    try {
      const messageId = await prepared.send();
      if (messageId) {
        this.db
          .prepare(
            'UPDATE receipt SET message_id=? WHERE session=? AND request_id=?',
          )
          .run(messageId, session, id);
      }
    } catch (error) {
      if (error instanceof BeforeClick) {
        this.db
          .prepare(
            'DELETE FROM receipt WHERE session=? AND request_id=? AND message_id IS NULL',
          )
          .run(session, id);
        throw error;
      }
      // The browser can disconnect after WhatsApp has already accepted the click.
    }
    return this.lookup(session, address, id, browser);
  }

  async lookup(session, address, id, browser) {
    const result = { id, channel_id: address.id, status: 'unknown' };
    const completed = this.confirmed(session, address, id);
    if (completed) return completed;
    const row = this.record(session, id);
    if (!row || row.channel !== address.id || !row.message_id) return result;
    try {
      if (await browser.published(address, row.message_id)) {
        this.db
          .prepare(
            'INSERT OR IGNORE INTO confirmation (session,request_id) VALUES (?,?)',
          )
          .run(session, id);
        return { ...result, status: 'published', message_id: row.message_id };
      }
    } catch {
      // Missing UI evidence never proves that the post is absent.
    }
    return result;
  }

  close() {
    this.db.close();
  }
}
