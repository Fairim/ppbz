import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const { JSDOM } = require('jsdom');
const mode = process.argv[2];
const switchedModel = mode.endsWith('model-switch');
const scoped = mode.endsWith('document-scope') || switchedModel;
const plain = mode.startsWith('plain-');
const oldModel = 'openai/gpt-oss-120b';
const newModel = 'Qwen/Qwen4-35B-A3B-FP8';
const html = plain ? readFileSync(new URL('../plain/index.html', import.meta.url), 'utf8')
  : `<!doctype html><html><body><div id="${mode === 'login-page' ? 'login' : 'app'}"></div></body></html>`;
const dom = new JSDOM(html, {
  url: `http://localhost:8000/${mode === 'unavailable' || scoped ? '' : '?mock=1'}`,
  pretendToBeVisual: true,
});
for (const name of ['window', 'document', 'location', 'localStorage', 'Element', 'HTMLElement',
  'SVGElement', 'Node', 'MutationObserver', 'Option']) globalThis[name] = dom.window[name];
dom.window.HTMLElement.prototype.scrollIntoView = function () {};
globalThis.fetch = async () => { throw new TypeError('Offline'); };
const submitted = [];
let modelReads = 0;
if (scoped) {
  const responses = {
    '/api/v1/health': { documents: 2 },
    '/api/v1/auth/session': {},
    '/api/v1/documents?limit=10000': [
      { doc_id: 'keep', title: 'Выбранный документ' },
      { doc_id: 'other', title: 'Другой документ' },
    ],
  };
  globalThis.fetch = async (url, options) => {
    if (url === '/api/v1/models') {
      assert.equal(options.cache, 'no-store');
      modelReads++;
      const model = switchedModel && submitted.length ? newModel : oldModel;
      return new Response(JSON.stringify({ models: [model], default: model }));
    }
    assert.ok(url in responses, `Unexpected request: ${url}`);
    return new Response(JSON.stringify(responses[url]));
  };
  globalThis.XMLHttpRequest = class {
    open(method, url) { assert.deepEqual([method, url], ['POST', '/api/v1/chat']); }
    setRequestHeader() {}
    send(body) {
      const request = JSON.parse(body);
      submitted.push(request);
      this.readyState = 4;
      if (switchedModel && request.model === oldModel) {
        this.status = 400;
        this.responseText = JSON.stringify({ detail: `Модель «${oldModel}» не скачана в Ollama` });
      } else {
        this.status = 200;
        this.responseText = 'data: {"type":"token","text":"Ответ по документу"}\n\n'
          + 'data: {"type":"done"}\n\n';
      }
      this.onload();
    }
  };
  if (switchedModel) localStorage.setItem('rag-model', oldModel);
  localStorage.setItem('rag-chat-v1', JSON.stringify([
    { role: 'user', content: 'Вопрос из другого документа', doc_id: 'other' },
    { role: 'user', content: 'Вопрос по всем документам' },
    { role: 'user', content: 'Предыдущий вопрос в выбранном документе', doc_id: 'keep' },
  ]));
}
if (mode === 'login' || mode === 'login-page') {
  let email = null;
  globalThis.fetch = async (url, options = {}) => {
    const body = JSON.parse(options.body || '{}');
    let data;
    let status = 200;
    if (url.endsWith('/session')) data = { email };
    else if (url.endsWith('/start')) {
      assert.equal(body.email, 'tester@outlook.com');
      data = { challenge: 'test-challenge' };
    } else if (url.endsWith('/verify')) {
      assert.equal(body.challenge, 'test-challenge');
      if (body.code !== '123456') {
        status = 401;
        data = { detail: 'Код неверен или истёк.' };
      } else data = { email: email = 'tester@outlook.com' };
    } else if (url.endsWith('/logout')) data = { email: email = null };
    else throw new Error(`Unexpected request: ${url}`);
    return new Response(JSON.stringify(data), { status, headers: { 'Content-Type': 'application/json' } });
  };
  dom.window.HTMLDialogElement.prototype.showModal = function () { this.setAttribute('open', ''); };
  dom.window.HTMLDialogElement.prototype.close = function () {
    this.removeAttribute('open');
    this.dispatchEvent(new dom.window.Event('close'));
  };
}

// Reproduce the photographed failure if any Vue template is still compiled in the browser.
let compilations = 0;
globalThis.Function = new Proxy(globalThis.Function, {
  apply(target, receiver, args) {
    if (args[0] === 'Vue') {
      compilations++;
      throw new SyntaxError('missing ) after argument list');
    }
    return Reflect.apply(target, receiver, args);
  },
  construct(target, args) {
    if (args[0] === 'Vue') {
      compilations++;
      throw new SyntaxError('missing ) after argument list');
    }
    return Reflect.construct(target, args);
  },
});
const errors = [];
const report = console.error;
console.error = (...args) => { errors.push(args.map(String).join(' ')); report(...args); };
if (mode === 'history') {
  localStorage.setItem('rag-chat-v1', JSON.stringify([
    { role: 'user', content: 'Сохранённый вопрос' },
    { role: 'assistant', content: 'Ответ из таблицы [1]', sources: [{
      n: 1, chunk_id: 'table-1', document: 'Положение', point_ref: 'таблица 1',
      page: 1, page_end: 1, chunk_type: 'table', source_file: 'document.pdf',
      text: '| Надбавка | Размер |\n|---|---|\n| Вредность | 12% |',
    }] },
  ]));
}

