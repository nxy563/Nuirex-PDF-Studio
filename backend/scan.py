"""Gescannte Seiten und Fotos in bearbeitbare Seiten umwandeln (komplett lokal).

Ablauf je Seite:
  1. Bild der Seite holen
  2. Geometrie: Blattkanten finden und Perspektive entzerren (Fotos)
  3. Licht ausgleichen (Schatten, Verläufe, grauer Scan-Hintergrund)
  4. OCR (RapidOCR / PaddleOCR-Modelle, Deutsch) -> Schräglage messen und geraderücken -> OCR erneut
  5. Pro Zeile Schriftfamilie, pro Wort Schriftschnitt (fett/kursiv) und Farbe bestimmen,
     indem Kandidatenschriften gerendert und mit dem Bild verglichen werden
  6. Text aus dem Bild entfernen (Inpainting) -> "sauberer" Hintergrund
  7. Neue PDF-Seite bauen:
       mode "keep":    entzerrtes Originalbild + unsichtbarer Text (sieht aus wie das Original,
                       nur geänderte Stellen werden später neu gesetzt)
       mode "rebuild": sauberer Hintergrund + sichtbarer Text (einheitlich, alles echter Text)
"""
from __future__ import annotations

import json
import math
import shutil
import threading
from dataclasses import dataclass, field
from pathlib import Path

import cv2
import numpy as np
import pymupdf
from PIL import Image, ImageDraw, ImageFont

from .fonts import SystemFont, SystemFontIndex, load_font_bytes

TARGET_WIDTH = 2200          # Arbeitsauflösung in Pixel (ca. 270 dpi bei A4)
MIN_LINE_CONF = 0.5          # schlechtere Zeilen bleiben Bild (z. B. Unterschriften)
UNCERTAIN = 0.90             # darunter: "bitte prüfen"
REF_SIZE = 64                # Rendergröße für den Schriftvergleich
A4 = (595.28, 841.89)

# Gängige Schriften in Anträgen/Behördenformularen (müssen installiert sein)
FAMILIES = ["arial", "timesnewroman", "couriernew", "verdana", "georgia",
            "calibri", "tahoma", "trebuchetms", "segoeui"]
STYLES = ["regular", "bold", "italic", "bolditalic"]

_ocr = None
_ocr_lock = threading.Lock()


def _engine():
    global _ocr
    if _ocr is None:
        from rapidocr import RapidOCR
        _ocr = RapidOCR(params={"Rec.lang_type": "de", "Global.log_level": "warning"})
    return _ocr


# --------------------------------------------------------------------------- Erkennung

def is_scanned(page: pymupdf.Page) -> bool:
    """Seite besteht aus einem Bild ohne (sichtbaren) Text."""
    if not page.get_images():
        return False
    visible = [s for s in page.get_texttrace() if s.get("type") != 3 and any(c[0] > 32 for c in s["chars"])]
    return not visible


def page_to_image(page: pymupdf.Page) -> np.ndarray:
    zoom = TARGET_WIDTH / page.rect.width
    pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False, colorspace=pymupdf.csRGB)
    img = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3)
    return cv2.cvtColor(img, cv2.COLOR_RGB2BGR)


# --------------------------------------------------------------------------- Geometrie & Licht

def _order(pts: np.ndarray) -> np.ndarray:
    s, d = pts.sum(1), np.diff(pts, axis=1).ravel()
    return np.float32([pts[s.argmin()], pts[d.argmin()], pts[s.argmax()], pts[d.argmax()]])


