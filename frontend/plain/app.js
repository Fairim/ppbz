// Чат без Vue: разметка и шаблоны — в index.html, стили — style.css.
// Тот же API и та же история (localStorage), что у основного фронтенда, — можно переключаться.
import { documentLabel, getDocuments, getHealth, getModels, streamChat } from '../src/api.js';
import { answerFigures, openFigure } from '../src/figures.js';
import { renderAnswer, renderChunk } from '../src/markdown.js';
import { toolLabel } from '../src/tool-label.js';
import { modelLabel } from '../src/model-names.js';

const STORAGE_KEY = 'rag-chat-v1';
const MODEL_KEY = 'rag-model';
const DOCUMENT_KEY = 'rag-document';
const WIDTH_KEY = 'rag-sources-width';
const SOURCES_WIDTH = 400;
const MIN_SOURCES = 280;
const MIN_CHAT = 360;
const HISTORY_FOR_MODEL = 20;

const $ = (id) => document.getElementById(id);
const layout = $('app');
const log = $('log');
const input = $('input');
const modelSelect = $('model');
const documentSelect = $('document-scope');

const state = {
  messages: load(),
  controller: null,
  selected: null, // индекс ответа, чьи источники в панели
  health: null,
  healthError: false,
  models: [],
  documentsLoading: true,
  documentsError: false,
};

function storageGet(key) {
  try {
    return localStorage.getItem(key);
  } catch {
    return null;
  }
}

function storageSet(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // приватный режим или квота — просто не сохранится
  }
}

function load() {
  try {
    const saved = JSON.parse(storageGet(STORAGE_KEY) ?? '[]');
    return Array.isArray(saved) ? saved.map((m) => ({ ...m, pending: false })) : [];
  } catch {
    return [];
  }
}

function save() {
  storageSet(STORAGE_KEY, JSON.stringify(state.messages.map(({ el, ...m }) => m)));
}

function clone(id) {
  return $(id).content.firstElementChild.cloneNode(true);
}

// ---------- сообщения ----------

function renderMessage(m, index) {
  if (m.role === 'user') {
    const el = clone('tpl-user');
    el.querySelector('.bubble').textContent = m.content;
    return el;
  }
  const el = clone('tpl-answer');
  el.dataset.index = index;
  el.querySelector('.md').addEventListener('click', (e) => {
    const cite = e.target.closest('.cite');
    if (cite) showSources(index, Number(cite.dataset.n));
  });
  el.querySelector('.sources-link').addEventListener('click', () => showSources(index));
  updateAnswer(el, m);
  return el;
}

function updateAnswer(el, m) {
  const steps = el.querySelector('.steps');
  steps.hidden = !m.steps?.length;
  steps.replaceChildren(...(m.steps ?? []).map((step, i) => {
    const li = clone('tpl-step');
    li.querySelector('.step-text').textContent = toolLabel(step);
    li.classList.toggle('running', m.pending && i === m.steps.length - 1 && !m.content);
    return li;
  }));

  const md = el.querySelector('.md');
  md.hidden = !m.content;
  if (m.content) md.innerHTML = renderAnswer(m.content, new Set((m.sources ?? []).map((s) => s.n)));
  el.querySelector('.typing').hidden = !(m.pending && !m.content && !m.steps?.length);

  const figures = m.pending ? [] : answerFigures(m.sources, m.doc_id);
  const box = el.querySelector('.figures');
  box.hidden = !figures.length;
  box.replaceChildren(...figures.map((f) => renderFigure(f, el.dataset.index)));

  const error = el.querySelector('.error');
  error.hidden = !m.error;
  error.textContent = m.error ?? '';

  const n = m.sources?.length ?? 0;
  const showModel = m.model && !m.pending;
  el.querySelector('.answer-foot').hidden = !(n || showModel);
  const link = el.querySelector('.sources-link');
  link.hidden = !n;
  link.textContent = `Источники: ${n}`;
  const model = el.querySelector('.answer-model');
  model.hidden = !showModel;
  model.textContent = modelLabel(m.model);
}

function renderFigure(f, index) {
  const el = clone('tpl-figure');
  const img = el.querySelector('img');
  img.src = f.url;
  img.alt = f.caption;
  el.querySelector('.figure-open').addEventListener('click', () => openFigure(f));
  const cite = el.querySelector('.cite');
  cite.textContent = f.n;
  cite.setAttribute('aria-label', `Источник ${f.n}`);
  cite.addEventListener('click', () => showSources(Number(index), f.n));
  el.querySelector('.figure-caption').textContent = ` ${f.caption} `;
  el.querySelector('.figure-where').textContent = `· ${f.document}, стр. ${f.page}`;
  return el;
}

