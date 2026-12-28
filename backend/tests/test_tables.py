"""Таблицы от OCR в формате table_v1 (bench/tables/TABLE_V1.md): загрузка, склейка частей,
многоуровневая шапка, строки-группы, строки номеров колонок."""

import json
from pathlib import Path

import pytest

from app.b1_core.models import DocMeta, InputDocument
from app.b5_chunking.chunker import chunk_document
from app.b5_chunking.table_parser import is_number_row, normalize_table
from app.loader import _html_table, load_document

EXAMPLE = Path(__file__).resolve().parents[2] / "bench" / "tables" / "example_table_v1.json"


def _meta(doc: InputDocument) -> DocMeta:
    return DocMeta(doc_id="d", source_file=doc.source_file, source_sha256=doc.source_sha256, pages=len(doc.pages))


def _tables(doc: InputDocument, hard_limit: int = 8000):
    return [c for c in chunk_document(doc, _meta(doc), hard_limit=hard_limit) if c.chunk_type == "table"]


def _cell(row, col, text, rowspan=1, colspan=1):
    return {"row": row, "col": col, "rowspan": rowspan, "colspan": colspan, "text": text}


def _doc(tmp_path, pages: list[dict]) -> InputDocument:
    p = tmp_path / "t.json"
    p.write_text(json.dumps({"schema_version": "table_v1", "source_file": "t.pdf", "pages": pages},
                            ensure_ascii=False), "utf-8")
    return load_document(p)


# Синтетическая таблица: шапка в две строки, строка номеров колонок, группы во всю ширину,
# таблица продолжается на следующей странице (там снова строка номеров колонок)
HEAD = [
    _cell(0, 0, "Квалификационные уровни", rowspan=2),
    _cell(0, 1, "Должности", rowspan=2),
    _cell(0, 2, "Минимальный размер оклада (руб.)", colspan=2),
    _cell(1, 2, "с 01.10.2013"), _cell(1, 3, "с 01.01.2014"),
    _cell(2, 0, "1"), _cell(2, 1, "2"), _cell(2, 2, "3"), _cell(2, 3, "4"),
]
GROUP1 = "Профессиональная квалификационная группа «Общеотраслевые должности служащих первого уровня»"
GROUP2 = "Профессиональная квалификационная группа «Общеотраслевые должности служащих второго уровня»"


def _pay_table_example(tmp_path) -> InputDocument:
    part1 = HEAD + [
        _cell(3, 0, GROUP1, colspan=3), _cell(3, 3, ""),
        _cell(4, 0, "1 квалификационный уровень"), _cell(4, 1, "Архивариус"), _cell(4, 2, "2 462"),
        _cell(4, 3, "2 560"),
        _cell(5, 0, GROUP2, colspan=4),
        _cell(6, 0, "1 квалификационный уровень"), _cell(6, 1, "Техники"), _cell(6, 2, "3 030"),
        _cell(6, 3, "3 151"),
    ]
    part2 = [
        _cell(0, 0, "1"), _cell(0, 1, "2"), _cell(0, 2, "3"), _cell(0, 3, "4"),
        _cell(1, 0, "4 квалификационный уровень"), _cell(1, 1, "Ведущий специалист"), _cell(1, 2, "4 167"),
        _cell(1, 3, "4 334"),
    ]
    return _doc(tmp_path, [
        {"page": 1, "text": "Приложение № 1\n\n", "tables": [
            {"id": "p001_t01", "position": None, "caption": None, "continues": None, "header_rows": None,
             "n_rows": 7, "n_cols": 4, "cells": part1}]},
        {"page": 2, "text": "Примечание.", "tables": [
            {"id": "p002_t01", "position": 0, "caption": None, "continues": "p001_t01", "header_rows": None,
             "n_rows": 2, "n_cols": 4, "cells": part2}]},
    ])


