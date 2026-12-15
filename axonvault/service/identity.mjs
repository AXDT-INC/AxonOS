import { createHash, createPublicKey, randomBytes, randomUUID, verify } from 'node:crypto';

const challengeLifetime = 3 * 60_000;
const recentLoginWindow = 5 * 60_000;
const sessionLifetime = 60 * 60_000;
const maxActiveChallenges = 256;
const maxAccounts = 256;
const maxSessions = 1024;

function reject(status, message) {
  throw Object.assign(new Error(message), { status });
}

function bytesFromBase64Url(value, size) {
  if (typeof value !== 'string' || value.length !== Math.ceil(size * 4 / 3)) {
    reject(400, 'Invalid fixed-length encoding');
  }
  const bytes = Buffer.from(value, 'base64url');
  if (bytes.length !== size || bytes.toString('base64url') !== value) {
    reject(400, 'Invalid fixed-length encoding');
  }
  return bytes;
}

function digestToken(token) {
  return createHash('sha256').update(bytesFromBase64Url(token, 32)).digest('hex');
}

function verifyChallenge(challenge, signature) {
  const bytes = bytesFromBase64Url(signature, 64);
  const key = createPublicKey({
    format: 'jwk',
    key: { kty: 'OKP', crv: 'Ed25519', x: challenge.publicKey },
  });
  if (!verify(null, Buffer.from(challenge.message, 'utf8'), key, bytes)) {
    reject(401, 'Signature verification failed');
  }
}

// All operations are synchronous. The service serializes calls and commits this
// JSON-compatible state before acknowledging a mutation. Never log the returned token.
export class IdentityService {
  constructor(state, { domain, now = Date.now, requireAccess }) {
    if (typeof domain !== 'string' || !/^[a-zA-Z0-9.:-]{1,253}$/.test(domain)) {
      throw new TypeError('Configure a fixed relying-party domain, optionally with a port');
    }
    this.state = state;
    this.domain = domain;
    this.requireAccess = requireAccess;
    this.now = now;
    state.accounts ??= [];
    state.sessions ??= [];
    state.challenges ??= [];
  }

  prune() {
    const now = this.now();
    this.state.challenges = this.state.challenges.filter(c => c.expiresAt > now);
    this.state.sessions = this.state.sessions.filter(s => s.expiresAt > now);
  }

  issue(fields, lines) {
    this.prune();
    if (this.state.challenges.length >= maxActiveChallenges) reject(429, 'Challenge capacity reached');
    const id = randomBytes(24).toString('base64url');
    const expiresAt = this.now() + challengeLifetime;
    const message = [
      'AxonLife development prototype v1',
      'Domain: ' + this.domain,
      ...lines,
      'Nonce: ' + id,
      'Expires: ' + new Date(expiresAt).toISOString(),
    ].join('\n');
    this.state.challenges.push({ ...fields, id, expiresAt, message, domain: this.domain });
    return { id, expiresAt, message };
  }

  take(id, kind, sessionId) {
    this.prune();
    const i = this.state.challenges.findIndex(c =>
      c.id === id && c.domain === this.domain && c.kind === kind && c.sessionId === sessionId);
    if (i < 0) reject(401, 'Unknown or expired challenge');
    return this.state.challenges.splice(i, 1)[0];
  }

  accountChallenge({ publicKey, existingAccountId }, identity) {
    const principal = identity?.principal;
    this.requireAccess?.(principal);
    const accessUntil = identity?.expiresAt;
    bytesFromBase64Url(publicKey, 32);
    if (existingAccountId !== undefined) {
      if (typeof existingAccountId !== 'string' || !/^[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}$/i.test(existingAccountId)) {
        reject(400, 'Invalid existing account ID');
      }
      return this.issue({ kind: 'account', publicKey, existingAccountId, principal, accessUntil }, [
        'Intent: authenticate to an existing prototype account', 'Account: ' + existingAccountId,
        'Account signing key: ' + publicKey,
      ]);
    }
    return this.issue({ kind: 'account', publicKey, principal, accessUntil }, [
      'Intent: authenticate or create a prototype account',
      'Account signing key: ' + publicKey,
    ]);
  }

