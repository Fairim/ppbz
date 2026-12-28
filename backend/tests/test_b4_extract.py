from datetime import date

import pytest

from app.b4_extract import regex_rules
from app.b4_extract.date_policy import find_dates, parse_iso_partial
from app.b4_extract.extractor import extract_meta
from app.config import Settings


@pytest.mark.parametrize(
    "text, expected, precision",
    [
        ("от 15.03.2024 № 7", date(2024, 3, 15), "full"),
        ("«5» мая 2023 г.", date(2023, 5, 5), "full"),
        ("1 сентября 2022 года", date(2022, 9, 1), "full"),
        ("март 2021 г.", date(2021, 3, 1), "month"),
        ("введено в 2020 г.", date(2020, 1, 1), "year"),
    ],
)
def test_find_dates(text, expected, precision):
    _, d, prec = find_dates(text)[0]
    assert (d, prec) == (expected, precision)


def test_invalid_date_skipped():
    assert find_dates("31.02.2024") == []


def test_parse_iso_partial():
    assert parse_iso_partial("2024-03") == (date(2024, 3, 1), "month")
    assert parse_iso_partial("мусор") == (None, None)


def test_regex_header():
    res = regex_rules.extract("РАСПОРЯЖЕНИЕ\n01.02.2023 № 12/4-р\nО проведении инвентаризации\n\n1. Провести")
    assert res.doc_type == "Распоряжение"
    assert res.doc_number == "12/4-р"
    assert res.doc_date == date(2023, 2, 1)
    assert res.title == "О проведении инвентаризации"


def test_extract_meta_order(order_doc):
    meta = extract_meta(order_doc, Settings(), use_llm=False)
    assert meta.doc_type == "Приказ"
    assert meta.doc_number == "15-к"
    assert meta.doc_date == date(2024, 3, 15)
    assert meta.title == "Об утверждении Положения о защите персональных данных работников"
    # Детерминизм: тот же документ — тот же doc_id
    assert extract_meta(order_doc, Settings(), use_llm=False).doc_id == meta.doc_id


# ---------- Примеры сложных шапок документов ----------


def test_approval_stamp_two_columns():
    header = ("СОГЛАСОВАНО УТВЕРЖДЕНО\nПредседатель профкома Заведующий МБДОУ «Учебный пример»\n"
              "«30» августа 2024 г. Приказ от 30.08. 2024 г. № 213\n\nПОЛОЖЕНИЕ\n"
              "о размерах и условиях оплаты труда\nработников учреждения\n\nПринято\n")
    res = regex_rules.extract(header)
    assert (res.doc_type, res.doc_number, res.doc_date) == ("Положение", "213", date(2024, 8, 30))
    assert res.title == "О размерах и условиях оплаты труда работников учреждения"
    assert res.number_source == "approval"


def test_ocr_number_sign_and_law_reference_skipped():
    header = ("ПОСТАНОВЛЕНИЕ\n\n12.10.2017 N2 726-ПП\nг.Примерный\n\nОб утверждении положения\n\n"
              "В соответствии с Законом от 20 июля 2015 года N2 94-ОЗ")
    res = regex_rules.extract(header)
    assert (res.doc_number, res.doc_date) == ("726-ПП", date(2017, 10, 12))
    assert regex_rules.find_number("от 29.12.2012 № 273-ФЗ") is None


def test_spaced_type_and_number_suffix():
    header = "УТВЕРЖДЕНА\nПриказом ректора\nот 06.05.2019 № 540 адм\n\nИ Н С Т Р У К Ц И Я\nпо делопроизводству\n"
    res = regex_rules.extract(header)
    assert (res.doc_type, res.doc_number, res.title) == ("Инструкция", "540 адм", "По делопроизводству")


def test_appendix_to_parent_act():
    header = "Приложение № 1\nк постановлению администрации\nгорода Примерного\nот 20.02.2014 № 433\n"
    res = regex_rules.extract(header)
    assert (res.doc_type, res.doc_number, res.number_source) == ("Постановление", "433", "parent")


