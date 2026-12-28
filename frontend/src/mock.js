// Имитация бэкенда для разработки UI без сервера: откройте index.html?mock=1

const SOURCES = [
  {
    n: 1,
    chunk_id: 'c1',
    doc_id: 'd1',
    document: 'Положение № 316 адм от 03.03.2020 «Об оплате труда и премировании работников»',
    point_ref: 'п. 3.6',
    section: '3. ОБЩИЙ ПОРЯДОК И УСЛОВИЯ УСТАНОВЛЕНИЯ ВЫПЛАТ КОМПЕНСАЦИОННОГО ХАРАКТЕРА',
    page: 7,
    page_end: 7,
    chunk_type: 'text',
    text: '3.6. Работникам подразделений, указанных в приложении № 4,\nустанавливается повышенный размер компенсационной надбавки за работу во\nвредных условиях труда - 12 % от оклада.',
    source_file: 'spmi_polozhenie_oplata_truda_2020.pdf',
  },
  {
    n: 2,
    chunk_id: 'c2',
    doc_id: 'd1',
    document: 'Положение № 316 адм от 03.03.2020 «Об оплате труда и премировании работников»',
    point_ref: 'таблица 4',
    section: 'Приложение № 4',
    page: 21,
    page_end: 22,
    chunk_type: 'table',
    text: 'Таблица 4 — Перечень подразделений\n\n| № | Подразделение | Надбавка |\n| --- | --- | --- |\n| 1 | Химическая лаборатория | 12 % |\n| 2 | Горно-обогатительный цех | 12 % |',
    source_file: 'spmi_polozhenie_oplata_truda_2020.pdf',
  },
];

const ANSWER =
  'Работникам подразделений из приложения № 4 устанавливается повышенная компенсационная надбавка ' +
  'за работу во вредных условиях труда — **12 % от оклада** [1].\n\n' +
  'Перечень таких подразделений приведён в таблице [2]:\n\n' +
  '| Подразделение | Надбавка |\n| --- | --- |\n| Химическая лаборатория | 12 % |\n| Горно-обогатительный цех | 12 % |';

const sleep = (ms, signal) =>
  new Promise((resolve, reject) => {
    const t = setTimeout(resolve, ms);
    signal?.addEventListener('abort', () => {
      clearTimeout(t);
      reject(new DOMException('Aborted', 'AbortError'));
    });
  });

export async function mockChat(messages, onEvent, signal) {
  const question = messages[messages.length - 1]?.content ?? '';
  if (/^(привет|здравствуй|спасибо)/i.test(question.trim())) {
    for (const word of 'Здравствуйте! Задайте вопрос по документам — я найду ответ и укажу источники.'.split(/(?<= )/)) {
      await sleep(30, signal);
      onEvent({ type: 'token', text: word });
    }
    onEvent({ type: 'done' });
    return;
  }
  onEvent({ type: 'tool', name: 'search_documents', args: { query: question } });
  await sleep(700, signal);
  onEvent({ type: 'tool', name: 'get_section', args: { source: 1, point_ref: 'таблица 4' } });
  await sleep(500, signal);
  for (const piece of ANSWER.match(/.{1,6}/gs)) {
    await sleep(18, signal);
    onEvent({ type: 'token', text: piece });
  }
  onEvent({ type: 'sources', items: SOURCES });
  onEvent({ type: 'done' });
}
