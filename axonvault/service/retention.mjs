import { randomUUID } from 'node:crypto';
import { resolve } from 'node:path';

export const day = 86400000;

// The operator can shorten these development defaults. Deployments must choose
// and disclose policy based on the actual use and storage arrangements.
export function retentionPolicy(env = {}) {
  function days(name, fallback) {
    const value = String(env[name] ?? fallback);
    if (!/^[1-9]\d{0,2}$/.test(value) || Number(value) > 365) throw new Error('Invalid retention period: ' + name);
    return Number(value);
  }
  return { snapshotDays: days('AXON_SNAPSHOT_DAYS', 90), receiptDays: days('AXON_RECEIPT_DAYS', 30) };
}

/** The caller serializes every mutation with the same SQLite transaction as the protected data. */
export class Retention {
  constructor(db, file, options) {
    this.db = db;
    this.policy = options.policy ?? retentionPolicy();
    this.guard = options.guard;
    if (this.guard !== undefined && !this.guard) throw new Error('Empty erasure checkpoint path');
    if (this.guard) {
      if (file === ':memory:' || resolve(file) === resolve(this.guard)) throw new Error('Separate on-disk checkpoint required');
      // Crash atomicity across attached files relies on rollback journals and FULL sync.
      db.prepare('ATTACH DATABASE ? AS retention_guard').run(this.guard);
      for (const schema of ['main', 'retention_guard']) {
        const { journal_mode } = db.prepare('PRAGMA ' + schema + '.journal_mode=DELETE').get();
        if (journal_mode !== 'delete') throw new Error('Retention requires rollback journals');
        db.exec('PRAGMA ' + schema + '.synchronous=FULL');
      }
    }
    db.exec('BEGIN IMMEDIATE');
    try {
      const upgrading = db.prepare('PRAGMA main.user_version').get().user_version < 3;
      if (this.guard) {
        for (const schema of ['main', 'retention_guard']) {
          db.exec('CREATE TABLE IF NOT EXISTS ' + schema + '.erasure_checkpoint (id INTEGER PRIMARY KEY CHECK(id=1), token TEXT NOT NULL)');
        }
        const local = db.prepare('SELECT token FROM main.erasure_checkpoint WHERE id=1').get();
        const witness = db.prepare('SELECT token FROM retention_guard.erasure_checkpoint WHERE id=1').get();
        const initialized = db.prepare("SELECT 1 FROM main.sqlite_schema WHERE name='retention_terms'").get();
        if (!local && !witness && !initialized && upgrading) this.advance();
        else if (!local?.token || local.token !== witness?.token) throw new Error('Stale database or missing erasure checkpoint; restore refused');
      }
      db.exec('CREATE TABLE IF NOT EXISTS snapshot_age (account TEXT, category TEXT, written_at INTEGER NOT NULL, PRIMARY KEY(account,category))');
      db.exec('CREATE INDEX IF NOT EXISTS snapshot_written_at ON snapshot_age(written_at); CREATE INDEX IF NOT EXISTS receipt_issued_at ON receipts(issued_at)');
      // Existing objects have no recorded upload time. Start their bounded grace period once.
      db.prepare('INSERT OR IGNORE INTO snapshot_age SELECT account,category,? FROM snapshots WHERE snapshot IS NOT NULL').run(Date.now());
      db.exec('CREATE TABLE IF NOT EXISTS retention_terms (version INTEGER PRIMARY KEY, snapshot_days INTEGER NOT NULL, receipt_days INTEGER NOT NULL)');
      const previous = db.prepare('SELECT * FROM retention_terms ORDER BY version DESC LIMIT 1').get();
      if (!upgrading && !previous) throw new Error('Missing retention terms; restore refused');
      const changed = previous && (previous.snapshot_days !== this.policy.snapshotDays || previous.receipt_days !== this.policy.receiptDays);
      const legacyGrants = upgrading && db.prepare("SELECT 1 FROM grants WHERE account LIKE 'health:%' AND scopes<>'[]' LIMIT 1").get();
      const reset = changed || legacyGrants;
      if (reset && !options.confirmReset) throw new Error('Current retention terms require an explicit health consent reset');
      this.version = previous?.version ?? 1;
      // A new terms revision fences already-running v2 writers even for a quiet realm.
      if (!previous || reset || upgrading) {
        if (previous || legacyGrants) this.version++;
        db.prepare('INSERT INTO retention_terms VALUES (?,?,?)').run(this.version,this.policy.snapshotDays,this.policy.receiptDays);
      }
      if (reset) {
        // An operator must explicitly retire the previous agreement before the new one takes effect.
        db.prepare("DELETE FROM snapshot_age WHERE account LIKE 'health:%'").run();
        db.prepare("UPDATE snapshots SET snapshot=NULL,revision=revision+1 WHERE account LIKE 'health:%' AND snapshot IS NOT NULL").run();
        db.prepare(`INSERT INTO receipts SELECT account,revision+1,?,?,'[]',? FROM grants
          WHERE account LIKE 'health:%' AND scopes<>'[]'`).run(this.version, options.recipient, Date.now());
        db.prepare("UPDATE grants SET scopes='[]',revision=revision+1 WHERE account LIKE 'health:%' AND scopes<>'[]'").run();
        this.advance();
      }
      if (upgrading) db.exec('PRAGMA main.user_version=3');
      db.exec('COMMIT');
    } catch (error) {
      db.exec('ROLLBACK');
      throw error;
    }
  }

  check() {
    if (this.db.prepare('SELECT max(version) AS v FROM retention_terms').get().v !== this.version) {
      throw new Error('Retention configuration changed; restart with the current policy');
    }
    if (!this.guard) return;
    const valid = this.db.prepare(`SELECT 1 FROM main.erasure_checkpoint local
      JOIN retention_guard.erasure_checkpoint witness USING (id,token) WHERE local.id=1`).get();
    if (!valid) throw new Error('Stale database or missing erasure checkpoint; access refused');
  }

  advance() {
    if (!this.guard) return;
    const token = randomUUID();
    for (const schema of ['main', 'retention_guard']) {
      this.db.prepare('INSERT OR REPLACE INTO ' + schema + '.erasure_checkpoint VALUES (1,?)').run(token);
    }
  }

  forget(account, category) {
    if (category === undefined) this.db.prepare('DELETE FROM snapshot_age WHERE account=?').run(account);
    else this.db.prepare('DELETE FROM snapshot_age WHERE account=? AND category=?').run(account, category);
  }

  wrote(account, category, now) {
    this.db.prepare('INSERT OR REPLACE INTO snapshot_age VALUES (?,?,?)').run(account, category, now);
  }

  sweep(now) {
    this.check();
    const cutoff = now - this.policy.snapshotDays * day;
    const expired = this.db.prepare(`UPDATE snapshots SET snapshot=NULL, revision=revision+1
      WHERE snapshot IS NOT NULL AND (account,category) IN
        (SELECT account,category FROM snapshot_age WHERE written_at<=?)`).run(cutoff).changes;
    this.db.prepare('DELETE FROM snapshot_age WHERE written_at<=?').run(cutoff);
    const receipts = this.db.prepare('DELETE FROM receipts WHERE issued_at<=?').run(now - this.policy.receiptDays * day).changes;
    this.db.prepare('DELETE FROM proof_challenges WHERE expires<=?').run(now);
    if (expired || receipts) this.advance();
    return { expiredSnapshots: expired, expiredReceipts: receipts };
  }
}