def test_empty_registration_and_city_not_title():
    header = "ПРИКАЗ\n« » 2021 г. №\n\nМосква\n\nОб утверждении Положения о Комиссии\n\nприказываю:"
    res = regex_rules.extract(header)
    assert res.doc_number is None
    assert res.doc_date_precision == "year"
    assert res.title == "Об утверждении Положения о Комиссии"


def test_parse_iso_partial_tolerates_llm_formats():
    from datetime import date

    from app.b4_extract.date_policy import parse_iso_partial

    assert parse_iso_partial("2021-03") == (date(2021, 3, 1), "month")
    assert parse_iso_partial("12.03.2021") == (date(2021, 3, 12), "full")
    assert parse_iso_partial("12 марта 2021 г.") == (date(2021, 3, 12), "full")
    assert parse_iso_partial("\\dddd-\\dd-\\dd") == (None, None)


def test_catalog_keeps_latest_card_per_source(tmp_path):
    import os

    from app.b1_core.models import DocMeta
    from app.b4_extract.extractor import save_meta
    from app.rag.catalog import Catalog

    old = DocMeta(doc_id="old", source_file="a.pdf", source_sha256="x", pages=1, extracted_by={})
    new = DocMeta(doc_id="new", source_file="a.pdf", source_sha256="x", pages=1, extracted_by={},
                  doc_number="1")
    os.utime(save_meta(old, tmp_path), (1, 1))
    save_meta(new, tmp_path)
    assert list(Catalog(tmp_path).docs) == ["new"]


@pytest.mark.parametrize("org, expected", [
    ('МАОУ "Инженерный лицей Примерного"', "МАОУ «Инженерный лицей Примерного»"),  # кавычки приводятся к «»
    ("Примерный технический университет", None),  # нет в тексте — отброшено
    ("МАОУ лицей Примерного", "МАОУ лицей Примерного"),  # слова есть в тексте, но не подряд — принимается
    ("Муниципальное автономное учреждение «Инженерный лицей Примерного»",
     "Муниципальное автономное учреждение «Инженерный лицей Примерного»"),  # раскрыта аббревиатура
])
def test_organization_from_llm_must_be_in_text(monkeypatch, org, expected):
    from app.b1_core.models import InputDocument, InputPage
    from app.b4_extract import llm_client

    monkeypatch.setattr(llm_client, "extract_meta_llm", lambda header, settings: {"organization": org})
    doc = InputDocument(source_file="x.json", source_sha256="0" * 64, pages=[InputPage(
        page=1, text="МАОУ «Инженерный лицей Примерного»\n\nПОЛОЖЕНИЕ № 1\nо структурных подразделениях")])
    meta = extract_meta(doc, Settings(), use_llm=True)
    assert meta.organization == expected
    assert ("organization" in meta.extracted_by) == bool(expected)


def test_organization_in_chunk_header():
    from app.b1_core.models import Chunk

    c = Chunk(chunk_id="c", doc_id="d", seq=0, chunk_type="table", point_ref="таблица 1", text="…",
              page=1, page_end=1, content_hash="h", doc_type="Положение", doc_number="213",
              title="Об оплате труда", organization="МБДОУ «Учебный пример»", source_file="x")
    assert c.context_header() == "Положение № 213 «Об оплате труда» — МБДОУ «Учебный пример» › таблица 1"


def test_approval_stamp_in_table():
    """Word: гриф с реквизитами — таблица перед заголовком, а не текст страницы."""
    from app.b1_core.models import InputDocument, InputPage, InputTable

    stamp = InputTable(rows=[["СОГЛАСОВАНО Педагогическим советом (протокол №1 от 10.01.2025)",
                              "УТВЕРЖДЕНО Приказ № 01-19/12-а от 17.01.2025"]], position=0)
    doc = InputDocument(source_file="x.doc", source_sha256="0" * 64, pages=[InputPage(
        page=1, text="ПОЛОЖЕНИЕ\nо текущем контроле успеваемости\n\n1.1. Настоящее положение…", tables=[stamp])])
    meta = extract_meta(doc, Settings(), use_llm=False)
    assert (meta.doc_number, meta.doc_date) == ("01-19/12-а", date(2025, 1, 17))


