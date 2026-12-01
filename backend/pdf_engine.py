"""Kern-Logik: PDF analysieren, Seiten rendern, Änderungen in das PDF zurückschreiben."""
from __future__ import annotations

import hashlib
import io
import json
import re
from pathlib import Path

import pymupdf

from .fonts import (SystemFontIndex, cmap_coverage, load_font_bytes, repair_embedded_font,
                    split_family_style, strip_subset)
from . import reflow
from .scan import is_scanned

PRODUCT = "Nuirex PDF Studio"  # Produktname, auch "erzeugendes Programm" in exportierten PDFs
RENDER_ZOOM = 2.0  # 144 dpi für die Seitenvorschau
WHITESPACE = {0x20, 0xA0, 0x09, 0x2009, 0x202F}
# Art der Schrift für die Standard-Ersatzschrift, wenn keine passende Schrift installiert ist
SERIF_HINT = re.compile(r"times|georgia|garamond|cambria|serif|book|antiqua|minion|palatino|caladea", re.I)
MONO_HINT = re.compile(r"courier|mono|consol|typewriter", re.I)
BUILTIN = {  # PDF-Standardschriften (immer verfügbar): Art -> (normal, fett, kursiv, fett kursiv)
    "sans": ("helv", "hebo", "heit", "hebi"),
    "serif": ("tiro", "tibo", "tiit", "tibi"),
    "mono": ("cour", "cobo", "coit", "cobi"),
}
BUILTIN_NAME = {"sans": "Helvetica", "serif": "Times", "mono": "Courier"}


def _rules(page: pymupdf.Page) -> tuple[list, list]:
    """Senkrechte und waagerechte Linien der Seite (Tabellenränder, Unterstreichungen)."""
    vr, hr = [], []

    def add(x0, y0, x1, y1):
        if abs(x1 - x0) < 1.5 and abs(y1 - y0) > 4:
            vr.append([round((x0 + x1) / 2, 2), round(min(y0, y1), 2), round(max(y0, y1), 2)])
        elif abs(y1 - y0) < 1.5 and abs(x1 - x0) > 8:
            hr.append([round(min(x0, x1), 2), round((y0 + y1) / 2, 2), round(max(x0, x1), 2)])

    try:
        drawings = page.get_drawings()
    except Exception:  # noqa: BLE001
        return vr, hr
    for d in drawings[:4000]:
        for item in d["items"]:
            if item[0] == "l":
                add(item[1].x, item[1].y, item[2].x, item[2].y)
            elif item[0] == "re":
                r = item[1]
                if r.width < 1.5 and r.height >= 1.5:  # als dünnes Rechteck gezeichnete Linie
                    add(r.x0, r.y0, r.x0, r.y1)
                elif r.height < 1.5 and r.width >= 1.5:
                    add(r.x0, r.y0, r.x1, r.y0)
                elif r.width >= 1.5 and r.height >= 1.5:  # Kasten/Tabellenzelle: alle vier Kanten
                    for a, b in ((r.tl, r.bl), (r.tr, r.br), (r.tl, r.tr), (r.bl, r.br)):
                        add(a.x, a.y, b.x, b.y)
    return vr[:2000], hr[:2000]


def _ocr_conf(page_ocr: dict, bbox, origin) -> float | None:
    """Kleinste OCR-Sicherheit der Textläufe, die in dieser Textstelle liegen."""
    x0, _, x1, _ = bbox
    confs = [r["conf"] for r in page_ocr["runs"]
             if abs(r["origin"][1] - origin[1]) < 1.5 and x0 - 2 <= r["origin"][0] <= x1]
    return min(confs) if confs else None


def _rgb_hex(color: int) -> str:
    return f"#{color & 0xFFFFFF:06x}"


def _rgb_tuple(color: int) -> tuple[float, float, float]:
    return (((color >> 16) & 255) / 255, ((color >> 8) & 255) / 255, (color & 255) / 255)


# --------------------------------------------------------------------------- Analyse

