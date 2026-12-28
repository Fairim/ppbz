from app.b1_core.models import DocMeta, InputDocument, InputPage, InputTable
from app.b4_extract.extractor import extract_meta
from app.b5_chunking.chunker import chunk_document
from app.b5_chunking.splitter import split_spans
from app.b5_chunking.title_handler import truncate_title
from app.config import Settings


def _meta(doc: InputDocument, title: str | None = None) -> DocMeta:
    return DocMeta(doc_id="d", source_file=doc.source_file, source_sha256=doc.source_sha256,
                   pages=len(doc.pages), title=title)


def _doc(*pages: InputPage) -> InputDocument:
    return InputDocument(source_file="x.pdf", source_sha256="0" * 64, pages=list(pages))


def test_order_structure(order_doc):
    chunks = chunk_document(order_doc, extract_meta(order_doc, Settings(), use_llm=False))
    refs = [c.point_ref for c in chunks]
    assert refs[0] == "преамбула"
    assert {"п. 1", "п. 2", "приложение 1, п. 1.1", "приложение 1, п. 3.1", "приложение 1, таблица 1"} <= set(refs)
    # Пункт-заголовок «2.1. Общие требования:» не стал отдельным чанком, а ушёл в section потомков
    assert "приложение 1, п. 2.1" not in refs
    p211 = [c for c in chunks if c.point_ref.startswith("приложение 1, п. 2.1.1")]
    assert p211 and all("п. 2.1 Общие требования" in c.section for c in p211)
    assert len({c.chunk_id for c in chunks}) == len(chunks)


def test_long_point_split_into_parts(order_doc):
    """Сценарий §4 п.2: пункт > 2500 знаков → «(ч. 1)», «(ч. 2)», каждая часть ≤ 2000."""
    chunks = chunk_document(order_doc, extract_meta(order_doc, Settings(), use_llm=False))
    parts = [c for c in chunks if c.point_ref.startswith("приложение 1, п. 2.1.1")]
    assert [c.point_ref for c in parts] == [
        "приложение 1, п. 2.1.1 (ч. 1)",
        "приложение 1, п. 2.1.1 (ч. 2)",
    ]
    assert all(len(c.text) <= 2000 for c in parts)


def test_table_across_pages_merged(order_doc):
    chunks = chunk_document(order_doc, extract_meta(order_doc, Settings(), use_llm=False))
    (table,) = [c for c in chunks if c.chunk_type == "table"]
    assert table.text.startswith("Таблица 1 — Сроки хранения")
    lines = table.text.split("\n")
    assert lines[2] == "| Вид документа | Срок хранения | Основание |"
    assert lines[3] == "| --- | --- | --- |"
    assert sum(line.startswith("| Документ") for line in lines) == 8  # шапка со стр. 3 не дублируется
    assert (table.page, table.page_end) == (2, 3)


def test_big_table_split_by_rows():
    rows = [["№", "Наименование", "Значение"]] + [[str(i), "x" * 100, str(i)] for i in range(1, 201)]
    doc = _doc(InputPage(page=1, text="1. Общие сведения.", tables=[InputTable(rows=rows)]))
    tables = [c for c in chunk_document(doc, _meta(doc)) if c.chunk_type == "table"]
    assert len(tables) > 1
    data_rows = 0
    for t in tables:
        assert len(t.text) <= 8000
        assert t.point_ref.startswith("таблица 1 (строки ")
        lines = t.text.split("\n")
        assert lines[2] == "| № | Наименование | Значение |"  # шапка в каждой части
        body = lines[4:]
        assert all(line.startswith("| ") and line.endswith(" |") for line in body)  # строки целые
        data_rows += len(body)
    assert data_rows == 200
    assert tables[0].point_ref == "таблица 1 (строки 1–" + tables[0].point_ref.split("–")[1]


def test_title_truncation_and_full_title_in_first_chunk():
    title = "О порядке " + "очень длинного наименования документа " * 20
    doc = _doc(InputPage(page=1, text="ПРИКАЗ\n1. Утвердить."))
    chunks = chunk_document(doc, _meta(doc, title))
    assert all(len(c.title) <= 512 for c in chunks)
    assert chunks[0].title.endswith("…")
    assert title in chunks[0].text


def test_truncate_title_word_boundary():
    t = truncate_title("слово " * 200)
    assert len(t) <= 510 and t.endswith("слово…")


def test_splitter_prefers_paragraphs():
    text = "А" * 1500 + "\n\n" + "Б" * 1500
    spans = split_spans(text, 2000)
    assert [text[s:e].strip()[0] for s, e in spans] == ["А", "Б"]


