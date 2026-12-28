"""«Выведи таблицу/рисунок из документа X»: документ по номеру, имени файла, заголовку; объект — из
него напрямую; нет объекта — так и сказано; документ не назван — список документов; чужой рисунок
не попадает в источники ответа."""

from datetime import date

from app.b1_core.models import Chunk, DocMeta, FigureRef
from app.rag.catalog import Catalog
from app.rag.index import SearchFilters
from app.rag.retriever import Hit
from app.rag.tools import DocObject, Source, ToolExecutor, doc_label, parse_object

OCR_FILE = "a148d5f672c3bb880126e9958bc4602d.pdf"
DOCS = [
    DocMeta(doc_id="A", doc_type="Положение", doc_number="213", doc_date=date(2024, 1, 9),
            title="О размерах и условиях оплаты труда работников", organization="МБДОУ «Учебный пример»",
            source_file="dou.pdf", source_sha256="a", pages=9),
    DocMeta(doc_id="B", doc_type="Постановление", doc_number="726-ПП",
            title="Об утверждении Примерного положения об оплате труда работников государственных "
                  "учреждений кадастровой оценки", organization="Правительство Примерной области",
            source_file="example_region.pdf", source_sha256="b", pages=30),
    DocMeta(doc_id="C", source_file=OCR_FILE, source_sha256="c", pages=4),  # реквизиты OCR не извлёк
    DocMeta(doc_id="D", doc_type="Инструкция", doc_number="540 адм", title="По делопроизводству",
            source_file="instr.pdf", source_sha256="d", pages=50),
]
META = {m.doc_id: m for m in DOCS}


def _c(doc: str, seq: int, kind: str, ref: str, text: str, figures=()) -> Chunk:
    m = META[doc]
    return Chunk(chunk_id=f"{doc}{seq}", doc_id=doc, seq=seq, chunk_type=kind, point_ref=ref, text=text,
                 page=seq + 1, page_end=seq + 1, content_hash="h", doc_type=m.doc_type, doc_number=m.doc_number,
                 title=m.title, organization=m.organization, source_file=m.source_file, figures=list(figures))


def _fig(doc: str, seq: int, number: str) -> Chunk:
    ref = FigureRef(id=f"p{seq}_f01", page=seq + 1, caption=f"Рисунок {number} – Схема {doc}", key=doc * 16, image=True)
    return _c(doc, seq, "figure", f"рисунок {number}", f"Рисунок {number} – Схема {doc}\nРисунок на странице {seq + 1}.",
              [ref])


CHUNKS = [
    _c("A", 0, "text", "п. 1.1", "1.1. Оплата труда работников ДОУ."),
    _c("A", 1, "table", "таблица 1", "Таблица 1\n\n| Должность | Оклад |\n| Делопроизводитель | 15 799 |"),
    _c("A", 2, "table", "таблица 2", "Таблица 2\n\n| Должность | Оклад |\n| Кладовщик | 16 832 |"),
    _fig("A", 3, "1"),
    _c("B", 0, "text", "п. 1", "1. Утвердить примерное положение."),
    _c("B", 1, "table", "приложение 1, таблица 2 (строки 1–20)", "Таблица 2\n\n| ПКГ | Оклад |\n| 1 уровень | 26 177 |"),
    _c("B", 2, "table", "приложение 1, таблица 2 (строки 21–30)", "Таблица 2\n\n| ПКГ | Оклад |\n| 4 уровень | 31 000 |"),
    _fig("B", 3, "1"),
    _c("C", 0, "text", "п. 1", "1. Общие положения скана."),
    _c("C", 1, "table", "таблица 2", "Таблица 2\n\n| Показатель | Значение |\n| Скан | 7 |"),
    _fig("C", 2, "Б.1"),
    _c("D", 0, "table", "таблица 1", "Таблица 1\n\n| Реквизит | Шрифт |"),
]


