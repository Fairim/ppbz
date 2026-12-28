// Рисунки в ответе: картинки из источников (source.figures, url — GET /api/v1/figures/…) под ответом,
// по клику — крупно в <dialog>. Общий модуль основного чата и plain/.

/** Рисунки источников ответа без повторов: url, подпись, номер источника, документ, страница. */
export function answerFigures(sources, docId = null) {
  const docs = new Set((sources ?? []).map(source => source.doc_id).filter(Boolean));
  if (!docId && docs.size > 1) return [];
  const selected = docId || docs.values().next().value;
  const seen = new Set();
  const out = [];
  for (const s of sources ?? []) {
    if (selected && s.doc_id !== selected) continue;
    for (const f of s.figures ?? []) {
      if (!f.url || seen.has(f.url)) continue;
      seen.add(f.url);
      out.push({ url: f.url, caption: f.caption || `Рисунок на странице ${f.page}`, n: s.n, document: s.document, page: f.page });
    }
  }
  return out;
}

let dialog = null;

/** Рисунок крупно; закрыть — клик или Esc. */
export function openFigure(f) {
  if (!dialog) {
    dialog = document.createElement('dialog');
    dialog.className = 'figure-zoom';
    dialog.append(document.createElement('img'), document.createElement('p'));
    dialog.addEventListener('click', () => dialog.close());
    document.body.append(dialog);
  }
  const img = dialog.querySelector('img');
  img.src = f.url;
  img.alt = f.caption;
  dialog.querySelector('p').textContent = `${f.caption} · ${f.document}, стр. ${f.page}`;
  dialog.showModal();
}
