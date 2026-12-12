import crypto from 'node:crypto';
import { lstat, mkdir, readdir, readFile, rm } from 'node:fs/promises';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';

import makeWASocket, {
  Browsers,
  DisconnectReason,
  useMultiFileAuthState,
} from 'baileys';
import pino from 'pino';
import QRCode from 'qrcode';
import { WebSocket, WebSocketServer } from 'ws';

const PORT = Number(process.env.WHATSAPP_GATEWAY_PORT || '3005');
const HOST = process.env.WHATSAPP_GATEWAY_HOST || '127.0.0.1';
const AUTH_TOKEN = process.env.WHATSAPP_GATEWAY_TOKEN || '';
const DATA_DIR = process.env.WHATSAPP_GATEWAY_DATA_DIR ||
  path.join(os.homedir(), '.multirag', 'whatsapp-gateway');
const logger = pino({ level: 'silent' });
const MAX_BODY = 64 * 1024;
const MAX_TEXT = 32768;
const USER_JID = /^\d+(?::\d+)?@(s\.whatsapp\.net|lid)$/;
const GROUP_JID = /^\d+(?:-\d+)?@g\.us$/;

function now() {
  return Date.now() / 1000;
}

function normalizeJid(chatId) {
  if (typeof chatId !== 'string' || chatId.length > 128) return '';
  const raw = chatId.trim();
  if (USER_JID.test(raw) || GROUP_JID.test(raw)) return raw;
  if (!/^\+?[\d ()-]+$/.test(raw)) return '';
  const digits = raw.replace(/\D/g, '');
  return digits ? digits + '@s.whatsapp.net' : '';
}

function detectChatType(jid) {
  if (GROUP_JID.test(jid)) return 'group';
  if (USER_JID.test(jid)) return 'dm';
  return null;
}

function extractText(message) {
  const text = message?.conversation ||
    message?.extendedTextMessage?.text ||
    message?.imageMessage?.caption ||
    message?.videoMessage?.caption ||
    message?.documentMessage?.caption ||
    message?.buttonsResponseMessage?.selectedButtonId ||
    message?.listResponseMessage?.title;
  return typeof text === 'string' && text.length <= MAX_TEXT ? text.trim() : '';
}

function safeMessageKey(message) {
  const { remoteJid, fromMe, id, participant } = message?.key || {};
  if (fromMe || typeof id !== 'string' || !id.trim() || id.length > 256 ||
      typeof remoteJid !== 'string' || remoteJid.length > 128) return null;
  const type = detectChatType(remoteJid);
  if (!type || (type === 'group' && (typeof participant !== 'string' ||
      participant.length > 128 || !USER_JID.test(participant)))) return null;
  return { remoteJid, id, type, sender: type === 'group' ? participant : remoteJid };
}

function sendWsText(socket, payload) {
  if (socket.readyState !== WebSocket.OPEN) return;
  if (socket.bufferedAmount > 4 * 1024 * 1024) return socket.terminate();
  socket.send(JSON.stringify(payload));
}

function isAuthorized(req, sessionKey) {
  const auth = req.headers.authorization;
  if (req.headers.origin || !/^Bearer [a-f0-9]{64}$/.test(auth)) return false;
  const expected = crypto.createHmac('sha256', AUTH_TOKEN).update(sessionKey).digest();
  return crypto.timingSafeEqual(expected, Buffer.from(auth.slice(7), 'hex'));
}

async function privateDirectory(dir) {
  await mkdir(dir, { recursive: true, mode: 0o700 });
  const stat = await lstat(dir);
  if (!stat.isDirectory() || (process.getuid &&
      (stat.uid !== process.getuid() || (stat.mode & 0o077)))) {
    throw new Error('unsafe data directory');
  }
}

