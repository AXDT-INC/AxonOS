import { createHash, createPublicKey, verify } from 'node:crypto';
import { closeSync, constants, fstatSync, openSync, readFileSync } from 'node:fs';
import { retentionPolicy } from './retention.mjs';

function unauthorized() {
  throw Object.assign(new Error('Issuer authentication required'), { status: 401 });
}

function decode(value) {
  if (!value || !/^[A-Za-z0-9_-]+$/.test(value)) unauthorized();
  const bytes = Buffer.from(value, 'base64url');
  if (bytes.toString('base64url') !== value) unauthorized();
  return bytes;
}

function trustedKeys(jwks) {
  if (!Array.isArray(jwks.keys) || !jwks.keys.length || jwks.keys.length > 16) throw new Error('Invalid trusted JWKS');
  const keys = new Map();
  for (const jwk of jwks.keys) {
    if (!jwk || jwk.kty !== 'RSA' || typeof jwk.kid !== 'string' || !/^[\w.-]{1,128}$/.test(jwk.kid ?? '') || keys.has(jwk.kid) ||
        ['d','p','q','dp','dq','qi','oth','k'].some(field => Object.hasOwn(jwk,field)) || (jwk.use !== undefined && jwk.use !== 'sig') ||
        (jwk.alg !== undefined && jwk.alg !== 'RS256') ||
        (jwk.key_ops !== undefined && (!Array.isArray(jwk.key_ops) || !jwk.key_ops.includes('verify')))) {
      throw new Error('Invalid trusted RSA verification key');
    }
    const key = createPublicKey({ key: jwk, format: 'jwk' });
    const bits = key.asymmetricKeyDetails.modulusLength;
    if (bits < 2048 || bits > 8192) throw new Error('Unsupported RSA modulus length');
    keys.set(jwk.kid, key);
  }
  return keys;
}

function loadKeySet(path) {
  const file = openSync(path, constants.O_RDONLY | constants.O_NONBLOCK);
  try {
    const stat = fstatSync(file);
    if (!stat.isFile() || stat.size <= 0 || stat.size > 131072) throw new Error('Invalid pinned JWKS file');
    return trustedKeys(JSON.parse(readFileSync(file,'utf8')));
  } finally { closeSync(file); }
}

function required(env, name) {
  const value = env['AXON_' + name];
  if (typeof value !== 'string' || !value.length || value.length > 2048 || /[\x00-\x1f\x7f]/.test(value)) {
    throw new Error('Invalid or missing ' + name);
  }
  return value;
}

function allowedClients(env) {
  if (env.AXON_OIDC_CLIENT_IDS !== undefined && env.AXON_OIDC_CLIENT_ID !== undefined) {
    throw new Error('Choose one native client configuration');
  }
  const ids = env.AXON_OIDC_CLIENT_IDS === undefined ? [required(env,'OIDC_CLIENT_ID')] : JSON.parse(env.AXON_OIDC_CLIENT_IDS);
  if (!Array.isArray(ids) || !ids.length || ids.length > 16 || new Set(ids).size !== ids.length ||
      ids.some(id => typeof id !== 'string' || !id.length || id.length > 256 || /[\s\x00-\x1f\x7f]/.test(id) || id.includes('*'))) {
    throw new Error('Invalid native client allowlist');
  }
  return ids.sort();
}

