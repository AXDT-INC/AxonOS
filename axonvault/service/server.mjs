import { createServer as createHTTP } from 'node:http';
import { createServer as createHTTPS } from 'node:https';
import { configure } from './authentication.mjs';
import { Backend } from './backend.mjs';

const maxBody = 524288 + 1024;

function handler(config, backend) {
  return async function handle(req, res) {
    res.setHeader('Content-Type', 'application/json');
    res.setHeader('Cache-Control', 'no-store');
    res.setHeader('X-Content-Type-Options', 'nosniff');
    try {
      // This development service supports CLI clients only. A browser origin
      // must never be able to operate an accidentally published local endpoint.
      if (req.headers.origin || req.headers.cookie) throw Object.assign(new Error('CLI clients only'), { status: 403 });
      const authorization = req.headers.authorization;
      const issuerRoute = config.mode === 'secure' && req.method === 'POST' && ['/v1/account/challenge','/v1/recovery/replace/challenge','/v1/recovery/replace/verify'].includes(req.url);
      const identity = issuerRoute ? config.authenticate(authorization, Date.now(), {
        forRecovery: req.url.startsWith('/v1/recovery/replace/'),
      }) : undefined;
      if (!issuerRoute && authorization && !/^Bearer [A-Za-z0-9_-]{43}$/.test(authorization)) {
        throw Object.assign(new Error('Invalid authorization'), { status: 401 });
      }
      let body = {};
      if (req.method !== 'GET') {
        if (req.headers['content-type'] !== 'application/json') throw Object.assign(new Error('JSON required'), { status: 415 });
        const chunks = [];
        let size = 0;
        for await (const chunk of req) {
          size += chunk.length;
          if (size > maxBody) throw Object.assign(new Error('Request too large'), { status: 413 });
          chunks.push(chunk);
        }
        try { body = JSON.parse(Buffer.concat(chunks).toString('utf8')); }
        catch { throw Object.assign(new Error('Invalid JSON'), { status: 400 }); }
      }
      if (req.method === 'GET' && req.url === '/health') {
        backend.retention?.check();
        res.end(JSON.stringify({ ready: true }));
        return;
      }
      const result = backend.request(req.method, req.url, issuerRoute ? undefined : authorization?.slice(7), body, identity);
      res.end(JSON.stringify(result));
    } catch (error) {
      const status = error.status ?? 500;
      res.writeHead(status);
      res.end(JSON.stringify({ error: status === 500 ? 'Storage or service unavailable' : error.message }));
    }
  };
}

export function createService(config, dbFile) {
  const limits = { requestTimeout: 10000, headersTimeout: 10000, maxHeaderSize: 20 * 1024 };
  if (!['development', 'secure'].includes(config.mode)) throw new Error('Invalid transport mode');
  const serve = config.mode === 'secure' ? createHTTPS({ ...limits, ...config.tls }) : createHTTP(limits);
  const backend = new Backend(dbFile, config.backend);
  serve.on('request', handler(config, backend));
  let maintenance;
  if (config.mode === 'secure') {
    maintenance = setInterval(() => {
      try { backend.maintain(); }
      catch { console.error('Scheduled storage maintenance failed'); }
    }, 60_000).unref();
  }
  serve.on('close', () => { clearInterval(maintenance); backend.db.close(); });
  return serve;
}

// Keep the last fully validated set if delivery or parsing fails. Log no key/token content.
export function reloadPinnedKeys(config, log = console) {
  try { log.info('Reloaded pinned issuer verification keys:', config.reloadKeys()); }
  catch { log.error('Pinned issuer key reload failed. Prior validated keys remain active.'); }
}

if (import.meta.main) {
  process.umask(0o077);
  const config = configure(process.env);
  const server = createService(config, process.env.AXON_DB ?? '/data/axon.sqlite');
  if (config.mode === 'secure') {
    process.on('SIGHUP', () => reloadPinnedKeys(config));
  }
  server.listen(8080, config.listen);
}