def find_document_quad(img: np.ndarray) -> np.ndarray | None:
    """Sucht die vier Ecken des Blattes. None, wenn das Bild bereits nur das Blatt zeigt (Scan)."""
    h, w = img.shape[:2]
    s = 900 / max(h, w)
    small = cv2.resize(img, (int(w * s), int(h * s)), interpolation=cv2.INTER_AREA)
    gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (7, 7), 0)
    _, th = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    th = cv2.morphologyEx(th, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (25, 25)))
    contours, _ = cv2.findContours(th, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return None
    c = max(contours, key=cv2.contourArea)
    area, total = cv2.contourArea(c), small.shape[0] * small.shape[1]
    if area < 0.2 * total or area > 0.93 * total:
        return None
    hull = cv2.convexHull(c)
    peri = cv2.arcLength(hull, True)
    quad = None
    for eps in np.linspace(0.01, 0.1, 19):
        approx = cv2.approxPolyDP(hull, eps * peri, True)
        if len(approx) == 4:
            quad = approx.reshape(4, 2).astype(np.float32)
            break
    if quad is None:
        quad = cv2.boxPoints(cv2.minAreaRect(hull)).astype(np.float32)
    return _order(quad / s)


def warp_document(img: np.ndarray, quad: np.ndarray) -> np.ndarray:
    tl, tr, br, bl = quad
    width = max(np.linalg.norm(tr - tl), np.linalg.norm(br - bl))
    height = max(np.linalg.norm(bl - tl), np.linalg.norm(br - tr))
    aspect = height / width
    for standard in (math.sqrt(2), 11 / 8.5):  # A4, US Letter
        if abs(aspect - standard) / standard < 0.06:
            aspect = standard
    out_w = TARGET_WIDTH
    out_h = int(round(out_w * aspect))
    dst = np.float32([[0, 0], [out_w - 1, 0], [out_w - 1, out_h - 1], [0, out_h - 1]])
    m = cv2.getPerspectiveTransform(quad, dst)
    return cv2.warpPerspective(img, m, (out_w, out_h), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)


def flatten_light(img: np.ndarray) -> np.ndarray:
    """Entfernt Schatten/Lichtverläufe: Bild durch geschätzten Papierhintergrund teilen."""
    h, w = img.shape[:2]
    small = cv2.resize(img, (w // 8, h // 8), interpolation=cv2.INTER_AREA)
    # feiner Hintergrund folgt harten Schattenkanten, grober Hintergrund schützt Logos/Farbflächen
    fine = cv2.dilate(small, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))).astype(np.float32)
    coarse = cv2.medianBlur(cv2.dilate(small, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (31, 31))), 31)
    coarse = coarse.astype(np.float32)
    # Papier = hell UND unbunt. Bunte helle Flächen (z. B. gelbes Logo) sind kein Papier.
    chroma = (fine.max(axis=2, keepdims=True) - fine.min(axis=2, keepdims=True))
    shade = (fine.mean(axis=2, keepdims=True) >= 0.7 * coarse.mean(axis=2, keepdims=True)) & (chroma < 45)
    bg = np.where(shade, fine, coarse)
    bg = cv2.GaussianBlur(bg, (5, 5), 0)
    bg = cv2.resize(bg, (w, h), interpolation=cv2.INTER_LINEAR)
    out = img.astype(np.float32) / np.maximum(bg, 1) * 255
    out = (out - 8) * (255 / 238)  # Papier sauber weiß, Text satt
    return np.clip(out, 0, 255).astype(np.uint8)


def rotate(img: np.ndarray, angle: float) -> np.ndarray:
    h, w = img.shape[:2]
    m = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0)
    return cv2.warpAffine(img, m, (w, h), flags=cv2.INTER_CUBIC, borderValue=(255, 255, 255))


# --------------------------------------------------------------------------- OCR

@dataclass
class Word:
    text: str
    conf: float
    quad: np.ndarray


@dataclass
class Line:
    text: str
    conf: float
    quad: np.ndarray
    words: list[Word] = field(default_factory=list)


def run_ocr(img: np.ndarray) -> list[Line]:
    with _ocr_lock:
        res = _engine()(img, return_word_box=True)
    if res.boxes is None:
        return []
    lines = []
    word_results = res.word_results or [()] * len(res.txts)
    for quad, text, conf, words in zip(res.boxes, res.txts, res.scores, word_results):
        text = text.strip()
        if not text:
            continue
        line = Line(text, float(conf), np.float32(quad))
        for w in words or ():
            if len(w) >= 3 and str(w[0]).strip():
                line.words.append(Word(str(w[0]).strip(), float(w[1]), np.float32(w[2])))
        if not line.words or " ".join(w.text for w in line.words).replace(" ", "") != text.replace(" ", ""):
            line.words = [Word(text, float(conf), np.float32(quad))]  # Wortboxen unbrauchbar
        lines.append(line)
    return lines


def skew_angle(lines: list[Line], img_w: int) -> float:
    angles, weights = [], []
    for ln in lines:
        tl, tr = ln.quad[0], ln.quad[1]
        dx, dy = tr[0] - tl[0], tr[1] - tl[1]
        if dx > img_w * 0.12:
            angles.append(math.degrees(math.atan2(dy, dx)))
            weights.append(dx)
    if not angles:
        return 0.0
    order = np.argsort(angles)
    cum = np.cumsum(np.array(weights)[order])
    return float(np.array(angles)[order][np.searchsorted(cum, cum[-1] / 2)])


