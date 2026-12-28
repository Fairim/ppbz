import uuid
from datetime import date

from app.b1_core.identifiers import NS_DOC, make_chunk_id, make_doc_id
from app.b1_core.normalizer import normalize_doc_number, normalize_text, normalize_title


def test_doc_number_normalization():
    assert normalize_doc_number("№ 15 – к") == "15-к"
    assert normalize_doc_number("№123 / 45-ОД") == "123/45-ОД"  # регистр сохраняется


def test_title_normalization():
    assert normalize_title('Об утверждении "Положения"  о защите.') == "Об утверждении «Положения» о защите"


def test_text_normalization_keeps_paragraphs():
    assert normalize_text("a  b\r\n\r\n\r\n\nc d") == "a b\n\nc d"


def test_doc_id_deterministic():
    a = make_doc_id("Приказ", "15-к", date(2024, 3, 15), "x" * 64)
    b = make_doc_id("ПРИКАЗ", "15-к", date(2024, 3, 15), "y" * 64)
    assert a == b == str(uuid.uuid5(NS_DOC, "ПРИКАЗ|15-к|2024-03-15"))


def test_doc_id_fallback_to_sha():
    assert make_doc_id("Приказ", None, None, "x" * 64) != make_doc_id("Приказ", None, None, "y" * 64)


def test_chunk_id_stable_and_distinct():
    assert make_chunk_id("d", "п. 1.1") == make_chunk_id("d", "п. 1.1")
    assert make_chunk_id("d", "п. 1.1", 0) != make_chunk_id("d", "п. 1.1", 1)