@pytest.mark.skipif(not EXAMPLE.exists(), reason="нет bench/tables/example_table_v1.json")
def test_example_table_v1_loaded_and_parts_glued():
    doc = load_document(EXAMPLE)
    t = doc.pages[0].tables[0]
    assert t.header_rows == 2 and t.id == "p004_t01" and t.caption.startswith("Таблица 1")
    assert t.rows[0] == ["Должность", "Оклад, руб.", "Оклад, руб."]  # объединения развёрнуты
    assert doc.pages[1].tables[0].continues == "p004_t01"

    (chunk,) = _tables(doc)
    lines = chunk.text.split("\n")
    assert lines[0] == "Таблица 1. Размеры должностных окладов"
    assert lines[2] == "| Должность | Оклад, руб. / 2020 | Оклад, руб. / 2021 |"
    assert lines[4:] == ["| Профессор | 45 000 | 47 000 |", "| Доцент | 38 000 |  |", "| Ассистент | 30 000 | 31 500 |"]
    assert (chunk.page, chunk.page_end) == (4, 5)


def test_two_level_header_groups_and_number_rows(tmp_path):
    (chunk,) = _tables(_pay_table_example(tmp_path))
    lines = chunk.text.split("\n")
    assert lines[2] == ("| Квалификационные уровни | Должности | Минимальный размер оклада (руб.) / с 01.10.2013 "
                        "| Минимальный размер оклада (руб.) / с 01.01.2014 |")
    assert f"| {GROUP1} |  |  |  |" in lines  # группа — один раз, а не копия в каждой ячейке
    assert f"| {GROUP2} |  |  |  |" in lines
    assert "| 1 | 2 | 3 | 4 |" not in lines  # строки номеров колонок (и повтор на стр. 2) убраны
    assert lines[-1] == "| 4 квалификационный уровень | Ведущий специалист | 4 167 | 4 334 |"  # часть со стр. 2
    assert (chunk.page, chunk.page_end) == (1, 2)


def test_big_table_part_carries_header_and_group(tmp_path):
    chunks = _tables(_pay_table_example(tmp_path), hard_limit=420)
    assert len(chunks) > 1
    last = chunks[-1].text.split("\n")
    assert "с 01.01.2014" in last[2]  # шапка в каждой части
    assert last[4] == f"| {GROUP2} |  |  |  |"  # и текущая группа
    assert last[-1].startswith("| 4 квалификационный уровень")
    assert chunks[-1].page_end == 2 and chunks[0].page == 1
    for c in chunks:  # группа не остаётся последней строкой части
        assert not c.text.split("\n")[-1].startswith("| Профессиональная")


def test_header_repeated_on_next_page_dropped(tmp_path):
    head = [_cell(0, 0, "Показатель"), _cell(0, 1, "Баллы")]
    doc = _doc(tmp_path, [
        {"page": 1, "text": "", "tables": [{"id": "a", "continues": None, "n_rows": 2, "n_cols": 2,
                                            "cells": head + [_cell(1, 0, "План"), _cell(1, 1, "60")]}]},
        {"page": 2, "text": "Текст до таблицы.\n\n", "tables": [
            {"id": "b", "continues": "a", "position": 19, "n_rows": 2, "n_cols": 2,
             "cells": head + [_cell(1, 0, "Задание"), _cell(1, 1, "25")]}]},
    ])
    (chunk,) = _tables(doc)
    assert chunk.text.count("Показатель") == 1 and chunk.text.endswith("| Задание | 25 |")


def test_table_v1_without_continues_not_glued(tmp_path):
    """У table_v1 склейка только по continues: таблица в начале страницы с тем же числом колонок —
    отдельная таблица, если OCR не сказал иначе."""
    t = {"n_rows": 2, "n_cols": 2, "continues": None,
         "cells": [_cell(0, 0, "A"), _cell(0, 1, "B"), _cell(1, 0, "1"), _cell(1, 1, "2")]}
    doc = _doc(tmp_path, [{"page": 1, "text": "", "tables": [{**t, "id": "a"}]},
                          {"page": 2, "text": "", "tables": [{**t, "id": "b", "position": 0}]}])
    assert len(_tables(doc)) == 2