@pytest.mark.parametrize("header, doc_type, number, dated", [
    # Word: вид не капсом; номер — из ссылки приложения, а не из протокола учёного совета
    ("Приложение\nк приказу НИУ «Примерный институт»\nот 20.11.2025 № 6.18-01/201125-4\n\nУТВЕРЖДЕНО\nученым советом НИУ «Примерный институт»\n"
     "(протокол от 25.06.2025 № 8)\n\nПоложение об оплате труда работников\n\n1. Общие положения",
     "Положение", "6.18-01/201125-4", date(2025, 11, 20)),
    ("Примерное положение\nоб оплате труда работников муниципальных учреждений\n\n1.1. Настоящее…",
     "Положение", None, None),
    # Ячейка грифа: строки через пустые, номер через две строки после «приказом»
    ("РАССМОТРЕНО\n\nна заседании педагогического совета\n\nпротокол № 1\n\nот 31.08. 2023г.\n\n"
     "УТВЕРЖДЕНО\n\nприказом директора КГБПОУ «Примерный технический колледж» от\n\n01.09. 2023г.\n\n№ 466а\n\n"
     "ПОЛОЖЕНИЕ\n\nо стипендиальном обеспечении\n\n1 Общие положения",
     "Положение", "466а", date(2023, 9, 1)),
])
def test_word_style_headers(header, doc_type, number, dated):
    rx = regex_rules.extract(header)
    assert (rx.doc_type, rx.doc_number, rx.doc_date) == (doc_type, number, dated)


def test_sentence_starting_with_type_word_is_not_type_line():
    rx = regex_rules.extract("Положение разработано в соответствии с Трудовым кодексом")
    assert rx.doc_type is None


def test_eskd_title_page_service_lines_not_title(monkeypatch):
    """Титульный лист РЭ по ЕСКД: «код продукции при поставке на экспорт», лист утверждения, литера —
    не заголовок; LLM, назвавшая их заголовком, отбрасывается (их нет в шапке)."""
    from app.b1_core.models import InputDocument, InputPage
    from app.b4_extract import llm_client
    from app.b4_extract.extractor import header_text

    seen = {}

    def fake(header, settings):
        seen["header"] = header
        return {"title": "Код продукции при поставке на экспорт"}

    monkeypatch.setattr(llm_client, "extract_meta_llm", fake)
    doc = InputDocument(source_file="x.json", source_sha256="0" * 64, pages=[
        InputPage(page=1, text="27.12.31.000\n\nкод продукции при поставке на экспорт\n\n"
                               "Утвержден ПРМР.123456.001 - 02.04 РЭ1-ЛУ\n\nБЛОК МИКРОПРОЦЕССОРНЫЙ РЕЛЕЙНОЙ "
                               "ЗАЩИТЫ МОДЕЛЬ-ТЕСТ-01\n\nРуководство по эксплуатации"),
        InputPage(page=2, text="Содержание\n\nЛитера А Листов 55 Формат А4\n\nИнв. № подл. Подп. и дата")])
    head = header_text(doc)
    assert "код продукции" not in head.lower() and "ЛУ" not in head and "Листов" not in head
    assert "Инв" not in head and "Подп" not in head
    assert "БЛОК МИКРОПРОЦЕССОРНЫЙ" in head and "Руководство по эксплуатации" in head
    meta = extract_meta(doc, Settings(), use_llm=True)
    assert "код продукции" not in (meta.title or "").lower()
    assert "код продукции" not in seen["header"].lower()


def test_approval_stamp_with_order_is_kept():
    """«Утверждено приказом от … № …» — обычный гриф, не лист утверждения ЕСКД: остаётся в шапке."""
    from app.b1_core.models import InputDocument, InputPage
    from app.b4_extract.extractor import header_text

    doc = InputDocument(source_file="x.json", source_sha256="0" * 64, pages=[InputPage(
        page=1, text="УТВЕРЖДЕНО\nприказом от 12.03.2024 № 45-ЛС\n\nПОЛОЖЕНИЕ\nоб оплате труда")])
    assert "приказом от 12.03.2024 № 45-ЛС" in header_text(doc)