  accountVerify({ id, signature }) {
    const c = this.take(id, 'account', undefined);
    this.requireAccess?.(c.principal);
    if (c.accessUntil !== undefined && c.accessUntil <= this.now()) reject(401, 'Issuer token expired');
    verifyChallenge(c, signature);
    if (this.state.sessions.length >= maxSessions) reject(429, 'Session capacity reached');
    if (this.recoveryOwner(c.publicKey)) reject(403, 'An offline recovery key cannot sign in');
    let account = this.accountForKey(c.publicKey);
    if (c.existingAccountId !== undefined && account?.id !== c.existingAccountId) {
      reject(401, 'Existing account unavailable');
    }
    if (account && (account.principal !== c.principal ||
        (account.publicKey !== c.publicKey && c.existingAccountId !== account.id))) {
      reject(401, 'Existing account unavailable');
    }
    if (!account) {
      if (c.principal && this.state.accounts.some(a => a.principal === c.principal)) {
        reject(403, 'An approved device is required for this identity');
      }
      if (this.state.accounts.length >= maxAccounts) reject(429, 'Account capacity reached');
      account = { id: randomUUID(), publicKey: c.publicKey, principal: c.principal };
      this.state.accounts.push(account);
    }
    const token = randomBytes(32).toString('base64url');
    const issuedAt = this.now();
    const expiresAt = Math.min(issuedAt + sessionLifetime, c.accessUntil ?? Infinity);
    this.state.sessions.push({
      id: randomUUID(), domain: this.domain, hash: digestToken(token), accountId: account.id, deviceKey: c.publicKey, issuedAt, expiresAt,
    });
    return { accountId: account.id, token, expiresAt };
  }

  session(token) {
    this.prune();
    if (typeof token !== 'string' || !/^[\w-]{43}$/.test(token)) reject(401, 'Invalid session');
    const hash = digestToken(token);
    const session = this.state.sessions.find(s => s.hash === hash && s.domain === this.domain);
    if (!session) reject(401, 'Invalid session');
    this.requireAccess?.(this.state.accounts.find(a => a.id === session.accountId)?.principal);
    return session;
  }

  authenticate(token) {
    return this.session(token).accountId;
  }

  logout(token) {
    const session = this.session(token);
    this.state.sessions = this.state.sessions.filter(s => s.id !== session.id);
    this.state.challenges = this.state.challenges.filter(c => c.sessionId !== session.id);
    return { revoked: true };
  }

  recentSession(token) {
    const session = this.session(token);
    if (this.now() - session.issuedAt >= recentLoginWindow) reject(401, 'Sign in again to authorize this operation');
    return session;
  }

  accountForKey(publicKey) {
    return this.state.accounts.find(account => account.publicKey === publicKey || account.devices?.includes(publicKey));
  }

  primary(token, recent = true) {
    const session = recent ? this.recentSession(token) : this.session(token);
    const account = this.state.accounts.find(a => a.id === session.accountId);
    // Legacy sessions belonged exclusively to the primary signer.
    if (!account || (session.deviceKey && session.deviceKey !== account.publicKey)) reject(403, 'Primary device required');
    return { session, account };
  }

  primaryKey(token) {
    const owner = this.authenticate(token);
    return { publicKey: this.state.accounts.find(a => a.id === owner).publicKey };
  }

  listDevices(token) {
    const { account } = this.primary(token, false);
    return { publicKeys: [...(account.devices ?? [])], deviceRevision: account.deviceRevision ?? 0 };
  }

  deviceChallenge(token, { publicKey, action }) {
    const { session, account } = this.primary(token);
    bytesFromBase64Url(publicKey, 32);
    if (!['enroll', 'revoke', 'revoke-and-rotate'].includes(action) || publicKey === account.publicKey) reject(400, 'Invalid device operation');
    const revision = account.deviceRevision ?? 0;
    return this.issue({ kind: 'device', sessionId: session.id, accountId: account.id, publicKey: account.publicKey,
      action, target: publicKey, revision, healthEpoch: account.healthEpoch ?? 0 }, [
      'Intent: ' + action + ' a secondary device', 'Account: ' + account.id, 'Session: ' + session.id,
      'Primary signing key: ' + account.publicKey, 'Device signing key: ' + publicKey, 'Device revision: ' + revision,
      ...(action === 'revoke-and-rotate' ? ['Health key epoch: ' + (account.healthEpoch ?? 0)] : []),
    ]);
  }