def test_dates_and_numbers_not_points():
    doc = _doc(InputPage(page=1, text="1. Срок до\n01.02.2024 г. включительно.\n2.5 мм — допуск."))
    refs = [c.point_ref for c in chunk_document(doc, _meta(doc))]
    assert refs == ["п. 1"]


def test_pages_tracked():
    doc = _doc(InputPage(page=1, text="1. Начало пункта"), InputPage(page=2, text="продолжение.\n2. Второй."))
    chunks = chunk_document(doc, _meta(doc))
    assert [(c.point_ref, c.page, c.page_end) for c in chunks] == [("п. 1", 1, 2), ("п. 2", 2, 2)]


# ---------- Дополнительные примеры структуры документов ----------


def test_toc_is_single_chunk():
    toc = "С О Д Е Р Ж А Н И Е\n1. ОБЩИЕ ПОЛОЖЕНИЯ 3\n3.2. Бланки документов 8\n4. ТРЕБОВАНИЯ К ОФОРМЛЕНИЮ 29\nВИДОВ ДОКУМЕНТОВ"
    body = "1. ОБЩИЕ ПОЛОЖЕНИЯ\n1.1. Инструкция устанавливает порядок работы с документами."
    doc = _doc(InputPage(page=2, text=toc), InputPage(page=3, text=body))
    refs = [c.point_ref for c in chunk_document(doc, _meta(doc))]
    assert refs == ["оглавление", "п. 1.1"]


def test_multiline_caps_section_heading_folded():
    text = ("2. ОСНОВНЫЕ УСЛОВИЯ ОПЛАТЫ ТРУДА\nРАБОТНИКОВ УНИВЕРСИТЕТА\n"
            "2.1. Месячная заработная плата работника не может быть ниже МРОТ.")
    doc = _doc(InputPage(page=1, text=text))
    (chunk,) = chunk_document(doc, _meta(doc))
    assert chunk.point_ref == "п. 2.1"
    assert chunk.section == "2. ОСНОВНЫЕ УСЛОВИЯ ОПЛАТЫ ТРУДА РАБОТНИКОВ УНИВЕРСИТЕТА"


def test_section_with_space_before_dot():
    doc = _doc(InputPage(page=1, text="1 .ОБЩИЕ ПОЛОЖЕНИЯ\n1.1. Настоящее Положение определяет порядок."))
    (chunk,) = chunk_document(doc, _meta(doc))
    assert chunk.section.startswith("1. ОБЩИЕ ПОЛОЖЕНИЯ")


def test_bare_headings_merged_but_short_points_kept():
    text = "1. ОБЩИЕ ПОЛОЖЕНИЯ\n2. ЗАДАЧИ\n3. ФУНКЦИИ\n\n4. Подразделение подчиняется ректору."
    doc = _doc(InputPage(page=1, text="Текст примерного положения.\n" + text))
    chunks = chunk_document(doc, _meta(doc))
    assert [c.point_ref for c in chunks] == ["преамбула", "п. 4"]
    assert "2. ЗАДАЧИ" in chunks[0].text  # голые заголовки приклеены к предыдущему чанку
    assert chunks[1].section == "3. ФУНКЦИИ"  # последний — заголовок пункта 4


def test_page_numbers_and_symbol_bullets_removed():
    doc = _doc(InputPage(page=1, text="12\n1. Перечень:\n первый;\n второй.\n- 12 -"))
    (chunk,) = chunk_document(doc, _meta(doc))
    assert chunk.text == "1. Перечень:\n- первый;\n• второй."


def test_appendix_only_at_page_top():
    body = ("1. ОБЩИЕ ПОЛОЖЕНИЯ\n1.1. Отметка о наличии приложения оформляется так:\n"
            "Приложение 2\nна 3 л. в 1 экз.\n1.2. Следующий пункт.")
    appendix = "Приложение 1\nк Инструкции\n1. Форма бланка письма."
    doc = _doc(InputPage(page=1, text=body), InputPage(page=2, text=appendix))
    refs = [c.point_ref for c in chunk_document(doc, _meta(doc))]
    assert refs == ["п. 1.1", "п. 1.2", "приложение 1", "приложение 1, п. 1"]


