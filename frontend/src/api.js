// Клиент бэкенда. Контракт POST /api/v1/chat — см. frontend/README.md.
// Ответ — text/event-stream, каждое событие: `data: {"type": ..., ...}\n\n`.

import { mockChat } from './mock.js';
import { requestChatStream } from './chat-stream.js';

const API = '/api/v1';
const USE_MOCK = new URLSearchParams(location.search).has('mock');
// Прежнее гостевое значение для совместимости. Режим веб-чата сервер определяет по cookie.
const DEFAULT_EMPLOYEE_FIO = 'Гость веб-интерфейса';

/**
 * Отправляет историю диалога и вызывает onEvent для каждого события потока.
 * События: {type:'tool', name, args} | {type:'token', text} | {type:'sources', items}
 *          | {type:'error', message} | {type:'done'}
 */
export async function streamChat(messages, onEvent, signal, model = null, docId = null, onModelChange) {
  if (USE_MOCK) return mockChat(messages, onEvent, signal);

  const body = {
    messages, fio: DEFAULT_EMPLOYEE_FIO, ...(model ? { model } : {}), ...(docId ? { doc_id: docId } : {}),
  };
  try {
    await requestChatStream(`${API}/chat`, body, onEvent, signal);
  } catch (error) {
    if (error.status !== 400 || !model) throw error;

    // An open tab can still have the model selected before the server switched models.
    const available = await getModels(signal).catch(lookupError => {
      if (lookupError.name === 'AbortError') throw lookupError;
      throw error;
    });
    const { default: fallback, models } = available;
    if (!fallback || !Array.isArray(models) || models.includes(model) || !models.includes(fallback)) throw error;
    signal?.throwIfAborted();
    onModelChange?.(available);
    await requestChatStream(`${API}/chat`, { ...body, model: fallback }, onEvent, signal);
  }
}

/** Модели чата на сервере LLM: {default: 'qwen2.5:7b-instruct', models: [...]} */
export async function getModels(signal) {
  if (USE_MOCK) return { default: 'qwen2.5:7b-instruct', models: ['qwen2.5:3b-instruct', 'qwen2.5:7b-instruct'] };
  const resp = await fetch(`${API}/models`, { cache: 'no-store', signal });
  if (!resp.ok) throw new Error(String(resp.status));
  return resp.json();
}

export async function getHealth() {
  if (USE_MOCK) return { documents: 9, chunks: 1074, llm_model: 'mock' };
  const resp = await fetch(`${API}/health`);
  if (!resp.ok) throw new Error(String(resp.status));
  return resp.json();
}

export async function getDocuments() {
  if (USE_MOCK) return [{ doc_id: 'd1', title: 'Об оплате труда' }];
  const resp = await fetch(`${API}/documents?limit=10000`);
  if (!resp.ok) throw new Error(String(resp.status));
  return resp.json();
}

export function documentLabel(doc) {
  return [doc.doc_type, doc.doc_number ? `№ ${doc.doc_number}` : '', doc.title, doc.organization, doc.source_file]
    .filter(Boolean).join(' · ');
}