def analyze(work: Path, sysfonts: SystemFontIndex) -> dict:
    """Liest alle Textstellen mit Schrift, Größe, Farbe und Position aus."""
    doc = pymupdf.open(work / "original.pdf")
    font_dir = work / "fonts"
    font_dir.mkdir(exist_ok=True)

    ocr_file = work / "ocr.json"
    ocr_meta = json.loads(ocr_file.read_text(encoding="utf-8")) if ocr_file.exists() else {"pages": {}}

    fonts: dict[int, dict] = {}
    font_names: dict[int, str] = {}
    pages = []
    for pno, page in enumerate(doc):
        page_ocr = ocr_meta["pages"].get(str(pno))
        name2xref: dict[str, int] = {}
        for xref, ext, ftype, basefont, *_ in page.get_fonts(full=True):
            name2xref.setdefault(strip_subset(basefont), xref)
            fonts.setdefault(xref, {"xref": xref, "ext": ext, "type": ftype,
                                    "basefont": basefont, "uni2gid": {}})
            # Die Textextraktion nennt Schriften nach ihrem internen Namen (z. B. "ArialMT"),
            # der vom PDF-Namen ("Arial Regular") abweichen kann -> beide zuordnen
            internal = font_names.get(xref)
            if internal is None:
                try:  # PostScript-Name aus der Schriftdatei (Name-ID 6)
                    from fontTools.ttLib import TTFont
                    internal = str(TTFont(io.BytesIO(doc.extract_font(xref)[3]), lazy=True)["name"].getDebugName(6) or "")
                except Exception:  # noqa: BLE001
                    internal = ""
                font_names[xref] = internal
            if internal:
                name2xref.setdefault(strip_subset(internal), xref)

        # Unicode -> Glyph-ID je Schrift (zum Reparieren der Subset-Schriften)
        for tspan in page.get_texttrace():
            xref = name2xref.get(tspan["font"])
            if xref is None:
                continue
            u2g = fonts[xref]["uni2gid"]
            for ucs, gid, *_ in tspan["chars"]:
                if ucs > 0 and gid >= 0:
                    u2g.setdefault(ucs, gid)

        spans = []
        text_dict = page.get_text("dict", flags=pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES)
        for block_no, block in enumerate(text_dict["blocks"]):
            if block.get("type") != 0:
                continue
            for line in block["lines"]:
                horizontal = abs(line["dir"][0] - 1) < 1e-3 and abs(line["dir"][1]) < 1e-3
                for s in line["spans"]:
                    if not s["text"].strip():
                        continue
                    text = s["text"]
                    conf = None
                    if page_ocr is not None:
                        text = text.replace("\xa0", " ")
                        conf = _ocr_conf(page_ocr, s["bbox"], s["origin"])
                    spans.append({
                        "id": f"p{pno}s{len(spans)}",
                        "text": text,
                        "conf": conf,
                        "bbox": [round(v, 3) for v in s["bbox"]],
                        "origin": [round(v, 3) for v in s["origin"]],
                        "size": round(s["size"], 3),
                        "font": name2xref.get(s["font"]),
                        "fontname": s["font"],
                        "color": _rgb_hex(s["color"]),
                        "bold": bool(s["flags"] & pymupdf.TEXT_FONT_BOLD),
                        "italic": bool(s["flags"] & pymupdf.TEXT_FONT_ITALIC),
                        "editable": horizontal,
                        "block": f"p{pno}b{block_no}",  # Absatz (für den Textfluss)
                    })

        vrules, hrules = _rules(page)
        pages.append({
            "vrules": vrules,  # senkrechte Linien (Tabellenränder) -> Grenzen für längeren Text
            "hrules": hrules,  # waagerechte Linien -> neue Zeilen dürfen sie nicht überdecken
            "index": pno,
            "width": round(page.rect.width, 3),
            "height": round(page.rect.height, 3),
            "spans": spans,
            "scanned": page_ocr is None and is_scanned(page),
            "ocr": ocr_meta["mode"] if page_ocr is not None else None,
            "photo": bool(page_ocr and page_ocr.get("photo")),
        })

    font_info = {}
    for xref, f in fonts.items():
        entry = {"basefont": strip_subset(f["basefont"]), "embedded": None, "coverage": [],
                 "system": None, "systemName": None}
        _, bold, italic = split_family_style(f["basefont"])
        entry["bold"], entry["italic"] = bold, italic
        try:
            _, ext, _, buf = doc.extract_font(xref)
        except Exception:  # noqa: BLE001
            ext, buf = "n/a", b""
        repaired = repair_embedded_font(buf, ext, f["uni2gid"], f["basefont"]) if buf else None
        if repaired:
            (font_dir / f"e{xref}.ttf").write_bytes(repaired)
            entry["embedded"] = f"e{xref}.ttf"
            entry["coverage"] = sorted(cmap_coverage(repaired))
        sysfont = sysfonts.match(f["basefont"])
        if sysfont:
            key = hashlib.sha1(f"{sysfont.path}#{sysfont.index}".encode()).hexdigest()[:12]
            target = font_dir / f"s{key}.ttf"
            if not target.exists():
                target.write_bytes(load_font_bytes(sysfont))
            entry["system"] = target.name
            entry["systemName"] = sysfont.display
        font_info[str(xref)] = entry

    layout = {"pageCount": len(pages), "pages": pages, "fonts": font_info,
              "renderZoom": RENDER_ZOOM, "ocrMode": ocr_meta.get("mode"),
              "needsOcr": any(p["scanned"] for p in pages)}
    (work / "layout.json").write_text(json.dumps(layout, ensure_ascii=False), encoding="utf-8")
    return layout


