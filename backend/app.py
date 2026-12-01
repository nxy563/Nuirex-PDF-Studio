"""Nuirex PDF Studio – Web-API + Auslieferung der Oberfläche.

Allein starten (Entwicklung):  .venv\\Scripts\\python -m uvicorn backend.app:app --port 8010
In NUIREX läuft der Dienst als eigener Container und ist nur über das NUIREX-Backend erreichbar
(D-066). Das Backend meldet die Person über `X-NUIREX-User` und weist sich mit dem gemeinsamen
Schlüssel `X-NUIREX-Token` aus; Dokumente liegen je Person getrennt und werden nach Ablauf der
Aufbewahrungsfrist automatisch gelöscht.

Lizenz: AGPL-3.0 (siehe LICENSE). Quellcode: siehe README.
"""

from __future__ import annotations

import hmac
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

import pymupdf
from fastapi import Depends, FastAPI, File, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import pdf_engine
from .fonts import SystemFontIndex

ROOT = Path(__file__).resolve().parent.parent
STORAGE = Path(os.environ.get("PDF_STUDIO_STORAGE", ROOT / "storage"))
FRONTEND = ROOT / "frontend"
MAX_UPLOAD = int(os.environ.get("PDF_STUDIO_MAX_MB", "25")) * 1024 * 1024
MAX_PAGES = int(os.environ.get("PDF_STUDIO_MAX_PAGES", "30"))
MAX_DOCS_PER_USER = int(os.environ.get("PDF_STUDIO_MAX_DOCS", "20"))
TTL_SECONDS = int(float(os.environ.get("PDF_STUDIO_TTL_HOURS", "24")) * 3600)
# Ohne Schlüssel (Einzelbetrieb auf dem eigenen Rechner) gibt es nur einen Bereich „local“.
TOKEN = os.environ.get("PDF_STUDIO_TOKEN", "")

STORAGE.mkdir(parents=True, exist_ok=True)
sysfonts = SystemFontIndex(STORAGE / "_system_fonts.json")

app = FastAPI(title="Nuirex PDF Studio", docs_url=None, redoc_url=None, openapi_url=None)

DOC_ID = re.compile(r"^[0-9a-f]{32}$")
OWNER_ID = re.compile(r"^[0-9a-f-]{8,64}$")
_ocr_lock = threading.Lock()  # OCR braucht viel CPU/RAM -> nacheinander
FONT_FILE = re.compile(r"^[es][0-9a-f]+\.ttf$")


# ---------- Wer fragt? ----------


def owner(
    x_nuirex_user: str | None = Header(default=None),
    x_nuirex_token: str | None = Header(default=None),
) -> str:
    """Bereich der anfragenden Person. Mit Schlüssel nur über NUIREX, ohne Schlüssel lokal."""
    if not TOKEN:
        return "local"
    if not x_nuirex_token or not hmac.compare_digest(x_nuirex_token, TOKEN):
        raise HTTPException(403, "Kein Zugriff")
    if not x_nuirex_user or not OWNER_ID.match(x_nuirex_user):
        raise HTTPException(403, "Kein Zugriff")
    return x_nuirex_user


def _user_dir(owner_id: str) -> Path:
    return STORAGE / "users" / owner_id


def _work(doc_id: str, owner_id: str) -> Path:
    if not DOC_ID.match(doc_id):
        raise HTTPException(404, "Dokument nicht gefunden")
    work = _user_dir(owner_id) / doc_id
    if not (work / "layout.json").exists():
        raise HTTPException(404, "Dokument nicht gefunden")
    return work


# ---------- Aufräumen ----------


def cleanup(now: float | None = None) -> int:
    """Dokumente nach Ablauf der Aufbewahrungsfrist löschen (Datensparsamkeit)."""
    now = now or time.time()
    removed = 0
    users = STORAGE / "users"
    if not users.is_dir():
        return 0
    for user in users.iterdir():
        if not user.is_dir():
            continue
        for work in user.iterdir():
            if work.is_dir() and now - work.stat().st_mtime > TTL_SECONDS:
                shutil.rmtree(work, ignore_errors=True)
                removed += 1
        if not any(user.iterdir()):
            user.rmdir()
    return removed


