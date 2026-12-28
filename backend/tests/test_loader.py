import json

from app.loader import extract_tables, load_document, split_pages


def test_native_json_unchanged(tmp_path):
    doc = {"source_file": "a.pdf", "source_sha256": "abc",
           "pages": [{"page": 1, "text": "ПРИКАЗ", "tables": [{"rows": [["a", "b"]], "position": 3}]}]}
    p = tmp_path / "a.json"
    p.write_text(json.dumps(doc, ensure_ascii=False), "utf-8")
    d = load_document(p)
    assert d.source_file == "a.pdf" and d.source_sha256 == "abc"
    assert d.pages[0].tables[0].rows == [["a", "b"]] and d.pages[0].tables[0].position == 3


def test_mistral_like_json_with_markdown_pages(tmp_path):
    data = {"pages": [
        {"index": 0, "markdown": "ПОЛОЖЕНИЕ\n\n1. Оклады:\n\n| Должность | Оклад |\n|---|---|\n| Инженер | 25 000 |\n\n2. Далее."},
        {"index": 1, "markdown": "3. Конец."},
    ]}
    p = tmp_path / "scan.json"
    p.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
    d = load_document(p)
    assert [pg.page for pg in d.pages] == [1, 2]
    assert d.source_file == "scan.pdf" and len(d.source_sha256) == 64
    t = d.pages[0].tables[0]
    assert t.rows == [["Должность", "Оклад"], ["Инженер", "25 000"]]
    assert "|" not in d.pages[0].text
    assert d.pages[0].text[t.position:].lstrip().startswith("2. Далее")


def test_list_of_pages_with_other_keys(tmp_path):
    p = tmp_path / "x.json"
    p.write_text(json.dumps([{"page_number": 5, "content": "текст", "tables": [[["h"], ["v"]]]}]), "utf-8")
    d = load_document(p)
    assert d.pages[0].page == 5 and d.pages[0].tables[0].rows == [["h"], ["v"]]


def test_markdown_file_pages_and_html_table(tmp_path):
    md = ("<!-- page 1 -->\nПРИКАЗ № 1\n<!-- page 2 -->\nТаблица 1\n"
          "<table><tr><th colspan=2>Шапка</th></tr><tr><td>а</td><td>б<br>в</td></tr></table>\nконец")
    p = tmp_path / "doc.md"
    p.write_text(md, "utf-8")
    d = load_document(p)
    assert [pg.page for pg in d.pages] == [1, 2]
    assert d.pages[1].tables[0].rows == [["Шапка", "Шапка"], ["а", "б\nв"]]
    assert "<table" not in d.pages[1].text and "конец" in d.pages[1].text


def test_split_pages_variants():
    assert split_pages("a\fb") == ["a", "b"]
    assert split_pages("a\n--- page 2 ---\nb") == ["a", "b"]
    assert split_pages("без маркеров") == ["без маркеров"]


def test_extract_tables_keeps_text_without_tables():
    text = "1. Пункт | с вертикальной чертой\n2. Другой"
    assert extract_tables(text) == (text, [])


def test_html_table_rowspan_repeated_and_columns_aligned():
    from app.loader import _html_rows

    long = "Ответственные " * 60
    html = ("<table><tr><td>№</td><td>Показатель</td><td>Критерий</td><td>Баллы</td><td>Кто</td></tr>"
            '<tr><td rowspan="3">1</td><td rowspan="3">План ОМС</td><td>более 95%</td><td>60</td>'
            f'<td rowspan="3">{long}</td></tr>'
            "<tr><td>80-95%</td><td>40</td></tr><tr><td>менее 80%</td><td>0</td></tr>"
            '<tr><td>2</td><td colspan="2">Госзадание</td><td>25</td><td></td></tr></table>')
    rows = _html_rows(html)
    assert rows[2] == ["1", "План ОМС", "80-95%", "40", ""]  # длинная ячейка не размножается
    assert rows[3][:4] == ["1", "План ОМС", "менее 80%", "0"]
    assert rows[1][4] == long.strip()
    assert rows[4] == ["2", "Госзадание", "Госзадание", "25", ""]
