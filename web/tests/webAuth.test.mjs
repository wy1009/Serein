import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash, scryptSync } from 'node:crypto';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { hasAruCredentials, requireWebAuth as requireAruBasic } from '../server/aru_serein_web_auth.mjs';
import { authenticate } from '../server/webAuth.mjs';

test('web credentials require both username and the correct password', () => {
  const salt = Buffer.from('00112233445566778899aabbccddeeff', 'hex');
  const record = { username: '测试', salt: salt.toString('hex'), hash: scryptSync('a:long-password', salt, 32).toString('hex') };
  const header = text => 'Basic ' + Buffer.from(text).toString('base64');
  assert.equal(authenticate(header('测试:a:long-password'), record), true);
  assert.equal(authenticate(header('测试:wrong'), record), false);
  assert.equal(authenticate(header('other:a:long-password'), record), false);
  assert.equal(authenticate('Bearer anything', record), false);
});

test('the selected credential file determines whether Aru Basic can authenticate MCP', t => {
  const dir = mkdtempSync(join(tmpdir(), 'serein-auth-'));
  t.after(() => rmSync(dir, {recursive: true, force: true}));
  const file = join(dir, 'login');
  assert.equal(hasAruCredentials(file), false);
  writeFileSync(file, JSON.stringify({username: 'example', hash: 'a'.repeat(64)}));
  assert.equal(hasAruCredentials(file), false);
  const password = 'fixture:password';
  writeFileSync(file, 'INBOX_DIGEST=' + createHash('sha256').update(password).digest('hex'));
  assert.equal(hasAruCredentials(file), true);
  const request = {headers: {authorization: 'Basic ' + Buffer.from('aru:' + password).toString('base64')}};
  assert.equal(requireAruBasic(request, {}, file), true);
});