def load_layout(work: Path) -> dict:
    return json.loads((work / "layout.json").read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- Rendering

def _remove_all_text(page: pymupdf.Page) -> None:
    page.add_redact_annot(page.rect, fill=False)
    page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE,
                          graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                          text=pymupdf.PDF_REDACT_TEXT_REMOVE)


def render_page(work: Path, pno: int, variant: str) -> Path:
    """variant 'original' = Seite wie sie ist (rechts im Editor),
               'source'   = Vorlage zum Vergleich (links; bei Scans das entzerrte Scanbild),
               'clean'    = Seite ohne Text (Hintergrund unter geänderten Stellen)."""
    scan_img = work / "scan" / f"{'clean' if variant == 'clean' else 'source'}-{pno}.jpg"
    if variant in ("source", "clean") and scan_img.exists():
        return scan_img
    if variant == "source":
        variant = "original"
    target = work / "render" / f"{variant}-{pno}.png"
    if target.exists():
        return target
    target.parent.mkdir(exist_ok=True)
    doc = pymupdf.open(work / "original.pdf")
    page = doc[pno]
    if variant == "clean":
        _remove_all_text(page)
    page.get_pixmap(matrix=pymupdf.Matrix(RENDER_ZOOM, RENDER_ZOOM), alpha=False).save(target)
    return target


# --------------------------------------------------------------------------- Export

