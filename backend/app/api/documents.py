from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

from app.figures import figure_path

router = APIRouter(prefix="/api/v1")


@router.get("/health")
def health(request: Request) -> dict:
    app = request.app.state.app
    try:
        chunks = app.index.client.count(app.index.collection).count
    except Exception:
        chunks = None  # Qdrant недоступен или коллекция ещё не создана
    return {"documents": len(app.catalog.docs), "chunks": chunks, "llm_model": app.settings.llm_model}


@router.get("/documents")
def list_documents(request: Request, doc_type: str | None = None, limit: int = 200) -> list[dict]:
    docs = request.app.state.app.catalog.find(doc_type=doc_type, limit=limit)
    return [d.model_dump(mode="json") for d in docs]


@router.get("/documents/{doc_id}")
def get_document(doc_id: str, request: Request) -> dict:
    meta = request.app.state.app.catalog.get(doc_id)
    if meta is None:
        raise HTTPException(404, "Документ не найден")
    return meta.model_dump(mode="json")


@router.get("/documents/{doc_id}/chunks")
def get_chunks(doc_id: str, request: Request) -> list[dict]:
    chunks = request.app.state.app.index.document_chunks(doc_id)
    if not chunks:
        raise HTTPException(404, "Чанки документа не найдены")
    return [c.model_dump(mode="json") for c in chunks]


@router.get("/figures/{key}/{figure_id}.png")
def get_figure(key: str, figure_id: str, request: Request) -> FileResponse:
    """Картинка рисунка: key — документ (FigureRef.key), figure_id — id рисунка от OCR."""
    path = figure_path(request.app.state.app.settings.figures_dir, key, figure_id)
    if path is None:
        raise HTTPException(404, "Рисунок не найден")
    # новая версия документа перезаписывает файл — браузер сверяет ETag
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "no-cache"})


@router.post("/catalog/reload")
def reload_catalog(request: Request) -> dict:
    catalog = request.app.state.app.catalog
    catalog.reload()
    return {"documents": len(catalog.docs)}