class FakeIndex:
    def __init__(self, chunks):
        self.chunks = chunks

    def document_chunks(self, doc_id):
        return [c for c in self.chunks if c.doc_id == doc_id]

    def refs_of_type(self, chunk_type):
        return [(c.chunk_id, c.doc_id, c.point_ref) for c in self.chunks if c.chunk_type == chunk_type]

    def get(self, ids):
        return [c for c in self.chunks if c.chunk_id in ids]


class FakeRetriever:
    """Как семантический поиск без документа: «таблица 2» документа A всегда первой."""

    def __init__(self, chunks):
        self.chunks = chunks
        self.filters: list[SearchFilters] = []

    def search(self, query, filters=None, top_k=None):
        self.filters.append(filters)
        ids = filters.doc_ids if filters and filters.doc_ids else None
        return [Hit(c, 1.0) for c in self.chunks if ids is None or c.doc_id in ids][:8]


def _catalog(tmp_path, docs=DOCS) -> Catalog:
    catalog = Catalog(tmp_path)
    catalog.docs = {m.doc_id: m for m in docs}
    return catalog


def _ex(tmp_path, question="", chunks=CHUNKS) -> ToolExecutor:
    return ToolExecutor(FakeRetriever(chunks), FakeIndex(chunks), _catalog(tmp_path), 20_000, question=question)


def _docs_of(ex: ToolExecutor) -> set[str]:
    return {s.chunk.doc_id for s in ex.sources.values()}


def test_parse_object():
    assert parse_object("Выведи табл. 3 положения") == DocObject("table", "3")
    assert parse_object("покажи таблицу №2") == DocObject("table", "2")
    assert parse_object("рис. 2 и подпись") == DocObject("figure", "2")
    assert parse_object("рисунок б.1") == DocObject("figure", "Б.1")
    assert parse_object("рисунок B.1") == DocObject("figure", "В.1")  # латинская B
    assert parse_object("что в приложении 2?") == DocObject("appendix", "2")
    assert parse_object("таблица 1 приложения 2") == DocObject("table", "1", "2")
    assert parse_object("приложение к приказу") is None
    assert parse_object("рисунок на странице 2") is None and parse_object("оклад в 2024 году") is None


def test_catalog_match(tmp_path):
    catalog = _catalog(tmp_path)

    def ids(text, explicit=False):
        found = catalog.match(text, explicit)
        return [m.doc_id for m in found.docs] if found else []

    assert ids("таблица 2 постановления 726-ПП") == ["B"] and catalog.match("726 пп", True).strong
    assert ids("таблица 2 положения № 213") == ["A"] and ids("таблица 2 положения 213") == ["A"]
    assert ids("покажи 213 строку таблицы") == []  # голое число в вопросе — не номер документа
    assert ids("213", explicit=True) == ["A"]
    assert ids(f"рисунок из {OCR_FILE}") == ["C"] and ids("a148d5f6", explicit=True) == ["C"]
    assert ids("Выведи таблицу 2 из положения о размерах и условиях оплаты труда") == ["A"]
    assert ids("таблицу 1 инструкции по делопроизводству") == ["D"]
    assert ids("кадастровой оценки", explicit=True) == ["B"]
    assert ids("какая надбавка за стаж?") == [] and ids("") == []


def test_object_from_document_named_by_number(tmp_path):
    ex = _ex(tmp_path, question="Выведи таблицу 2 из постановления 726-ПП")
    out = ex.run("search_documents", {"query": "таблица 2"})
    assert "26 177" in out and "31 000" in out  # обе части многостраничной таблицы
    assert _docs_of(ex) == {"B"} and ex.trace[0]["docs"] == ["B"]
    assert not ex.retriever.filters  # объект взят из документа напрямую, без семантического поиска


