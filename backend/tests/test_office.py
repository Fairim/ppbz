"""Документы Word: XHTML LibreOffice → текст и таблицы; загрузка .doc через loader."""

import shutil
import subprocess
from pathlib import Path

import pytest

from app import loader
from app.office import html_to_text

# Фрагмент реального вывода LibreOffice (XHTML Writer File) для .doc с многоуровневой нумерацией
XHTML = """<html><head><title>x</title><style>p { margin: 0 }</style></head><body dir="ltr">
<p class="paragraph-P1">ПОЛОЖЕНИЕ № 7</p>
<ol><li><p class="P2"><span style="display:block;float:left;min-width:0.4991cm;">1.</span>Общие положения<span class="odfLiEnd"/> </p>
<ol><li><p class="P3"><span style="display:block;float:left;min-width:0.4991cm;">1.1.</span>Положение разработано
 в соответствии с законом.<span class="odfLiEnd"/> </p></li></ol></li></ol>
<table border="0" class="table-Table1"><colgroup><col width="133"/></colgroup>
<tr class="row-Table1_1"><td class="cell-Table1_A1">
<p class="paragraph-P5">Должность</p>
</td><td colspan="2"><p>Оклад &amp; надбавка</p></td></tr>
<tr><td><p class="paragraph-P6">Заведующий</p>

<p class="paragraph-P5">складом</p>
</td><td><p>16 832</p></td></tr></table>
<p>Приложение 1</p>
</body></html>"""


def test_html_to_text_keeps_numbering_paragraphs_and_tables():
    text = html_to_text(XHTML)
    assert "x" not in text.split("\n")[0]  # <title> и <style> не попадают в текст
    assert "ПОЛОЖЕНИЕ № 7\n\n1. Общие положения\n\n1.1. Положение разработано в соответствии с законом." in text

    page = loader._page(1, text)
    (table,) = page.tables
    assert table.rows == [["Должность", "Оклад & надбавка", "Оклад & надбавка"], ["Заведующий\nскладом", "16 832", ""]]
    assert page.text.rstrip().endswith("Приложение 1")
    assert page.text[table.position:].lstrip().startswith("Приложение 1")  # таблица стоит на своём месте


def test_empty_numbered_items_dropped_and_heading_number_separated():
    label = '<span style="display:block;float:left;">{}</span>'
    markup = (
        '<h1><a><span class="heading_numbering">1</span></a><span>Общие положения</span></h1>'
        f'<ol><li><p>{label.format("7.3.")}<span class="odfLiEnd"/> </p></li>'
        f'<li><p>{label.format("7.4.")}<span class="odfLiEnd"/> </p>'
        f'<ol><li><p>{label.format("7.4.1.")}первым проректорам на 20%</p></li></ol></li></ol>'
        f'<p>{label.format("8.")}</p>'
    )
    assert html_to_text(markup) == "1 Общие положения\n\n7.4.1. первым проректорам на 20%"


def test_load_word_document(tmp_path, monkeypatch):
    doc = tmp_path / "polozhenie.doc"
    doc.write_bytes(b"\xd0\xcf\x11\xe0 binary")
    monkeypatch.setattr(loader, "office_to_text", lambda path: html_to_text(XHTML))
    d = loader.load_document(doc)
    assert d.source_file == "polozhenie.doc"
    assert len(d.pages) == 1 and d.pages[0].tables
    assert ".doc" in loader.SUFFIXES and ".docx" in loader.SUFFIXES


@pytest.mark.skipif(not shutil.which("soffice"), reason="нет LibreOffice (есть в Docker-образе backend)")
def test_real_doc_roundtrip(tmp_path):
    src = tmp_path / "src.html"
    src.write_text("<p>ПОЛОЖЕНИЕ</p><ol><li>Общие положения</li></ol>"
                   "<table border=1><tr><td>Должность</td><td>Оклад</td></tr>"
                   "<tr><td>Заведующий складом</td><td>16 832</td></tr></table>", "utf-8")
    subprocess.run(["soffice", "--headless", f"-env:UserInstallation={(tmp_path / 'p').as_uri()}",
                    "--convert-to", "doc:MS Word 97", "--outdir", str(tmp_path), str(src)],
                   check=True, capture_output=True, timeout=300)
    d = loader.load_document(tmp_path / "src.doc")
    assert "1. Общие положения" in d.pages[0].text
    assert d.pages[0].tables[0].rows[1] == ["Заведующий складом", "16 832"]
