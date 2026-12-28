"""Проверка ссылок [N] в ответах (app.eval)."""

from types import SimpleNamespace as NS

import pytest

from app.eval import _check_citations

IT = {"source": "demo_kindergarten", "answer": ["16832"]}
BY_N = {1: NS(source_file="demo_polozhenie.json"), 2: NS(source_file="demo_kindergarten_2024.json")}


@pytest.mark.parametrize("answer, verdict", [
    ("Оклад — 16 832 руб. [2].", "ok"),
    ("Оклад — 16 832 руб. [1, 2].", "ok"),
    # Значение в своём абзаце ссылается на чужой документ, хотя нужный процитирован рядом
    ("В ДОУ оклад 16 832 руб. [1].\n\nВ университете — 19 404 руб. [2].", "wrong"),
    ("Оклад — 16 832 руб. [22 ].", "ok"),  # «заикание» модели: [22] → [2]
    ("Оклад — 16 832 руб. [11].", "wrong"),  # [11] → [1], а это чужой документ
    ("Оклад — 16 832 руб. [33].", "wrong"),  # несуществующий номер
    ("Оклад — 16 832 руб.\n\nИсточник: [2] Положение № 213", "ok"),  # ссылка в блоке «Источник»
    ("Оклад — 16 832 руб.\n\n[1]: Положение № 316", "wrong"),  # дописанный моделью список — чужой документ
    ("Оклад — 16 832 руб.", "missing"),
])
def test_check_citations(answer, verdict):
    assert _check_citations(answer, IT, BY_N) == verdict


def test_check_questions():
    from app.eval import check_questions

    def chunk(src, ref, text):
        return NS(source_file=src, point_ref=ref, text=text)

    chunks = [chunk("a.doc", "п. 1", "Срок — 10 дней."), chunk("a.doc", "п. 2", "Срок — 10 дней."),
              chunk("b.doc", "п. 1", "Оклад 5000 рублей.")]
    items = [{"id": "ok", "source": "b", "expect": "оклад 5000"},
             {"id": "typo", "source": "b", "expect": "оклад 6000"},
             {"id": "dup", "source": "a", "expect": "10 дней"},
             {"id": "nodoc", "source": "c", "expect": "x"}]
    problems = check_questions(items, chunks)
    assert [p.split(":")[0] for p in problems] == ["typo", "dup", "nodoc"]