function renderLog() {
  $('empty').hidden = state.messages.length > 0;
  log.querySelectorAll('.msg').forEach((el) => el.remove());
  state.messages.forEach((m, i) => {
    m.el = renderMessage(m, i);
    log.append(m.el);
  });
  renderSources();
  renderControls();
}

function scrollToBottom(force = false) {
  const nearBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 160;
  if (force || nearBottom || state.controller) log.scrollTop = log.scrollHeight;
}

// ---------- панель источников ----------

function panelIndex() {
  if (state.selected !== null) return state.selected;
  for (let i = state.messages.length - 1; i >= 0; i--) {
    if (state.messages[i].role === 'assistant' && state.messages[i].sources?.length) return i;
  }
  return null;
}

function pages(s) {
  if (s.page == null) return '';
  return s.page === s.page_end ? `стр. ${s.page}` : `стр. ${s.page}–${s.page_end}`;
}

function renderSource(s) {
  const el = clone('tpl-source');
  el.dataset.n = s.n;
  el.querySelector('.source-n').textContent = s.n;
  el.querySelector('.source-doc').textContent = s.document;
  const tag = el.querySelector('.tag');
  tag.hidden = s.chunk_type !== 'table' && s.chunk_type !== 'figure';
  tag.textContent = s.chunk_type === 'figure' ? 'рисунок' : 'таблица';
  const p = pages(s);
  el.querySelector('.source-ref-text').textContent = `${s.point_ref ?? ''}${p ? ` · ${p}` : ''}`;
  const section = el.querySelector('.source-section');
  section.textContent = s.section ?? '';
  section.hidden = !s.section;
  el.querySelector('.chunk').innerHTML = renderChunk(s.text);
  el.querySelector('.source-file').before(...answerFigures([s]).map((f) => {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'figure-open';
    btn.title = 'Открыть крупно';
    btn.append(Object.assign(document.createElement('img'), { src: f.url, alt: f.caption, loading: 'lazy' }));
    btn.addEventListener('click', () => openFigure(f));
    return btn;
  }));
  el.querySelector('.source-file').textContent = s.source_file ?? '';
  el.querySelector('.source-head').addEventListener('click', () => setExpanded(el, !el.classList.contains('expanded')));
  return el;
}

function setExpanded(el, on) {
  el.classList.toggle('expanded', on);
  el.querySelector('.source-head').setAttribute('aria-expanded', String(on));
  el.querySelector('.source-body').hidden = !on;
}

function renderSources(activeN = null) {
  const idx = panelIndex();
  const sources = idx === null ? [] : state.messages[idx].sources ?? [];
  for (const m of state.messages) m.el?.querySelector('.answer')?.classList.toggle('selected', m === state.messages[idx]);
  $('panel-empty').hidden = sources.length > 0;
  $('sources').replaceChildren(...sources.map(renderSource));
  $('sources-toggle').disabled = !sources.length;
  $('sources-count').textContent = sources.length ? ` (${sources.length})` : '';
  if (activeN !== null) {
    const card = $('sources').querySelector(`.source[data-n="${activeN}"]`);
    if (card) {
      card.classList.add('active');
      setExpanded(card, true);
      card.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    }
  }
}

function showSources(index, n = null) {
  state.selected = index;
  layout.classList.add('sources-open');
  renderSources(n);
}

// ---------- шапка и поле ввода ----------

function renderControls() {
  const busy = state.controller !== null;
  $('send').hidden = busy;
  $('stop').hidden = !busy;
  $('send').disabled = !input.value.trim() || state.documentsLoading;
  $('new-chat').disabled = !state.messages.length;
  modelSelect.disabled = busy;
  documentSelect.disabled = busy || state.documentsLoading || state.documentsError;
  $('document-scope-error').hidden = !state.documentsError;

  const status = $('status');
  status.classList.toggle('down', state.healthError);
  if (state.healthError) status.textContent = 'сервер недоступен';
  else if (!state.health) status.textContent = 'подключение…';
  else {
    const parts = [];
    if (state.health.documents != null) parts.push(`${state.health.documents} док.`);
    if (state.health.llm_model && !state.models.length) parts.push(modelLabel(state.health.llm_model));
    status.textContent = parts.join(' · ') || 'онлайн';
  }
}

function autosize() {
  input.style.height = 'auto';
  input.style.height = `${Math.min(input.scrollHeight, 200)}px`;
}

function applyModels({ default: fallback, models }, preferred) {
  state.models = models;
  modelSelect.replaceChildren(...models.map(model => new Option(modelLabel(model), model)));
  modelSelect.value = models.includes(preferred) ? preferred : fallback;
  if (modelSelect.value) storageSet(MODEL_KEY, modelSelect.value);
  $('model-label').hidden = !models.length;
}

// ---------- отправка ----------

