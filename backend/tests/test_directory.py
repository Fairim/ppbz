"""Проверки справочника: OCR → записи и точный поиск в локальном Qdrant, без LLM."""

from types import SimpleNamespace as NS

import pytest
from qdrant_client import QdrantClient

from app.b1_core.models import Chunk, DocMeta, InputDocument, InputPage, InputTable
from app.b5_chunking.chunker import chunk_document
from app.config import Settings
from app.rag.embeddings import Embedding, SparseVec
from app.rag.index import ChunkIndex, SearchFilters
from app.rag.tools import ToolExecutor


HEADER = ["Ф. И. О.", "Должность", "IP-телефон", "Аналоговый телефон", "Городской телефон"]


def make_doc(rows, source="people.pdf", key="file:people.pdf"):
    return InputDocument(source_file=source, source_sha256="0" * 64, source_key=key,
                         pages=[InputPage(page=3, tables=[InputTable(rows=[HEADER, *rows], header_rows=1)])])


def chunks(doc, *, directory_mode=False):
    meta = DocMeta(doc_id="same-meta-id", source_file=doc.source_file, source_sha256=doc.source_sha256,
                   source_key=doc.source_key, pages=len(doc.pages), title="Телефонный справочник")
    return chunk_document(doc, meta, directory_mode=directory_mode)


def entries(doc):
    return [c for c in chunks(doc) if c.chunk_type == "directory_entry"]


def test_one_person_per_chunk_with_strings_nulls_and_groups():
    doc = make_doc([
        ["Отдел кадров"] * 5,
        ["Иванов Иван Иванович", "Начальник отдела", "0012", "", "+7 (000) 123-45-67"],
        ["Иванов Пётр Петрович", "Специалист", "0013", "012-34", ""],
    ])
    people = entries(doc)
    assert len(people) == 2
    assert len({p.chunk_id for p in people}) == 2
    assert people[0].IP_phone_number == "0012"
    assert people[0].analog_phone_number is None
    assert people[1].city_phone_number is None
    assert people[0].department == "Отдел кадров"
    assert people[0].page == 3
    assert "Иванов Иван Иванович" in people[0].embed_text()
    assert people[0].model_dump()["full_name"] == "Иванов Иван Иванович"


def test_continued_row_and_repeated_header_are_reassembled_first():
    doc = make_doc([["Иванов Иван Иванович", "Начальник", "0012", "", ""]])
    doc.pages[0].tables[0].id = "p3t1"
    doc.pages.append(InputPage(page=4, tables=[InputTable(
        rows=[HEADER, ["", "отдела", "", "", ""],
              ["Петров Пётр Петрович", "Специалист", "0013", "", ""]],
        header_rows=1, id="p4t1", continues="p3t1", continues_row=True)]))
    people = entries(doc)
    assert len(people) == 2
    assert "отдела" in people[0].profession
    assert people[1].page == 4


def test_reordering_columns_uses_labels_not_fixed_positions():
    doc = make_doc([])
    doc.pages[0].tables[0].rows = [
        ["Городской телефон", "Должность", "ФИО", "IP-телефон"],
        ["+7 000 1234567", "Инженер", "Петров П. П.", "0010"],
    ]
    person, = entries(doc)
    assert person.full_name == "Петров П. П."
    assert person.IP_phone_number == "0010"
    assert person.city_phone_number == "+7 000 1234567"


def test_bad_rows_keep_original_table_instead_of_silently_losing_data():
    doc = make_doc([["Иванов Иван Иванович", "Начальник", "0012", "", ""],
                    ["", "Инженер", "0013", "", ""]])
    result = chunks(doc)
    person, = [c for c in result if c.chunk_type == "directory_entry"]
    assert person.IP_phone_number == "0012"
    assert "0013" not in person.text
    assert any(c.chunk_type == "table" and "0013" in c.text for c in result)