def test_html_group_row_and_rowspan_header():
    t = _html_table('<table><tr><td rowspan="2">Уровень</td><td colspan="2">Оклад</td></tr>'
                    "<tr><td>2020</td><td>2021</td></tr>"
                    '<tr><td>1.</td><td colspan="2">ПКГ первого уровня</td></tr>'
                    "<tr><td>Архивариус</td><td>100</td><td>110</td></tr></table>")
    assert t.header_rows == 2 and t.group_rows == [2]
    table = normalize_table(t.rows, t.header_rows, t.group_rows)
    assert table.header == ["Уровень", "Оклад / 2020", "Оклад / 2021"]
    assert table.groups == {0: "1. ПКГ первого уровня"} and table.body[1] == ["Архивариус", "100", "110"]


def test_sub_row_with_other_cells_is_not_group():
    # «Международный уровень» во всю ширину критериев, но рядом объединённая сверху ячейка с текстом
    t = _html_table('<table><tr><td>№</td><td>Критерий</td><td>Баллы</td><td>Кто</td></tr>'
                    '<tr><td rowspan="2">1</td><td colspan="2">Международный уровень</td><td rowspan="2">Отв.</td></tr>'
                    "<tr><td>1 место</td><td>200</td></tr></table>")
    assert t.group_rows == []


def test_number_row_and_duplicate_columns():
    assert is_number_row(["1", "2", "3", "4"]) and is_number_row(["1.", "2.", "3."])
    assert not is_number_row(["1", "Архивариус", "2 462"]) and not is_number_row(["2", "3"])
    # Колонки, разрезанные объединёнными ячейками (серебряный эталон, вёрстка PDF), склеиваются
    rows = [["ПКГ", "Оклад", "Оклад", "Оклад"], ["рук/1", "", "48 700", ""], ["рук/2", "52 097", "52 097", "52 097"]]
    table = normalize_table(rows)
    assert table.header == ["ПКГ", "Оклад"] and table.body == [["рук/1", "48 700"], ["рук/2", "52 097"]]


def test_rows_without_span_info_guess_group():
    rows = [["Должность", "Оклад", "Надбавка"], ["2 уровень", "2 уровень", "2 уровень"], ["Инженер", "100", "5"]]
    assert normalize_table(rows).groups == {0: "2 уровень"}
    assert normalize_table(rows, group_rows=[]).groups == {}


def test_continues_row_appended_to_last_row(tmp_path):
    """table_v1.1 continues_row: строка, разрезанная разрывом страницы, — одна строка таблицы."""
    head = [_cell(0, 0, "Должность"), _cell(0, 1, "Оклад")]
    doc = _doc(tmp_path, [
        {"page": 1, "text": "", "tables": [{"id": "a", "continues": None, "n_rows": 3, "n_cols": 2, "cells": head + [
            _cell(1, 0, "Архивариус"), _cell(1, 1, "2 462"),
            _cell(2, 0, "Заведующий студенческим"), _cell(2, 1, "")]}]},
        {"page": 2, "text": "", "tables": [{"id": "b", "continues": "a", "continues_row": True, "position": 0,
                                            "header_rows": 1, "n_rows": 3, "n_cols": 2, "cells": head + [
            _cell(1, 0, "общежи-"), _cell(1, 1, "52 097"),
            _cell(2, 0, "Паспортист"), _cell(2, 1, "25 369")]}]},
    ])
    (chunk,) = _tables(doc)
    lines = chunk.text.split("\n")
    assert "| Заведующий студенческим общежи- | 52 097 |" in lines
    assert lines[-1] == "| Паспортист | 25 369 |" and chunk.text.count("Должность") == 1


def test_continues_row_joins_hyphenated_word():
    from app.b5_chunking.linearizer import _join_cut
    assert _join_cut("долж-", "ность") == "должность"
    assert _join_cut("Заведующий", "общежитием") == "Заведующий\nобщежитием"
    assert _join_cut("", "52 097") == "52 097"