class _FontPicker:
    """Wählt pro Textstelle dieselbe Logik wie der Editor im Browser.

    `forced`: Schriften (xref als Text), die im ganzen Dokument einheitlich durch ihre Ersatzschrift
    gesetzt werden (D-067) – so stehen Original- und Ersatzschrift nie gemischt nebeneinander."""

    def __init__(self, work: Path, layout: dict, forced: set[str] | frozenset[str] = frozenset()):
        self.work = work
        self.fonts = layout["fonts"]
        self.forced = set(forced)
        self._cov = {k: set(v["coverage"]) for k, v in self.fonts.items()}
        self._page_fonts: dict[tuple[int, str], str] = {}

    def _info(self, span: dict) -> dict | None:
        return self.fonts.get(str(span["font"])) if span["font"] is not None else None

    def kind(self, span: dict) -> str:
        info = self._info(span)
        name = (info["basefont"] if info else span.get("fontname")) or ""
        return "mono" if MONO_HINT.search(name) else "serif" if SERIF_HINT.search(name) else "sans"

    def needs_substitute(self, span: dict, text: str) -> bool:
        """Kann der Text nicht mit der eingebetteten Originalschrift gesetzt werden?"""
        info = self._info(span)
        if not info:
            return False  # Schrift unbekannt: ohnehin Standard-Ersatzschrift
        needed = {ord(c) for c in text} - WHITESPACE
        return not (info["embedded"] and needed <= self._cov[str(span["font"])])

    def substitute_name(self, span: dict) -> str:
        info = self._info(span)
        if info and info["system"]:
            return info["systemName"]
        return BUILTIN_NAME[self.kind(span)]

    def pick(self, span: dict, text: str) -> tuple[str | None, str, str | None]:
        """-> (font_file | None, beschreibung, warnung | None)"""
        info = self._info(span)
        if info and str(span["font"]) in self.forced:
            if info["system"]:
                return info["system"], f"{info['systemName']} (einheitlich ersetzt)", None
            return None, f"{BUILTIN_NAME[self.kind(span)]} (einheitlich ersetzt)", None
        needed = {ord(c) for c in text} - WHITESPACE
        if info:
            if info["embedded"] and needed <= self._cov[str(span["font"])]:
                return info["embedded"], f"Originalschrift {info['basefont']}", None
            if info["system"]:
                return info["system"], f"{info['systemName']} (vollständige Schrift)", None
            if info["embedded"]:
                missing = "".join(sorted(chr(c) for c in needed - self._cov[str(span['font'])]))
                return (info["embedded"], f"Originalschrift {info['basefont']}",
                        f"Zeichen „{missing}“ fehlen in der eingebetteten Schrift {info['basefont']} "
                        f"und die Schrift ist nicht installiert.")
        name = info["basefont"] if info else span.get("fontname", "?")
        builtin = BUILTIN_NAME[self.kind(span)]
        return None, f"Ersatzschrift {builtin}", f"Schrift {name} nicht verfügbar – Ersatzschrift {builtin} verwendet."

    def width(self, span: dict, font_file: str | None, text: str, size: float) -> float:
        """Breite eines Textes in pt mit genau der Schrift, die auch eingesetzt wird."""
        key = font_file or self._builtin(span)
        font = self._font_objs.get(key) if hasattr(self, "_font_objs") else None
        if font is None:
            self._font_objs = getattr(self, "_font_objs", {})
            font = (pymupdf.Font(fontbuffer=(self.work / "fonts" / font_file).read_bytes()) if font_file
                    else pymupdf.Font(key))
            self._font_objs[key] = font
        return font.text_length(text, fontsize=size)

    def _builtin(self, span: dict) -> str:
        normal, bold, italic, both = BUILTIN[self.kind(span)]
        return {(False, False): normal, (True, False): bold,
                (False, True): italic, (True, True): both}[(bool(span["bold"]), bool(span["italic"]))]

    def register(self, page: pymupdf.Page, font_file: str | None, span: dict) -> str:
        if font_file is None:
            return self._builtin(span)
        key = (page.number, font_file)
        if key not in self._page_fonts:
            alias = "PE" + font_file.split(".")[0]
            page.insert_font(fontname=alias, fontbuffer=(self.work / "fonts" / font_file).read_bytes())
            self._page_fonts[key] = alias
        return self._page_fonts[key]


def substituted_fonts(layout: dict, edits: list[dict], unify: bool = False) -> set[str]:
    """Schriften, die im ganzen Dokument einheitlich ersetzt werden (D-067).

    - immer: jede Schrift, für die eine Änderung nicht mit der eingebetteten Originalschrift
      gesetzt werden kann (sonst stünden Original und Ersatz gemischt nebeneinander);
    - mit `unify`: zusätzlich jede Schrift, für die eine passende Schrift installiert ist.
      Schriften ohne Entsprechung (oft Logos in Sonderschriften) bleiben unangetastet."""
    picker = _FontPicker(Path("."), layout)
    spans = {s["id"]: s for p in layout["pages"] for s in p["spans"]}
    forced: set[str] = set()
    for e in edits:
        span = spans.get(e.get("id"))
        if span and span["editable"] and e["text"] != span["text"] and picker.needs_substitute(span, e["text"]):
            forced.add(str(span["font"]))
    if unify:
        forced |= {k for k, v in layout["fonts"].items() if v.get("system")}
    return forced


def font_summary(layout: dict, forced: set[str]) -> list[dict]:
    """Für die Anzeige: welche Originalschrift wird durch welche Ersatzschrift ersetzt, wie oft."""
    picker = _FontPicker(Path("."), layout)
    out: dict[str, dict] = {}
    for page in layout["pages"]:
        for span in page["spans"]:
            key = str(span["font"])
            if key not in forced or not span["editable"]:
                continue
            info = layout["fonts"].get(key) or {}
            entry = out.setdefault(key, {"font": key, "original": info.get("basefont") or span.get("fontname"),
                                         "substitute": picker.substitute_name(span), "count": 0})
            entry["count"] += 1
    return sorted(out.values(), key=lambda x: -x["count"])


def _redact_rect(bbox: list[float]) -> pymupdf.Rect:
    r = pymupdf.Rect(bbox)
    dy = r.height * 0.2
    return pymupdf.Rect(r.x0 + 0.3, r.y0 + dy, r.x1 - 0.3, r.y1 - dy)


def _clean(s: str) -> str:
    return "".join(s.split())


