"""Schrift-Handling: eingebettete PDF-Schriften reparieren und Systemschriften finden.

In PDFs eingebettete Schriften sind meist *Subsets* (nur die verwendeten Zeichen) und haben
oft keine brauchbare Unicode-Zuordnung (cmap). Wir bauen die Zuordnung aus den tatsächlich im
PDF verwendeten Zeichen (Unicode -> Glyph-ID) neu auf. Danach ist die Schrift
  * im Browser als Webfont nutzbar (Editor zeigt Originalschrift) und
  * beim Export wieder in das PDF einbettbar.
"""
from __future__ import annotations

import io
import json
import os
import re
import threading
from dataclasses import dataclass
from pathlib import Path

from fontTools.fontBuilder import FontBuilder
from fontTools.ttLib import TTFont

SUBSET_PREFIX = re.compile(r"^[A-Z]{6}\+")

# Gängige PDF-Standardschriften -> metrisch kompatible Windows-Schriften
ALIASES = {
    "helvetica": "arial",
    "arialmt": "arial",
    "timesroman": "timesnewroman",
    "times": "timesnewroman",
    "timesnewromanpsmt": "timesnewroman",
    "courier": "couriernew",
    "couriernewpsmt": "couriernew",
}

# Freie, metrisch gleiche Schriften (Linux/Container) unter dem Namen des Windows-Originals
# führen, damit Bearbeitung und Texterkennung „Arial“, „Times New Roman“ usw. auch ohne
# Windows finden (D-066).
METRIC_EQUIVALENTS = {
    "liberationsans": "arial",
    "liberationserif": "timesnewroman",
    "liberationmono": "couriernew",
    "carlito": "calibri",
    "caladea": "cambria",
}

STYLE_WORDS = ("bolditalic", "boldoblique", "semibold", "bold", "italic", "oblique",
               "regular", "roman", "book", "medium", "light", "black", "mt", "ps")


def strip_subset(name: str) -> str:
    return SUBSET_PREFIX.sub("", name or "")


def norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def split_family_style(basefont: str) -> tuple[str, bool, bool]:
    """'TimesNewRomanPS-BoldItalicMT' -> ('timesnewroman', bold=True, italic=True)."""
    raw = strip_subset(basefont)
    low = raw.lower()
    bold = any(w in low for w in ("bold", "black", "heavy", "semibold", "demi"))
    italic = any(w in low for w in ("italic", "oblique", "kursiv"))
    fam = re.split(r"[-,]", raw, maxsplit=1)[0]
    fam = norm(fam)
    for w in STYLE_WORDS:
        if fam.endswith(w) and len(fam) > len(w) + 2:
            fam = fam[: -len(w)]
    fam = ALIASES.get(fam, fam)
    return fam, bold, italic


# --------------------------------------------------------------------------- Reparatur

def repair_embedded_font(buf: bytes, ext: str, uni2gid: dict[int, int], fallback_name: str) -> bytes | None:
    """Gibt eine browser- und PDF-taugliche TrueType/OpenType-Schrift zurück (oder None)."""
    if ext not in ("ttf", "otf"):
        return None  # CFF / Type1 / Type3: (noch) nicht unterstützt -> Systemschrift-Fallback
    try:
        font = TTFont(io.BytesIO(buf))
        order = font.getGlyphOrder()

        mapping: dict[int, str] = {}
        if "cmap" in font:  # vorhandene Unicode-Tabellen übernehmen
            for table in font["cmap"].tables:
                if table.isUnicode():
                    for cp, gname in table.cmap.items():
                        mapping.setdefault(cp, gname)
        for cp, gid in uni2gid.items():  # Zuordnung aus dem PDF hat Vorrang
            if 0 < cp and 0 <= gid < len(order):
                mapping[cp] = order[gid]
        # Leerzeichen-Varianten absichern
        if 0x20 in mapping:
            mapping.setdefault(0xA0, mapping[0x20])
        if not mapping:
            return None

        fb = FontBuilder(font=font)
        fb.setupCharacterMap(mapping)
        family = strip_subset(fallback_name) or "Embedded"
        if "name" not in font:
            fb.setupNameTable({"familyName": family, "styleName": "Regular",
                               "psName": norm(family) or "Embedded"})
        if "post" not in font:
            fb.setupPost()
        if "OS/2" not in font:
            hhea = font["hhea"]
            fb.setupOS2(sTypoAscender=hhea.ascent, sTypoDescender=hhea.descent,
                        usWinAscent=hhea.ascent, usWinDescent=abs(hhea.descent))
        for tag in ("VDMX", "hdmx", "LTSH"):  # veraltete Tabellen, die Browser gern ablehnen
            if tag in font:
                del font[tag]
        out = io.BytesIO()
        font.save(out)
        return out.getvalue()
    except Exception:  # noqa: BLE001 - kaputte Schrift: Fallback statt Abbruch
        return None


