"""Read submitted OCR documents strictly from storage/verified, never storage/rag or ocr_raw."""

import json
import re
from datetime import datetime, timezone
from pathlib import Path

NEVER = datetime.min.replace(tzinfo=timezone.utc)
_SID = re.compile(r"[0-9a-f]{32}(?:[0-9a-f]{32})?")
_RUN = re.compile(r"[0-9]{3}(?:\.tables)?\.json")


def verified_at(value) -> datetime:
    if not isinstance(value, str) or not value:
        return NEVER
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return NEVER
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


def verified_root(path: Path) -> Path | None:
    """Resolved ancestry also excludes symlinks escaping the verified tree."""
    path = path.resolve()
    return next((p for p in (path, *path.parents)
                 if p.name == "verified" and p.parent.name == "storage"), None)


def rag_files(src: Path) -> list[Path]:
    """Accept a project, storage, verified, a subdirectory or a file inside verified."""
    src = src.resolve()
    if verified_root(src) is not None:
        roots = [src]
    else:
        roots = [p for p in (src / "storage" / "verified", src / "verified")
                 if p.is_dir() and verified_root(p) is not None]
    files = []
    for root in roots:
        for path in ([root] if root.is_file() else sorted(root.rglob("*.json"))):
            if (not path.is_file() or verified_root(path) is None
                    or not path.resolve().is_relative_to(verified_root(root))):
                continue
            if path.name == "manifest.json" or path.name.endswith((".submitted.json", ".editor.json")):
                continue
            # The corrected table_v1 file includes text, tables and figures. Do not also
            # import its word-level OCR run as a second copy of the same document.
            if _RUN.fullmatch(path.name) and not path.name.endswith(".tables.json"):
                if path.with_name(path.stem + ".tables.json").exists():
                    continue
            files.append(path)
    return sorted(set(files))


def _read(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("JSON документа должен быть объектом")
    return data


def read_document(path: Path) -> dict:
    """Normalize verified table_v1 or a legacy corrected word run for the RAG loader.

    OCR manifests supply original names/hashes only; document content always comes
    from verified. Internal runs require the matching submitted report.
    """
    root = verified_root(path)
    if root is None:
        raise ValueError("документ должен находиться внутри storage/verified")
    data = _read(path)
    internal = bool(_RUN.fullmatch(path.name))
    if internal:
        run = path.name[:3]
        report = _read(path.with_name(run + ".submitted.json"))
        sid = path.parent.name
        if (not _SID.fullmatch(sid) or report.get("source_id") != sid
                or report.get("run_id") != run or data.get("source_id", sid) != sid):
            raise ValueError("идентификаторы документа и отчёта верификации не совпадают")
        data["verified_at"] = report.get("verified_at")
        manifest_path = root.parent / "meta" / (sid + ".manifest.json")
        manifest = _read(manifest_path) if manifest_path.is_file() else {}
        if manifest.get("source_id", sid) != sid:
            raise ValueError("идентификатор манифеста не совпадает с документом")
        data["source_file"] = manifest.get("original_name") or data.get("source_file") or (sid + ".pdf")
        data["source_sha256"] = manifest.get("sha256") or data.get("source_sha256") or sid
        # Older OCR submissions have corrected page.lines[].words instead of table_v1.
        # Preserve their real page numbers; never flatten final_text into a fake page 1.
        if not path.name.endswith(".tables.json"):
            for page in data.get("pages", []):
                if "text" not in page and "lines" in page:
                    page["text"] = "\n".join(
                        " ".join(str(word.get("text", "")) for word in line.get("words", []))
                        for line in page["lines"])
    if verified_at(data.get("verified_at")) == NEVER:
        raise ValueError("нет корректного verified_at")
    if not data.get("source_sha256") or not data.get("source_file"):
        raise ValueError("нет source_sha256 или source_file")
    if not isinstance(data.get("pages"), list) or not data["pages"]:
        raise ValueError("нет страниц документа")
    if not all(isinstance(p, dict) and any(k in p for k in ("text", "markdown", "content", "tables", "figures"))
               for p in data["pages"]):
        raise ValueError("страницы не содержат текста, таблиц или рисунков")
    return data