# --------------------------------------------------------------------------- Tinte, Farbe, Inpainting

def _rect(quad: np.ndarray, shape, pad: int = 0) -> tuple[int, int, int, int]:
    h, w = shape[:2]
    x0, y0 = np.floor(quad.min(0)).astype(int) - pad
    x1, y1 = np.ceil(quad.max(0)).astype(int) + pad
    return max(0, x0), max(0, y0), min(w, x1), min(h, y1)


def ink_mask(gray: np.ndarray) -> np.ndarray:
    if gray.size == 0:
        return np.zeros_like(gray, bool)
    t, _ = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    t = min(max(t, 90), 200)
    return gray < t


def ink_bbox(mask: np.ndarray) -> tuple[int, int, int, int] | None:
    ys, xs = np.nonzero(mask)
    if len(xs) < 4:
        return None
    return xs.min(), ys.min(), xs.max() + 1, ys.max() + 1


def stroke_width(mask: np.ndarray) -> float:
    """Mittlere Strichbreite: 2 * Fläche / Umfang."""
    m8 = mask.astype(np.uint8)
    area = float(m8.sum())
    if area < 10:
        return 0.0
    contours, _ = cv2.findContours(m8, cv2.RETR_LIST, cv2.CHAIN_APPROX_NONE)
    perimeter = sum(cv2.arcLength(c, True) for c in contours)
    return 2 * area / max(perimeter, 1.0)


def ink_color(img: np.ndarray, mask: np.ndarray) -> str:
    px = img[mask]
    if len(px) == 0:
        return "#000000"
    lum = px.astype(np.float32) @ np.float32([0.114, 0.587, 0.299])
    # dünne Striche sind an den Rändern aufgehellt -> nur die dunkelsten Pixel zählen
    core = px[lum <= np.percentile(lum, 12)]
    b, g, r = np.median(core, axis=0)
    if max(r, g, b) - min(r, g, b) < 28 and (r + g + b) / 3 < 70:  # fast schwarz -> schwarz
        r = g = b = 0
    return f"#{int(r):02x}{int(g):02x}{int(b):02x}"


def clean_background(img: np.ndarray, boxes: list[tuple[int, int, int, int]]) -> np.ndarray:
    """Entfernt den übernommenen Text aus dem Bild. Alles andere (Linien, Logos,
    Unterschriften, Ankreuzfelder, nicht erkannter Text) bleibt erhalten."""
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    mask = np.zeros(gray.shape, np.uint8)
    h, w = gray.shape
    for bx0, by0, bx1, by1 in boxes:
        # Umgebung großzügig betrachten, aber nur Tintenteile entfernen, die den Text berühren:
        # so verschwinden Buchstaben vollständig, Tabellenlinien daneben bleiben stehen.
        mx = int(0.35 * (by1 - by0)) + 3
        x0, y0, x1, y1 = max(0, bx0 - mx), max(0, by0 - 4), min(w, bx1 + mx), min(h, by1 + 4)
        ink = ink_mask(gray[y0:y1, x0:x1]).astype(np.uint8)
        vert = cv2.morphologyEx(ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, y1 - y0 - 2)))
        horiz = cv2.morphologyEx(ink, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (max(25, 3 * (by1 - by0)), 1)))
        ink = ink & (1 - (vert | horiz))
        n, labels, stats, _ = cv2.connectedComponentsWithStats(ink, connectivity=8)
        cx0, cy0, cx1, cy1 = bx0 - x0, by0 - y0, bx1 - x0, by1 - y0
        keep = np.zeros(n, bool)
        for i in range(1, n):
            sx, sy, sw, sh, _ = stats[i]
            keep[i] = sx < cx1 and sx + sw > cx0 and sy < cy1 and sy + sh > cy0
        core = keep[labels].astype(np.uint8)
        # Kantenpixel (hell-graue Ränder der Buchstaben) mitnehmen, sonst bleiben "Geister" stehen
        near = cv2.dilate(core, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7)))
        # dunkelster Farbkanal: erfasst auch blasse Ränder farbiger Schrift
        faint = (img[y0:y1, x0:x1].min(axis=2) < 236).astype(np.uint8) & near & (1 - (vert | horiz))
        mask[y0:y1, x0:x1] |= (core | faint) * 255
    mask = cv2.dilate(mask, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5)), iterations=1)
    return cv2.inpaint(img, mask, 4, cv2.INPAINT_TELEA)


