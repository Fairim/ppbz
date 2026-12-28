"""Реестр документов: последние версии карточек из storage/meta. ~1000 документов — держим в памяти."""

import math
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from app.b1_core.models import DocMeta
from app.b1_core.normalizer import normalize_doc_number

# Основы слов, которые не отличают один документ от другого: служебные, виды документов, слова запроса
_STOP = {
    "для", "при", "или", "что", "как", "все", "всех", "этог", "этой", "этом", "есть", "года", "утве", "внес",
    "изме", "доку", "табл", "рису", "рис", "прил", "пока", "выве", "найд", "како", "кото", "номе", "прик", "поло",
    "пост", "расп", "инст", "регл", "стан", "пунк", "разд", "файл", "схем", "из", "приве", "прив",
}
_DOC_KIND = r"(?:приказ|постановлени|положени|распоряжени|инструкци|регламент|стандарт|решени)\w*"


_ENDING = re.compile(r"(?:ами|ями|ого|его|ому|ему|ыми|ими|ых|их|ой|ей|ий|ый|ая|яя|ое|ее|ую|юю|ов|ев|ам|ям|ах|ях"
                     r"|ом|ем|ы|и|а|я|о|е|у|ю|ь)$")


def _stem(word: str) -> str:
    """Основа слова: окончание долой, не длиннее 6 букв. «оплате»/«оплаты» → «оплат», «горный»/«горном» →
    «горн»; а «контактов»/«контроля», «перегрева»/«перевода» — разные (4 буквы их склеивали)."""
    base = _ENDING.sub("", word) if len(word) > 4 else word
    return (base if len(base) >= 3 else word)[:6]


def stems(text: str) -> set[str]:
    return {st for w in re.findall(r"[а-яa-z0-9]{3,}", text.lower().replace("ё", "е"))
            if not w.isdigit() and w[:4] not in _STOP and (st := _stem(w))}  # стоп-слова — по 4 буквам


@dataclass
class DocMatch:
    docs: list[DocMeta]
    strong: bool  # по номеру или имени файла; по словам заголовка/организации — False