def test_header_rows_zero_key_value_table(tmp_path):
    """header_rows = 0 от OCR — шапки нет (таблица «ключ — значение»): первая строка — данные."""
    doc = _doc(tmp_path, [{"page": 1, "text": "", "tables": [
        {"id": "a", "continues": None, "header_rows": 0, "n_rows": 3, "n_cols": 2, "cells": [
            _cell(0, 0, "Наименование"), _cell(0, 1, "Общий отдел"),
            _cell(1, 0, "Вид подразделения"), _cell(1, 1, "административно-управленческое"),
            _cell(2, 0, "Сокращение (англ.)"), _cell(2, 1, "Administrative Department")]}]}])
    t = doc.pages[0].tables[0]
    assert t.header_rows == 0
    (chunk,) = _tables(doc)
    lines = chunk.text.split("\n")
    assert "| Наименование | Общий отдел |" in lines[4:]  # первая строка — в данных, не в шапке
    assert "Вид подразделения" not in lines[2]


def test_header_rows_given_overrides_guess_and_skips_repeat(tmp_path):
    # Первая строка объединена по вертикали на 3 строки («№» на всю таблицу), но OCR говорит: шапка — 1 строка
    cells = [_cell(0, 0, "Раздел", rowspan=3), _cell(0, 1, "Показатель"), _cell(1, 1, "План"), _cell(2, 1, "Факт")]
    doc = _doc(tmp_path, [
        {"page": 1, "text": "", "tables": [{"id": "a", "continues": None, "header_rows": 1, "n_rows": 3,
                                            "n_cols": 2, "cells": cells}]},
        # продолжение: повтор шапки в 1 строку, который отличается от шапки части 1 (OCR прочёл иначе)
        {"page": 2, "text": "", "tables": [{"id": "b", "continues": "a", "header_rows": 1, "position": 0,
                                            "n_rows": 2, "n_cols": 2, "cells": [
            _cell(0, 0, "Раздeл"), _cell(0, 1, "Показатель"), _cell(1, 0, "Итог"), _cell(1, 1, "Отчёт")]}]},
    ])
    assert doc.pages[0].tables[0].header_rows == 1
    (chunk,) = _tables(doc)
    lines = chunk.text.split("\n")
    assert lines[2] == "| Раздел | Показатель |" and "Раздeл" not in chunk.text
    assert lines[4:] == ["| Раздел | План |", "| Раздел | Факт |", "| Итог | Отчёт |"]


def test_page_header_kept_in_meta_not_in_every_chunk(tmp_path):
    """table_v1.1 page.header (колонтитул) — в карточке документа и один раз в первом чанке."""
    from app.b4_extract.extractor import extract_meta, header_text
    from app.config import Settings

    head = "ФГБОУ ВО «СГУВТ»\nСТО 12-2020"
    body = "\n\n".join(f"{i}. Пункт номер {i} положения о порядке работы, достаточно длинный текст." for i in range(1, 4))
    doc = _doc(tmp_path, [
        {"page": 1, "text": "ПОЛОЖЕНИЕ\nо практике\n\n" + body, "tables": []},
        {"page": 2, "header": head, "text": body.replace("Пункт", "Раздел"), "tables": []},
        {"page": 3, "header": head, "text": body.replace("Пункт", "Глава"), "tables": []},
    ])
    assert doc.pages[1].header == head and doc.pages[0].header is None
    assert "СТО 12-2020" not in header_text(doc)  # на первой странице колонтитула нет
    meta = extract_meta(doc, Settings(), use_llm=False)
    assert meta.page_header == head
    chunks = chunk_document(doc, meta)
    assert chunks[0].text.startswith(head) and all("СТО 12-2020" not in c.text for c in chunks[1:])


def test_first_page_header_used_for_requisites(tmp_path):
    from app.b4_extract.extractor import header_text

    doc = _doc(tmp_path, [{"page": 1, "header": "АО «Ромашка» СТП 7-2021", "text": "ПОЛОЖЕНИЕ", "tables": []}])
    assert header_text(doc).startswith("АО «Ромашка» СТП 7-2021")