await import(plain ? '../plain/app.js' : mode === 'login-page' ? '../src/login.js' : '../src/main.js');
const { nextTick } = await import('../vendor/vue.esm-browser.prod.js');
await new Promise(resolve => setTimeout(resolve, 50));
assert.ok(document.querySelector(mode === 'login-page' ? '.login-form' : '.composer textarea'), 'The interface did not render');
assert.equal(location.pathname, '/', 'The main Vue interface must remain on /');
if (scoped) {
  const select = document.querySelector('.document-scope select');
  assert.equal(select.options.length, 3);
  select.value = 'keep';
  select.dispatchEvent(new dom.window.Event('change', { bubbles: true }));
  const input = document.querySelector('.composer textarea');
  const question = 'Что указано в выбранном документе?';
  input.value = question;
  input.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
  await nextTick();
  document.querySelector('.composer').dispatchEvent(new dom.window.Event('submit', { cancelable: true }));
  await new Promise(resolve => setImmediate(resolve));
  await nextTick();
  const firstRequest = submitted[0];
  assert.equal(firstRequest.doc_id, 'keep');
  assert.deepEqual(firstRequest.messages.map(message => message.content), [
    'Предыдущий вопрос в выбранном документе', question,
  ]);
  assert.equal(localStorage.getItem('rag-document'), 'keep');
  assert.equal(modelReads, switchedModel ? 2 : 1);
  assert.equal(submitted.length, switchedModel ? 2 : 1);
  if (switchedModel) {
    assert.equal(firstRequest.model, oldModel);
    assert.deepEqual(submitted[1], { ...firstRequest, model: newModel });
    assert.equal(document.querySelector('.model-select select').value, newModel);
    assert.equal(localStorage.getItem('rag-model'), newModel);
    const messages = JSON.parse(localStorage.getItem('rag-chat-v1'));
    assert.equal(messages.filter(message => message.content === question).length, 1);
    assert.equal(messages.at(-1).model, newModel);
    assert.equal(messages.at(-1).content, 'Ответ по документу');
  }
} else if (mode === 'empty') {
  assert.ok(document.querySelector('.empty h1'));
  assert.equal(document.querySelectorAll('.model-select option').length, 2);
} else if (mode === 'history') {
  assert.equal(document.querySelectorAll('.msg').length, 2);
  assert.equal(document.querySelectorAll('.source').length, 1);
  document.querySelector('.msg .cite').click();
  await nextTick();
  await nextTick();
  assert.ok(document.querySelector('.source.expanded .chunk table'));
  assert.ok(document.querySelector('.source.expanded').textContent.includes('12%'));
} else if (mode === 'stream') {
  const input = document.querySelector('.composer textarea');
  input.value = 'Какой размер надбавки?';
  input.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
  await nextTick();
  document.querySelector('.composer').dispatchEvent(new dom.window.Event('submit', { cancelable: true }));
  const deadline = Date.now() + 12000;
  while ((document.querySelector('.stop') || !document.querySelector('.msg.assistant')) && Date.now() < deadline) {
    await new Promise(resolve => setTimeout(resolve, 30));
  }
  assert.ok(document.querySelector('.msg.assistant .md')?.textContent.length > 20);
  assert.ok(document.querySelectorAll('.source').length > 0, 'Streaming sources did not render');
  assert.equal(JSON.parse(localStorage.getItem('rag-chat-v1')).length, 2);
  assert.equal(document.querySelector('.msg .error'), null);
} else if (mode === 'unavailable') {
  assert.equal(document.querySelector('.status').textContent, 'сервер недоступен');
  assert.ok(document.querySelector('.empty h1'));
} else if (mode === 'login' || mode === 'login-page') {
  const settle = async () => {
    await new Promise(resolve => setTimeout(resolve, 20));
    await nextTick();
  };
  const enter = async (selector, value) => {
    const input = document.querySelector(selector);
    input.value = value;
    input.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
    await nextTick();
  };
  const submit = async () => {
    document.querySelector('.login-form').dispatchEvent(new dom.window.Event('submit', { cancelable: true }));
    await settle();
  };
  if (mode === 'login') {
    assert.equal(document.querySelector('.chat-account button').textContent, 'Войти');
    document.querySelector('.chat-account button').click();
    await settle();
    assert.ok(document.querySelector('dialog[open] .login-form'));
  }
  assert.ok(document.querySelector('#login-username'), 'Password login is the default');
  document.querySelector('.email-login-toggle').click();
  await settle();
  await enter('#login-email', 'tester@outlook.com');
  await submit();
  assert.ok(document.querySelector('#login-code'));
  if (mode === 'login') {
    await enter('#login-code', '000000');
    await submit();
    assert.match(document.querySelector('.login-error').textContent, /Код неверен/);
    await enter('#login-code', '123456');
    await submit();
    assert.equal(document.querySelector('dialog[open]'), null);
    assert.match(document.querySelector('.chat-account').textContent, /Расширенный доступ/);
    assert.equal(document.querySelector('.chat-account button').textContent, 'Выйти');
    document.querySelector('.chat-account button').click();
    await settle();
    assert.equal(document.querySelector('.chat-account button').textContent, 'Войти');
    assert.match(document.querySelector('.chat-account').textContent, /По документам/);
  }
}
assert.equal(compilations, 0, 'Unexpected browser template compilation');
assert.deepEqual(errors, []);
dom.window.close();