# --------------------------------------------------------------------------- Schrifterkennung

class FontMatcher:
    """Vergleicht Textausschnitte mit gerenderten Kandidatenschriften."""

    def __init__(self, sysfonts: SystemFontIndex):
        self.cands: dict[str, dict[str, SystemFont]] = {}
        for f in sysfonts.fonts():
            if f.family in FAMILIES and f.path.lower().endswith((".ttf", ".otf")):
                style = ("bold" if f.bold else "") + ("italic" if f.italic else "") or "regular"
                self.cands.setdefault(f.family, {}).setdefault(style, f)
        self.cands = {k: v for k, v in self.cands.items() if "regular" in v}
        self._pil: dict[str, ImageFont.FreeTypeFont] = {}
        self._cache: dict[tuple[str, str], tuple[np.ndarray, tuple[float, float, float, float]] | None] = {}

    def render(self, sf: SystemFont, text: str):
        """-> (Tintenmaske, Tinten-Box relativ zum Ursprung auf der Grundlinie) bei REF_SIZE."""
        key = (sf.path, text)
        if key in self._cache:
            return self._cache[key]
        font = self._pil.get(sf.path) or self._pil.setdefault(sf.path, ImageFont.truetype(sf.path, REF_SIZE))
        x0, y0, x1, y1 = font.getbbox(text, anchor="ls")
        w, h = int(x1 - x0) + 6, int(y1 - y0) + 6
        if w <= 6 or h <= 6:
            self._cache[key] = None
            return None
        im = Image.new("L", (w, h), 0)
        ImageDraw.Draw(im).text((3 - x0, 3 - y0), text, font=font, fill=255, anchor="ls")
        mask = np.asarray(im) > 110
        bb = ink_bbox(mask)
        if bb is None:
            self._cache[key] = None
            return None
        bx0, by0, bx1, by1 = bb
        out = (mask[by0:by1, bx0:bx1], (bx0 - (3 - x0), by0 - (3 - y0), bx1 - (3 - x0), by1 - (3 - y0)))
        self._cache[key] = out
        return out

    @staticmethod
    def similarity(target: np.ndarray, cand: np.ndarray) -> tuple[float, float]:
        """-> (Formähnlichkeit, Strichstärke Ziel/Kandidat)"""
        th, tw = target.shape
        ch, cw = cand.shape
        aspect = abs(math.log((tw / th) / (cw / ch)))
        H = 36
        W = max(8, min(1600, int(round(tw * H / th))))
        a = cv2.GaussianBlur(cv2.resize(target.astype(np.float32), (W, H), interpolation=cv2.INTER_AREA), (3, 3), 0)
        b = cv2.GaussianBlur(cv2.resize(cand.astype(np.float32), (W, H), interpolation=cv2.INTER_AREA), (3, 3), 0)
        denom = math.sqrt(float((a * a).sum() * (b * b).sum())) or 1.0
        corr = float((a * b).sum()) / denom
        ratio = float(a.mean()) / max(float(b.mean()), 1e-6)
        return corr - 1.2 * aspect, ratio

    def stroke_extra(self, target: np.ndarray, text: str, fam: str, italic: bool) -> tuple[float, float]:
        """-> (Strichbreite Ziel minus normaler Schnitt, Abstand fett minus normal), in Pixeln des Ziels."""
        reg = self.render(self.font(fam, "italic" if italic else "regular"), text)
        bold = self.render(self.font(fam, "bolditalic" if italic else "bold"), text)
        if reg is None:
            return 0.0, 0.0
        scale = target.shape[0] / max(reg[0].shape[0], 1)
        sw_t = stroke_width(target)
        sw_r = stroke_width(reg[0]) * scale
        sw_b = stroke_width(bold[0]) * scale if bold is not None and bold[0] is not reg[0] else sw_r
        return sw_t - sw_r, sw_b - sw_r

    def font(self, fam: str, style: str) -> SystemFont:
        styles = self.cands[fam]
        return styles.get(style) or styles.get("bold" if "bold" in style else "regular") or styles["regular"]


# --------------------------------------------------------------------------- Zeilen -> Textläufe