export function issuerSettings(env) {
  if (env.AXON_SERVICE_MODE !== 'secure') throw new Error('Secure service configuration required');
  const issuer = required(env,'OIDC_ISSUER');
  const url = new URL(issuer);
  if (url.protocol !== 'https:' || url.username || url.password || /[?#\\]/.test(issuer) || /\s/.test(issuer)) throw new Error('Invalid trusted issuer URL');
  const audience = required(env,'OIDC_AUDIENCE'), domain = required(env,'DOMAIN'), recipient = required(env,'RECIPIENT');
  if (!/^[A-Za-z0-9.:-]{1,253}$/.test(domain) || !/^[\w.-]{1,128}$/.test(recipient)) throw new Error('Invalid relying-party identifiers');
  const clients = allowedClients(env);
  let recovery;
  if (env.AXON_OIDC_RECOVERY_ACR !== undefined || env.AXON_OIDC_RECOVERY_MAX_AGE_SECONDS !== undefined) {
    const acr = required(env,'OIDC_RECOVERY_ACR');
    const age = env.AXON_OIDC_RECOVERY_MAX_AGE_SECONDS ?? '300';
    if (!/^[1-9]\d{0,2}$/.test(age) || Number(age) > 300 || /\s/.test(acr)) throw new Error('Invalid recovery assurance policy');
    recovery = { acr, maxAge:Number(age) };
  }
  // Keep the exact hash of pre-allowlist, single-client databases.
  const realm = createHash('sha256').update(JSON.stringify([issuer,audience,clients.length === 1 ? clients[0] : clients,domain,recipient])).digest('hex');
  return { issuer,audience,domain,recipient,clients,realm,recovery,jwksPath:required(env,'OIDC_JWKS') };
}

export function issuerVerifier(settings) {
  const { issuer, audience, clients, recovery, jwksPath } = settings;
  let keys = loadKeySet(jwksPath);
  return {
    pinnedPublicKeys() {
      return [...keys].map(([kid,key]) => ({kid, ...key.export({format:'jwk'})}));
    },
    reloadKeys() {
      // Parse every replacement key before swapping the only reference used by requests.
      const replacement = loadKeySet(jwksPath);
      keys = replacement;
      return keys.size;
    },
    authenticate(authorization, now = Date.now(), { forRecovery = false } = {}) {
      if (!authorization?.startsWith('Bearer ') || authorization.length > 16384) unauthorized();
      const parts = authorization.slice(7).split('.');
      if (parts.length !== 3) unauthorized();
      let header, claims;
      try {
        header = JSON.parse(decode(parts[0]));
        claims = JSON.parse(decode(parts[1]));
      } catch { unauthorized(); }
      if (!header || !claims || typeof header.typ !== 'string' || !['at+jwt','application/at+jwt'].includes(header.typ.toLowerCase()) ||
          header.alg !== 'RS256' || Object.keys(header).some(k => !['alg','typ','kid'].includes(k))) unauthorized();
      const key = keys.get(header.kid);
      if (!key || !verify('RSA-SHA256', Buffer.from(parts[0] + '.' + parts[1]), key, decode(parts[2]))) unauthorized();
      const seconds = Math.floor(now / 1000);
      if (claims.iss !== issuer || claims.aud !== audience || !clients.includes(claims.client_id) ||
          typeof claims.sub !== 'string' || !claims.sub.length || claims.sub.length > 256 ||
          typeof claims.jti !== 'string' || !claims.jti.length || claims.jti.length > 256 ||
          !Number.isSafeInteger(claims.iat) || !Number.isSafeInteger(claims.exp) ||
          claims.iat > seconds || claims.exp <= seconds || claims.exp <= claims.iat || claims.exp - claims.iat > 3600 ||
          (claims.nbf !== undefined && (!Number.isSafeInteger(claims.nbf) || claims.nbf > seconds)) ||
          typeof claims.scope !== 'string' || !claims.scope.split(' ').includes('axonlife:account')) unauthorized();
      if (forRecovery && recovery && (claims.acr !== recovery.acr || !Number.isSafeInteger(claims.auth_time) ||
          claims.auth_time > claims.iat || seconds - claims.iat >= 300 || seconds - claims.auth_time > recovery.maxAge)) unauthorized();
      return { principal: createHash('sha256').update(JSON.stringify([issuer, claims.sub])).digest('hex'), issuedAt: claims.iat * 1000, expiresAt: claims.exp * 1000 };
    },
  };
}
// Shared storage identity contains only public realm settings and the retention contract.
export function storageSettings(env, settings = issuerSettings(env)) {
  return {
    realm: settings.realm, domain: settings.domain, consentRecipient: settings.recipient,
    retention: retentionPolicy(env), checkpoint: env.AXON_ERASURE_CHECKPOINT,
  };
}

export function configure(env) {
  if (env.AXON_SERVICE_MODE === 'development') {
    if (Object.keys(env).some(k => /^AXON_(OIDC_|TLS_|DOMAIN$|RECIPIENT$|VAULT_ACCESS_MODE$)/.test(k))) throw new Error('Conflicting development configuration');
    return { mode:'development',backend:{},listen:env.AXON_LISTEN ?? '127.0.0.1' };
  }
  const settings = issuerSettings(env);
  const accessMode = env.AXON_VAULT_ACCESS_MODE;
  if (accessMode !== undefined && accessMode !== 'pilot' && accessMode !== 'public') {
    throw new Error('AXON_VAULT_ACCESS_MODE must be pilot or public');
  }
  const publicAccess = accessMode === 'public';
  const roster = publicAccess ? undefined : env.AXON_PILOT_SUBJECTS;
  const production = new URL(settings.issuer).hostname === 'app.axonos.io' || settings.domain === 'app.axonos.io';
  if (!publicAccess && !roster && (accessMode === 'pilot' || production)) {
    throw new Error('Pilot access requires a pilot subject list');
  }
  function pilotPrincipals() {
    const subjects = JSON.parse(readFileSync(roster, 'utf8'));
    if (!Array.isArray(subjects) || subjects.length > 256 ||
        subjects.some(sub => typeof sub !== 'string' || !/^[A-Za-z0-9_-]{43}$/.test(sub))) {
      throw new Error('Invalid pilot subject list');
    }
    return subjects.map(sub => createHash('sha256').update(JSON.stringify([settings.issuer, sub])).digest('hex'));
  }
  if (roster) pilotPrincipals();
  function requireAccess(principal) {
    if (typeof principal !== 'string' || !/^[a-f0-9]{64}$/.test(principal)) unauthorized();
    if (publicAccess) return;
    let allowed;
    try { allowed = pilotPrincipals().includes(principal); }
    catch { throw Object.assign(new Error('Pilot authorization unavailable'), { status: 503 }); }
    if (!allowed) throw Object.assign(new Error('Pilot access denied'), { status: 403 });
  }
  const verifier = issuerVerifier(settings);
  return {
    mode:'secure',listen:env.AXON_LISTEN ?? '127.0.0.1',
    backend:{...storageSettings(env,settings),
      requireAccess: roster || publicAccess ? requireAccess : undefined,
      confirmRetentionReset:env.AXON_RETENTION_CHANGE === 'reset-health-consent'},
    tls:{cert:readFileSync(required(env,'TLS_CERT')),key:readFileSync(required(env,'TLS_KEY')),minVersion:'TLSv1.3'},
    ...verifier,
  };
}
