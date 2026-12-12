import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { createHash, createHmac, randomBytes, randomUUID } from 'node:crypto';
import { once } from 'node:events';
import { appendFileSync } from 'node:fs';
import {
  appendFile, chmod, mkdir, readFile, readdir, rm, stat, symlink, writeFile,
} from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { test } from 'node:test';
import { setTimeout as delay } from 'node:timers/promises';
import WebSocket from 'ws';

const hash = (value) => createHash('sha256').update(value).digest('hex');
const token = randomBytes(32).toString('hex');
const authorization = (key) => 'Bearer ' + createHmac('sha256', token).update(key).digest('hex');
const A = hash('tenant-one/channel/binding/1');
const B = hash('tenant-two/channel/binding/1');
const C = hash('tenant-one/channel/binding/2');
const chat = '10000000001@s.whatsapp.net';
const text = 'private-test-text-你好';
const id = 'private-id';
const message = { op: 'message', chat, text, id };

async function until(check, timeout = 6000) {
  const end = Date.now() + timeout;
  do {
    const result = await check();
    if (result) return result;
    await delay(25);
  } while (Date.now() < end);
  assert.fail('timed out while waiting for test condition');
}

function journal(event, fields) {
  if (process.env.MULTIRAG_RUN_JOURNAL) {
    appendFileSync(process.env.MULTIRAG_RUN_JOURNAL, JSON.stringify({
      event, run_id: process.env.MULTIRAG_RUN_ID, ...fields,
    }) + '\n', { flush: true });
  }
}