def _cleanup_loop() -> None:
    while True:
        try:
            cleanup()
        except Exception:  # noqa: BLE001, S110 - Aufräumen darf den Dienst nie stoppen
            pass
        time.sleep(1800)


@app.on_event("startup")
def _startup() -> None:
    threading.Thread(target=sysfonts.fonts, daemon=True).start()
    threading.Thread(target=_cleanup_loop, daemon=True).start()


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.delete("/internal/users/{owner_id}", status_code=204)
def delete_user(owner_id: str, me: str = Depends(owner)) -> None:
    """Alle Dokumente einer Person löschen (Kontolöschung in NUIREX)."""
    if me != owner_id:
        raise HTTPException(403, "Kein Zugriff")
    shutil.rmtree(_user_dir(owner_id), ignore_errors=True)


# ---------- Dokumente ----------


@app.post("/api/documents")
def upload(file: UploadFile = File(...), me: str = Depends(owner)) -> dict:
    data = file.file.read(MAX_UPLOAD + 1)
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, f"Datei ist größer als {MAX_UPLOAD // (1024 * 1024)} MB.")
    if data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n":
        data = _image_to_pdf(data)  # Handyfoto / Scan als Bild
    elif not data.startswith(b"%PDF"):
        raise HTTPException(400, "Bitte eine PDF-Datei oder ein Foto (JPG/PNG) hochladen.")
    try:
        doc = pymupdf.open(stream=data, filetype="pdf")
    except Exception:  # noqa: BLE001
        raise HTTPException(400, "Die PDF-Datei ist beschädigt und kann nicht gelesen werden.")
    if doc.needs_pass:
        raise HTTPException(400, "Die PDF-Datei ist passwortgeschützt.")
    pages = doc.page_count
    doc.close()
    if pages > MAX_PAGES:
        raise HTTPException(400, f"Bitte höchstens {MAX_PAGES} Seiten hochladen.")

    user_dir = _user_dir(me)
    user_dir.mkdir(parents=True, exist_ok=True)
    existing = sorted((p for p in user_dir.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime)
    for old in existing[: max(0, len(existing) - MAX_DOCS_PER_USER + 1)]:
        shutil.rmtree(old, ignore_errors=True)  # älteste zuerst, damit niemand den Speicher füllt

    doc_id = uuid.uuid4().hex
    work = user_dir / doc_id
    work.mkdir()
    (work / "original.pdf").write_bytes(data)
    try:
        layout = pdf_engine.analyze(work, sysfonts)
    except Exception:  # noqa: BLE001
        shutil.rmtree(work, ignore_errors=True)
        raise HTTPException(500, "Die Datei konnte nicht analysiert werden.")
    return {"id": doc_id, "name": file.filename, **layout}


def _image_to_pdf(data: bytes) -> bytes:
    """Foto -> einseitiges PDF. Berücksichtigt die Ausrichtung aus den Kameradaten (EXIF)."""
    import io

    from PIL import Image, ImageOps

    Image.MAX_IMAGE_PIXELS = 60_000_000  # Schutz vor „Pixel-Bomben“
    try:
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
    except Exception:  # noqa: BLE001
        raise HTTPException(400, "Das Bild kann nicht gelesen werden.")
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=92)
    return pymupdf.open(stream=buf.getvalue(), filetype="jpeg").convert_to_pdf()


@app.get("/api/documents/{doc_id}")
def get_document(doc_id: str, me: str = Depends(owner)) -> dict:
    return {"id": doc_id, **pdf_engine.load_layout(_work(doc_id, me))}


@app.delete("/api/documents/{doc_id}", status_code=204)
def delete_document(doc_id: str, me: str = Depends(owner)) -> None:
    shutil.rmtree(_work(doc_id, me), ignore_errors=True)


class OcrRequest(BaseModel):
    mode: str  # "keep" = Original bewahren, "rebuild" = komplett neu aufbauen