def test_stamp_table_in_header_goes_to_preamble():
    stamp = InputTable(rows=[["", "ПРИЛОЖЕНИЕ УТВЕРЖДЕНО постановлением администрации от 01.07.2015 №1123"]],
                       position=0)
    data = InputTable(rows=[["Численность", "Кратность"], ["до 10", "от 1 до 3"]])
    text = "Положение\nоб оплате труда\n\n1. Оклад устанавливается по таблице."
    doc = _doc(InputPage(page=1, text=text, tables=[stamp, data]))
    chunks = chunk_document(doc, _meta(doc))
    assert [c.point_ref for c in chunks] == ["преамбула", "п. 1", "таблица 1"]
    assert chunks[0].text.startswith("ПРИЛОЖЕНИЕ УТВЕРЖДЕНО постановлением")
    assert "Численность" in chunks[2].text


def test_table_with_stamp_words_outside_header_kept():
    table = InputTable(rows=[["Принято решений", "12"]], position=1600)
    doc = _doc(InputPage(page=1, text="1. Отчёт.\n" + "Текст отчёта. " * 120, tables=[table]))
    assert any(c.chunk_type == "table" for c in chunk_document(doc, _meta(doc)))


def test_word_appendix_mid_page_and_multiline_caption():
    text = ("1. Общие положения.\n2. Выплата устанавливается по таблице (приложение 2).\n\n"
            "Приложение 2\nк Положению\n\nТаблица №1\nПоказатели оценки\n(для руководителей всех ГУ)\n")
    table = InputTable(rows=[["Показатель", "Баллы"], ["План ОМС", "60"]], position=len(text))
    doc = _doc(InputPage(page=1, text=text, tables=[table]))
    chunks = chunk_document(doc, _meta(doc))
    assert [c.point_ref for c in chunks] == ["п. 1", "п. 2", "приложение 2", "приложение 2, таблица 1"]
    assert chunks[-1].text.startswith("Таблица №1 Показатели оценки (для руководителей всех ГУ)\n\n|")


def test_table_numbers_from_ocr_captions():
    """OCR школы № 13: подпись приклеена к абзацу или с опечаткой «Таблипа»; сноски, принятые
    за таблицу, не должны занять номер 5 у настоящей таблицы 5."""
    rows = [["Должность", "Оклад"], ["Сторож", "14 766"]]
    p1 = "1. Оклады приведены в таблице 4.\n\nТаблица 4\n\n"
    p2 = "2. Выплаты указаны в таблице 5.\n\nТаблипа 5\n\n"
    p3 = "3. Оклады руководителей приведены в таблице 6. Таблица 6\n\n"
    doc = _doc(
        InputPage(page=1, text=p1, tables=[InputTable(rows=rows, position=len(p1)),
                                           InputTable(rows=[["Приказ Минтруда", "№274н"]], position=len(p1))]),
        InputPage(page=2, text=p2, tables=[InputTable(rows=rows, position=len(p2))]),
        InputPage(page=3, text=p3, tables=[InputTable(rows=rows, position=len(p3))]),
    )
    chunks = [c for c in chunk_document(doc, _meta(doc)) if c.chunk_type == "table"]
    assert [c.point_ref for c in chunks] == ["таблица 4", "таблица без номера, стр. 1", "таблица 5", "таблица 6"]
    assert chunks[2].text.startswith("Таблица 5\n\n")
    assert chunks[3].text.startswith("Таблица 6\n\n")
    text = next(c.text for c in chunk_document(doc, _meta(doc)) if c.point_ref == "п. 3")
    assert text.endswith("в таблице 6.")


def test_appendix_reference_mid_page_ignored_in_paged_docs():
    body = "1. Отметка о приложении\nоформляется так:\nПриложение 2\nна 3 л. в 1 экз.\n2. Следующий пункт."
    doc = _doc(InputPage(page=1, text=body), InputPage(page=2, text="3. Ещё пункт."))
    assert not any(c.point_ref.startswith("приложение") for c in chunk_document(doc, _meta(doc)))



def test_decimal_and_letter_table_numbers():
    """«Таблица 6.2» и «Таблица 6.3» — разные таблицы, «Таблица Б.1» — со своим номером."""
    rows = [["Параметр", "Значение"], ["Ток", "5 А"]]
    p1 = "Таблица 6.2 – Ток\n\n"
    p2 = "Таблица 6.3 – Напряжение\n\n"
    p3 = "Таблица Б.1\n\n"
    doc = _doc(
        InputPage(page=1, text=p1, tables=[InputTable(rows=rows, position=len(p1))]),
        InputPage(page=2, text=p2, tables=[InputTable(rows=rows, position=len(p2))]),
        InputPage(page=3, text=p3, tables=[InputTable(rows=rows, position=len(p3))]),
    )
    refs = [c.point_ref for c in chunk_document(doc, _meta(doc)) if c.chunk_type == "table"]
    assert refs == ["таблица 6.2", "таблица 6.3", "таблица Б.1"]