KANSK = ('<table><tr><td>№</td><td>Направление</td><td colspan="2">Место</td><td>Размер</td><td>Кто</td></tr>'
         '<tr><td rowspan="7">4</td><td rowspan="7">Участие в «Ворлдскилс»</td>'
         '<td colspan="3">Международный уровень</td><td rowspan="7"></td></tr>'
         '<tr><td colspan="2">1 место</td><td>400</td></tr>'
         '<tr><td colspan="2">2 место</td><td>350</td></tr>'
         '<tr><td colspan="3">Всероссийский уровень</td></tr>'
         '<tr><td colspan="2">1 место</td><td>300</td></tr>'
         '<tr><td colspan="2">2 место</td><td>250</td></tr>'
         '<tr><td colspan="2">за участие</td><td>150</td></tr></table>')


def test_subgroup_inside_vertical_block_prefixes_rows():
    """Подгруппа рядом с объединёнными по вертикали ячейками (tb-kansk-ws-ru2): уровень — в каждой строке."""
    t = _html_table(KANSK)
    table = normalize_table(t.rows, t.header_rows, t.group_rows)
    body = [r for r in table.body]
    assert ["4", "Участие в «Ворлдскилс»", "Всероссийский уровень: 2 место", "250", ""] in body
    assert ["4", "Участие в «Ворлдскилс»", "Международный уровень: 2 место", "350", ""] in body
    assert ["4", "Участие в «Ворлдскилс»", "Всероссийский уровень: за участие", "150", ""] in body
    assert t.group_rows == []


def test_group_is_single_filled_cell_not_only_full_width():
    # p_pay_table_example: группа colspan=3 и пустая 4-я ячейка; группа без объединения — тоже одна непустая ячейка
    t = _html_table("<table><tr><td>Уровень</td><td>Должность</td><td>2013</td><td>2014</td></tr>"
                    '<tr><td colspan="3">ПКГ первого уровня</td><td></td></tr>'
                    "<tr><td>1 уровень</td><td>Архивариус</td><td>100</td><td>110</td></tr>"
                    "<tr><td>ПКГ второго уровня</td><td></td><td></td><td></td></tr>"
                    "<tr><td>1 уровень</td><td>Техник</td><td>200</td><td></td></tr>"
                    "<tr><td></td><td>Инженер</td><td></td><td></td></tr></table>")
    # строка 5: одиночный текст не в первой колонке — пропуск значений, а не группа
    assert t.group_rows == [1, 3]


def test_cut_group_row_stays_group_after_continues_row(tmp_path):
    """Строка-группа, разрезанная разрывом страницы (низ — в тех же колонках), остаётся группой."""
    head = [_cell(0, 0, "№"), _cell(0, 1, "Уровень"), _cell(0, 2, "Оклад")]
    doc = _doc(tmp_path, [
        {"page": 1, "text": "", "tables": [{"id": "a", "continues": None, "header_rows": 1, "n_rows": 3, "n_cols": 3,
                                            "cells": head + [_cell(1, 0, "1.1."), _cell(1, 1, "Архивариус"), _cell(1, 2, "100"),
                                                             _cell(2, 0, "2."), _cell(2, 1, "ПКГ «Общеотраслевые", colspan=2)]}]},
        {"page": 2, "text": "", "tables": [{"id": "b", "continues": "a", "continues_row": True, "header_rows": 1,
                                            "position": 0, "n_rows": 3, "n_cols": 3, "cells": head + [
            _cell(1, 0, ""), _cell(1, 1, "должности второго уровня»", colspan=2),
            _cell(2, 0, "2.1."), _cell(2, 1, "Техник"), _cell(2, 2, "200")]}]},
    ])
    (chunk,) = _tables(doc)
    assert "| 2. ПКГ «Общеотраслевые должности второго уровня» |  |  |" in chunk.text.split("\n")


def test_table_limit_separate_from_text_limit(tmp_path):
    """Часть большой таблицы режется по своему лимиту (table_limit), текст — по hard_limit."""
    doc = _pay_table_example(tmp_path)
    whole = [c for c in chunk_document(doc, _meta(doc)) if c.chunk_type == "table"]
    parts = [c for c in chunk_document(doc, _meta(doc), table_limit=420) if c.chunk_type == "table"]
    assert len(whole) == 1 and len(parts) > 1 and all(len(c.text) <= 420 for c in parts)
