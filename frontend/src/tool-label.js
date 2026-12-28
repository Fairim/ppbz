const TOOL_LABELS = {
  search_documents: (a) => {
    const filters = [a.doc_type, a.doc_number && `№ ${a.doc_number}`, a.date_from && `с ${a.date_from}`, a.date_to && `по ${a.date_to}`]
      .filter(Boolean)
      .join(', ');
    return `Ищу в документах: «${a.query ?? ''}»${filters ? ` (${filters})` : ''}`;
  },
  get_section: (a) => `Открываю ${a.point_ref ? `«${a.point_ref}»` : 'соседние фрагменты'}${a.source ? ` (источник [${a.source}])` : ''}`,
  list_documents: () => 'Смотрю перечень документов',
  get_production_report: (a) => `Формирую отчёт 1С «Товарная сдача»${a.department ? ` · ${a.department}` : ''}${a.date_from && a.date_to ? ` · ${a.date_from} – ${a.date_to}` : ''}`,
};

export function toolLabel(step) {
  return (TOOL_LABELS[step.name] ?? (() => `Инструмент ${step.name}`))(step.args ?? {});
}