class WhatsAppSession {
  constructor(sessionKey, makeSocket, qrMs) {
    this.sessionKey = sessionKey;
    this.sessionDir = path.join(DATA_DIR, sessionKey);
    this.makeSocket = makeSocket;
    this.qrMs = qrMs;
    this.qrTimer = null;
    this.qrRevision = 0;
    this.status = 'stopped';
    this.lastError = '';
    this.qrDataUrl = '';
    this.qrUpdatedAt = 0;
    this.connectedAt = 0;
    this.authRegistered = false;
    this.lastSnapshotAt = 0;
    this.eventSeq = 0;
    this.events = [];
    this.messageStore = new Map();
    this.sentMessages = new Map();
    this.sock = null;
    this.persistence = Promise.resolve();
    this.starting = null;
    this.stopping = false;
    this.restartTimer = null;
    this.subscribers = new Set();
  }

  addSubscriber(socket, afterSeq) {
    this.subscribers.add(socket);
    socket.on('close', () => this.subscribers.delete(socket));
    socket.on('error', () => socket.terminate());
    socket.on('message', () => socket.close(1008));
    sendWsText(socket, { type: 'snapshot', data: this.snapshot() });
    for (const event of this.listEvents(afterSeq).items) {
      sendWsText(socket, { type: 'event', data: event });
    }
  }

  broadcast(message) {
    for (const socket of this.subscribers) sendWsText(socket, message);
  }

  snapshot() {
    const expires = this.qrUpdatedAt + this.qrMs / 1000;
    const valid = this.status === 'qr' && now() < expires;
    return {
      session_key: this.sessionKey,
      status: this.status === 'qr' && !valid ? 'expired' : this.status,
      last_error: this.lastError || null,
      qr_data_url: valid ? this.qrDataUrl : null,
      qr_updated_at: valid ? this.qrUpdatedAt : null,
      qr_expires_at: valid ? expires : null,
      connected_at: this.connectedAt || null,
      auth_registered: this.authRegistered,
      last_snapshot_at: this.lastSnapshotAt || null,
      event_cursor: this.eventSeq,
      event_queue_size: this.events.length,
    };
  }

  setStatus(status, error = '') {
    this.status = status;
    this.lastError = error;
    if (status !== 'qr') {
      clearTimeout(this.qrTimer);
      this.qrRevision++;
      this.qrDataUrl = '';
      this.qrUpdatedAt = 0;
    }
    if (status !== 'connected') this.connectedAt = 0;
    this.lastSnapshotAt = now();
    this.broadcast({ type: 'snapshot', data: this.snapshot() });
  }

  listEvents(afterSeq) {
    return {
      next_cursor: this.eventSeq,
      items: this.events.filter((event) => event.seq > afterSeq),
    };
  }

  async start() {
    if (this.starting) return this.starting;
    if (this.sock || this.stopping) return;
    clearTimeout(this.restartTimer);
    this.starting = this._start().catch((error) => {
      this.setStatus('error', 'startup_failed');
      throw error;
    }).finally(() => {
      this.starting = null;
    });
    return this.starting;
  }