class Catalog:
    def __init__(self, meta_dir: Path):
        self.meta_dir = meta_dir
        self.docs: dict[str, DocMeta] = {}
        self.reload()

    def reload(self) -> None:
        # Если реквизиты файла изменились, у него новый doc_id, а старая карточка остаётся
        # в storage/meta (история). В реестр берём только самую свежую карточку документа
        # (source_key; у карточек, записанных до него, — имя файла).
        latest: dict[str, tuple[float, DocMeta]] = {}
        for doc_dir in self.meta_dir.glob("*/"):
            versions = sorted(doc_dir.glob("v*.json"), key=lambda p: int(p.stem[1:]))
            if versions:
                meta = DocMeta.model_validate_json(versions[-1].read_text("utf-8"))
                mtime = versions[-1].stat().st_mtime
                key = meta.source_key or f"file:{meta.source_file}"
                if key not in latest or latest[key][0] < mtime:
                    latest[key] = (mtime, meta)
        # старая карточка без source_key того же файла, загруженного заново с ключом, — история
        renewed = {}
        for mtime, m in latest.values():
            if m.source_key:
                renewed[m.source_file] = max(renewed.get(m.source_file, 0.0), mtime)
        self.docs = {m.doc_id: m for mtime, m in latest.values()
                     if m.source_key or renewed.get(m.source_file, 0.0) < mtime}

    def get(self, doc_id: str) -> DocMeta | None:
        return self.docs.get(doc_id)

    def find(
        self,
        doc_type: str | None = None,
        doc_number: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        title_contains: str | None = None,
        limit: int = 50,
        *,
        doc_id: str | None = None,
    ) -> list[DocMeta]:
        result = []
        for m in self.docs.values():
            if doc_id is not None and m.doc_id != doc_id:
                continue
            if doc_type and (m.doc_type or "").lower() != doc_type.lower():
                continue
            if doc_number and (m.doc_number or "").lower() != normalize_doc_number(doc_number).lower():
                continue
            if date_from and (not m.doc_date or m.doc_date < date_from):
                continue
            if date_to and (not m.doc_date or m.doc_date > date_to):
                continue
            if title_contains and title_contains.lower() not in f"{m.title or ''} {m.organization or ''}".lower():
                continue
            result.append(m)
        result.sort(key=lambda m: (m.doc_date or date.min), reverse=True)
        return result[:limit]

    def match(self, text: str, explicit: bool = False) -> DocMatch | None:
        """Документ, названный в тексте: по номеру, имени файла или словам заголовка/организации.
        explicit — текст и есть название документа (параметр document), а не вопрос целиком.
        None — уверенного совпадения нет (или подходит больше трёх документов)."""
        low = (text or "").lower().replace("ё", "е")
        if not low.strip():
            return None
        strong = [m for m in self.docs.values() if _names_file(m, low, explicit) or _names_number(m, low, explicit)]
        if strong:
            return DocMatch(strong, True)
        words = stems(low)
        if not words:
            return None
        own = {m.doc_id: stems(f"{m.title or ''} {m.organization or ''} {m.page_header or ''}")
               for m in self.docs.values()}
        df = Counter(st for ws in own.values() for st in ws)
        n = len(self.docs)

        def weight(st: str) -> float:  # 1 — слово только у этого документа, ~0 — почти у всех
            return math.log((n + 1) / df[st]) / math.log(n + 1) if n > 1 else 1.0

        scored = []
        for m in self.docs.values():
            shared = words & own[m.doc_id]
            title = stems(m.title or "")
            score = sum(map(weight, shared))
            # из вопроса — названа заметная часть заголовка или приметные слова («Примерный институт»);
            # параметр document — сам название, хватает и одного приметного слова
            covered = bool(title) and len(shared & title) >= 0.6 * len(title)
            if score >= 0.5 if explicit else (covered and score >= 0.8 or score >= 1.5):
                scored.append((score, m))
        if not scored:
            return None
        best = max(sc for sc, _ in scored)
        docs = [m for sc, m in sorted(scored, key=lambda x: -x[0]) if sc >= 0.75 * best]
        return DocMatch(docs, False) if len(docs) <= 3 else None


def _names_file(m: DocMeta, low: str, explicit: bool) -> bool:
    name = m.source_file.lower()
    stem = name.rsplit(".", 1)[0]
    # «Положение.docx» — имя из одного обычного слова, в вопросе оно не про файл
    distinct = len(stem) >= 12 or len(stem) >= 4 and re.search(r"[\d_\-\s]", stem)
    if distinct and stem in low:
        return True
    # параметр document — часть имени файла («a148d5f6», «demo_kindergarten»)
    token = low.strip().strip("«»\"'")
    return explicit and len(token) >= 6 and " " not in token and token in name


_CODE_KIND = re.compile(r"^(?:сто|гост(?:\s*р)?|ост|ту|рд|сп|снип|санпин)\s+", re.IGNORECASE)


def _names_number(m: DocMeta, low: str, explicit: bool) -> bool:
    if not m.doc_number:
        return False
    # «СТО ТПУ 2.5.01-2006» называют и без вида: «ТПУ 2.5.01-2006»
    core = _CODE_KIND.sub("", m.doc_number)
    if core != m.doc_number and len(core) >= 6 and re.search(r"\d", core) and \
            _names_number(m.model_copy(update={"doc_number": core}), low, True):
        return True
    num = re.escape(m.doc_number.lower().replace("ё", "е"))
    num = num.replace(r"\-", r"\s*[-–—]?\s*").replace(r"\ ", r"\s*").replace("/", r"\s*/\s*")
    bare = rf"(?<![\w./-]){num}(?![\w/-]|[.,]\d)"
    if (explicit or not m.doc_number.isdigit() and len(m.doc_number) >= 3) and re.search(bare, low):
        return True  # «726-ПП», «316 адм» приметны и в вопросе
    # чисто цифровой номер в вопросе — только как номер документа: «№ 433», «постановление 433»
    return bool(re.search(rf"(?:№|номер\w*|{_DOC_KIND})\s*(?:№\s*)?{bare}", low))