@dataclass
class Run:
    text: str
    conf: float
    family: str
    style: str
    color: str
    bbox: tuple[int, int, int, int]  # Tinten-Box in Pixel
    size_px: float = 0
    x_px: float = 0
    baseline_px: float = 0
    line_no: int = -1


DEBUG: list = []  # Diagnose der letzten Seite
SCORE_MIN = 0.35   # schlechter passt keine Druckschrift -> z. B. Unterschrift/Handschrift, bleibt Bild
MAX_FAMILIES = 3   # Dokumente verwenden nur wenige Schriftfamilien
SKIP_CHARS = set("□■☐☑☒✓✔✗✘○●◯")
# leichter Vorrang für die in Anträgen/Behördenschreiben häufigsten Schriften
FAMILY_PRIOR = {"arial": 0.03, "timesnewroman": 0.03, "calibri": 0.02, "couriernew": 0.01}


def _pick_families(line_scores: list[dict], families: list[str]) -> list[str]:
    """Wählt dokumentweit die wenigen Schriftfamilien, die alle Zeilen am besten erklären."""
    chosen: list[str] = []

    def best(sc, fams):
        return max((v for (f, _), v in sc.items() if f in fams), default=0)

    def total(fams):
        return sum(best(sc, fams) * w for sc, w in line_scores)

    def clear_gain(fam):
        # nur Zeilen zählen, die mit der neuen Familie *deutlich* besser passen
        return sum(w for sc, w in line_scores if best(sc, chosen + [fam]) - best(sc, chosen) > 0.07)

    current = 0.0
    while len(chosen) < MAX_FAMILIES:
        gains = {f: total(chosen + [f]) - current for f in families if f not in chosen}
        if not gains:
            break
        fam, gain = max(gains.items(), key=lambda kv: kv[1])
        weight = sum(w for _, w in line_scores)
        if chosen and (gain < 0.015 * weight or clear_gain(fam) < 0.03 * weight):
            break
        chosen.append(fam)
        current += gain

    # Familien wieder entfernen, die nach Hinzunahme besserer Familien kaum noch etwas erklären
    weight = sum(w for _, w in line_scores)
    while len(chosen) > 1:
        removable = []
        for fam in chosen:
            others = [f for f in chosen if f != fam]
            lost = sum(w for sc, w in line_scores if best(sc, chosen) - best(sc, others) > 0.07)
            if lost < 0.03 * weight:
                removable.append((total(chosen) - total(others), fam))
        if not removable:
            break
        chosen = [f for f in chosen if f != min(removable)[1]]  # die am wenigsten fehlende entfernen
    return chosen


def _snap_sizes(runs: list["Run"]) -> None:
    """Schriftgrößen in Dokumenten sind wenige feste Werte -> ähnliche Größen vereinheitlichen."""
    if not runs:
        return
    order = sorted(runs, key=lambda r: r.size_px)
    groups, cur = [], [order[0]]
    for r in order[1:]:
        if r.size_px / cur[0].size_px < 1.07:
            cur.append(r)
        else:
            groups.append(cur)
            cur = [r]
    groups.append(cur)
    for g in groups:
        weights = np.array([len(r.text) for r in g], float)
        sizes = np.array([r.size_px for r in g])
        idx = np.argsort(sizes)
        cum = np.cumsum(weights[idx])
        size = float(sizes[idx][np.searchsorted(cum, cum[-1] / 2)])
        for r in g:
            r.size_px = size


def _scores(matcher: FontMatcher, target: np.ndarray, text: str, options) -> dict[tuple[str, str], tuple[float, float]]:
    """-> {(familie, schnitt): (formähnlichkeit, strichstärke-verhältnis)}"""
    out = {}
    for fam, style in options:
        sf = matcher.cands.get(fam, {}).get(style)
        r = matcher.render(sf, text) if sf else None
        if r is not None:
            shape, ratio = matcher.similarity(target, r[0])
            out[(fam, style)] = (shape + FAMILY_PRIOR.get(fam, 0.0), ratio)
    return out