async function directory(t) {
  const dir = path.join(tmpdir(), 'b777n-' + randomUUID());
  journal('reserve-whatsapp-dir', { dir });
  await mkdir(dir, { mode: 0o700 });
  const children = new Set();
  t.after(async () => {
    try {
      for (const stop of children) await stop();
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
    await assert.rejects(stat(dir), { code: 'ENOENT' });
    journal('removed-whatsapp-dir', { dir });
  });
  return { dir, children };
}

async function launch({ dir, children }, controlled = true, env = {}) {
  journal('reserve-whatsapp-listener', { dir, host: '127.0.0.1', port: 0, controlled });
  const child = spawn(process.execPath, [controlled ? 'test/controlled.js' : 'index.js'], {
    env: {
      WHATSAPP_GATEWAY_PORT: '0',
      WHATSAPP_GATEWAY_TOKEN: token,
      WHATSAPP_GATEWAY_DATA_DIR: dir,
      ...env,
    },
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  let logs = '';
  child.stdout.on('data', (data) => { logs += data; });
  child.stderr.on('data', (data) => { logs += data; });
  const done = once(child, 'close');
  const sockets = new Set();
  const sensitive = [
    A, B, C, token, authorization(A), authorization(B), authorization(C), chat, id, text,
    'synthetic-private-name', 'synthetic-only-', 'data:image', 'sensitive-', '@s.whatsapp.net',
    'Unexpected outbound connection', 'advSecretKey', 'noiseKey', dir,
  ];
  async function stop(signal = 'SIGTERM') {
    if (child.exitCode === null) child.kill(signal);
    const timer = setTimeout(() => child.kill('SIGKILL'), 10000);
    const [exit, killed] = await done;
    clearTimeout(timer);
    children.delete(stop);
    for (const socket of sockets) socket.terminate();
    assert.ok(!sensitive.some((value) => logs.includes(value)), 'gateway logs leaked sensitive data');
    assert.equal(killed, null);
    assert.equal(exit, 0);
    if (base) await assert.rejects(fetch(base + '/health'), (err) => err.cause?.code === 'ECONNREFUSED');
    journal('whatsapp-closed', { dir, pid: child.pid, port: Number(port), exit, signal });
  }
  let port;
  let base;
  children.add(stop);
  port = await until(() => {
    assert.equal(child.exitCode, null, 'gateway exited before listening');
    return logs.match(/listening on port (\d+)/)?.[1];
  });
  journal('whatsapp-listening', { dir, host: '127.0.0.1', port: Number(port), pid: child.pid });
  base = 'http://127.0.0.1:' + port;
  const health = await fetch(base + '/health');
  assert.deepEqual(await health.json(), { ok: true });

  async function request(key, action, body, expected = 200, auth = authorization(key)) {
    const response = await fetch(base + '/whatsapp/' + key + '/' + action, {
      method: body === undefined ? 'GET' : 'POST',
      headers: { Authorization: auth, 'Content-Type': 'application/json' },
      body: typeof body === 'string' ? body : JSON.stringify(body),
    });
    assert.equal(response.status, expected, 'unexpected HTTP response for ' + action);
    assert.equal(response.headers.get('cache-control'), 'no-store');
    const json = await response.json();
    assert.equal(json.code, expected === 200 ? 0 : expected);
    if (expected !== 200) {
      assert.equal(json.data, null);
      assert.ok(!sensitive.some((value) => json.message.includes(value)), 'HTTP error leaked data');
    } else if (['start', 'status'].includes(action)) {
      assert.ok(json.data.session_key === key);
      assert.equal(json.data.session_id, undefined);
      if (json.data.status !== 'qr') {
        for (const field of ['qr_data_url', 'qr_updated_at', 'qr_expires_at']) {
          assert.ok(json.data[field] === null);
        }
      }
    } else {
      assert.equal(json.data, true);
    }
    return json.data;
  }

  async function subscribe(key, after = 0, expected = 101, auth = authorization(key)) {
    const url = base.replace('http:', 'ws:') + '/whatsapp/' + key + '/events/ws?after=' + after;
    const client = new WebSocket(url, { headers: { Authorization: auth }, handshakeTimeout: 3000 });
    const frames = [];
    client.on('message', (bytes) => frames.push(JSON.parse(bytes.toString())));
    if (expected !== 101) {
      const [, response] = await once(client, 'unexpected-response');
      response.resume();
      assert.equal(response.statusCode, expected);
      return;
    }
    sockets.add(client);
    await once(client, 'open');
    await until(() => frames.length);
    assert.equal(frames[0].type, 'snapshot');
    assert.ok(frames[0].data.session_key === key);
    return { client, frames, events: () => frames.filter((frame) => frame.type === 'event') };
  }

  async function peer(...commands) {
    await appendFile(path.join(dir, 'peer-in.jsonl'),
      commands.map((command) => JSON.stringify(command) + '\n').join(''));
  }

  async function readback() {
    const lines = await readFile(path.join(dir, 'peer-out.jsonl'), 'utf8');
    return lines.trim().split('\n').filter(Boolean).map((line) => JSON.parse(line));
  }

  async function status(key, expected) {
    return until(async () => {
      const result = await request(key, 'status');
      return result.status === expected && result;
    });
  }

  return { base, request, subscribe, status, peer, readback, stop, sensitive };
}

test('production entry requires a strong token, listens on loopback and drains on SIGINT', async (t) => {
  const resources = await directory(t);
  const { dir } = resources;
  for (const override of [
    { WHATSAPP_GATEWAY_TOKEN: '' },
    { WHATSAPP_GATEWAY_TOKEN: 'short' },
    { WHATSAPP_GATEWAY_HOST: '0.0.0.0' },
  ]) {
    journal('reserve-whatsapp-invalid-start', { dir, host: '127.0.0.1', port: 0 });
    const child = spawn(process.execPath, ['index.js'], {
      env: { WHATSAPP_GATEWAY_PORT: '0', WHATSAPP_GATEWAY_TOKEN: token,
        WHATSAPP_GATEWAY_DATA_DIR: dir, ...override },
      timeout: 5000,
    });
    assert.deepEqual(await once(child, 'close'), [1, null]);
    journal('whatsapp-invalid-start-closed', { dir, pid: child.pid, exit: child.exitCode });
  }
  const app = await launch(resources, false);
  // No valid start is ever sent to the production transport.
  await app.request(A, 'start', {}, 401, '');
  await app.request(A, 'status', undefined, 404);
  await app.stop('SIGINT');
  assert.deepEqual(await readdir(dir), []);
});

test('HTTP and WS require exact scope before allocating state, including binding changes', async (t) => {
  const resources = await directory(t);
  const { dir } = resources;
  const app = await launch(resources);
  const { request, subscribe, peer, status } = app;
  for (const auth of ['', 'Bearer ' + token, authorization(B), authorization(C)]) {
    await request(A, 'start', {}, 401, auth);
    await subscribe(A, 0, 401, auth);
  }
  await subscribe(A, 0, 404);
  await request(A, 'start', { account_id: 'override' }, 400);
  await request(A, 'start', '{', 400);
  await request(A, 'start', 'x'.repeat(70000), 400);
  await request('%2f' + A, 'start', {}, 404);
  await request(A, 'status?token=bad', undefined, 404);
  await assert.rejects(stat(path.join(dir, A)), { code: 'ENOENT' });
  await Promise.all([request(A, 'start', {}), request(A, 'start', {}), request(B, 'start', {})]);
  const qrA = await status(A, 'qr');
  const qrB = await status(B, 'qr');
  assert.ok(qrA.qr_data_url.startsWith('data:image/png;base64,iVBOR'));
  assert.ok(qrA.qr_data_url !== qrB.qr_data_url);
  assert.equal(qrA.qr_expires_at - qrA.qr_updated_at, 20);
  for (const action of ['status', 'stop', 'send']) {
    await request(A, action, action === 'status' ? undefined : {}, 401, authorization(B));
  }
  await subscribe(A, 0, 401, authorization(B));
  await subscribe(A, -1, 404);
  const a = await subscribe(A);
  const b = await subscribe(B);
  const pong = once(a.client, 'pong');
  a.client.ping('pulse');
  assert.equal((await pong)[0].toString(), 'pulse');
  await request(A, 'send', { chat_id: chat, text }, 409);
  await peer({ ...message, key: A }, { op: 'open', key: A }, { ...message, key: A });
  await status(A, 'connected');
  await until(() => a.events().length === 1);
  assert.equal(b.events().length, 0);
  assert.equal((await status(B, 'qr')).event_cursor, 0);
  const closed = once(a.client, 'close');
  await request(A, 'stop', {});
  assert.equal((await closed)[0], 1001);
  await request(A, 'status', undefined, 404);
  await status(B, 'qr');
  await request(B, 'stop', {});
  await app.stop();
});

test('QR expires, rotates, cannot reappear after login and is cleared on stop', async (t) => {
  const resources = await directory(t);
  const app = await launch(resources, true, { N_QR_MS: '500' });
  await app.request(A, 'start', {});
  const first = await app.status(A, 'qr');
  await app.status(A, 'expired');
  const second = await app.status(A, 'qr');
  assert.ok(first.qr_data_url !== second.qr_data_url);
  await app.peer({ op: 'qr' }, { op: 'open' });
  await app.status(A, 'connected');
  await delay(600);
  assert.equal((await app.request(A, 'status')).status, 'connected');
  await app.request(A, 'stop', {});
  await app.request(A, 'status', undefined, 404);
  await app.stop();
});

test('live messages, per-chat dedupe, resume cursor, quoted replies and send failures', async (t) => {
  const resources = await directory(t);
  const app = await launch(resources);
  const { request, subscribe, peer, status, readback } = app;
  await request(A, 'start', {});
  await status(A, 'qr');
  const stream = await subscribe(A);
  const group = '10000000002-123@g.us';
  const participant = '10000000003@lid';
  const extra = { ...message, id: 'second-id', text: 'answer with Unicode 👋' };
  await peer(
    { op: 'open' }, { ...message, fromMe: true }, { ...message, type: 'append' },
    { ...message, chat: 'status@broadcast' }, { ...message, chat: '123@newsletter' },
    { ...message, chat: group }, { ...message, text: 123 }, { ...message, text: ' ' },
    { ...message, id: null }, message, message,
    { ...message, chat: group, participant, message: { extendedTextMessage: { text: 'group text' } } },
    extra,
  );
  await until(() => stream.events().length >= 3);
  const snapshot = await status(A, 'connected');
  assert.equal(snapshot.event_cursor, 3);
  assert.equal(snapshot.event_queue_size, 3);
  const [dm, room] = stream.events().map((frame) => frame.data);
  assert.deepEqual(dm, {
    kind: 'message', seq: 1, chat_id: chat, chat_type: 'dm', sender_id: chat, message_id: id, text,
  });
  assert.deepEqual(room, {
    kind: 'message', seq: 2, chat_id: group, chat_type: 'group', sender_id: participant,
    message_id: id, text: 'group text',
  });
  stream.client.close();
  const resumed = await subscribe(A, 1);
  await until(() => resumed.events().length === 2);
  assert.deepEqual(resumed.events().map((event) => event.data.seq), [2, 3]);
  await peer(extra, { ...message, id: 'new-id' });
  await until(() => resumed.events().length === 3);
  assert.deepEqual(resumed.events().map((event) => event.data.seq), [2, 3, 4]);

  const reply = { chat_id: chat, text, reply_to_message_id: id };
  await request(A, 'send', { ...reply, session_key: B }, 400);
  await request(A, 'send', { ...reply, text: '' }, 400);
  await request(A, 'send', { ...reply, chat_id: 'anything' }, 400);
  await request(A, 'send', { ...reply, chat_id: group, reply_to_message_id: extra.id }, 409);
  await peer({ op: 'failSend' });
  await until(async () => (await readback()).some((row) => row.op === 'failSend'));
  await request(A, 'send', reply, 502);
  assert.equal((await readback()).filter((row) => row.op === 'sent').length, 0);
  await request(A, 'send', reply);
  await request(A, 'send', { chat_id: '+1 000 000 0001', text: 'next' });
  assert.deepEqual((await readback()).filter((row) => row.op === 'sent'), [
    { op: 'sent', chat_sha256: hash(chat), text_sha256: hash(text), reply_sha256: hash(id) },
    { op: 'sent', chat_sha256: hash(chat), text_sha256: hash('next'), reply_sha256: null },
  ]);
  await app.stop();
});

test('credentials survive SIGTERM and explicit stop, disconnect resumes, logout requires fresh QR',
  { timeout: 35000 }, async (t) => {
    const resources = await directory(t);
    const { dir } = resources;
    let app = await launch(resources);
    await app.request(A, 'start', {});
    const qr = await app.status(A, 'qr');
    await app.peer({ op: 'pair' });
    await app.status(A, 'disconnected');
    await app.status(A, 'connected');
    await app.stop();

    const creds = path.join(dir, A, 'creds.json');
    assert.equal((await stat(path.join(dir, A))).mode & 0o777, 0o700);
    assert.equal((await stat(creds)).mode & 0o777, 0o600);
    const original = JSON.parse(await readFile(creds, 'utf8'));
    assert.ok(original.registered && original.me?.id && original.advSecretKey);
    app = await launch(resources);
    app.sensitive.push(original.advSecretKey);
    await app.request(A, 'start', {});
    assert.equal((await app.status(A, 'connected')).auth_registered, true);
    await app.request(A, 'stop', {});
    assert.ok(JSON.parse(await readFile(creds, 'utf8')).advSecretKey === original.advSecretKey);
    await app.request(C, 'start', {});
    assert.equal((await app.status(C, 'qr')).auth_registered, false);
    await app.request(C, 'stop', {});
    await app.request(A, 'start', {});
    await app.status(A, 'connected');
    const stream = await app.subscribe(A);
    await app.peer(message, { op: 'disconnect' });
    const offline = await app.status(A, 'disconnected');
    assert.equal(offline.last_error, 'disconnected');
    assert.equal(offline.event_cursor, 1);
    await app.status(A, 'connected');
    await app.peer(message, { ...message, id: 'second' });
    await until(() => stream.events().length === 2);
    assert.equal((await app.request(A, 'status')).event_cursor, 2);

    await app.peer({ op: 'logout' });
    const loggedOut = await app.status(A, 'error');
    assert.equal(loggedOut.last_error, 'logged_out');
    assert.equal(loggedOut.auth_registered, false);
    assert.equal(loggedOut.event_queue_size, 0);
    const fresh = await app.status(A, 'qr');
    await assert.rejects(stat(creds), { code: 'ENOENT' });
    assert.ok(fresh.qr_data_url !== qr.qr_data_url);
    await app.peer({ op: 'open' });
    await app.status(A, 'connected');
    await app.request(A, 'send', { chat_id: chat, text, reply_to_message_id: id }, 409);
    await app.peer({ op: 'disconnect' });
    await app.status(A, 'disconnected');
    await app.request(A, 'stop', {});
    const previousCount = (await app.readback()).length;
    await delay(3200);
    await app.request(A, 'status', undefined, 404);
    assert.equal((await app.readback()).length, previousCount);
    assert.ok(JSON.parse(await readFile(creds, 'utf8')).advSecretKey !== original.advSecretKey);
    await app.stop();
  });

test('unsafe paths, malformed credentials and storage errors fail closed without logging secrets', async (t) => {
  const resources = await directory(t);
  const { dir } = resources;
  const app = await launch(resources);
  const target = path.join(dir, B);
  const link = path.join(dir, A);
  await mkdir(target, { mode: 0o700 });
  await symlink(target, link, 'dir');
  await app.request(A, 'start', {}, 500);
  assert.deepEqual(await readdir(target), []);
  await rm(link);
  await mkdir(link, { mode: 0o700 });
  await symlink(path.join(target, 'creds.json'), path.join(link, 'creds.json'));
  await app.request(A, 'start', {}, 500);
  await rm(path.join(link, 'creds.json'));
  await chmod(link, 0o755);
  await app.request(A, 'start', {}, 500);
  await chmod(link, 0o700);
  await writeFile(path.join(link, 'creds.json'), 'invalid-' + token, { mode: 0o600 });
  await app.request(A, 'start', {}, 500);
  assert.ok((await readFile(path.join(link, 'creds.json'), 'utf8')) === 'invalid-' + token);
  await writeFile(path.join(link, 'creds.json'), '{"registered":true}');
  await app.request(A, 'start', {}, 500);
  await rm(path.join(link, 'creds.json'));
  await app.request(A, 'start', {});
  await app.status(A, 'qr');
  await mkdir(path.join(link, 'creds.json'));
  await app.peer({ op: 'open' });
  const err = await app.status(A, 'error');
  assert.equal(err.last_error, 'storage_failed');
  await app.request(A, 'stop', {}, 500);
  await app.request(A, 'status', undefined, 404);
  await app.stop();
});