@app.post("/api/documents/{doc_id}/ocr")
def run_ocr(doc_id: str, req: OcrRequest, me: str = Depends(owner)) -> dict:
    """Gescannte Seiten/Fotos erkennen und bearbeitbar machen (lokal, ohne Cloud)."""
    from . import scan

    work = _work(doc_id, me)
    if req.mode not in ("keep", "rebuild"):
        raise HTTPException(400, "Unbekannter Modus")
    with _ocr_lock:
        try:
            scan.process(work, req.mode, sysfonts)
            for f in (work / "fonts").glob("*.ttf"):
                f.unlink()
            layout = pdf_engine.analyze(work, sysfonts)
        except Exception:  # noqa: BLE001
            raise HTTPException(500, "Die Texterkennung ist fehlgeschlagen.")
    (work / "result.pdf").unlink(missing_ok=True)
    return {"id": doc_id, **layout}


@app.get("/api/documents/{doc_id}/pages/{pno}.png")
def page_image(
    doc_id: str, pno: int, variant: str = "original", me: str = Depends(owner)
) -> FileResponse:
    work = _work(doc_id, me)
    layout = pdf_engine.load_layout(work)
    if variant not in ("original", "clean", "source") or not 0 <= pno < layout["pageCount"]:
        raise HTTPException(404)
    path = pdf_engine.render_page(work, pno, variant)
    media = "image/jpeg" if path.suffix == ".jpg" else "image/png"
    # kein langes Caching: nach der Texterkennung ändern sich die Bilder unter derselben Adresse
    return FileResponse(path, media_type=media, headers={"Cache-Control": "private, no-cache"})


@app.get("/api/documents/{doc_id}/fonts/{name}")
def font_file(doc_id: str, name: str, me: str = Depends(owner)) -> FileResponse:
    work = _work(doc_id, me)
    if not FONT_FILE.match(name) or not (work / "fonts" / name).exists():
        raise HTTPException(404)
    return FileResponse(
        work / "fonts" / name,
        media_type="font/ttf",
        headers={"Cache-Control": "private, max-age=3600"},
    )


class Edit(BaseModel):
    id: str
    text: str


class ExportRequest(BaseModel):
    edits: list[Edit]
    # D-067: zusätzlich alle Schriften mit passender Ersatzschrift einheitlich neu setzen
    unify: bool = False


@app.post("/api/documents/{doc_id}/export")
def export(doc_id: str, req: ExportRequest, me: str = Depends(owner)) -> dict:
    work = _work(doc_id, me)
    _, warnings, summary = pdf_engine.export(work, [e.model_dump() for e in req.edits], req.unify)
    # relativ zur API, damit die Oberfläche auch hinter dem NUIREX-Proxy funktioniert
    return {"download": f"documents/{doc_id}/result.pdf", "warnings": warnings, "fontSummary": summary}


@app.post("/api/documents/{doc_id}/reflow")
def reflow_preview(doc_id: str, req: ExportRequest, me: str = Depends(owner)) -> dict:
    """Textfluss-Vorschau: dieselbe Berechnung wie beim Export, nur ohne PDF zu schreiben."""
    work = _work(doc_id, me)
    plans, summary = pdf_engine.plan(work, [e.model_dump() for e in req.edits], req.unify)
    return {
        "fontSummary": summary,  # einheitlich ersetzte Schriften (D-067)
        "pages": {
            str(pno): {
                "cover": list(dict.fromkeys(p.cover)),
                "runs": p.runs,
                "warnings": p.warnings,
                "notes": p.notes,
                "newLines": p.new_lines,
            }
            for pno, p in plans.items()
        }
    }


@app.get("/api/documents/{doc_id}/result.pdf")
def result(doc_id: str, name: str = "bearbeitet.pdf", me: str = Depends(owner)) -> FileResponse:
    work = _work(doc_id, me)
    if not (work / "result.pdf").exists():
        raise HTTPException(404)
    safe = re.sub(r"[^\w.\- ]", "_", name)[:120] or "bearbeitet.pdf"
    return FileResponse(work / "result.pdf", media_type="application/pdf", filename=safe)


app.mount("/", StaticFiles(directory=FRONTEND, html=True), name="frontend")
