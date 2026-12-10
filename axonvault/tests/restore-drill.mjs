// Runs only in the network-isolated Compose drill, with fresh tmpfs storage.
import assert from 'node:assert/strict';
import { execFileSync, spawn, spawnSync } from 'node:child_process';
import { createCipheriv, createHash, generateKeyPairSync, randomBytes, randomUUID, sign } from 'node:crypto';
import { once } from 'node:events';
import { copyFileSync, readFileSync, readdirSync } from 'node:fs';
import { request } from 'node:https';
import { DatabaseSync } from 'node:sqlite';
import { setTimeout as sleep } from 'node:timers/promises';

const records = '/records/current.sqlite';
const guard = '/witness/erasure.sqlite';
const backups = '/backups';
const env = { ...process.env, AXON_DB:records, AXON_ERASURE_CHECKPOINT:guard };
assert.equal(env.AXON_OIDC_ISSUER, 'https://drill.invalid');
for (const dir of ['/records', '/witness', backups]) assert.deepEqual(readdirSync(dir), []);
const ca = readFileSync('/fixture/ca.pem');
function digest(path) {
  return createHash('sha256').update(readFileSync(path)).digest('hex');
}
function row(path, sql) {
  const db = new DatabaseSync(path, { readOnly:true });
  try { return db.prepare(sql).get(); } finally { db.close(); }
}
function issuerToken() {
  const { kid } = JSON.parse(readFileSync(env.AXON_OIDC_JWKS)).keys[0];
  const now = Math.floor(Date.now()/1000);
  const claims = { iss:env.AXON_OIDC_ISSUER, aud:env.AXON_OIDC_AUDIENCE, sub:randomUUID(),
    client_id:env.AXON_OIDC_CLIENT_ID, scope:'axonlife:account', jti:randomUUID(), iat:now, exp:now+300 };
  const encoded = [{ typ:'at+jwt', alg:'RS256', kid }, claims]
    .map(obj => Buffer.from(JSON.stringify(obj)).toString('base64url')).join('.');
  return encoded+'.'+sign('RSA-SHA256',Buffer.from(encoded),readFileSync('/fixture/signing.pem')).toString('base64url');
}
function call(method, path, body, token, expected=200) {
  return new Promise((resolve,reject) => {
    const req = request({ host:'127.0.0.1', port:8080, servername:'vault', ca, minVersion:'TLSv1.3',
      agent:false, method, path, timeout:2000, headers:{ 'content-type':'application/json',
        ...(token ? {authorization:'Bearer '+token} : {}) } }, res => {
      let response = '';
      res.setEncoding('utf8').on('data', chunk => {response += chunk;});
      res.on('end', () => {
        try { assert.equal(res.statusCode,expected,method+' '+path); resolve(JSON.parse(response)); }
        catch (err) { reject(err); }
      });
    });
    req.on('error',reject).on('timeout',() => req.destroy(new Error('HTTP timeout')));
    req.end(body ? JSON.stringify(body) : undefined);
  });
}
let listener;
async function startCurrent() {
  listener = spawn(process.execPath,['service/server.mjs'],{env,stdio:['ignore','ignore','inherit']});
  for (let n=0;n<50;n++) {
    try { await call('GET','/health'); return; }
    catch (err) { if (err.code !== 'ECONNREFUSED' || listener.exitCode !== null) throw err; }
    await sleep(100);
  }
  throw new Error('Listener did not become ready');
}
async function stopCurrent() {
  if (listener && listener.exitCode === null && listener.signalCode === null) {
    const stopped = once(listener,'exit');
    listener.kill('SIGTERM');
    await stopped;
  }
}
try {
  await startCurrent();
  const key = generateKeyPairSync('ed25519');
  const challenge = await call('POST','/v1/account/challenge',
    {publicKey:key.publicKey.export({format:'jwk'}).x},issuerToken());
  const session = await call('POST','/v1/account/verify',{id:challenge.id,
    signature:sign(null,Buffer.from(challenge.message),key.privateKey).toString('base64url')});
  const token = session.token;
  const {epoch,retention} = await call('GET','/v1/health/epoch',null,token);
  const prefix = '/v1/health/epochs/'+epoch+'/';
  const consent = prefix+'consent', activity = prefix+'sync/activity';
  const grant = await call('PUT',consent,{version:1,expectedRevision:0,scopes:['health:activity'],retention},token);
  const iv = randomBytes(12);
  const cipher = createCipheriv('aes-256-gcm',randomBytes(32),iv);
  cipher.setAAD(Buffer.from(JSON.stringify([session.accountId,epoch,'activity',1])));
  const encrypted = Buffer.concat([iv,cipher.update(JSON.stringify({date:'2026-01-03',steps:321})),cipher.final(),cipher.getAuthTag()]).toString('base64url');
  await call('PUT',activity,{expectedRevision:0,consentRevision:grant.revision,snapshot:encrypted},token);
  assert.equal((await call('GET',activity,null,token)).snapshot,encrypted);

  const cli = (...args) => JSON.parse(execFileSync(process.execPath,['service/storage-maintenance.mjs',...args],{env}));
  const {backup} = cli('backup',backups);
  const saved = backups+'/'+backup;
  const sql = "SELECT revision,snapshot FROM snapshots WHERE category='activity'";
  assert.equal(row(saved,sql).snapshot,encrypted);
  const generation = path => row(path,'SELECT token FROM erasure_checkpoint WHERE id=1').token;
  assert.equal(generation(saved),generation(guard));
  console.log('Pre-withdrawal CLI backup contains the uploaded ciphertext at revision',row(saved,sql).revision);
  console.log('Backup SHA-256',digest(saved));

  const withdrawn = await call('PUT',consent,{version:1,expectedRevision:grant.revision,scopes:[]},token);
  assert.deepEqual(withdrawn.scopes,[]);
  await call('GET',activity,null,token,403);
  await stopCurrent();
  assert.equal(row(records,sql).snapshot,null);
  assert.equal(row(records,sql).revision,2);
  assert.equal(generation(records),generation(guard));
  assert.notEqual(generation(saved),generation(guard));
  const afterWithdrawal = digest(guard);
  const restored = '/records/restored.sqlite';
  copyFileSync(saved,restored);
  assert.equal(digest(restored),digest(saved));
  const attempt = spawnSync(process.execPath,['service/server.mjs'],{
    env:{...env,AXON_DB:restored},encoding:'utf8',timeout:5000
  });
  assert.ifError(attempt.error);
  assert.equal(attempt.status,1);
  assert.match(attempt.stderr,/Error: Stale database or missing erasure checkpoint; restore refused/);
  assert.match(attempt.stderr,/at createService /);
  assert.equal(digest(guard),afterWithdrawal);
  console.log('Stale restore: service/server.mjs exited 1 in createService before listen: restore refused');
  console.log('Preserved checkpoint SHA-256',afterWithdrawal);
  await startCurrent();
  assert.deepEqual((await call('GET',consent,null,token)).scopes,[]);
  await call('GET',activity,null,token,403);
  console.log('Current database restarted: scopes=[], ciphertext=NULL, revision=2, authenticated read HTTP 403');
  assert.equal(cli('prune',backups).obsolete,1);
  assert.equal(cli('prune',backups,'--apply').removed,1);
  console.log('Production prune CLI removed the obsolete disposable backup');
} finally { await stopCurrent(); }