def test_ordinary_table_stays_a_table():
    doc = make_doc([])
    doc.pages[0].tables[0].rows = [["Должность", "Оклад"], ["Инженер", "50000"]]
    assert not entries(doc)
    assert any(c.chunk_type == "table" for c in chunks(doc))


@pytest.mark.parametrize("name_header", ["ФИО", "ФИО сотрудника", "Ф. И. О. работника"])
def test_directory_without_profession_splits_each_employee_from_ocr_cells(tmp_path, name_header):
    import json
    from app.loader import load_document

    rows = [[name_header, "Номер", "Запасной номер"],
            ["Иванов Иван Иванович", "0012", "5195717"],
            ["Петров Пётр Петрович", "0013", ""]]
    path = tmp_path / "directory.json"
    path.write_text(json.dumps({"source_file": "directory.pdf", "pages": [{"page": 1, "tables": [{
        "header_rows": 1, "cells": [{"row": r, "col": c, "text": text}
                                    for r, row in enumerate(rows) for c, text in enumerate(row)]
    }]}]}), encoding="utf-8")
    result = chunks(load_document(path))
    assert len(result) == 2 and all(c.chunk_type == "directory_entry" for c in result)
    a, b = result
    assert a.chunk_id != b.chunk_id
    assert (a.full_name, a.phone_number, a.backup_phone_number) == ("Иванов Иван Иванович", "0012", "5195717")
    assert (b.full_name, b.phone_number, b.backup_phone_number) == ("Петров Пётр Петрович", "0013", None)
    assert a.profession is b.profession is None
    assert "Петров" not in a.text and "Иванов" not in b.text


@pytest.mark.parametrize("rows", [
    [["ФИО сотрудника", "Оклад"], ["Иванов Иван Иванович", "50000"], ["Петров Пётр Петрович", "60000"]],
    [["Служба", "Телефон"], ["Охрана", "4960"], ["Диспетчерская", "0013"]],
])
def test_tables_without_directory_headers_keep_normal_table_chunking(rows):
    doc = make_doc([])
    doc.pages[0].tables[0].rows = rows
    result = chunks(doc)
    assert len(result) == 1 and result[0].chunk_type == "table"
    assert all(row[0] in result[0].text for row in rows[1:])


def test_explicit_directory_mode_keeps_500_unknown_rows_separate_and_all_columns():
    doc = make_doc([])
    doc.pages[0].tables[0].rows = [
        ["Получатель", "Связь", "Примечание"],
        *[["Иванов Иван Иванович", f"{i:04d}", f"Отдельная запись {i}"] for i in range(500)],
    ]
    normal = chunks(doc)
    assert len(normal) < 500 and all(c.chunk_type == "table" for c in normal)
    result = chunks(doc, directory_mode=True)
    assert len(result) == len({c.chunk_id for c in result}) == 500
    for i, c in enumerate(result):
        assert c.point_ref.endswith(f"строка {i + 1}")
        assert len(c.text.splitlines()) == 3  # header, separator, exactly one data row
        assert f"| Иванов Иван Иванович | {i:04d} | Отдельная запись {i} |" in c.text
        assert c.page == c.page_end == 3


def test_explicit_directory_mode_preserves_structured_people_and_shared_contacts():
    doc = make_doc([["Иванов Иван Иванович", "Инженер", "0012", "", ""],
                    ["При пожаре", "-", "4960", "", "5195717"]])
    a, b = chunks(doc, directory_mode=True)
    assert a.chunk_type == b.chunk_type == "directory_entry"
    assert a.full_name == "Иванов Иван Иванович" and a.IP_phone_number == "0012"
    assert b.contact_name == "При пожаре" and b.city_phone_number == "5195717"


