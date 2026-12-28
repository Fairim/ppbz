"""Реквизиты фрагментов от OCR без титульной страницы: шифр, колонтитул, самоссылки, имя файла."""

import json

import pytest

from app.b1_core.models import Chunk, InputDocument, InputPage
from app.b4_extract import fallback
from app.b4_extract.extractor import extract_meta
from app.config import Settings
from app.loader import load_document

SHA = "0" * 64


def _doc(pages: list[InputPage], name: str = "a148d5f672c3bb880126e9958bc4602d.pdf", **kw) -> InputDocument:
    return InputDocument(source_file=name, source_sha256=SHA, pages=pages, **kw)


@pytest.mark.parametrize("line, kind, code", [
    ("СТО 4.2-07- 2012", "Стандарт организации", "СТО 4.2-07-2012"),
    ("CTO1.701-2010", "Стандарт организации", "СТО 1.701-2010"),  # OCR: латиница, без пробела
    ("СТО СГАУ 02068410-004-2007", "Стандарт организации", "СТО СГАУ 02068410-004-2007"),
    ("ГОСТ Р 7.0.97-2016", "Стандарт", "ГОСТ Р 7.0.97-2016"),
    ("ТУ 6365-001-12345678-2020", "Технические условия", "ТУ 6365-001-12345678-2020"),
    ("Шифр документа: CMK.CTO.ОП8-010- 2017", "Стандарт организации", "СМК.СТО.ОП8-010-2017"),
])
def test_find_codes(line, kind, code):
    assert fallback.find_codes(line)[0][2:] == (kind, code)


def test_no_code_without_number():
    assert fallback.find_codes("Подпункт приводят в ТУ на соединители") == []


def test_code_and_title_from_page_header():
    head = "Система менеджмента качества Общие требования к оформлению документов\nСТО 4.2-07- 2012\nСтраница {} из 70"
    doc = _doc([InputPage(page=n, header=head.format(n), text=f"{n}.1 Текст пункта.") for n in (2, 3, 4)])
    meta = extract_meta(doc, Settings(), use_llm=False)
    assert (meta.doc_type, meta.doc_number) == ("Стандарт организации", "СТО 4.2-07-2012")
    assert meta.title == "Система менеджмента качества Общие требования к оформлению документов"


def test_title_and_org_next_to_code_in_header():
    title, org = fallback.header_title_org(["АО «Ромашка» | СТО 02-2024 Положение об оплате труда | Лист 5"])
    assert (title, org) == ("Положение об оплате труда", "АО «Ромашка»")


def test_running_code_in_page_text_not_reference():
    """OCR не отделил колонтитул: шифр — первая строка нескольких страниц; ГОСТ в тексте — ссылка."""
    pages = [InputPage(page=n, text=f"СТО ТПУ 2.5.01-2006\n\n{n}.1 Испытание проводят методом 105-1 ГОСТ РВ 0020-57.416.")
             for n in (25, 26)]
    meta = extract_meta(_doc(pages), Settings(), use_llm=False)
    assert (meta.doc_type, meta.doc_number) == ("Стандарт организации", "СТО ТПУ 2.5.01-2006")
    single = _doc([InputPage(page=1, text="8.4.2 Испытание проводят методом 12-1 ГОСТ РВ 0020-57.416.")])
    assert extract_meta(single, Settings(), use_llm=False).doc_number is None


def test_standard_title_page():
    text = ("СТАНДАРТ ОРГАНИЗАЦИИ\n\nСТО 02068634-001-2020\n\nСистема менеджмента качества. "
            "Управление документацией\n\n1 Область применения")
    meta = extract_meta(_doc([InputPage(page=1, text=text)]), Settings(), use_llm=False)
    assert (meta.doc_type, meta.doc_number) == ("Стандарт организации", "СТО 02068634-001-2020")
    assert meta.title == "Система менеджмента качества. Управление документацией"


def test_fragment_type_from_self_reference():
    """Фрагмент из середины ТУ (пример a148d5f672…): вид — по «настоящих ТУ», заголовка нет."""
    doc = _doc([InputPage(page=1, text="10.3 Хвостовики контактов обеспечивают соединение.\n\n"
                                       "8.4 Методы контроля, приведенные, при необходимости, в настоящих ТУ.")])
    meta = extract_meta(doc, Settings(), use_llm=False)
    assert meta.doc_type == "Технические условия"
    assert meta.title is None and meta.doc_number is None  # имя файла — хеш, не заголовок


def test_appendix_to_instruction():
    doc = _doc([InputPage(page=111, text="111\n\nПриложение 9 к Инструкции по делопроизводству\n\nФорма журнала")])
    meta = extract_meta(doc, Settings(), use_llm=False)
    assert (meta.doc_type, meta.title) == ("Инструкция", "По делопроизводству")


@pytest.mark.parametrize("name, title", [
    ("a148d5f672c3bb880126e9958bc4602d.pdf", None),
    ("a148d5f672c3bb880126e9958bc4602d_a148d5f6.pdf", None),
    ("scan_0001.pdf", None),
    ("Положение об оплате труда 2024.pdf", "Положение об оплате труда 2024"),
    ("demo_polozhenie_oplata_truda_2020.pdf", "Demo polozhenie oplata truda 2020"),
    ("Microsoft Word - Документ1.docx", None),
])
def test_name_title(name, title):
    assert fallback.name_title(name) == title


def test_title_from_file_name_and_ocr_title(tmp_path):
    page = InputPage(page=5, text="5.1 Оклады устанавливаются по таблице.")
    meta = extract_meta(_doc([page], name="Положение об оплате труда.pdf"), Settings(), use_llm=False)
    assert (meta.title, meta.extracted_by["title"]) == ("Положение об оплате труда", "file")
    # Поле OCR source_title (свойства исходника) — раньше имени файла; без поля — как раньше
    data = {"source_file": "a148d5f672c3bb880126e9958bc4602d.pdf", "source_sha256": SHA,
            "source_title": "Технические условия на соединители", "pages": [page.model_dump()]}
    p = tmp_path / "a148d5f6.json"
    p.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
    doc = load_document(p)
    assert doc.source_title == "Технические условия на соединители"
    meta = extract_meta(doc, Settings(), use_llm=False)
    assert (meta.title, meta.extracted_by["title"]) == ("Технические условия на соединители", "source")
    data.pop("source_title")
    p.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
    assert load_document(p).source_title is None


def test_llm_topic_when_nothing_else(monkeypatch):
    from app.b4_extract import llm_client

    monkeypatch.setattr(llm_client, "extract_meta_llm", lambda header, settings: {})
    # вид документа в начале темы LLM отбрасывается — он уже в doc_type
    monkeypatch.setattr(llm_client, "describe_topic_llm",
                        lambda text, kind, settings: "Технические условия на электрические соединители")
    doc = _doc([InputPage(page=1, text="Испытания проводят по настоящим ТУ.")])
    meta = extract_meta(doc, Settings(), use_llm=True)
    assert (meta.doc_type, meta.title, meta.extracted_by["title"]) == (
        "Технические условия", "На электрические соединители", "llm_topic")


def test_code_number_without_sign_in_chunk_header():
    c = Chunk(chunk_id="c", doc_id="d", seq=0, chunk_type="text", point_ref="п. 1", text="…", page=1, page_end=1,
              content_hash="h", doc_type="Стандарт организации", doc_number="СТО 4.2-07-2012", source_file="x")
    assert c.context_header() == "Стандарт организации СТО 4.2-07-2012 › п. 1"
