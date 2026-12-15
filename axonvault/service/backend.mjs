import { randomBytes } from 'node:crypto';
import { DatabaseSync } from 'node:sqlite';
import { Retention } from './retention.mjs';
import { IdentityService } from './identity.mjs';
import { SYNTHETIC_CAMPAIGN, SYNTHETIC_PERIOD, verifySyntheticProof } from '../zk/synthetic.mjs';

const recipient = 'axonlife-dev';
const scopes = ['sync:activity', 'sync:sleep'];

function reject(status, message) {
  throw Object.assign(new Error(message), { status });
}

function exact(body, fields) {
  if (!body || Array.isArray(body) || typeof body !== 'object' ||
      Object.keys(body).length !== fields.length || fields.some(k => !Object.hasOwn(body, k))) {
    reject(400, 'Invalid request fields');
  }
}

// Version zero stored external wallet addresses on accounts. The embedded AXGT
// wallet has its own device storage and exposes no signer or address to this service.
function migrate(db, realm) {
  db.exec('BEGIN IMMEDIATE');
  try {
    const hadSchema = Boolean(db.prepare("SELECT 1 FROM sqlite_schema LIMIT 1").get());
    const { user_version: version } = db.prepare('PRAGMA user_version').get();
    if (version < 0 || version > 3) throw new Error('Unsupported service database version');
    db.exec('CREATE TABLE IF NOT EXISTS service_realm (id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL)');
    const recorded = db.prepare('SELECT value FROM service_realm WHERE id=1').get()?.value;
    if (recorded !== undefined && recorded !== realm) throw new Error('Database belongs to another authentication realm');
    if (recorded === undefined) {
      if (hadSchema) {
        if (realm !== 'development') throw new Error('Existing development database cannot become an authenticated realm');
        const legacy = db.prepare(`SELECT count(*) AS tables FROM sqlite_schema WHERE type='table'
          AND name IN ('identity','grants','receipts','snapshots','proof_challenges','claims')`).get();
        if (version > 1 || legacy.tables !== 6) throw new Error('Unrecognized database without a service realm');
      }
      db.prepare('INSERT INTO service_realm VALUES (1,?)').run(realm);
    }
    db.exec(`
      CREATE TABLE IF NOT EXISTS identity (id INTEGER PRIMARY KEY CHECK(id=1), state TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS grants (account TEXT PRIMARY KEY, revision INTEGER, scopes TEXT);
      CREATE TABLE IF NOT EXISTS receipts (account TEXT, revision INTEGER, policy INTEGER, recipient TEXT,
        scopes TEXT, issued_at INTEGER, PRIMARY KEY(account,revision));
      CREATE TABLE IF NOT EXISTS snapshots (account TEXT, category TEXT, revision INTEGER, snapshot TEXT,
        PRIMARY KEY(account,category));
      CREATE TABLE IF NOT EXISTS proof_challenges (nonce TEXT PRIMARY KEY, expires INTEGER);
      CREATE TABLE IF NOT EXISTS claims (campaign TEXT, period TEXT, nullifier TEXT,
        PRIMARY KEY(campaign,period,nullifier));
    `);
    if (version === 0) {
      const row = db.prepare('SELECT state FROM identity WHERE id=1').get();
      if (row) {
        const state = JSON.parse(row.state);
        for (const account of state.accounts) {
          delete account.address;
          delete account.walletRevision;
        }
        state.challenges = state.challenges.filter(challenge => challenge.kind !== 'wallet');
        db.prepare('UPDATE identity SET state=? WHERE id=1').run(JSON.stringify(state));
      }
      // Retain historical health consent and withdrawals, including empty scope
      // sets, without retaining a record of wallet participation.
      db.exec(`
        UPDATE receipts SET scopes = (
          SELECT json_group_array(value ORDER BY key) FROM json_each(receipts.scopes)
          WHERE value <> 'wallet:link'
        ) WHERE EXISTS (SELECT 1 FROM json_each(receipts.scopes) WHERE value = 'wallet:link')
      `);
      const affected = db.prepare(`SELECT account,revision,scopes FROM grants
        WHERE EXISTS (SELECT 1 FROM json_each(grants.scopes) WHERE value = 'wallet:link')`).all();
      for (const grant of affected) {
        const nextScopes = JSON.stringify(JSON.parse(grant.scopes).filter(scope => scope !== 'wallet:link'));
        const revision = grant.revision + 1;
        db.prepare('UPDATE grants SET revision=?,scopes=? WHERE account=?').run(revision, nextScopes, grant.account);
        db.prepare('INSERT INTO receipts VALUES (?,?,?,?,?,?)')
          .run(grant.account, revision, 1, recipient, nextScopes, Date.now());
      }
    }
    if (version < 2) db.exec('PRAGMA user_version = 2');
    db.exec('COMMIT');
  } catch (error) {
    db.exec('ROLLBACK');
    throw error;
  }
}