@pytest.mark.parametrize("module", ["app.ingest", "app.ocr_import"])
def test_directory_flag_saves_500_separate_rows_without_index_or_llm(tmp_path, module):
    import json
    import os
    from pathlib import Path
    import subprocess
    import sys

    source = tmp_path / "OCR/storage/verified/book.json"
    source.parent.mkdir(parents=True)
    source.write_text(json.dumps({
        "source_file": "directory.pdf", "source_sha256": "a" * 64, "verified_at": "2026-12-01T00:00:00Z",
        "pages": [{"page": 1, "text": "", "tables": [{"rows": [
            ["Получатель", "Связь"], *[["Иванов Иван Иванович", f"{i:04d}"] for i in range(500)]
        ]}]}],
    }), encoding="utf-8")
    storage = tmp_path / "output"
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
           "RAG_STORAGE_DIR": str(storage), "RAG_DIRECTORY_MODE": "false"}
    run = subprocess.run([sys.executable, "-m", module, str(source), "--directory", "--no-index", "--no-llm"],
                         env=env, capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    path, = storage.glob("chunks/*/chunks.jsonl")
    result = [json.loads(line) for line in path.read_text().splitlines()]
    assert len(result) == len({c["chunk_id"] for c in result}) == 500
    assert all(len(c["text"].splitlines()) == 3 for c in result)


def test_generic_numbers_and_single_cell_departments_after_row_thirty():
    doc = make_doc([])
    header = ["ФИО", "Должность", "Номер", "Запасной номер"]
    first = [[f"Иванов Иван Сотрудникович", "Начальник" if i == 0 else "Инженер",
              f"8950505{i:04d}", "" if i % 2 else f"00{i:03d}"] for i in range(35)]
    second = [["Петров Пётр Петрович", "Мастер", "+7 (900) 100-20-30", "0010"]]
    doc.pages[0].tables[0].rows = [header, ["Первый отдел"], *first, ["Второй отдел"], *second]
    people = entries(doc)
    assert len(people) == 36
    assert all(p.department == "Первый отдел" for p in people[:35])
    assert people[27].phone_number == "89505050027"
    assert people[27].backup_phone_number is None
    assert people[-1].department == "Второй отдел"
    assert people[-1].backup_phone_number == "0010"
    assert people[0].IP_phone_number is None and people[0].city_phone_number is None


def test_departments_carry_across_page_ids_repeated_headers_and_later_explicit_link():
    header = ["ФИО", "Должность", "Номер", "Запасной номер"]
    doc = make_doc([])
    doc.pages = []
    for page in range(1, 4):
        body = [["Отдел кадров"]] if page == 1 else []
        for i in range(30):
            if page == 2 and i == 5:
                body.append(["Технический отдел"])
            body.append([f"Иванов Иван Иванович", "Инженер", f"{page}{i:04d}", ""])
        doc.pages.append(InputPage(page=page, tables=[InputTable(
            rows=[header, *body], header_rows=1, id=f"p{page}t1",
            continues="p2t1" if page == 3 else None)]))
    people = entries(doc)
    assert len(people) == 90
    assert all(p.department == "Отдел кадров" for p in people[:35])
    assert all(p.department == "Технический отдел" for p in people[35:])
    assert [p.page for p in people] == [1] * 30 + [2] * 30 + [3] * 30
    assert people[29].phone_number == "10029"
    assert people[30].phone_number == "20000"


def test_department_heading_and_employee_cells_split_over_pages():
    doc = make_doc([["Производственно-техни-", "", "", "", ""]])
    doc.pages[0].tables[0].id = "t1"
    doc.pages.append(InputPage(page=4, tables=[InputTable(
        rows=[HEADER, ["ческий отдел", "", "", "", ""],
              ["Иванов Иван Иванович", "Начальник", "0012", "", ""]],
        header_rows=1, id="t2", continues="t1", continues_row=True)]))
    doc.pages.append(InputPage(page=5, tables=[InputTable(
        rows=[HEADER, ["", "отдела", "", "", ""],
              ["Отдел снабжения", "", "", "", ""],
              ["Петров Пётр Петрович", "Мастер", "", "", ""]],
        header_rows=1, id="t3", continues="t2", continues_row=True)]))
    a, b = entries(doc)
    assert a.department == "Производственно-технический отдел"
    assert a.profession == "Начальник\nотдела"
    assert a.IP_phone_number == "0012"
    assert (a.page, a.page_end) == (4, 5)
    assert b.department == "Отдел снабжения"
    assert b.IP_phone_number is None


def test_bad_row_thirty_does_not_disable_other_people_or_change_department():
    doc = make_doc([["Первый отдел"], *[
        ["Иванов Иван Иванович", "Инженер", f"{i:04d}", "", ""] for i in range(29)],
        ["", "Инженер", "9999", "", ""],
        ["Петров Пётр Петрович", "Мастер", "0030", "", ""]])
    result = chunks(doc)
    people = [c for c in result if c.chunk_type == "directory_entry"]
    assert len(people) == 30
    assert all(p.department == "Первый отдел" for p in people)
    assert people[-1].IP_phone_number == "0030"
    assert all("9999" not in p.text for p in people)
    raw, = [c for c in result if c.chunk_type == "table"]
    assert "9999" in raw.text and "Первый отдел" in raw.text


def test_department_does_not_leak_to_separate_table_or_through_intervening_text():
    doc = make_doc([["Первый отдел"], ["Иванов Иван Иванович", "Инженер", "0012", "", ""]])
    doc.pages[0].tables[0].id = "t1"
    doc.pages.append(InputPage(page=4, text="Другой список сотрудников.", tables=[InputTable(
        rows=[HEADER, ["Петров Пётр Петрович", "Мастер", "0013", "", ""]],
        header_rows=1, id="t2")]))
    a, b = entries(doc)
    assert a.department == "Первый отдел"
    assert b.department is None


def test_name_only_person_is_not_mistaken_for_department():
    doc = make_doc([["Отдел кадров"], ["Иванов Иван Иванович"],
                    ["Петров Пётр Петрович", "Мастер", "0013", "", ""]])
    a, b = entries(doc)
    assert a.department == b.department == "Отдел кадров"
    assert a.IP_phone_number is None


def test_profession_only_row_does_not_replace_department():
    doc = make_doc([["Первый отдел"], ["", "Инженер", "", "", ""],
                    ["иванов иван иванович"],
                    ["Петров Пётр Петрович", "Мастер", "0013", "", ""]])
    a, b = entries(doc)
    assert a.department == b.department == "Первый отдел"


def test_ragged_markdown_and_html_departments_reach_directory_chunks(tmp_path):
    from app.loader import load_document

    for suffix, text in [
        ('md', '|ФИО|Должность|Номер|Запасной номер|\n|---|---|---|---|\n'
               '|Первый отдел|\n|Иванов Иван Иванович|Начальник|89505059266||'),
        ('json', '')]:
        path = tmp_path / ('phonebook.' + suffix)
        if suffix == 'json':
            import json
            path.write_text(json.dumps({'pages': [{'page': 1, 'text': '', 'tables': [
                '<table><tr><th>ФИО</th><th>Должность</th><th>Номер</th><th>Запасной номер</th></tr>'
                '<tr><td colspan="4">Первый отдел</td></tr>'
                '<tr><td>Иванов Иван Иванович</td><td>Начальник</td><td>89505059266</td><td></td></tr></table>'
            ]}]}))
        else:
            path.write_text(text)
        person, = entries(load_document(path))
        assert person.department == 'Первый отдел'
        assert person.phone_number == '89505059266'


def test_html_name_paragraphs_reach_search_context_with_spaces(index):
    from app.loader import extract_tables

    _, tables = extract_tables(
        "<table><tr><th>ФИО</th><th>Номер</th></tr>"
        "<tr><td><p>Ива<span>нов</span></p><p>Иван</p><p>Иванович</p></td><td>0007</td></tr></table>"
    )
    assert tables[0].rows[1][0] == "Иванов\nИван\nИванович"
    doc = make_doc([])
    doc.pages[0].tables = tables
    add(index, entries(doc))
    person, = index.directory_search("Иванов", SearchFilters())
    assert person.full_name == "Иванов Иван Иванович" and person.contact_name is None
    assert person.phone_number == "0007"
    executor = ToolExecutor(None, index, None, 16000)
    executor.question = "Телефон Иванова"
    context = executor.run("search_documents", {"query": "Иванов"})
    assert "ФИО: Иванов Иван Иванович" in context and "Номер: 0007" in context


@pytest.mark.parametrize(("raw", "expected"), [
    ("ИвановИванИванович", "Иванов Иван Иванович"),
    ("Петрова АннаИльинична", "Петрова Анна Ильинична"),
    ("ПетровП.П.", "Петров П. П."),
])
def test_directory_restores_visible_name_boundaries_and_preserves_contact(raw, expected):
    doc = make_doc([["Отдел кадров"], [raw],
                    ["Иванов Иван Иванович", "Инженер", "0012", "", ""],
                    ["ОхранаЦеха", "", "0013", "", ""]])
    person, other, contact = entries(doc)
    assert person.full_name == expected and person.contact_name is None
    assert person.department == other.department == "Отдел кадров"
    assert contact.contact_name == "ОхранаЦеха" and contact.full_name is None


def test_directory_generic_numbers_roundtrip_in_exact_lookup(index):
    doc = make_doc([])
    doc.pages[0].tables[0].rows = [
        ["ФИО", "Должность", "Номер", "Запасной номер"], ["Отдел кадров"],
        ["Иванов Иван Иванович", "Начальник", "89505059266", "0010"]]
    add(index, entries(doc))
    person, = index.directory_search("Иванов", SearchFilters())
    assert person.department == "Отдел кадров"
    assert person.phone_number == "89505059266" and person.backup_phone_number == "0010"
    assert "Подразделение: Отдел кадров" in person.text
    assert "Номер: 89505059266" in person.embed_text()


@pytest.mark.parametrize("label", ["При пожаре", "ПРИ ПОЖАРЕ", "Охрана", "Диспетчерская",
                                    "Бюро пропусков", "Аварийная служба"])
def test_shared_contacts_keep_their_label_and_own_numbers(label):
    doc = make_doc([])
    doc.pages[0].tables[0].rows = [
        ["ФИО", "Должность", "Номер", "Запасной номер"], ["Первый отдел"],
        [label, "-", "4960", "5195717"],
        ["Иванов Иван Иванович", "Инженер", "0012", ""]]
    contact, person = entries(doc)
    assert contact.full_name is None
    assert contact.contact_name == label
    assert contact.profession is None
    assert (contact.phone_number, contact.backup_phone_number) == ("4960", "5195717")
    assert f"Контакт: {label}" in contact.text and "ФИО:" not in contact.text
    assert contact.department == person.department == "Первый отдел"
    assert person.full_name == "Иванов Иван Иванович" and person.contact_name is None
    assert "4960" not in person.text and "5195717" not in person.text


def test_shared_contact_with_missing_profession_and_single_phone_stays_a_record():
    doc = make_doc([["Отдел кадров"], ["Охрана", "", "004960", "", ""],
                    ["Петров П. П.", "", "0013", "", ""]])
    contact, person = entries(doc)
    assert contact.contact_name == "Охрана" and contact.IP_phone_number == "004960"
    assert person.full_name == "Петров П. П."
    assert contact.department == person.department == "Отдел кадров"


@pytest.mark.parametrize("query", ["При пожаре", "Куда звонить при пожаре?", "пожаре"])
def test_shared_contacts_are_found_by_label_without_matching_common_prepositions(index, query):
    def shared(source, key):
        doc = make_doc([], source, key)
        doc.pages[0].tables[0].rows = [
            ["ФИО", "Должность", "Номер", "Запасной номер"],
            ["При пожаре", "-", "4960", "5195717"],
            ["При аварии", "-", "7777", ""],
            ["Иванов Иван Иванович", "Инженер", "0012", ""]]
        return entries(doc)

    add(index, shared("people.pdf", "file:people.pdf") + shared("other.pdf", "file:other.pdf"))
    found, = index.directory_search(query, SearchFilters(source_keys=["file:people.pdf"]))
    assert found.contact_name == "При пожаре"
    assert (found.phone_number, found.backup_phone_number) == ("4960", "5195717")
    assert index.directory_search("При каких условиях звонить?", SearchFilters()) == []


def test_shared_contact_does_not_hide_namesakes_or_use_neighboring_numbers(index):
    doc = make_doc([["Иванов Иван Иванович", "Инженер", "0012", "", ""],
                    ["При пожаре", "-", "4960", "", "5195717"]])
    add(index, entries(doc))

    def unexpected(*args, **kwargs):
        raise AssertionError("Точный контакт должен находиться без векторного поиска")

    executor = ToolExecutor(NS(search=unexpected), index, None, 16000)
    executor.question = "Куда звонить при пожаре?"
    contact, = executor._search("общий номер", SearchFilters())
    assert contact.contact_name == "При пожаре" and contact.IP_phone_number == "4960"
    person, = index.directory_search("Иванов", SearchFilters())
    assert person.IP_phone_number == "0012" and person.contact_name is None


@pytest.fixture
def index():
    client = QdrantClient(":memory:")
    idx = ChunkIndex(Settings(qdrant_collection="directory_test"), client=client)
    idx.ensure_collection()
    yield idx
    client.close()


def add(index, people):
    emb = Embedding([1.0] + [0.0] * 1023, SparseVec([1], [1.0]))
    index.upsert(people, [emb] * len(people))


def test_exact_search_keeps_all_namesakes_and_honors_file_even_if_doc_ids_collide(index):
    a = entries(make_doc([["Семёнов Иван Иванович", "Инженер", "0012", "", ""],
                          ["Семёнов Пётр Петрович", "Мастер", "0013", "", ""]]))
    b = entries(make_doc([["Семёнов Иван Иванович", "Инженер", "9999", "", ""]],
                         "other.pdf", "file:other.pdf"))
    assert a[0].chunk_id != b[0].chunk_id
    add(index, a + b)
    found = index.directory_search("Найди СЕМЕНОВ в people.pdf", SearchFilters(
        doc_ids=["same-meta-id"], source_keys=["file:people.pdf"]))
    assert {p.IP_phone_number for p in found} == {"0012", "0013"}
    assert len(index.directory_search("Семенов", SearchFilters())) == 3
    assert index.directory_search("Несуществующий", SearchFilters()) == []


def test_tool_exact_match_bypasses_embedding_and_reranker(index):
    add(index, entries(make_doc([["Иванов Иван Иванович", "Инженер", "0012", "", ""]])))

    def unexpected(*args, **kwargs):
        raise AssertionError("Для точного совпадения векторный поиск не нужен")

    executor = ToolExecutor(NS(search=unexpected), index, None, 16000)
    executor.question = "Какой телефон у Иванов?"
    result = executor._search("номер сотрудника", SearchFilters(source_keys=["file:people.pdf"]))
    assert result[0].IP_phone_number == "0012"


def test_named_file_does_not_fallback_to_other_files():
    from app.rag.catalog import DocMatch

    meta = DocMeta(doc_id="d", source_file="people.pdf", source_sha256="0" * 64,
                   source_key="file:people.pdf", pages=1)
    catalog = NS(match=lambda *args, **kwargs: DocMatch([meta], True))
    calls = []

    def search(query, filters):
        calls.append(filters)
        return []

    executor = ToolExecutor(NS(search=search), None, catalog, 16000)
    text = executor.run("search_documents", {"query": "Иванов", "document": "people.pdf"})
    assert "другим файлам не выполнялся" in text
    assert len(calls) == 1
    assert calls[0].source_keys == ["file:people.pdf"]