  async _start() {
    this.setStatus('connecting');
    await this.persistence;
    await privateDirectory(this.sessionDir);
    // Baileys follows file symlinks and treats unreadable credentials as a new account.
    const entries = await readdir(this.sessionDir, { withFileTypes: true });
    if (entries.some((entry) => !entry.isFile())) throw new Error('unsafe session');
    const { state, saveCreds } = await useMultiFileAuthState(this.sessionDir);
    if (entries.some((entry) => entry.name === 'creds.json')) {
      // A read error inside useMultiFileAuthState silently generates fresh keys.
      const saved = JSON.parse(await readFile(path.join(this.sessionDir, 'creds.json'), 'utf8'));
      const creds = state.creds;
      if (!creds.advSecretKey || saved.advSecretKey !== creds.advSecretKey ||
          !Buffer.isBuffer(creds.noiseKey?.private) || !Buffer.isBuffer(creds.signedIdentityKey?.private) ||
          !Buffer.isBuffer(creds.signedPreKey?.keyPair?.private) || (creds.registered && !creds.me?.id)) {
        throw new Error('invalid credentials');
      }
    }
    if (this.stopping) return;
    this.authRegistered = Boolean(state.creds.me?.id || state.creds.registered);
    const sock = this.makeSocket({
      auth: state,
      logger,
      browser: Browsers.ubuntu('MultiRAG'),
      qrTimeout: this.qrMs,
      markOnlineOnConnect: false,
      syncFullHistory: false,
      // Baileys uses this for outbound retries, never quote a received message as our own.
      getMessage: async (key) => this.sock === sock
        ? this.sentMessages.get(key.remoteJid + ':' + key.id)
        : undefined,
    }, this.sessionKey);
    this.sock = sock;
    sock.ev.on('creds.update', () => {
      if (this.sock !== sock) return;
      this.persistence = this.persistence.then(saveCreds);
      this.persistence.catch(() => this.fail(sock, 'storage_failed'));
    });
    sock.ev.on('connection.update', (update) => {
      if (this.sock !== sock) return;
      this._handleConnectionUpdate(update).catch(() => this.fail(sock, 'connection_failed'));
    });
    sock.ev.on('messages.upsert', (update) => {
      if (this.sock === sock && this.status === 'connected') this._handleMessagesUpsert(update);
    });
  }

  fail(sock, code) {
    if (this.sock !== sock) return;
    this.sock = null;
    this.setStatus('error', code);
    Promise.resolve(sock.end()).catch(() => this.setStatus('error', 'stop_failed'));
  }

  async _handleConnectionUpdate(update) {
    if (update.connection === 'close') {
      const reason = update.lastDisconnect?.error?.output?.statusCode;
      const loggedOut = reason === DisconnectReason.loggedOut;
      this.sock = null;
      if (loggedOut) {
        this.authRegistered = false;
        this.events = [];
        this.messageStore.clear();
        this.sentMessages.clear();
        // Finish prior credential writes before removing the invalid login.
        this.persistence = this.persistence.then(() => rm(this.sessionDir, { recursive: true }));
        this.persistence.catch(() => this.setStatus('error', 'storage_failed'));
      }
      this.setStatus(loggedOut ? 'error' : 'disconnected', loggedOut ? 'logged_out' : 'disconnected');
      if (!this.stopping) {
        this.restartTimer = setTimeout(() => {
          this.start().catch(() => process.stderr.write('WhatsApp restart failed\n'));
        }, 3000);
      }
      return;
    }

    if (update.connection === 'open') {
      this.authRegistered = true;
      this.connectedAt = now();
      this.setStatus('connected');
      return;
    }
    if (update.isNewLogin) {
      this.setStatus('connecting');
      return;
    }
    if (update.qr && this.status !== 'connected') {
      if (this.status === 'qr') this.setStatus('expired');
      const revision = ++this.qrRevision;
      const issued = now();
      const data = await QRCode.toDataURL(update.qr, {
        errorCorrectionLevel: 'M', margin: 4, scale: 8,
      });
      // Rendering can finish after a newer QR, login, socket close or stop.
      if (revision !== this.qrRevision) return;
      const remaining = this.qrMs - (now() - issued) * 1000;
      if (remaining <= 0) return this.setStatus('expired');
      this.qrUpdatedAt = issued;
      this.qrDataUrl = data;
      this.setStatus('qr');
      this.qrTimer = setTimeout(() => this.setStatus('expired'), remaining);
    }
  }