export class Backend {
  constructor(file, { domain = 'axonlife.test', realm = 'development', consentRecipient = recipient, retention, checkpoint, confirmRetentionReset, requireAccess } = {}) {
    this.domain = domain;
    this.requireAccess = requireAccess;
    this.requirePrincipal = realm !== 'development';
    this.recipient = consentRecipient;
    this.db = new DatabaseSync(file);
    try {
      this.db.exec('PRAGMA busy_timeout=5000; PRAGMA secure_delete=ON; PRAGMA synchronous=FULL');
      migrate(this.db, realm);
      if (this.requirePrincipal) {
        this.retention = new Retention(this.db, file, { policy: retention, recipient: this.recipient, confirmReset: confirmRetentionReset,
          guard: file === ':memory:' ? undefined : checkpoint ?? (file + '.erasure') });
      }
    } catch (error) {
      this.db.close();
      throw error;
    }
  }

  maintain(now = Date.now()) {
    this.db.exec('BEGIN IMMEDIATE');
    try {
      const counts = this.retention?.sweep(now);
      const saved = this.db.prepare('SELECT state FROM identity WHERE id=1').get();
      if (saved) {
        const state = JSON.parse(saved.state);
        new IdentityService(state, { domain: this.domain, now: () => now }).prune();
        this.db.prepare('UPDATE identity SET state=? WHERE id=1').run(JSON.stringify(state));
      }
      this.db.exec('COMMIT');
      return counts;
    } catch (error) {
      this.db.exec('ROLLBACK');
      throw error;
    }
  }

  // Each request observes one committed state. Even a rejected signature consumes
  // its one-use challenge. An unexpected error rolls the entire request back.
  request(method, path, token, body = {}, identity) {
    this.db.exec('BEGIN IMMEDIATE');
    try {
      this.retention?.sweep(Date.now());
      if (path.startsWith('/v1/proofs/')) {
        const result = this.proof(method, path, token, body);
        this.db.exec('COMMIT');
        return result;
      }
      const saved = this.db.prepare('SELECT state FROM identity WHERE id=1').get();
      const state = saved ? JSON.parse(saved.state) : {};
      const auth = new IdentityService(state, { domain: this.domain, requireAccess: this.requireAccess });
      let result;
      let failure;
      try {
        result = this.accountRequest(auth, method, path, token, body, identity);
      } catch (error) {
        if (!error.status) throw error;
        failure = error;
      }
      this.db.prepare('INSERT OR REPLACE INTO identity VALUES (1,?)').run(JSON.stringify(state));
      this.db.exec('COMMIT');
      if (failure) throw failure;
      return result;
    } catch (error) {
      if (this.db.isTransaction) this.db.exec('ROLLBACK');
      throw error;
    }
  }

  receipt(account) {
    const row = this.db.prepare('SELECT revision,scopes FROM grants WHERE account=?').get(account);
    return { version: 1, revision: row?.revision ?? 0, scopes: row ? JSON.parse(row.scopes) : [], recipient: this.recipient };
  }

  resetHealth(account) {
    const epoch = (account.healthEpoch ?? 0) + 1;
    if (!Number.isSafeInteger(epoch) || epoch > 2147483647) throw new Error('Health epoch exhausted');
    account.healthEpoch = epoch;
    const owner = 'health:' + account.id;
    this.retention?.forget(owner);
    this.retention?.advance();
    this.db.prepare('DELETE FROM snapshots WHERE account=?').run(owner);
    const revision = this.receipt(owner).revision + 1;
    this.db.prepare('INSERT OR REPLACE INTO grants VALUES (?,?,?)').run(owner, revision, '[]');
    this.db.prepare('INSERT INTO receipts VALUES (?,?,?,?,?,?)').run(owner, revision, this.retention.version, this.recipient, '[]', Date.now());
  }

