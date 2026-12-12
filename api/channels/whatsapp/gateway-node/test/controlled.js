// Standalone synthetic peer. Never load it from the production entry point.
import { createHash, randomUUID } from 'node:crypto';
import { EventEmitter } from 'node:events';
import { appendFileSync, readFileSync, writeFileSync } from 'node:fs';
import net from 'node:net';
import path from 'node:path';
import { DisconnectReason } from 'baileys';
import { runGateway } from '../index.js';

const dir = process.env.WHATSAPP_GATEWAY_DATA_DIR;
const qrMs = Number(process.env.N_QR_MS || 20000);
if (!dir || !Number.isInteger(qrMs) || qrMs < 100 || qrMs > 60000) {
  throw new Error('Specify a private test directory and a valid QR lifetime');
}
const input = path.join(dir, 'peer-in.jsonl');
const output = path.join(dir, 'peer-out.jsonl');
const peers = new Map();
const hash = (value) => createHash('sha256').update(value).digest('hex');
const record = (info) => appendFileSync(output, JSON.stringify(info) + '\n');

// The fixture accepts local HTTP/WS only. Even a new version check must fail the test.
net.Socket.prototype.connect = globalThis.fetch = () => {
  process.stderr.write('Unexpected outbound connection\n');
  process.exit(2);
};

function controlledSocket({ auth, logger, qrTimeout }, key) {
  const ev = new EventEmitter();
  let timer;
  let failSend = false;
  let online = false;
  function end() {
    clearTimeout(timer);
    peers.delete(key);
  }

  function command({ op, id, chat, participant, text, fromMe, type, message }) {
    if (op === 'qr') {
      clearTimeout(timer);
      ev.emit('connection.update', { qr: 'synthetic-only-' + randomUUID() });
      timer = setTimeout(() => command({ op: 'qr' }), qrTimeout + 500);
    } else if (op === 'open' || op === 'pair') {
      clearTimeout(timer);
      online = op === 'open';
      auth.creds.registered = online;
      auth.creds.me = { id: '10000000000@s.whatsapp.net', name: 'Synthetic' };
      ev.emit('creds.update', auth.creds);
      if (online) {
        ev.emit('connection.update', { connection: 'open' });
      } else {
        // Initial pairing populates me before the required socket restart.
        ev.emit('connection.update', { isNewLogin: true });
        end();
        const error = { output: { statusCode: DisconnectReason.restartRequired } };
        ev.emit('connection.update', { connection: 'close', lastDisconnect: { error } });
      }
    } else if (op === 'message') {
      logger.info({ message, text, chat }, 'unredacted synthetic peer diagnostic');
      ev.emit('messages.upsert', {
        type: type ?? 'notify',
        messages: [{
          key: { remoteJid: chat, participant, id, fromMe },
          message: message ?? { conversation: text },
          pushName: 'synthetic-private-name',
        }],
      });
    } else if (op === 'failSend') {
      failSend = true;
    } else if (op === 'disconnect' || op === 'logout') {
      end();
      const statusCode = op === 'logout' ? DisconnectReason.loggedOut : DisconnectReason.connectionLost;
      const error = { message: 'sensitive-peer-error-' + key, output: { statusCode } };
      ev.emit('connection.update', { connection: 'close', lastDisconnect: { error } });
      // Late callbacks from a dead socket must not revive a session or save credentials.
      setImmediate(() => {
        ev.emit('connection.update', { connection: 'open' });
        ev.emit('creds.update', auth.creds);
      });
    } else {
      throw new Error('unknown test command');
    }
    record({ op, accepted: true });
  }

  peers.set(key, command);
  setImmediate(() => {
    if (peers.get(key) === command) command({ op: auth.creds.me?.id ? 'open' : 'qr' });
  });
  return {
    ev,
    end,
    async sendMessage(jid, { text }, { quoted }) {
      if (!online || failSend) {
        failSend = false;
        throw new Error('sensitive-send-error-' + text);
      }
      record({
        op: 'sent',
        chat_sha256: hash(jid),
        text_sha256: hash(text),
        reply_sha256: quoted ? hash(quoted.key.id) : null,
      });
      return { key: { id: randomUUID() }, message: { conversation: text } };
    },
  };
}

const server = await runGateway(controlledSocket, qrMs);
writeFileSync(input, '', { mode: 0o600 });
writeFileSync(output, '', { mode: 0o600 });
let offset = 0;
const poll = setInterval(() => {
  const data = readFileSync(input, 'utf8');
  const end = data.lastIndexOf('\n') + 1;
  if (end <= offset) return;
  const lines = data.slice(offset, end).trim().split('\n');
  offset = end;
  for (const line of lines) {
    try {
      const command = JSON.parse(line);
      const peer = command.key ? peers.get(command.key) :
        peers.size === 1 ? peers.values().next().value : null;
      if (!peer) throw new Error('ambiguous test command');
      peer(command);
    } catch {
      record({ op: 'rejected', accepted: false });
    }
  }
}, 25);
poll.unref();
server.on('close', () => clearInterval(poll));