  deviceVerify(token, { id, signature }, secure = false) {
    const { session, account } = this.primary(token);
    const c = this.take(id, 'device', session.id);
    verifyChallenge(c, signature);
    if (c.accountId !== account.id || c.publicKey !== account.publicKey || c.revision !== (account.deviceRevision ?? 0)) {
      reject(409, 'Device authorization changed');
    }
    if (secure && c.action === 'revoke') reject(409, 'Confirm device revocation and health key rotation');
    if (c.action === 'revoke-and-rotate' && (!secure || c.healthEpoch !== (account.healthEpoch ?? 0))) {
      reject(409, 'Health key epoch changed');
    }
    const devices = account.devices ?? [];
    if (c.action === 'enroll') {
      if (this.accountForKey(c.target) || this.recoveryOwner(c.target)) reject(409, 'Device unavailable');
      if (devices.length >= 16) reject(429, 'Device capacity reached');
      account.devices = [...devices, c.target];
    } else {
      if (!devices.includes(c.target)) reject(404, 'Device unavailable');
      account.devices = devices.filter(key => key !== c.target);
      this.state.sessions = this.state.sessions.filter(s => s.accountId !== account.id || s.deviceKey !== c.target);
    }
    // Challenges obtained before this authorization change cannot become new
    // sessions, including an outstanding create-account challenge for this key.
    this.state.challenges = this.state.challenges.filter(ch => !(ch.kind === 'account' && ch.publicKey === c.target));
    account.deviceRevision = c.revision + 1;
    return { publicKey: c.target, action: c.action };
  }

  recoveryOwner(publicKey) {
    return this.state.accounts.find(a => a.recoveryKey === publicKey);
  }

  recoveryStatus(token) {
    const { account } = this.primary(token, false);
    if (!account.principal) reject(403, 'Issuer-bound account required');
    return { revision: account.recoveryRevision ?? 0, publicKey: account.recoveryKey ?? null };
  }

  recoveryEnrollChallenge(token, { publicKey }) {
    const { account, session } = this.primary(token);
    if (!account.principal) reject(403, 'Issuer-bound account required');
    bytesFromBase64Url(publicKey, 32);
    if (this.accountForKey(publicKey) || this.recoveryOwner(publicKey)) reject(409, 'Independent unused recovery key required');
    const revision = account.recoveryRevision ?? 0;
    const result = this.issue({ kind: 'recovery-enroll', accountId: account.id, sessionId: session.id,
      publicKey: account.publicKey, recoveryKey: publicKey, revision }, [
      'Intent: enroll independent account recovery key', 'Account: ' + account.id, 'Session: ' + session.id,
      'Primary signing key: ' + account.publicKey, 'Recovery signing key: ' + publicKey, 'Recovery revision: ' + revision,
    ]);
    return { ...result, revision, primaryKey: account.publicKey };
  }

  recoveryEnrollVerify(token, { id, primarySignature, recoverySignature }) {
    const { account, session } = this.primary(token);
    const c = this.take(id, 'recovery-enroll', session.id);
    if (!account.principal || account.id !== c.accountId || account.publicKey !== c.publicKey ||
        (account.recoveryRevision ?? 0) !== c.revision || this.accountForKey(c.recoveryKey) || this.recoveryOwner(c.recoveryKey)) {
      reject(409, 'Recovery authorization changed');
    }
    verifyChallenge(c, primarySignature);
    verifyChallenge({ ...c, publicKey: c.recoveryKey }, recoverySignature);
    account.recoveryKey = c.recoveryKey;
    account.recoveryRevision = c.revision + 1;
    this.state.challenges = this.state.challenges.filter(ch => ch.accountId !== account.id || !ch.kind.startsWith('recovery-'));
    return { accountId: account.id, revision: account.recoveryRevision, publicKey: account.recoveryKey };
  }

  freshIssuer(identity) {
    const now = this.now();
    if (typeof identity?.principal !== 'string' || !/^[a-f0-9]{64}$/.test(identity.principal) ||
        !Number.isSafeInteger(identity.issuedAt) || !Number.isSafeInteger(identity.expiresAt) ||
        identity.issuedAt > now || now - identity.issuedAt >= recentLoginWindow || identity.expiresAt <= now) {
      reject(401, 'Fresh issuer authentication required');
    }
    this.requireAccess?.(identity.principal);
    return identity.principal;
  }

