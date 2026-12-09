// Offline operator entry point. Uses only caller-selected private local paths.
import { DatabaseSync } from 'node:sqlite';
import { linkSync, lstatSync, openSync, closeSync, fsyncSync,
  readdirSync, unlinkSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { randomUUID } from 'node:crypto';
import { pathToFileURL } from 'node:url';
import { Backend } from './backend.mjs';
import { storageSettings } from './authentication.mjs';
import { day } from './retention.mjs';

function privateDirectory(path) {
  const dir = resolve(path);
  const info = lstatSync(dir);
  if (!info.isDirectory() || (info.mode & 0o077) || info.uid !== process.getuid()) {
    throw new Error('Select an owner-only backup directory');
  }
  return dir;
}

function syncPath(path) {
  const fd = openSync(path, 'r');
  try { fsyncSync(fd); } finally { closeSync(fd); }
}

function inspect(path) {
  const copy = new DatabaseSync(path, {readOnly:true});
  try {
    return {
      realm:copy.prepare('SELECT value FROM service_realm WHERE id=1').get()?.value,
      token:copy.prepare('SELECT token FROM erasure_checkpoint WHERE id=1').get()?.token,
    };
  } finally { copy.close(); }
}

// Keep generation-dependent filesystem decisions serialized with erasure transactions.
function withCurrentGeneration(backend, work) {
  const db = backend.db;
  db.exec('BEGIN IMMEDIATE');
  try {
    backend.retention.check();
    const {token} = db.prepare('SELECT token FROM retention_guard.erasure_checkpoint WHERE id=1').get();
    const result = work(token);
    db.exec('COMMIT');
    return result;
  } catch (error) {
    db.exec('ROLLBACK');
    throw error;
  }
}

export function writeBackup(backend, directory) {
  const dir = privateDirectory(directory);
  backend.maintain();
  const suffix = Date.now() + '-' + randomUUID() + '.sqlite';
  const stagedFile = join(dir,'.axonlife-stage-' + suffix);
  closeSync(openSync(stagedFile, 'wx', 0o600));
  try {
    backend.db.prepare('VACUUM main INTO ?').run(stagedFile);
    const { token } = inspect(stagedFile);
    syncPath(stagedFile);
    return withCurrentGeneration(backend, current => {
      if (token !== current) throw new Error('A deletion occurred during backup. Retry with the current database');
      const name = 'axonlife-' + suffix;
      linkSync(stagedFile,join(dir,name));
      syncPath(dir);
      return name;
    });
  } finally { unlinkSync(stagedFile); }
}

export function pruneBackups(backend, directory, days, apply, now = Date.now()) {
  if (!Number.isInteger(days) || days < 1 || days > 30) throw new Error('Backup retention must be 1–30 days');
  const dir = privateDirectory(directory);
  backend.maintain(now);
  const { value:realm } = backend.db.prepare('SELECT value FROM service_realm WHERE id=1').get();
  return withCurrentGeneration(backend, token => pruneDirectory(dir, realm, token, days, apply, now));
}

function pruneDirectory(dir, realm, token, days, apply, now) {
  let obsolete = 0, skipped = 0;
  for (const name of readdirSync(dir)) {
    const match = /^(axonlife-|\.axonlife-stage-)(\d{13})-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\.sqlite$/.exec(name);
    if (!match) continue;
    const file = join(dir,name);
    const stat = lstatSync(file);
    if (!stat.isFile() || stat.uid !== process.getuid() || (stat.mode & 0o077)) { skipped++; continue; }
    const created = Number(match[2]);
    if (match[1] === '.axonlife-stage-') {
      // A process killed during VACUUM may leave an incomplete file. It was never published.
      if (created + day <= now) {
        obsolete++;
        if (apply) unlinkSync(file);
      }
      continue;
    }
    let metadata;
    try { metadata = inspect(file); } catch { skipped++; continue; }
    if (metadata.realm !== realm || !metadata.token) { skipped++; continue; }
    if (metadata.token !== token || created + days * day <= now) {
      obsolete++;
      if (apply) unlinkSync(file);
    }
  }
  if (apply && obsolete) syncPath(dir);
  return { obsolete, removed: apply ? obsolete : 0, skipped };
}

if (import.meta.url === pathToFileURL(resolve(process.argv[1] ?? '')).href) {
  process.umask(0o077);
  try {
    const [command, directory, flag, ...extra] = process.argv.slice(2);
    if (extra.length || !((command === 'sweep' && !directory) || (command === 'backup' && directory && !flag) ||
        (command === 'prune' && directory && (!flag || flag === '--apply')))) {
      throw new Error('Use sweep, backup DIRECTORY, or prune DIRECTORY [--apply]');
    }
    const storage = storageSettings(process.env);
    const file = process.env.AXON_DB ?? '/data/axon.sqlite';
    if (!lstatSync(file).isFile()) throw new Error('Select the existing service database');
    const backend = new Backend(file,storage);
    try {
      const result = command === 'sweep' ? backend.maintain() : command === 'backup' ? {backup:writeBackup(backend,directory)} :
        pruneBackups(backend,directory,Number(process.env.AXON_BACKUP_DAYS ?? 7),flag === '--apply');
      console.log(JSON.stringify(result));
    } finally { backend.db.close(); }
  } catch (error) { console.error(error.message); process.exitCode = 1; }
}