def test_object_from_document_param_by_file_name(tmp_path):
    ex = _ex(tmp_path, question="покажи рисунок Б.1 из того скана")
    out = ex.run("search_documents", {"query": "рисунок Б.1", "document": OCR_FILE})
    assert "Рисунок Б.1 – Схема C" in out and _docs_of(ex) == {"C"}
    assert f"(файл {OCR_FILE})" in out  # без реквизитов документ отличим по имени файла
    [src] = ex.cited("Вот рисунок.")  # модель не сослалась — рисунок всё равно под ответом
    assert src["doc_id"] == "C" and src["figures"][0]["url"]


def test_object_from_document_named_by_title(tmp_path):
    ex = _ex(tmp_path, question="Выведи таблицу 2 из положения о размерах и условиях оплаты труда")
    out = ex.run("search_documents", {"query": "таблица 2 оплата труда"})
    assert "Кладовщик" in out and _docs_of(ex) == {"A"}
    assert [s["doc_id"] for s in ex.cited("Таблица 2 [1].")] == ["A"]


def test_object_missing_in_named_document(tmp_path):
    ex = _ex(tmp_path, question="Покажи таблицу 5 положения № 213")
    out = ex.run("search_documents", {"query": "таблица 5"})
    assert "таблицы 5 нет" in out and "таблица 1, таблица 2" in out
    assert not ex.sources  # чужая «таблица 5» или что-то похожее не подсунуто
    out = ex.run("search_documents", {"query": "рисунок 9", "document": "213"})
    assert "рисунка 9 нет" in out and "рисунок 1" in out


def test_object_in_several_documents_asks_to_clarify(tmp_path):
    ex = _ex(tmp_path, question="Выведи таблицу 2")
    out = ex.run("search_documents", {"query": "таблица 2"})
    assert "есть в документах (3)" in out and "спроси" in out
    assert out.count("\n- [") == 3 and f"(файл {OCR_FILE})" in out and "726-ПП" in out
    assert "Кладовщик" not in out and "26 177" not in out  # содержимое не показано
    assert ex.cited("Уточните, из какого документа.") == []
    # рисунок 1 тоже в двух документах; уникальный рисунок Б.1 — сразу из своего документа
    ex = _ex(tmp_path, question="покажи рисунок Б.1")
    assert "Схема C" in ex.run("search_documents", {"query": "рисунок Б.1"}) and _docs_of(ex) == {"C"}


def test_section_without_source_uses_named_document(tmp_path):
    # Поиск по вопросу первым находит документ A, но в вопросе назван 726-ПП
    ex = _ex(tmp_path, question="Таблица 2 постановления 726-ПП")
    out = ex.run("get_section", {"source": 1, "point_ref": "таблица 2"})
    assert "26 177" in out and _docs_of(ex) == {"B"}
    ex = _ex(tmp_path, question="Таблица 7 постановления 726-ПП")
    assert "таблицы 7 нет" in ex.run("get_section", {"source": 1, "point_ref": "таблица 7"})
    ex = _ex(tmp_path, question="таблица 2")  # документ не назван — список, а не первый попавшийся
    assert "есть в документах" in ex.run("get_section", {"source": 1, "point_ref": "таблица 2"})


def test_search_restricted_to_named_document(tmp_path):
    ex = _ex(tmp_path, question="Какой оклад 1 уровня в постановлении 726-ПП?")
    ex.run("search_documents", {"query": "оклад 1 уровня", "doc_type": "Приказ"})
    assert {tuple(f.doc_ids or ()) for f in ex.retriever.filters} == {("B",)}
    assert all(f.doc_type is None for f in ex.retriever.filters)  # неверный вид не мешает
    assert _docs_of(ex) == {"B"}
    ex = _ex(tmp_path)
    out = ex.run("search_documents", {"query": "оклад", "document": "приказ о несуществующем"})
    assert "не найден" in out  # фрагменты других документов — с предупреждением


