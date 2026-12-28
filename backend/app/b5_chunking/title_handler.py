"""Политика длинных заголовков (п. 5.4 ТЗ)."""


def truncate_title(title: str | None, limit: int = 512) -> str | None:
    """Заголовок длиннее limit усекается по границе слова до limit-3 знаков + «…»."""
    if title is None or len(title) <= limit:
        return title
    cut = title[: limit - 3]
    if " " in cut and not title[limit - 3].isspace():
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(" ,;:-") + "…"
