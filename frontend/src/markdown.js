import { marked } from '../vendor/marked.esm.js';
import DOMPurify from '../vendor/purify.es.mjs';

marked.setOptions({ gfm: true, breaks: true });

// [1], [1, 3], [11 ] — вне HTML-тегов
const REF = /\[\s*(\d{1,3}(?:\s*,\s*\d{1,3})*)\s*\](?![^<]*>)/g;

/**
 * Номер ссылки → существующий источник или null. Модель изредка «заикается» на цифре
 * и пишет [11] вместо [1] — такие номера сводим к одной цифре. То же правило —
 * resolve_ref в backend/app/rag/tools.py, по нему бэкенд выбирает источники.
 * Пока источники не пришли (идёт ответ), номера показываются как есть.
 */
export function resolveRef(n, known) {
  if (!known.size || known.has(n)) return n;
  const digits = String(n);
  if (digits.length > 1 && new Set(digits).size === 1 && known.has(Number(digits[0]))) return Number(digits[0]);
  return null;
}

/** Markdown ответа модели → безопасный HTML; ссылки [N] превращаются в кнопки-цитаты. */
export function renderAnswer(text, knownSources = new Set()) {
  const html = marked.parse(text ?? '');
  const withCites = html.replace(REF, (match, group) =>
    group.split(',')
      .map((n) => resolveRef(Number(n.trim()), knownSources))
      .filter((n) => n !== null)
      .map((n) => `<button type="button" class="cite" data-n="${n}" aria-label="Источник ${n}">${n}</button>`)
      .join(''),
  );
  // Картинки модель не видит и выдумывает ссылки (![Рисунок](https://example.com/…)); настоящие
  // картинки рисунков показываются под ответом из источников
  return DOMPurify.sanitize(withCites, { ADD_ATTR: ['data-n'], FORBID_TAGS: ['img'] });
}

/** Текст чанка (в т.ч. Markdown-таблицы) → HTML. */
export function renderChunk(text) {
  return DOMPurify.sanitize(marked.parse(text ?? '', { breaks: true }));
}