  accountRequest(auth, method, path, token, body, identity) {
    const route = method + ' ' + path;
    if (route === 'POST /v1/account/challenge') {
      exact(body, body && Object.hasOwn(body, 'existingAccountId') ? ['publicKey', 'existingAccountId'] : ['publicKey']);
      if (this.requirePrincipal && !identity?.principal) reject(401, 'Issuer authentication required');
      return auth.accountChallenge(body, identity);
    }
    if (route === 'POST /v1/account/verify') {
      exact(body, ['id', 'signature']);
      const result = auth.accountVerify(body);
      return { ...result, sessionId: auth.session(result.token).id };
    }
    if (path.startsWith('/v1/recovery/') && !this.requirePrincipal) reject(403, 'Secure recovery service required');
    if (route === 'POST /v1/recovery/replace/challenge') {
      exact(body, ['accountId','recoveryKey','targetKey']);
      return auth.recoveryReplaceChallenge(identity, body);
    }
    if (route === 'POST /v1/recovery/replace/verify') {
      exact(body, ['id','recoverySignature','targetSignature']);
      const result = auth.recoveryReplaceVerify(identity, body);
      this.resetHealth(auth.state.accounts.find(row => row.id === result.accountId));
      this.retention?.forget(result.accountId);
      for (const table of ['snapshots','grants','receipts']) {
        this.db.prepare('DELETE FROM ' + table + ' WHERE account=?').run(result.accountId);
      }
      return result;
    }
    const account = auth.authenticate(token);
    if (route === 'GET /v1/recovery/status') return auth.recoveryStatus(token);
    if (route === 'POST /v1/recovery/enroll/challenge') {
      exact(body, ['publicKey']);
      return auth.recoveryEnrollChallenge(token, body);
    }
    if (route === 'POST /v1/recovery/enroll/verify') {
      exact(body, ['id','primarySignature','recoverySignature']);
      const enrolled = auth.recoveryEnrollVerify(token, body);
      this.retention?.advance();
      return enrolled;
    }
    if (route === 'GET /v1/account/primary') return auth.primaryKey(token);
    if (route === 'GET /v1/devices') return auth.listDevices(token);
    if (route === 'POST /v1/devices/challenge') {
      exact(body, ['publicKey', 'action']);
      if ((this.requirePrincipal && body.action === 'revoke') || (!this.requirePrincipal && body.action === 'revoke-and-rotate')) {
        reject(409, 'Use the revocation operation for this service realm');
      }
      return auth.deviceChallenge(token, body);
    }
    if (route === 'POST /v1/devices/verify') {
      exact(body, ['id', 'signature']);
      const result = auth.deviceVerify(token, body, this.requirePrincipal);
      if (result.action === 'revoke-and-rotate') this.resetHealth(auth.state.accounts.find(row => row.id === account));
      return result;
    }
    if (route === 'POST /v1/account/delete/challenge') {
      exact(body, ['confirm']);
      if (body.confirm !== true) reject(400, 'Deletion requires explicit confirmation');
      return auth.deletionChallenge(token);
    }
    if (route === 'POST /v1/account/delete/verify') {
      exact(body, ['id', 'signature']);
      const result = auth.deletionVerify(token, body);
      this.retention?.advance();
      for (const owner of [account, 'health:' + account]) {
        this.retention?.forget(owner);
        this.db.prepare('DELETE FROM snapshots WHERE account=?').run(owner);
        this.db.prepare('DELETE FROM grants WHERE account=?').run(owner);
        this.db.prepare('DELETE FROM receipts WHERE account=?').run(owner);
      }
      return result;
    }
    if (route === 'POST /v1/logout') {
      const result = auth.logout(token);
      this.retention?.advance();
      return result;
    }
    const health = path.startsWith('/v1/health/');
    if (health && !this.requirePrincipal) reject(403, 'Health data requires an authenticated TLS service');
    const owner = health ? 'health:' + account : account;
    let resource = path;
    if (health) {
      const epoch = auth.state.accounts.find(row => row.id === account).healthEpoch ?? 0;
      if (route === 'GET /v1/health/epoch') return { epoch, retention: this.retention.policy };
      const scoped = /^\/v1\/health\/epochs\/(0|[1-9]\d{0,9})\/(consent|sync\/(?:sleep|activity))$/.exec(path);
      if (scoped) {
        if (Number(scoped[1]) !== epoch) reject(409, 'Health key epoch changed');
        resource = '/v1/' + scoped[2];
      } else {
        if (!/^\/v1\/health\/(consent|sync\/(?:sleep|activity))$/.test(path)) reject(404, 'Unknown health operation');
        if (epoch !== 0 || this.retention.version > 1) reject(409, 'This account requires a current health client');
        resource = path.replace('/v1/health/', '/v1/');
      }
    }
    const prefix = health ? 'health:' : 'sync:';
    const permits = health ? ['health:activity', 'health:sleep'] : scopes;
    const grant = this.receipt(owner);
    if (method === 'GET' && resource === '/v1/consent') return grant;
    if (method === 'PUT' && resource === '/v1/consent') {
      const disclosed = health && body && Object.hasOwn(body, 'retention');
      exact(body, disclosed ? ['version', 'expectedRevision', 'scopes', 'retention'] : ['version', 'expectedRevision', 'scopes']);
      if (disclosed) {
        exact(body.retention, ['snapshotDays','receiptDays']);
        if (body.retention.snapshotDays !== this.retention.policy.snapshotDays || body.retention.receiptDays !== this.retention.policy.receiptDays) {
          reject(409, 'Review current retention terms');
        }
      }
      if (body.version !== 1 || !Array.isArray(body.scopes) || body.scopes.length > permits.length ||
          new Set(body.scopes).size !== body.scopes.length || body.scopes.some(s => !permits.includes(s))) {
        reject(400, 'Unknown policy or scope');
      }
      if (body.expectedRevision !== grant.revision) reject(409, 'Consent changed; review current settings');
      const next = [...body.scopes].sort();
      if (health && !disclosed && next.some(scope => !grant.scopes.includes(scope))) {
        reject(409, 'Review current retention terms');
      }
      if (next.join() === grant.scopes.join()) return grant;
      if (next.some(scope => !grant.scopes.includes(scope))) auth.primary(token, false);
      const withdrawals = grant.scopes.filter(s => !next.includes(s));
      if (withdrawals.length) this.retention?.advance();
      for (const withdrawn of withdrawals) {
        this.retention?.forget(owner, withdrawn.slice(prefix.length));
        this.db.prepare('UPDATE snapshots SET snapshot=NULL, revision=revision+1 WHERE account=? AND category=?')
          .run(owner, withdrawn.slice(prefix.length));
      }
      const revision = grant.revision + 1;
      const encoded = JSON.stringify(next);
      this.db.prepare('INSERT OR REPLACE INTO grants VALUES (?,?,?)').run(owner, revision, encoded);
      this.db.prepare('INSERT INTO receipts VALUES (?,?,?,?,?,?)').run(owner, revision, health ? this.retention.version : 1, this.recipient, encoded, Date.now());
      return this.receipt(owner);
    }
    const category = /^\/v1\/sync\/(sleep|activity)$/.exec(resource)?.[1];
    if (!category || !['GET', 'PUT'].includes(method)) reject(404, 'Unknown operation');
    if (!grant.scopes.includes(prefix + category)) reject(403, 'Category consent required');
    const row = this.db.prepare('SELECT revision,snapshot FROM snapshots WHERE account=? AND category=?')
      .get(owner, category) ?? { revision: 0, snapshot: null };
    if (method === 'GET') return row;
    exact(body, ['expectedRevision', 'consentRevision', 'snapshot']);
    if (body.consentRevision !== grant.revision) reject(409, 'Consent changed');
    if (body.expectedRevision !== row.revision) reject(409, 'Snapshot changed; download before retrying');
    // Only the client can authenticate and inspect an end-to-end encrypted envelope.
    const value = body.snapshot;
    if (typeof value !== 'string' || value.length < 40 || value.length > 512 * 1024 ||
        !/^[A-Za-z0-9_-]+$/.test(value) || Buffer.from(value, 'base64url').toString('base64url') !== value) {
      reject(400, 'Invalid snapshot envelope');
    }
    this.db.prepare('INSERT OR REPLACE INTO snapshots VALUES (?,?,?,?)')
      .run(owner, category, row.revision + 1, value);
    this.retention?.wrote(owner, category, Date.now());
    return { revision: row.revision + 1 };
  }