async function send(text) {
  const content = (text ?? input.value).trim();
  if (!content || state.controller || state.documentsLoading) return;
  const docId = documentSelect.value;
  input.value = '';
  autosize();

  state.messages.push({ role: 'user', content, doc_id: docId || null });
  const history = state.messages
    .filter((m) => m.content && !m.error && (m.doc_id || '') === docId)
    .slice(-HISTORY_FOR_MODEL)
    .map(({ role, content: c }) => ({ role, content: c }));
  const model = modelSelect.value || null;
  const answer = { role: 'assistant', content: '', steps: [], sources: [], pending: true, model, doc_id: docId || null };
  state.messages.push(answer);
  state.selected = null;
  state.controller = new AbortController();
  renderLog();
  scrollToBottom(true);

  try {
    await streamChat(history, (event) => {
      if (event.type === 'tool') answer.steps.push({ name: event.name, args: event.args ?? {} });
      else if (event.type === 'token') answer.content += event.text;
      else if (event.type === 'sources') {
        answer.sources = event.items ?? [];
        renderSources();
      } else if (event.type === 'error') answer.error = event.message;
      updateAnswer(answer.el, answer);
      scrollToBottom();
    }, state.controller.signal, model, docId, available => {
      applyModels(available);
      answer.model = modelSelect.value;
    });
  } catch (err) {
    if (err.name !== 'AbortError') answer.error = `Ошибка: ${err.message}`;
    else if (!answer.content) answer.error = 'Остановлено';
  } finally {
    answer.pending = false;
    state.controller = null;
    updateAnswer(answer.el, answer);
    renderSources();
    renderControls();
    save();
    input.focus();
  }
}

$('composer').addEventListener('submit', (e) => {
  e.preventDefault();
  send();
});
input.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    send();
  }
});
input.addEventListener('input', () => {
  autosize();
  renderControls();
});
$('stop').addEventListener('click', () => state.controller?.abort());
documentSelect.addEventListener('change', () => storageSet(DOCUMENT_KEY, documentSelect.value));
document.querySelectorAll('.example').forEach((b) => b.addEventListener('click', () => send(b.textContent)));
$('new-chat').addEventListener('click', () => {
  state.controller?.abort();
  state.messages = [];
  state.selected = null;
  save();
  renderLog();
});
$('sources-toggle').addEventListener('click', () => layout.classList.toggle('sources-open'));
$('close-sources').addEventListener('click', () => layout.classList.remove('sources-open'));
$('backdrop').addEventListener('click', () => layout.classList.remove('sources-open'));
modelSelect.addEventListener('change', () => storageSet(MODEL_KEY, modelSelect.value));

// ---------- ширина панели источников ----------

const resizer = $('resizer');
function setWidth(px) {
  const w = Math.round(Math.max(MIN_SOURCES, Math.min(window.innerWidth - MIN_CHAT, px)));
  layout.style.setProperty('--sources-width', `${w}px`);
  storageSet(WIDTH_KEY, String(w));
}
function currentWidth() {
  return parseInt(layout.style.getPropertyValue('--sources-width'), 10) || SOURCES_WIDTH;
}
resizer.addEventListener('pointerdown', (e) => {
  e.preventDefault();
  resizer.setPointerCapture(e.pointerId);
  layout.classList.add('resizing');
  const right = layout.getBoundingClientRect().right;
  const move = (ev) => setWidth(right - ev.clientX);
  const stop = () => {
    layout.classList.remove('resizing');
    resizer.removeEventListener('pointermove', move);
    resizer.removeEventListener('pointerup', stop);
    resizer.removeEventListener('pointercancel', stop);
  };
  resizer.addEventListener('pointermove', move);
  resizer.addEventListener('pointerup', stop);
  resizer.addEventListener('pointercancel', stop);
});
resizer.addEventListener('dblclick', () => setWidth(SOURCES_WIDTH));
resizer.addEventListener('keydown', (e) => {
  const step = e.shiftKey ? 80 : 20;
  if (e.key === 'ArrowLeft') setWidth(currentWidth() + step);
  else if (e.key === 'ArrowRight') setWidth(currentWidth() - step);
  else return;
  e.preventDefault();
});

// ---------- старт ----------

const savedWidth = Number(storageGet(WIDTH_KEY));
if (savedWidth) layout.style.setProperty('--sources-width', `${savedWidth}px`);
renderLog();
scrollToBottom(true);

getDocuments().then(documents => {
  documentSelect.append(...documents.map(doc => new Option(documentLabel(doc), doc.doc_id)));
  const saved = storageGet(DOCUMENT_KEY);
  documentSelect.value = documents.some(doc => doc.doc_id === saved) ? saved : '';
}).catch(() => {
  state.documentsError = true;
}).finally(() => {
  state.documentsLoading = false;
  renderControls();
});

try {
  state.health = await getHealth();
} catch {
  state.healthError = true;
}
try {
  applyModels(await getModels(), storageGet(MODEL_KEY));
} catch {
  state.models = [];
}
renderControls();