  recoveryReplaceChallenge(identity, { accountId, recoveryKey, targetKey }) {
    const principal = this.freshIssuer(identity);
    bytesFromBase64Url(recoveryKey, 32);
    bytesFromBase64Url(targetKey, 32);
    const account = this.state.accounts.find(a => a.id === accountId && a.principal === principal && a.recoveryKey === recoveryKey);
    if (!account) reject(403, 'Recovery is unavailable for this identity and credential');
    if (this.accountForKey(targetKey) || this.recoveryOwner(targetKey)) reject(409, 'New primary key must be unused');
    const revision = account.recoveryRevision;
    const result = this.issue({ kind: 'recovery-replace', accountId, publicKey: account.publicKey, targetKey,
      recoveryKey, principal, revision }, [
      'Intent: replace lost primary and reset remote data', 'Account: ' + accountId,
      'Primary signing key: ' + account.publicKey, 'Recovery signing key: ' + recoveryKey,
      'New primary signing key: ' + targetKey, 'Recovery revision: ' + revision,
      'Remove all sessions, device approvals, grants, and remote ciphertext.',
    ]);
    return { ...result, revision, primaryKey: account.publicKey };
  }

  clearAccountAccess(account, additionalKeys = []) {
    const keys = new Set([account.publicKey, ...(account.devices ?? []), ...additionalKeys]);
    if (account.recoveryKey) keys.add(account.recoveryKey);
    this.state.sessions = this.state.sessions.filter(s => s.accountId !== account.id);
    this.state.challenges = this.state.challenges.filter(c =>
      c.accountId !== account.id && c.existingAccountId !== account.id &&
      !(account.principal && c.principal === account.principal) &&
      !(c.kind === 'account' && keys.has(c.publicKey)));
  }

  recoveryReplaceVerify(identity, { id, recoverySignature, targetSignature }) {
    const principal = this.freshIssuer(identity);
    // An unrelated identity cannot consume a legitimate attempt using a copied public request code.
    if (!this.state.challenges.some(c => c.id === id && c.kind === 'recovery-replace' && c.principal === principal)) {
      reject(401, 'Unknown or expired challenge');
    }
    const c = this.take(id, 'recovery-replace', undefined);
    const account = this.state.accounts.find(a => a.id === c.accountId && a.principal === principal);
    if (!account || account.recoveryKey !== c.recoveryKey || account.publicKey !== c.publicKey ||
        account.recoveryRevision !== c.revision || this.accountForKey(c.targetKey) || this.recoveryOwner(c.targetKey)) {
      reject(409, 'Recovery authorization changed');
    }
    verifyChallenge({ ...c, publicKey: c.recoveryKey }, recoverySignature);
    verifyChallenge({ ...c, publicKey: c.targetKey }, targetSignature);
    this.clearAccountAccess(account, [c.targetKey]);
    account.publicKey = c.targetKey;
    account.devices = [];
    account.deviceRevision = (account.deviceRevision ?? 0) + 1;
    delete account.recoveryKey;
    account.recoveryRevision = c.revision + 1;
    // Backend invalidates consent, ciphertext and data-key epoch in this same transaction.
    return { accountId: account.id, revision: account.recoveryRevision, publicKey: account.publicKey };
  }

  deletionChallenge(token) {
    const { session, account } = this.primary(token);
    return this.issue({ kind: 'delete-account', sessionId: session.id, accountId: account.id, publicKey: account.publicKey }, [
      'Intent: permanently delete this remote development account',
      'Account: ' + account.id, 'Session: ' + session.id, 'Account signing key: ' + account.publicKey,
      'Remove consent receipts, encrypted remote snapshots, and all sessions.',
    ]);
  }

  deletionVerify(token, { id, signature }) {
    const session = this.recentSession(token);
    const challenge = this.take(id, 'delete-account', session.id);
    verifyChallenge(challenge, signature);
    const account = this.state.accounts.find(a => a.id === session.accountId);
    if (challenge.accountId !== account.id || challenge.publicKey !== account.publicKey) reject(401, 'Account changed');
    this.clearAccountAccess(account);
    this.state.accounts = this.state.accounts.filter(a => a.id !== account.id);
    return { deleted: true };
  }
}