  _handleMessagesUpsert(update) {
    if (update?.type !== 'notify' || !Array.isArray(update.messages)) return;
    for (const message of update.messages) {
      const key = safeMessageKey(message);
      if (!key) continue;
      const text = extractText(message.message);
      const ref = key.remoteJid + ':' + key.id;
      if (!text || this.messageStore.has(ref)) continue;
      const event = {
        seq: ++this.eventSeq,
        kind: 'message',
        message_id: key.id,
        chat_id: key.remoteJid,
        chat_type: key.type,
        sender_id: key.sender,
        text,
      };
      this.events.push(event);
      this.messageStore.set(ref, message);
      this.broadcast({ type: 'event', data: event });
      if (this.events.length > 1000) {
        for (const old of this.events.splice(0, this.events.length - 500)) {
          this.messageStore.delete(old.chat_id + ':' + old.message_id);
        }
      }
      this.lastSnapshotAt = now();
    }
  }

  async send(payload) {
    if (!this.sock || this.status !== 'connected') return 409;
    const jid = normalizeJid(payload.chat_id);
    const { text, reply_to_message_id: reply } = payload;
    if (!jid || typeof text !== 'string' || !text.trim() || text.length > MAX_TEXT ||
        (reply != null && typeof reply !== 'string')) return 400;
    const options = {};
    if (reply) {
      options.quoted = this.messageStore.get(jid + ':' + reply);
      if (!options.quoted) return 409;
    }
    const sock = this.sock;
    const sent = await sock.sendMessage(jid, { text, linkPreview: null }, options);
    if (!sent?.key?.id) return 502;
    if (sock === this.sock && sent.message) {
      this.sentMessages.set(jid + ':' + sent.key.id, sent.message);
      if (this.sentMessages.size > 500) this.sentMessages.delete(this.sentMessages.keys().next().value);
    }
    this.lastSnapshotAt = now();
    return 200;
  }

  async stop() {
    this.stopping = true;
    clearTimeout(this.restartTimer);
    const sock = this.sock;
    this.sock = null;
    this.authRegistered = false;
    this.events = [];
    this.messageStore.clear();
    this.sentMessages.clear();
    this.setStatus('stopped');
    for (const socket of this.subscribers) socket.close(1001);
    this.subscribers.clear();
    const results = await Promise.allSettled([this.starting, this.persistence, sock?.end()]);
    if (results.some((result) => result.status === 'rejected')) throw new Error('stop failed');
  }
}

async function readBody(req) {
  const chunks = [];
  let size = 0;
  for await (const chunk of req.iterator({ destroyOnReturn: false })) {
    size += chunk.length;
    if (size > MAX_BODY) {
      req.resume();
      return null;
    }
    chunks.push(chunk);
  }
  if (!size) return {};
  try {
    const value = JSON.parse(Buffer.concat(chunks).toString('utf8'));
    return value && typeof value === 'object' && !Array.isArray(value) ? value : null;
  } catch {
    return null;
  }
}

function sendJson(res, statusCode, payload) {
  const body = JSON.stringify(payload);
  res.writeHead(statusCode, {
    'cache-control': 'no-store',
    'content-type': 'application/json; charset=utf-8',
    'content-length': Buffer.byteLength(body),
  });
  res.end(body);
}

function sendError(res, statusCode) {
  sendJson(res, statusCode, { code: statusCode, message: http.STATUS_CODES[statusCode], data: null });
}