def _paste_clean(work: Path, page: pymupdf.Page, bboxes: list[list[float]], pad_x: list[float] | None = None) -> None:
    """Legt Ausschnitte des textfreien Scan-Hintergrunds über die angegebenen Bereiche."""
    import cv2  # nur für Scans benötigt

    clean = cv2.imread(str(work / "scan" / f"clean-{page.number}.jpg"))
    if clean is None:
        return
    h, w = clean.shape[:2]
    fx, fy = w / page.rect.width, h / page.rect.height
    for i, bbox in enumerate(bboxes):
        # waagerecht großzügig: die OCR-Box ist oft etwas schmaler als die echte Tinte;
        # das bereinigte Bild enthält außer Text alles, daher ist mehr Fläche unbedenklich
        px = max(1.5, pad_x[i]) if pad_x else 1.5
        r = pymupdf.Rect(bbox) + (-px, -1.5, px, 1.5)
        r &= page.rect
        x0, y0 = int(r.x0 * fx), int(r.y0 * fy)
        x1, y1 = int(round(r.x1 * fx)), int(round(r.y1 * fy))
        if x1 <= x0 or y1 <= y0:
            continue
        ok, buf = cv2.imencode(".png", clean[y0:y1, x0:x1])
        page.insert_image(pymupdf.Rect(x0 / fx, y0 / fy, x1 / fx, y1 / fy), stream=buf.tobytes())


def _edits_by_page(layout: dict, edits: list[dict]) -> dict[int, dict[str, str]]:
    spans = {s["id"]: (p["index"], s) for p in layout["pages"] for s in p["spans"]}
    by_page: dict[int, dict[str, str]] = {}
    for e in edits:
        if e.get("id") not in spans:
            continue
        pno, span = spans[e["id"]]
        if span["editable"] and e["text"] != span["text"]:
            by_page.setdefault(pno, {})[span["id"]] = e["text"]
    return by_page


def _in_place_runs(page: dict, forced: set[str], picker: "_FontPicker", covered: set[str]) -> list[dict]:
    """Unveränderte Stellen einer ersetzten Schrift an ihrer Originalposition neu setzen (D-067).

    Kein Neuumbruch: Jede Stelle bleibt, wo sie war. Ist die Ersatzschrift breiter, wird die Stelle
    waagerecht leicht gestaucht, damit sie exakt in ihren alten Platz passt (Layout bleibt stabil)."""
    runs = []
    for span in page["spans"]:
        if not span["editable"] or span["id"] in covered or str(span["font"]) not in forced:
            continue
        text = span["text"]
        font_file, _, _ = picker.pick(span, text)
        width = picker.width(span, font_file, text, span["size"])
        avail = span["bbox"][2] - span["bbox"][0]
        scale_x = round(min(1.0, avail / width), 4) if width > 0 and avail > 0 else 1.0
        runs.append({"span": span["id"], "text": text, "x": span["origin"][0], "baseline": span["origin"][1],
                     "size": span["size"], "font": font_file, "color": span["color"],
                     "bold": span["bold"], "italic": span["italic"], "scaleX": scale_x})
    return runs


def _plans(layout: dict, edits: list[dict], forced: set[str], picker: "_FontPicker") -> dict[int, "reflow.Plan"]:
    """Textfluss für geänderte Absätze plus Neusatz an Ort und Stelle für ersetzte Schriften."""
    plans = {pno: reflow.plan_page(layout["pages"][pno], page_edits, picker)
             for pno, page_edits in _edits_by_page(layout, edits).items()}
    if forced:
        for page in layout["pages"]:
            pno = page["index"]
            covered = set(plans[pno].cover) if pno in plans else set()
            extra = _in_place_runs(page, forced, picker, covered)
            if extra:
                pl = plans.setdefault(pno, reflow.Plan())
                pl.cover.extend(r["span"] for r in extra)
                pl.runs.extend(extra)
    return plans


def plan(work: Path, edits: list[dict], unify: bool = False) -> tuple[dict[int, "reflow.Plan"], list[dict]]:
    """Textfluss für alle geänderten Absätze berechnen (gleich für Vorschau und Export).
    Zweiter Wert: Zusammenfassung der einheitlich ersetzten Schriften."""
    layout = load_layout(work)
    forced = substituted_fonts(layout, edits, unify)
    picker = _FontPicker(work, layout, forced)
    return _plans(layout, edits, forced, picker), font_summary(layout, forced)