def cmap_coverage(font_bytes: bytes) -> set[int]:
    font = TTFont(io.BytesIO(font_bytes), lazy=True)
    return set(font.getBestCmap() or {})


# --------------------------------------------------------------------------- Systemschriften

@dataclass
class SystemFont:
    path: str
    index: int
    family: str  # normalisiert
    psname: str  # normalisiert
    bold: bool
    italic: bool
    display: str


class SystemFontIndex:
    """Index aller installierten Schriften (Windows-Fonts + Benutzer-Fonts), gecacht als JSON."""

    def __init__(self, cache_file: Path):
        self.cache_file = cache_file
        self._fonts: list[SystemFont] | None = None
        self._lock = threading.Lock()

    @staticmethod
    def font_dirs() -> list[Path]:
        dirs = [Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"]
        local = os.environ.get("LOCALAPPDATA")
        if local:
            dirs.append(Path(local) / "Microsoft" / "Windows" / "Fonts")
        # Linux/Container: freie Schriften (Liberation, Carlito, Caladea, DejaVu)
        dirs += [Path("/usr/share/fonts"), Path("/usr/local/share/fonts")]
        extra = os.environ.get("PDF_EDITOR_FONT_DIR")  # z. B. Kundenschriften
        if extra:
            dirs.append(Path(extra))
        return [d for d in dirs if d.is_dir()]

    def fonts(self) -> list[SystemFont]:
        with self._lock:
            if self._fonts is None:
                self._fonts = self._load()
            return self._fonts

    def _load(self) -> list[SystemFont]:
        files = sorted(str(p) for d in self.font_dirs() for p in d.rglob("*")
                       if p.suffix.lower() in (".ttf", ".otf", ".ttc"))
        if self.cache_file.exists():
            data = json.loads(self.cache_file.read_text(encoding="utf-8"))
            if data.get("files") == files:
                return [SystemFont(**f) for f in data["fonts"]]
        fonts: list[SystemFont] = []
        for path in files:
            count = 1
            if path.lower().endswith(".ttc"):
                try:
                    from fontTools.ttLib import TTCollection
                    count = len(TTCollection(path, lazy=True).fonts)
                except Exception:  # noqa: BLE001
                    continue
            for i in range(count):
                try:
                    f = TTFont(path, fontNumber=i, lazy=True)
                    name = f["name"]
                    fam = str(name.getDebugName(16) or name.getDebugName(1) or "")
                    sub = str(name.getDebugName(17) or name.getDebugName(2) or "").lower()
                    ps = str(name.getDebugName(6) or "")
                    if "glyf" not in f and "CFF " not in f:
                        continue
                    family = METRIC_EQUIVALENTS.get(norm(fam), norm(fam))
                    fonts.append(SystemFont(
                        path=path, index=i, family=family, psname=norm(ps),
                        bold="bold" in sub or "black" in sub,
                        italic="italic" in sub or "oblique" in sub,
                        display=f"{fam} {name.getDebugName(2) or ''}".strip()))
                except Exception:  # noqa: BLE001
                    continue
        self.cache_file.parent.mkdir(parents=True, exist_ok=True)
        self.cache_file.write_text(json.dumps(
            {"files": files, "fonts": [f.__dict__ for f in fonts]}), encoding="utf-8")
        return fonts

    def match(self, basefont: str) -> SystemFont | None:
        """Sucht die installierte Schrift, die exakt (oder bestmöglich) zum PDF-Namen passt."""
        fonts = self.fonts()
        ps = norm(strip_subset(basefont))
        for f in fonts:
            if f.psname == ps:
                return f
        fam, bold, italic = split_family_style(basefont)
        candidates = [f for f in fonts if f.family == fam]
        if not candidates:
            return None
        exact = [f for f in candidates if f.bold == bold and f.italic == italic]
        return (exact or candidates)[0]


def load_font_bytes(sf: SystemFont) -> bytes:
    if sf.path.lower().endswith(".ttc"):
        f = TTFont(sf.path, fontNumber=sf.index)
        out = io.BytesIO()
        f.save(out)
        return out.getvalue()
    return Path(sf.path).read_bytes()