// A separate test entry point injects only the external socket and QR clock.
export async function runGateway(makeSocket = makeWASocket, qrMs = 20000) {
  // libsignal can print session records directly, independently of the Baileys logger.
  for (const method of ['log', 'debug', 'info', 'warn', 'error']) {
    console[method] = () => process.stderr.write('WhatsApp transport diagnostic suppressed\n');
  }
  process.umask(0o077);
  if (!/^[!-~]{32,}$/.test(AUTH_TOKEN) || !['127.0.0.1', '::1'].includes(HOST) ||
      !Number.isInteger(PORT) || PORT < 0 || PORT > 65535) {
    throw new Error('invalid gateway configuration');
  }
  await privateDirectory(DATA_DIR);
  const sessions = new Map();
  let closing = false;
  const ws = new WebSocketServer({ noServer: true, maxPayload: 1024, perMessageDeflate: false });

  function getSession(key) {
    let session = sessions.get(key);
    if (!session) {
      session = new WhatsAppSession(key, makeSocket, qrMs);
      sessions.set(key, session);
    }
    return session;
  }

  function getExistingSession(key) {
    return sessions.get(key) || null;
  }

  const server = http.createServer(async (req, res) => {
    try {
      if (closing) return sendError(res, 503);
      if (req.method === 'GET' && req.url === '/health') return sendJson(res, 200, { ok: true });
      const parts = /^\/whatsapp\/([0-9a-f]{64})\/(start|stop|status|send)$/.exec(req.url);
      if (!parts) return sendError(res, 404);
      const [, key, action] = parts;
      if (!isAuthorized(req, key)) return sendError(res, 401);
      if (req.method !== (action === 'status' ? 'GET' : 'POST')) return sendError(res, 405);

      const body = action === 'status' ? {} : await readBody(req);
      const allowed = action === 'send' ? ['chat_id', 'text', 'reply_to_message_id'] : [];
      if (!body || Object.keys(body).some((field) => !allowed.includes(field))) return sendError(res, 400);
      if (closing) return sendError(res, 503);
      const session = action === 'start' ? getSession(key) : getExistingSession(key);
      if (!session) return sendError(res, 404);
      if (session.stopping) return sendError(res, 409);

      let data = true;
      if (action === 'start' || action === 'status') {
        if (action === 'start') await session.start();
        if (session.stopping) return sendError(res, 409);
        data = session.snapshot();
      } else if (action === 'send') {
        const result = await session.send(body).catch(() => 502);
        if (result !== 200) return sendError(res, result);
      } else {
        try {
          await session.stop();
        } finally {
          sessions.delete(key);
        }
      }
      return sendJson(res, 200, { code: 0, message: '', data });
    } catch {
      process.stderr.write('WhatsApp request failed\n');
      return sendError(res, 500);
    }
  });

  server.on('upgrade', (req, socket, head) => {
    socket.on('error', () => socket.destroy());
    const reject = (status) => socket.end('HTTP/1.1 ' + status + ' ' +
      http.STATUS_CODES[status] + '\r\nConnection: close\r\nContent-Length: 0\r\n\r\n');
    const parts = /^\/whatsapp\/([0-9a-f]{64})\/events\/ws(?:\?after=(\d+))?$/.exec(req.url);
    if (!parts || closing) return reject(404);
    const [, key, cursor] = parts;
    if (!isAuthorized(req, key)) return reject(401);
    const session = getExistingSession(key);
    if (!session || session.stopping) return reject(404);
    const after = Number(cursor || 0);
    if (!Number.isSafeInteger(after)) return reject(400);
    ws.handleUpgrade(req, socket, head, (client) => {
      session.addSubscriber(client, after > session.eventSeq ? 0 : after);
    });
  });

  async function shutdown() {
    if (closing) return;
    closing = true;
    const timeout = setTimeout(() => process.exit(1), 8000);
    timeout.unref();
    server.close();
    server.closeAllConnections();
    for (const client of ws.clients) client.terminate();
    const results = await Promise.allSettled([...sessions.values()].map((session) => session.stop()));
    sessions.clear();
    ws.close();
    if (results.some((result) => result.status === 'rejected')) {
      process.stderr.write('WhatsApp shutdown failed\n');
      process.exitCode = 1;
    }
  }

  process.on('SIGTERM', shutdown);
  process.on('SIGINT', shutdown);
  server.on('error', () => {
    process.stderr.write('WhatsApp listener failed\n');
    process.exitCode = 1;
    void shutdown();
  });
  server.listen(PORT, HOST, () => {
    process.stdout.write('WhatsApp gateway listening on port ' + server.address().port + '\n');
  });
  return server;
}

if (process.argv[1] && path.resolve(process.argv[1]) === import.meta.filename) {
  runGateway().catch(() => {
    process.stderr.write('WhatsApp gateway startup failed\n');
    process.exitCode = 1;
  });
}