def test_foreign_figure_not_in_cited(tmp_path):
    ex = _ex(tmp_path, question="Что изображено на рисунке 1?")
    by_id = {c.chunk_id: c for c in CHUNKS}
    ex._render([by_id["A0"], by_id["A3"], by_id["B3"]])  # [1] текст A, [2] рисунок 1 A, [3] рисунок 1 B
    assert [s["chunk_id"] for s in ex.cited("Схема ДОУ [1].")] == ["A0", "A3"]  # рисунок B не добавлен
    assert ex.cited("Рисунок 1 есть в документах.") == []  # ни ссылок, ни документа — не угадываем
    ex.target_docs = {"B"}
    assert [s["chunk_id"] for s in ex.cited("Рисунок 1.")] == ["B3"]


def test_large_table_keeps_head_and_found_parts(tmp_path):
    parts = [_c("A", i, "table", f"таблица 4 (строки {i * 10 + 1}–{i * 10 + 10})", f"Таблица 4\n\n| r{i} |")
             for i in range(20)]
    ex = _ex(tmp_path, question="Таблица 4 положения № 213: строка r17", chunks=parts)
    ex.retriever.chunks = [parts[17], parts[3]]  # поиск внутри документа нашёл эти части
    ex.run("search_documents", {"query": "таблица 4 r17"})
    assert [s.chunk.seq for s in ex.sources.values()] == [0, 3, 17]


def test_doc_label_without_requisites():
    c = _c("C", 0, "text", "п. 1", "x")
    assert doc_label(c) == f"Документ (файл {OCR_FILE})"
    assert Source(1, c).to_public()["document"] == f"Документ (файл {OCR_FILE})"
    assert doc_label(META["B"]).startswith("Постановление № 726-ПП «Об утверждении")
    assert doc_label(META["A"]) == ("Положение № 213 от 09.01.2024 «О размерах и условиях оплаты труда работников» "
                                    "— МБДОУ «Учебный пример»")


def test_qdrant_doc_ids_and_refs_of_type(tmp_path):
    from qdrant_client import QdrantClient

    from app.config import Settings
    from app.rag.embeddings import Embedding, SparseVec
    from app.rag.index import DENSE_DIM, ChunkIndex

    index = ChunkIndex(Settings(storage_dir=tmp_path), client=QdrantClient(":memory:"))
    index.ensure_collection()
    emb = Embedding([1.0] + [0.0] * (DENSE_DIM - 1), SparseVec([1], [1.0]))
    chunks = [c.model_copy(update={"chunk_id": f"00000000-0000-0000-0000-{i:012d}"}) for i, c in enumerate(CHUNKS)]
    index.upsert(chunks, [emb] * len(chunks))
    found = index.hybrid_search(emb, SearchFilters(doc_ids=["B", "C"]), 50)
    assert {c.doc_id for c in found} == {"B", "C"}
    tables = index.refs_of_type("table")
    assert {(d, r) for _, d, r in tables} == {(c.doc_id, c.point_ref) for c in CHUNKS if c.chunk_type == "table"}


def test_title_words_guess_is_not_trusted_blindly(tmp_path):
    # Документ угадан по словам заголовка, рисунка в нём нет, а в другом есть — даём выбрать
    ex = _ex(tmp_path, question="рисунок Б.1 положения о размерах и условиях оплаты труда")
    out = ex.run("search_documents", {"query": "рисунок Б.1"})
    assert "рисунка Б.1 нет" in out and "есть в документах (1)" in out and f"(файл {OCR_FILE})" in out
    assert "Схема C" not in out
    # Вопрос о содержании: слова заголовка поиск не ограничивают
    ex = _ex(tmp_path, question="Какие размеры и условия оплаты труда работников?")
    ex.run("search_documents", {"query": "размеры и условия оплаты труда"})
    assert ex.retriever.filters and all(not f.doc_ids for f in ex.retriever.filters)


