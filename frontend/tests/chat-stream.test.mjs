import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { createServer } from 'node:http';
import { after, before, test } from 'node:test';
import { createChatEventParser, requestChatStream } from '../src/chat-stream.js';

const require = createRequire(import.meta.url);
const { JSDOM } = require('jsdom');
const frame = (value, newline = '\n') => `data: ${JSON.stringify(value)}${newline}${newline}`;

test('SSE parses fragmented LF, CRLF and CR, multiline data and final unterminated event', () => {
  for (const newline of ['\n', '\r\n', '\r']) {
    const events = [];
    const parser = createChatEventParser(e => events.push(e));
    const text = `: heartbeat${newline}${newline}`
      + `event: message${newline}data: {"type":"token",${newline}data: "text":"Надбавка — 12% 🦊"}${newline}${newline}`
      + 'data: {"type":"done"}';
    for (const char of text) parser.push(char);
    parser.push('', true);
    assert.deepEqual(events, [{ type: 'token', text: 'Надбавка — 12% 🦊' }, { type: 'done' }]);
    assert.equal(parser.done, true);
  }
});

test('invalid JSON and UI callback errors are reported instead of swallowed', () => {
  const parser = createChatEventParser(() => {});
  assert.throws(() => parser.push('data: broken\n\n'), /некорректное событие/);
  const error = new Error('UI failed');
  const brokenUI = createChatEventParser(() => { throw error; });
  assert.throws(() => brokenUI.push(frame({ type: 'token', text: 'Ответ' })), e => e === error);
});

let server, dom, base;
let lastRequest;
before(async () => {
  server = createServer(async (req, res) => {
    let body = '';
    for await (const chunk of req) body += chunk;
    lastRequest = { method: req.method, headers: req.headers, body: JSON.parse(body) };
    if (req.url === '/http-error') {
      res.writeHead(503).end('Сервер занят');
      return;
    }
    res.writeHead(200, { 'Content-Type': 'text/event-stream; charset=utf-8' });
    res.write(': connected\n\n');
    if (req.url === '/abort') return;
    if (req.url === '/broken-json') { res.end('data: broken\n\n'); return; }
    res.write(frame({ type: 'tool', name: 'search_documents', args: {} }, '\r\n'));
    // UTF-8 bytes may be split anywhere by the network.
    const token = Buffer.from(frame({ type: 'token', text: 'Надбавка — 12% 🦊 [1]' }, '\r\n'));
    for (const byte of token) res.write(Buffer.from([byte]));
    if (req.url === '/missing-done') { res.end(); return; }
    res.write(frame({ type: 'sources', items: [{ n: 1, document: 'Положение' }] }));
    res.end(frame({ type: 'done' }));
  });
  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', resolve);
  });
  base = `http://127.0.0.1:${server.address().port}`;
  dom = new JSDOM('', { url: base });
  globalThis.XMLHttpRequest = dom.window.XMLHttpRequest;
  dom.window.document.cookie = 'rag_session=test-session; SameSite=Strict';
});
after(async () => {
  dom?.window.close();
  if (server) {
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
});

test('real XHR sends POST, preserves session and renders full SSE without TextDecoderStream', async () => {
  const events = [];
  const body = { messages: [{ role: 'user', content: 'Надбавка?' }], model: 'technical-model-id' };
  await requestChatStream(base + '/chat', body, e => events.push(e));
  assert.equal(lastRequest.method, 'POST');
  assert.equal(lastRequest.headers.accept, 'text/event-stream');
  assert.match(lastRequest.headers.cookie, /rag_session=test-session/);
  assert.deepEqual(lastRequest.body, body);
  assert.deepEqual(events.map(e => e.type), ['tool', 'token', 'sources', 'done']);
  assert.equal(events[1].text, 'Надбавка — 12% 🦊 [1]');
});

test('an incomplete response is not accepted as a complete answer', async () => {
  const events = [];
  await assert.rejects(requestChatStream(base + '/missing-done', {}, e => events.push(e)), /без события done/);
  assert.ok(events.some(e => e.type === 'token'), 'Partial answer is retained');
});

test('HTTP and parser errors remain visible', async () => {
  await assert.rejects(requestChatStream(base + '/http-error', {}, () => {}), /503.*Сервер занят/);
  await assert.rejects(requestChatStream(base + '/broken-json', {}, () => {}), /некорректное событие/);
});

test('Stop aborts a live request and a pre-aborted request is not sent', async () => {
  const controller = new AbortController();
  const pending = requestChatStream(base + '/abort', {}, () => {}, controller.signal);
  setTimeout(() => controller.abort(), 30);
  await assert.rejects(pending, { name: 'AbortError' });
  await assert.rejects(requestChatStream(base + '/abort', {}, () => {}, controller.signal), { name: 'AbortError' });
});