def clean_line_ink(gray: np.ndarray) -> np.ndarray:
    """Tinte einer Textzeile ohne Unterstreichungen, Tabellenlinien, Ankreuzkästchen und Nachbarzeilen."""
    mask = ink_mask(gray)
    h, w = mask.shape
    if h < 4 or w < 4:
        return mask
    m8 = mask.astype(np.uint8)
    horiz = cv2.morphologyEx(m8, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (max(25, int(h * 1.6)), 1)))
    vert = cv2.morphologyEx(m8, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(5, int(h * 0.92)))))
    m8 = m8 & (1 - (horiz | vert))
    n, labels, stats, _ = cv2.connectedComponentsWithStats(m8, connectivity=8)
    keep = np.zeros(n, bool)
    band0, band1 = h * 0.25, h * 0.75
    for i in range(1, n):
        x, y, cw, ch, area = stats[i]
        if y + ch < band0 or y > band1:
            continue  # liegt außerhalb der Zeilenmitte (Nachbarzeile, Punktlinie)
        if ch > 0.6 * h and 0.7 < cw / max(ch, 1) < 1.4 and area < 0.35 * cw * ch:
            continue  # hohles Quadrat = Ankreuzfeld
        keep[i] = True
    return keep[labels]


def build_runs(img: np.ndarray, lines: list[Line], matcher: FontMatcher) -> list[Run]:
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    families = list(matcher.cands)
    shape_options = [(f, s) for f in families for s in ("regular", "bold", "italic")]

    # 1) Zeilen vorbereiten und gegen alle Kandidaten bewerten
    prepared = []
    for ln in lines:
        if ln.conf < MIN_LINE_CONF:
            continue
        words = [Word("".join(c for c in w.text if c not in SKIP_CHARS).strip(), w.conf, w.quad)
                 for w in ln.words if w.conf >= MIN_LINE_CONF]
        words = [w for w in words if w.text]
        if not words:
            continue
        x0, y0, x1, y1 = _rect(ln.quad, gray.shape, pad=2)
        line_ink = clean_line_ink(gray[y0:y1, x0:x1])
        bb = ink_bbox(line_ink)
        if bb is None:
            continue
        text = " ".join(w.text for w in words)
        scores = _scores(matcher, line_ink[bb[1]:bb[3], bb[0]:bb[2]], text, shape_options)
        if scores:
            prepared.append((ln, words, (x0, y0, x1, y1), line_ink, scores))

    DEBUG.clear()
    shape_only = [({k: v[0] for k, v in sc.items()}, len(ln.text)) for ln, _, _, _, sc in prepared]
    fams = _pick_families(shape_only, families)

    # Pro Zeile: Familie + Kursiv aus der Form, Fett aus der Strichbreite.
    # Scan/Foto verdicken alle Striche um einen festen Betrag -> den schätzen wir dokumentweit.
    info = []
    for ln, words, rect, line_ink, sc in prepared:
        allowed = {k: v[0] for k, v in sc.items() if k[0] in fams}
        (fam, _), score = max(allowed.items(), key=lambda kv: kv[1])
        bb = ink_bbox(line_ink)
        target = line_ink[bb[1]:bb[3], bb[0]:bb[2]]
        text = " ".join(w.text for w in words)
        italic = allowed.get((fam, "italic"), -9) > max(allowed.get((fam, "regular"), -9),
                                                        allowed.get((fam, "bold"), -9)) + 0.04
        extra, gap = matcher.stroke_extra(target, text, fam, italic)
        info.append((fam, score, italic, extra, gap))
    thick = _weighted_median([i[3] for i in info], [len(p[0].text) for p in prepared]) if info else 0.0

    def is_bold(extra: float, gap: float) -> bool:
        return gap > 0 and (extra - thick) > 0.5 * gap

    def style_of(bold: bool, italic: bool) -> str:
        return {(False, False): "regular", (True, False): "bold",
                (False, True): "italic", (True, True): "bolditalic"}[(bold, italic)]

    all_runs: list[Run] = []
    for line_no, ((ln, words, (x0, y0, x1, y1), line_ink, _), (fam, line_score, italic, extra, gap)) in \
            enumerate(zip(prepared, info)):
        alnum = sum(c.isalnum() for c in ln.text)
        if line_score < SCORE_MIN or (alnum <= 2 and line_score < SCORE_MIN + 0.2):
            DEBUG.append((round(line_score, 3), "SKIP", ln.text))
            continue  # vermutlich Unterschrift, Stempel oder Grafik -> bleibt Bild
        line_bold = is_bold(extra, gap)
        line_style = style_of(line_bold, italic)
        DEBUG.append((round(line_score, 3), (fam, line_style, round(extra - thick, 2), round(gap, 2)), ln.text))

        # 2) Wörter: Schnitt (fett/kursiv) und Farbe
        items = []
        # Buchstaben (Komponenten) eindeutig einem Wort zuordnen: über den Mittelpunkt,
        # damit überlappende Wortboxen keine Teile des Nachbarworts enthalten
        n_comp, labels, stats, cents = cv2.connectedComponentsWithStats(line_ink.astype(np.uint8), connectivity=8)
        for w in words:
            wx0, _, wx1, _ = _rect(w.quad, gray.shape, pad=1)
            wx0, wx1 = max(wx0, x0), min(wx1, x1)
            own = np.zeros(n_comp, bool)
            own[1:] = (cents[1:, 0] >= wx0 - x0) & (cents[1:, 0] < wx1 - x0)
            if not own.any():
                continue
            xs = stats[own, 0]
            wx0, wx1 = x0 + int(xs.min()), x0 + int((stats[own, 0] + stats[own, 2]).max())
            m = own[labels][:, wx0 - x0:wx1 - x0]
            wb = ink_bbox(m)
            if wb is None:
                continue
            style = line_style
            if len(words) > 1 and sum(c.isalnum() for c in w.text) >= 3:
                wt = m[wb[1]:wb[3], wb[0]:wb[2]]
                ws = _scores(matcher, wt, w.text, [(fam, "regular"), (fam, "italic")])
                w_italic = italic
                if len(ws) == 2 and sum(c.isalpha() for c in w.text) >= 3:
                    margin = ws[(fam, "italic")][0] - ws[(fam, "regular")][0]
                    # einzelne Wörter sind verrauscht -> nur bei klarem, gutem Befund abweichen
                    if abs(margin) > 0.15 and max(ws[(fam, "italic")][0], ws[(fam, "regular")][0]) > 0.7:
                        w_italic = margin > 0
                w_extra, w_gap = matcher.stroke_extra(wt, w.text, fam, w_italic)
                w_bold = is_bold(w_extra, w_gap)
                # nur bei deutlichem Unterschied vom Zeilenstil abweichen
                if w_bold != line_bold and abs((w_extra - thick) - (extra - thick)) < 0.35 * max(w_gap, 1e-6):
                    w_bold = line_bold
                style = style_of(w_bold, w_italic)
            full = np.zeros(gray.shape, bool)
            full[y0:y1, wx0:wx1] = m
            items.append((w, style, ink_color(img, full), (wx0 + wb[0], y0 + wb[1], wx0 + wb[2], y0 + wb[3])))

        runs: list[Run] = []
        for w, style, color, wb in items:
            prev = runs[-1] if runs else None
            if prev and prev.style == style and _color_close(prev.color, color):
                prev.text += " " + w.text
                prev.conf = min(prev.conf, w.conf)
                prev.bbox = (min(prev.bbox[0], wb[0]), min(prev.bbox[1], wb[1]),
                             max(prev.bbox[2], wb[2]), max(prev.bbox[3], wb[3]))
            else:
                runs.append(Run(w.text, w.conf, fam, style, color, wb, line_no=line_no))

        # 3) Größe aus der Breite (bei passender Schrift sehr genau)
        for run in runs:
            r = matcher.render(matcher.font(run.family, run.style), run.text)
            if r is None:
                continue
            _, (ix0, iy0, ix1, iy1) = r
            tx0, ty0, tx1, ty1 = run.bbox
            sw = (tx1 - tx0) / max(ix1 - ix0, 1)
            sh = (ty1 - ty0) / max(iy1 - iy0, 1)
            run.size_px = REF_SIZE * (sw if abs(sw - sh) / max(sh, 1e-6) < 0.25 else sh)
        all_runs.extend(r for r in runs if r.size_px > 0)

    # 4) Größen vereinheitlichen, dann Position (Grundlinie/Start) neu berechnen
    _snap_sizes(all_runs)
    for run in all_runs:
        _, (ix0, iy0, ix1, iy1) = matcher.render(matcher.font(run.family, run.style), run.text)
        s = run.size_px / REF_SIZE
        tx0, ty0, tx1, ty1 = run.bbox
        run.x_px = tx0 - ix0 * s
        run.baseline_px = ty1 - iy1 * s if iy1 <= 0.05 * REF_SIZE else ty0 - iy0 * s
    # Läufe derselben Zeile teilen eine Grundlinie
    by_line: dict[int, list[Run]] = {}
    for run in all_runs:
        by_line.setdefault(run.line_no, []).append(run)
    for group in by_line.values():
        base = float(np.median([r.baseline_px for r in group]))
        for r in group:
            r.baseline_px = base
    return all_runs