def test_plain_word_file_name_is_not_a_document_name(tmp_path):
    word = DocMeta(doc_id="W", source_file="Положение.docx", source_sha256="w", pages=1)
    catalog = _catalog(tmp_path, [*DOCS, word])
    assert catalog.match("покажи таблицу 1 положения") is None
    assert [m.doc_id for m in catalog.match("таблица 2 положения о размерах и условиях оплаты труда").docs] == ["A"]
    named = DocMeta(doc_id="N", source_file="tu_1234-001.pdf", source_sha256="n", pages=1)
    assert _catalog(tmp_path, [*DOCS, named]).match("рисунок 1 из tu_1234-001").docs[0].doc_id == "N"


def test_get_section_without_source_uses_document(tmp_path):
    """Модель зовёт get_section только с document и point_ref — это не ошибка аргументов."""
    ex = _ex(tmp_path, question="Покажи таблицу 2")
    out = ex.run("get_section", {"document": "726-ПП", "point_ref": "таблица 2"})
    assert "Ошибка в аргументах" not in out and "таблица 2" in out.lower()
    assert "document" in ex.run("get_section", {})


def test_stems_keep_words_apart():
    from app.rag.catalog import stems
    assert stems("контактов перегрева") & stems("контроля перевода") == set()
    assert stems("оплате горном") == stems("оплаты горный")


def test_code_without_kind_and_invented_title(tmp_path):
    sto = DocMeta(doc_id="E", doc_type="Стандарт организации", doc_number="СТО ТПУ 2.5.01-2006",
                  title="Правила оформления таблиц", source_file="example_university.doc", source_sha256="e", pages=40)
    catalog = _catalog(tmp_path, [*DOCS, sto])
    assert [m.doc_id for m in catalog.match("таблица 13 из ТПУ 2.5.01-2006").docs] == ["E"]
    # модель сочинила название со словами чужого заголовка — номер из вопроса важнее
    ex = ToolExecutor(FakeRetriever(CHUNKS), FakeIndex(CHUNKS), catalog, 20_000,
                      question="Покажи таблицу 2 из СТО ТПУ 2.5.01-2006")
    target, _ = ex._target("Положение об оплате труда работников ТПУ")
    assert target.strong and [m.doc_id for m in target.docs] == ["E"]


def test_get_section_document_only_searches_inside(tmp_path):
    ex = _ex(tmp_path, question=f"Покажи рисунок на странице 3 документа {OCR_FILE}")
    out = ex.run("get_section", {"document": OCR_FILE, "source": 1})
    assert "Ошибка" not in out and _docs_of(ex) == {"C"}


def test_model_invented_document_and_number_do_not_limit_topic_search(tmp_path):
    ex = _ex(tmp_path, question="Какой оклад у кладовщика?")
    ex.run("search_documents", {"query": "По делопроизводству № 540 адм", "document": "instr.pdf", "doc_number": "540 адм"})
    assert ex.retriever.filters
    assert all(not f.doc_ids and not f.doc_number for f in ex.retriever.filters)
    assert set(ex.trace[-1]["ignored_filters"]) == {"document", "doc_number"}
    assert "A" in _docs_of(ex)


def test_short_filename_named_by_user_still_limits_search(tmp_path):
    ex = _ex(tmp_path, question="Какой оклад у кладовщика в файле dou.pdf?")
    ex.run("search_documents", {"query": "оклад кладовщика", "document": "dou.pdf"})
    assert _docs_of(ex) == {"A"}
    assert all(f.doc_ids == ["A"] for f in ex.retriever.filters)


def test_followup_scope_keeps_previously_named_document(tmp_path):
    ex = _ex(tmp_path, question="А что в нём про таблицу 2?")
    ex.scope_question = f"Покажи документ {OCR_FILE}\nА что в нём про таблицу 2?"
    ex.run("search_documents", {"query": "таблица 2", "document": "dou.pdf"})
    assert _docs_of(ex) == {"C"}


def test_explicit_title_in_question_can_be_used_as_document_scope(tmp_path):
    ex = _ex(tmp_path, question="Какие шрифты в инструкции по делопроизводству?")
    ex.run("search_documents", {"query": "шрифты", "document": "По делопроизводству"})
    assert _docs_of(ex) == {"D"}