def export(work: Path, edits: list[dict], unify: bool = False) -> tuple[Path, list[str], list[dict]]:
    """Schreibt die Änderungen in eine Kopie des Original-PDFs. Unveränderte Stellen bleiben unangetastet,
    außer Text in einheitlich ersetzten Schriften (D-067)."""
    layout = load_layout(work)
    forced = substituted_fonts(layout, edits, unify)
    picker = _FontPicker(work, layout, forced)
    warnings: list[str] = []

    doc = pymupdf.open(work / "original.pdf")
    edits_by_page = _edits_by_page(layout, edits)
    for pno, pl in _plans(layout, edits, forced, picker).items():
        page = doc[pno]
        page_layout = layout["pages"][pno]
        page_edits = edits_by_page.get(pno, {})
        by_id = {s["id"]: s for s in page_layout["spans"]}
        cover = [by_id[i] for i in dict.fromkeys(pl.cover)]
        rects = [_redact_rect(s["bbox"]) for s in cover]
        cover_ids = {s["id"] for s in cover}
        # Nachbar-Textstellen, die von der Entfernung versehentlich mit betroffen sein könnten
        neighbours = [s for s in page_layout["spans"]
                      if s["id"] not in cover_ids and any(pymupdf.Rect(s["bbox"]).intersects(r) for r in rects)]

        for r in rects:
            page.add_redact_annot(r, fill=False)
        page.apply_redactions(images=pymupdf.PDF_REDACT_IMAGE_NONE,
                              graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                              text=pymupdf.PDF_REDACT_TEXT_REMOVE)

        restore = [s for s in neighbours
                   if _clean(s["text"]) not in _clean(page.get_text("text", clip=pymupdf.Rect(s["bbox"]) + (-1, -1, 1, 1)))]

        # Scan im Modus "Original bewahren": der alte Text ist Teil des Bildes ->
        # an neu gesetzten Stellen den bereinigten Hintergrund (ohne Text) darüberlegen
        keep_scan = page_layout.get("ocr") == "keep"
        if keep_scan:
            _paste_clean(work, page, [s["bbox"] for s in cover] + pl.new_lines,
                         [0.5 * s["size"] for s in cover] + [0.0] * len(pl.new_lines))

        for run in pl.runs:
            span = by_id[run["span"]]
            _, _, warn = picker.pick(span, page_edits.get(span["id"], span["text"]))
            if warn:
                warnings.append(f"Seite {pno + 1}: {warn}")
            alias = picker.register(page, run["font"], span)
            point = pymupdf.Point(run["x"], run["baseline"])
            scale_x = run.get("scaleX", 1.0)
            # waagerecht gestaucht (Ersatzschrift breiter als das Original): Platz bleibt gleich
            morph = (point, pymupdf.Matrix(scale_x, 1)) if scale_x < 0.999 else None
            page.insert_text(point, run["text"], fontname=alias, fontsize=run["size"],
                             color=_rgb_tuple(int(run["color"][1:], 16)), morph=morph)
        for span in restore:  # versehentlich mit entfernten Nachbartext unverändert wieder einsetzen
            font_file, _, _ = picker.pick(span, span["text"])
            alias = picker.register(page, font_file, span)
            page.insert_text(span["origin"], span["text"], fontname=alias, fontsize=span["size"],
                             color=_rgb_tuple(int(span["color"][1:], 16)), render_mode=3 if keep_scan else 0)
        warnings += [f"Seite {pno + 1}: {w}" for w in pl.warnings.values()]
        warnings += [f"Seite {pno + 1} (Hinweis): {w}" for w in pl.notes.values()]

    try:
        doc.subset_fonts()  # nur benötigte Zeichen einbetten -> kleine Dateien
    except Exception:  # noqa: BLE001
        pass
    target = work / "result.pdf"
    # Dokumenteigenschaften: Titel/Autor des Originals behalten, Werkzeug vermerken
    meta = {k: v for k, v in (doc.metadata or {}).items()
            if k in ("title", "author", "subject", "keywords", "creator", "creationDate") and v}
    meta["producer"] = PRODUCT
    meta["modDate"] = pymupdf.get_pdf_now()
    doc.set_metadata(meta)
    doc.save(target, garbage=3, deflate=True)
    return target, sorted(set(warnings)), font_summary(layout, forced)