def _weighted_median(values, weights) -> float:
    values, weights = np.asarray(values, float), np.asarray(weights, float)
    idx = np.argsort(values)
    cum = np.cumsum(weights[idx])
    return float(values[idx][np.searchsorted(cum, cum[-1] / 2)])


def _color_close(a: str, b: str) -> bool:
    ca = [int(a[i:i + 2], 16) for i in (1, 3, 5)]
    cb = [int(b[i:i + 2], 16) for i in (1, 3, 5)]
    return sum((x - y) ** 2 for x, y in zip(ca, cb)) ** 0.5 < 60


# --------------------------------------------------------------------------- Hauptfunktion

def _jpeg(img: np.ndarray, quality: int = 90) -> bytes:
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, quality])
    return buf.tobytes()


def process(work: Path, mode: str, sysfonts: SystemFontIndex) -> dict:
    """Baut original.pdf aus source.pdf neu auf. Gibt Metadaten (ocr.json) zurück."""
    if mode not in ("keep", "rebuild"):
        raise ValueError("mode")
    src = work / "source.pdf"
    if not src.exists():
        shutil.copy(work / "original.pdf", src)
    scan_dir = work / "scan"
    shutil.rmtree(scan_dir, ignore_errors=True)
    shutil.rmtree(work / "render", ignore_errors=True)
    scan_dir.mkdir()

    matcher = FontMatcher(sysfonts)
    if not matcher.cands:
        raise RuntimeError("Keine passenden Schriften installiert.")
    font_bytes: dict[str, bytes] = {}

    doc = pymupdf.open(src)
    out = pymupdf.open()
    meta = {"mode": mode, "pages": {}}
    for pno, page in enumerate(doc):
        if not is_scanned(page):
            out.insert_pdf(doc, from_page=pno, to_page=pno)
            continue

        img = page_to_image(page)
        quad = find_document_quad(img)
        photo = quad is not None
        if photo:
            img = warp_document(img, quad)
        img = flatten_light(img)
        lines = run_ocr(img)
        angle = skew_angle(lines, img.shape[1])
        if abs(angle) > 0.15:
            img = rotate(img, angle)
            lines = run_ocr(img)
        runs = build_runs(img, lines, matcher)
        clean = clean_background(img, [r.bbox for r in runs])

        cv2.imwrite(str(scan_dir / f"source-{pno}.jpg"), img, [cv2.IMWRITE_JPEG_QUALITY, 90])
        cv2.imwrite(str(scan_dir / f"clean-{pno}.jpg"), clean, [cv2.IMWRITE_JPEG_QUALITY, 92])

        h, w = img.shape[:2]
        page_w = A4[0] if photo else page.rect.width
        page_h = page_w * h / w
        f = page_w / w  # Pixel -> pt
        new = out.new_page(width=page_w, height=page_h)
        new.insert_image(new.rect, stream=_jpeg(img if mode == "keep" else clean))
        aliases: dict[str, str] = {}
        page_runs = []
        for run in runs:
            sf = matcher.font(run.family, run.style)
            if sf.path not in aliases:
                alias = f"OCR{len(aliases)}"
                buf = font_bytes.get(sf.path) or font_bytes.setdefault(sf.path, load_font_bytes(sf))
                new.insert_font(fontname=alias, fontbuffer=buf)
                aliases[sf.path] = alias
            origin = (run.x_px * f, run.baseline_px * f)
            size = run.size_px * f
            rgb = tuple(int(run.color[i:i + 2], 16) / 255 for i in (1, 3, 5))
            new.insert_text(origin, run.text, fontname=aliases[sf.path], fontsize=size, color=rgb,
                            render_mode=3 if mode == "keep" else 0)
            page_runs.append({"text": run.text, "conf": round(run.conf, 3),
                              "origin": [round(origin[0], 2), round(origin[1], 2)], "size": round(size, 2)})
        meta["pages"][str(pno)] = {"photo": photo, "angle": round(angle, 2), "imgW": w, "imgH": h,
                                   "runs": page_runs}

    out.save(work / "original.pdf", garbage=3, deflate=True)
    (work / "ocr.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return meta