  proof(method, path, token, body) {
    if (method !== 'POST' || !['/v1/proofs/challenge', '/v1/proofs/verify'].includes(path)) {
      reject(404, 'Unknown proof operation');
    }
    if (token) reject(400, 'Use the unauthenticated synthetic verifier');
    const issue = path.endsWith('/challenge');
    exact(body, issue ? ['policy', 'accept'] : ['policy', 'accept', 'challenge', 'proof']);
    if (body.policy !== 1 || body.accept !== true) reject(403, 'Explicit synthetic proof consent required');
    const campaign = SYNTHETIC_CAMPAIGN;
    const period = SYNTHETIC_PERIOD;
    this.db.prepare('DELETE FROM proof_challenges WHERE expires<=?').run(Date.now());
    if (issue) {
      const count = this.db.prepare('SELECT count(*) AS n FROM proof_challenges').get().n;
      if (count >= 64) reject(429, 'Challenge capacity reached');
      const challenge = randomBytes(24).toString('base64url');
      this.db.prepare('INSERT INTO proof_challenges VALUES (?,?)').run(challenge, Date.now() + 120000);
      return { campaign, period, challenge };
    }
    if (typeof body.challenge !== 'string' || !/^[A-Za-z0-9_-]{32}$/.test(body.challenge) ||
        !this.db.prepare('SELECT 1 FROM proof_challenges WHERE nonce=?').get(body.challenge)) {
      reject(409, 'Challenge expired or consumed');
    }
    if (!verifySyntheticProof(body.proof, { campaign, period, challenge: body.challenge })) {
      reject(422, 'Invalid synthetic proof');
    }
    const claimed = this.db.prepare('INSERT OR IGNORE INTO claims VALUES (?,?,?)')
      .run(campaign, period, body.proof.nullifier);
    if (!claimed.changes) reject(409, 'Synthetic claim already accepted');
    this.db.prepare('DELETE FROM proof_challenges WHERE nonce=?').run(body.challenge);
    return { eligible: true };
  }
}