def test_unnamed_figure_found_by_description(tmp_path):
    plain = _c("C", 3, "figure", "рисунок без подписи", "Рисунок на странице 4 (без подписи).\nТекст после рисунка: форма карты заказа…",
               [FigureRef(id="p4_f01", page=4, caption=None, key="c" * 16, image=True)])
    chunks = [*CHUNKS, plain]
    ex = ToolExecutor(FakeRetriever(chunks), FakeIndex(chunks), _catalog(tmp_path), 20_000,
                      question=f"Покажи рисунок В.1 — форму карты заказа соединителей из {OCR_FILE}")
    out = ex.run("search_documents", {"query": ex.question})
    assert "без подписи" in out and "рисунка В.1 нет" in out
    assert "C3" in {s.chunk.chunk_id for s in ex.sources.values()}


def test_object_by_get_section_shown_without_ref(tmp_path):
    ex = _ex(tmp_path, question="Покажи таблицу 2 постановления 726-ПП")
    ex.run("get_section", {"document": "726-ПП", "point_ref": "таблица 2"})
    assert {s["doc_id"] for s in ex.cited("Вот таблица.")} == {"B"}


def test_figure_ref_does_not_take_subfigures(tmp_path):
    chunks = [*CHUNKS, _fig("C", 5, "Б.1.1")]
    ex = ToolExecutor(FakeRetriever(chunks), FakeIndex(chunks), _catalog(tmp_path), 20_000)
    assert [c.point_ref for c in ex._point_chunks("C", "рисунок Б.1")] == ["рисунок Б.1"]
    assert [c.point_ref for c in ex._point_chunks("C", "п. 1")] == ["п. 1"]


def test_bare_number_takes_kind_from_question(tmp_path):
    """Модель передала «2» вместо «таблица 2» — вид объекта берётся из вопроса."""
    from app.rag.tools import with_object_kind
    assert with_object_kind("В.1", "Покажи таблицу В.1 из стандарта ИРНИТУ") == "таблица В.1"
    assert with_object_kind("3", "Покажи рис. 3 из РЭ") == "рисунок 3"
    assert with_object_kind("1", "Покажи таблицу 1.2") == "1"           # другой номер
    assert with_object_kind("3.2", "Что сказано в п. 3.2?") == "3.2"      # пункт остаётся пунктом
    assert with_object_kind("таблица 2", "Покажи таблицу 2") == "таблица 2"
    ex = _ex(tmp_path, question="Покажи таблицу 2 из постановления 726-ПП")
    out = ex.run("get_section", {"document": "726-ПП", "point_ref": "2"})
    assert "таблица 2" in out.lower() and "не найден" not in out


def test_big_object_table_shortened_for_model_only(tmp_path):
    """Большая таблица по номеру: модели — начало и просьба не переписывать, пользователю — целиком."""
    rows = "\n".join(f"| 0x{i:04x} | Сигнал номер {i} с длинным описанием | 3.{i} |" for i in range(92))
    big = _c("B", 7, "table", "таблица 9", "Таблица 9 — Адресация\n| GIN | Описание | ASDU |\n| --- | --- | --- |\n" + rows)
    chunks = [*CHUNKS, big]
    ex = ToolExecutor(FakeRetriever(chunks), FakeIndex(chunks), _catalog(tmp_path), 20_000,
                      question="Покажи таблицу 9 из постановления 726-ПП")
    out = ex.run("get_section", {"document": "726-ПП", "point_ref": "таблица 9"})
    assert "Таблица 9 — Адресация" in out and "0x0000" in out and "0x005b" not in out
    assert "не переписывай" in out and len(out) < 2500
    shown = [s for s in ex.cited("Вот таблица.") if s["point_ref"] == "таблица 9"]
    assert shown and "0x005b" in shown[0]["text"]
