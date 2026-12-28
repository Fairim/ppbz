import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
const { JSDOM } = createRequire(import.meta.url)('jsdom');
const mode = process.argv[2];
const dom = new JSDOM(`<div id="${mode === 'password' ? 'app' : 'admin'}"></div>`, {
  url: 'https://testserver/?mock=1', pretendToBeVisual: true,
});
for (const name of ['window', 'document', 'location', 'localStorage', 'Element', 'HTMLElement', 'SVGElement', 'Node', 'MutationObserver']) {
  globalThis[name] = dom.window[name];
}
dom.window.HTMLDialogElement.prototype.showModal = function () { this.setAttribute('open', ''); };
dom.window.HTMLDialogElement.prototype.close = function () {
  this.removeAttribute('open'); this.dispatchEvent(new dom.window.Event('close'));
};
const regular = { id: 2, username: 'tester', role: 'user' };
const administrator = { id: 1, username: 'admin', role: 'admin' };
let user = mode === 'admin' ? administrator : mode === 'denied' ? regular : null;
let users = [administrator, regular];
const calls = [];
globalThis.fetch = async (url, options = {}) => {
  calls.push({ url, method: options.method || 'GET', body: JSON.parse(options.body || '{}') });
  const call = calls.at(-1);
  let result;
  let status = 200;
  if (url.endsWith('/session')) result = { user, email: null };
  else if (url.endsWith('/auth/login')) {
    assert.equal(call.body.username, 'tester');
    if (call.body.password === 'wrong') { status = 401; result = { detail: 'Неверный логин или пароль.' }; }
    else { assert.equal(call.body.password, 'correct-long-password'); result = { user: user = regular }; }
  } else if (url.endsWith('/auth/logout')) result = { user: user = null };
  else if (url.endsWith('/auth/password')) {
    assert.deepEqual(call.body, { current_password: 'correct-long-password', new_password: 'new-long-password' });
    result = { user };
  } else if (url.endsWith('/admin/users') && call.method === 'GET') result = { users };
  else if (url.endsWith('/admin/users') && call.method === 'POST') {
    assert.deepEqual(call.body, { username: 'new-user' });
    const created = { id: 3, username: 'new-user', role: 'user' };
    users.push(created);
    result = { user: created, password: 'generated-long-password' };
  } else if (url.endsWith('/admin/users/3/password')) result = { user: users.at(-1), password: 'reset-long-password' };
  else if (url.endsWith('/admin/users/3') && call.method === 'DELETE') {
    users = users.filter(item => item.id !== 3); result = { deleted: true };
  } else throw new Error(`Unexpected request: ${url}`);
  return new Response(JSON.stringify(result), { status, headers: { 'Content-Type': 'application/json' } });
};
const errors = [];
console.error = (...args) => errors.push(args.join(' '));
await import(mode === 'password' ? '../src/main.js' : '../src/admin.js');
const { nextTick } = await import('../vendor/vue.esm-browser.prod.js');
const settle = async () => { await new Promise(resolve => setTimeout(resolve, 20)); await nextTick(); };
const enter = async (selector, value) => {
  const input = document.querySelector(selector);
  assert.ok(input, selector);
  input.value = value;
  input.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
  await nextTick();
};
const submit = async selector => {
  document.querySelector(selector).dispatchEvent(new dom.window.Event('submit', { cancelable: true }));
  await settle();
};
await settle();

if (mode === 'password') {
  document.querySelector('.chat-account button').click(); await settle();
  await enter('#login-username', 'tester'); await enter('#login-password', 'wrong');
  await submit('.login-form');
  assert.match(document.querySelector('.login-error').textContent, /Неверный логин/);
  await enter('#login-password', 'correct-long-password'); await submit('.login-form');
  assert.equal(document.querySelector('dialog[open]'), null);
  assert.match(document.querySelector('.chat-account').textContent, /Расширенный доступ/);
  assert.match(document.querySelector('.hint').textContent, /пояснения LLM/);
  document.querySelector('.chat-account button').click(); await settle();
  assert.ok(document.querySelector('dialog[open] #current-password'));
  assert.equal(document.querySelector('.users-table'), null);
  await enter('#current-password', 'correct-long-password');
  await enter('#next-password', 'new-long-password'); await enter('#repeat-password', 'mismatch');
  await submit('.account-panel form');
  assert.match(document.querySelector('.account-panel .login-error').textContent, /не совпадают/);
  assert.ok(!calls.some(call => call.url.endsWith('/auth/password')));
  await enter('#repeat-password', 'new-long-password'); await submit('.account-panel form');
  assert.match(document.querySelector('.account-success').textContent, /Пароль изменён/);
  assert.equal(document.querySelector('#current-password').value, '');
  document.querySelector('.account-dialog .login-close').click(); await settle();
  [...document.querySelectorAll('.chat-account button')].find(button => button.textContent === 'Выйти').click();
  await settle();
  assert.match(document.querySelector('.chat-account').textContent, /По документам/);
} else if (mode === 'denied') {
  assert.match(document.body.textContent, /Доступно только администратору/);
  assert.equal(document.querySelector('.users-table'), null);
  assert.ok(!calls.some(call => call.url.includes('/admin/users')));
} else {
  assert.equal(document.querySelectorAll('.users-table tbody tr').length, 2);
  assert.equal(document.querySelectorAll('.users-table tbody tr:first-child button').length, 0);
  await enter('#new-username', 'new-user'); await submit('.account-panel form');
  assert.match(document.querySelector('.issued-credentials').textContent, /generated-long-password/);
  assert.equal(document.querySelectorAll('.users-table tbody tr').length, 3);
  document.querySelector('[aria-label="Сбросить пароль: new-user"]').click(); await settle();
  assert.ok(!calls.some(call => call.url.endsWith('/3/password')));
  document.querySelector('.account-confirm .primary').click(); await settle();
  assert.match(document.querySelector('.issued-credentials').textContent, /reset-long-password/);
  document.querySelector('[aria-label="Удалить: new-user"]').click(); await settle();
  document.querySelector('.account-confirm .ghost').click(); await settle();
  assert.ok(!calls.some(call => call.method === 'DELETE'));
  document.querySelector('[aria-label="Удалить: new-user"]').click(); await settle();
  document.querySelector('.account-confirm .primary').click(); await settle();
  assert.equal(document.querySelectorAll('.users-table tbody tr').length, 2);
  assert.equal(document.querySelector('.issued-credentials'), null);
  assert.match(document.querySelector('.account-success').textContent, /Доступ отозван/);
}
assert.deepEqual(errors, []);
dom.window.close();
