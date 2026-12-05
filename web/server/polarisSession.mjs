// A one-use handoff lets the embedded browser open the normal authenticated dashboard.
import { randomBytes, createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';

const cookieName = '__Host-polaris_serein';
export function embeddedSessions(authFile, basePath) {
  const tickets = new Map(), sessions = new Map();
  const fingerprint = () => createHash('sha256').update(readFileSync(authFile)).digest('hex');
  function issue(cache, ttl, identity) {
    const now = Date.now();
    for (const [key, value] of cache) if (value.until <= now) cache.delete(key);
    if (cache.size >= 2048) cache.delete(cache.keys().next().value);
    const token = randomBytes(32).toString('base64url');
    cache.set(token, { until: now + ttl, identity });
    return token;
  }
  function valid(record) {
    try { return !!record && record.until > Date.now() && record.identity === fingerprint(); }
    catch { return false; }
  }
  return {
    mint(res) {
      let ticket;
      try { ticket = issue(tickets, 30000, fingerprint()); }
      catch { res.writeHead(503, { 'Cache-Control': 'no-store' }); res.end(); return; }
      res.writeHead(200, { 'Content-Type': 'application/json', 'Cache-Control': 'no-store' });
      res.end(JSON.stringify({ ticket }));
    },
    open(res, ticket) {
      const record = tickets.get(ticket);
      tickets.delete(ticket);
      if (!valid(record)) { res.writeHead(401, { 'Cache-Control':'no-store' }); res.end(); return; }
      const token = issue(sessions, 3600000, record.identity);
      res.writeHead(303, { Location: basePath + '#materials', 'Referrer-Policy': 'no-referrer', 'Cache-Control': 'no-store',
        'Set-Cookie': cookieName + '=' + token + '; Path=/; Max-Age=3600; Secure; HttpOnly; SameSite=None; Partitioned' });
      res.end();
    },
    consumeCookie(req) {
      const cookies = (req.headers.cookie || '').split(';').map(part => part.trim());
      const prefix = cookieName + '=';
      const token = cookies.find(part => part.startsWith(prefix))?.slice(prefix.length);
      if (!token) return false;
      req.headers.cookie = cookies.filter(part => !part.startsWith(prefix)).join('; ');
      return valid(sessions.get(token));
    },
  };
}
