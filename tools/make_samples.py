"""Erzeugt Test-PDFs (fiktive Anträge) für die Entwicklung.

Die HTML-Vorlagen werden mit Microsoft Edge (headless) in PDF gedruckt. So entstehen
PDFs mit eingebetteten Teilschriften (Subsets) - wie bei echten Dokumenten aus Word,
Browsern oder Behördensoftware.

Aufruf:  .venv\\Scripts\\python tools\\make_samples.py
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "samples"

EDGE_CANDIDATES = [
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
]

SIGNATURE_SVG = """
<svg width="210" height="70" viewBox="0 0 210 70" xmlns="http://www.w3.org/2000/svg">
  <path d="M8 48 C 20 10, 32 10, 30 40 S 44 62, 55 30 S 70 8, 74 38 C 76 52, 86 52, 94 34
           C 100 22, 108 22, 110 40 C 112 56, 126 50, 134 30 C 140 18, 150 24, 148 42
           C 146 58, 168 52, 182 26 M 60 58 C 100 50, 150 52, 200 46"
        fill="none" stroke="#1b2a7a" stroke-width="2.4" stroke-linecap="round"/>
</svg>"""

LOGO_SVG = """
<svg width="64" height="64" viewBox="0 0 64 64" xmlns="http://www.w3.org/2000/svg">
  <rect x="2" y="2" width="60" height="60" rx="12" fill="#0d5c63"/>
  <path d="M16 44 L32 16 L48 44 Z" fill="#f4d35e"/>
  <circle cx="32" cy="38" r="6" fill="#0d5c63"/>
</svg>"""

ANTRAG_REISEKOSTEN = f"""<!doctype html><html lang="de"><head><meta charset="utf-8">
<style>
  @page {{ size: A4; margin: 18mm 20mm; }}
  body {{ font-family: Arial; font-size: 10.5pt; color: #111; }}
  header {{ display:flex; align-items:center; gap:14px; border-bottom: 1.5pt solid #0d5c63; padding-bottom: 8px; }}
  header .org {{ font-family: Georgia; font-size: 15pt; color:#0d5c63; }}
  header .sub {{ font-size: 8.5pt; color:#555; }}
  h1 {{ font-family: Georgia; font-size: 17pt; margin: 22px 0 4px; }}
  .az {{ font-size: 9pt; color:#444; margin-bottom: 14px; }}
  table {{ width:100%; border-collapse: collapse; margin: 8px 0 14px; }}
  td {{ border: 0.75pt solid #999; padding: 5px 7px; vertical-align: top; }}
  td.l {{ width: 34%; background:#eef4f4; font-weight: bold; font-size: 9.5pt; }}
  h2 {{ font-size: 11.5pt; margin: 16px 0 4px; color:#0d5c63; }}
  .cb {{ display:inline-block; width:9pt; height:9pt; border:0.75pt solid #333; margin-right:5px; vertical-align:-1pt; text-align:center; line-height:9pt; font-size:8pt; }}
  p {{ line-height: 1.4; margin: 6px 0; }}
  .sig {{ margin-top: 26px; display:flex; justify-content: space-between; align-items:flex-end; }}
  .sig .line {{ border-top: 0.75pt solid #333; width: 230px; font-size: 8.5pt; padding-top: 3px; }}
  footer {{ position: fixed; bottom: 0; font-size: 7.5pt; color:#777; width:100%; border-top:0.5pt solid #ccc; padding-top:4px; }}
</style></head><body>
<header>{LOGO_SVG}<div><div class="org">Stadtwerke Musterhausen GmbH</div>
<div class="sub">Personalabteilung · Hauptstraße 12 · 12345 Musterhausen</div></div></header>

<h1>Antrag auf Erstattung von Reisekosten</h1>
<div class="az">Aktenzeichen: RK-2026-04817 &nbsp;·&nbsp; Eingang: 14.11.2026</div>

<h2>1. Angaben zur antragstellenden Person</h2>
<table>
<tr><td class="l">Name, Vorname</td><td>Beispiel, Erika</td></tr>
<tr><td class="l">Personalnummer</td><td>004711</td></tr>
<tr><td class="l">Abteilung</td><td>Netzbetrieb Strom</td></tr>
<tr><td class="l">IBAN</td><td>DE02 1203 0000 0000 2020 51</td></tr>
</table>

<h2>2. Angaben zur Dienstreise</h2>
<table>
<tr><td class="l">Reiseziel</td><td>Hannover, Fachmesse Energie</td></tr>
<tr><td class="l">Zeitraum</td><td>03.11.2026 bis 05.11.2026</td></tr>
<tr><td class="l">Verkehrsmittel</td><td><span class="cb">X</span>Bahn &nbsp;&nbsp; <span class="cb"></span>Pkw &nbsp;&nbsp; <span class="cb"></span>Flugzeug</td></tr>
<tr><td class="l">Gesamtbetrag</td><td>486,30 EUR</td></tr>
</table>

<h2>3. Begründung</h2>
<p>Die Teilnahme an der Fachmesse dient der Information über neue Messtechnik für das
Verteilnetz. Die Ergebnisse werden im Team vorgestellt und fließen in die Planung für das
kommende Geschäftsjahr ein.</p>
<p>Ich versichere, dass die Angaben vollständig und richtig sind.</p>

<div class="sig">
  <div><div style="height:70px; display:flex; align-items:flex-end;">Musterhausen, 14.11.2026</div>
       <div class="line">Ort, Datum</div></div>
  <div>{SIGNATURE_SVG}<div class="line">Unterschrift Antragsteller/in</div></div>
</div>
<footer>Stadtwerke Musterhausen GmbH · Formular RK-01 · Stand 01/2026 · Fiktives Testdokument</footer>
</body></html>"""

ANTRAG_MITGLIED = """<!doctype html><html lang="de"><head><meta charset="utf-8">
<style>
  @page { size: A4; margin: 22mm 24mm; }
  body { font-family: 'Times New Roman'; font-size: 11.5pt; color: #000; }
  .kopf { text-align:right; font-family: Verdana; font-size: 8pt; color:#333; }
  h1 { font-size: 16pt; text-align:center; margin: 28px 0 6px; letter-spacing: .5px; }
  .untertitel { text-align:center; font-style: italic; margin-bottom: 22px; }
  .feld { display:flex; margin: 9px 0; }
  .feld .k { width: 170px; }
  .feld .v { flex:1; border-bottom: 0.6pt dotted #000; font-family: 'Courier New'; }
  p { text-align: justify; line-height: 1.45; }
  .klein { font-size: 9pt; }
  b.rot { color: #a00000; }
</style></head><body>
<div class="kopf">Turnverein Grünwald 1898 e.V.<br>Am Sportplatz 3 · 54321 Grünwald</div>
<h1>Beitrittserklärung</h1>
<div class="untertitel">zur Mitgliedschaft im Turnverein Grünwald 1898 e.V.</div>
<div class="feld"><div class="k">Name:</div><div class="v">Mustermann</div></div>
<div class="feld"><div class="k">Vorname:</div><div class="v">Max</div></div>
<div class="feld"><div class="k">Geburtsdatum:</div><div class="v">12.03.1988</div></div>
<div class="feld"><div class="k">Straße, Hausnr.:</div><div class="v">Lindenallee 7</div></div>
<div class="feld"><div class="k">PLZ, Ort:</div><div class="v">54321 Grünwald</div></div>
<div class="feld"><div class="k">Abteilung:</div><div class="v">Leichtathletik</div></div>
<p>Hiermit erkläre ich meinen Beitritt zum Turnverein Grünwald 1898 e.V. Die Satzung sowie die
Beitragsordnung erkenne ich an. Der Jahresbeitrag beträgt derzeit <b>96,00 EUR</b> und wird
jährlich zum 1. Februar per Lastschrift eingezogen.</p>
<p class="klein">Die Mitgliedschaft kann mit einer Frist von <b class="rot">drei Monaten</b> zum Ende
des Kalenderjahres schriftlich gekündigt werden. Datenschutzhinweise erhalten Sie in der Geschäftsstelle.</p>
<p style="margin-top:40px">Grünwald, den 20.11.2026 &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp; ______________________________</p>
<p class="klein" style="margin-left: 260px; margin-top:-6px">Unterschrift</p>
</body></html>"""


def find_browser() -> Path:
    for p in EDGE_CANDIDATES:
        if p.exists():
            return p
    sys.exit("Kein Edge/Chrome gefunden.")


def html_to_pdf(browser: Path, html: str, target: Path) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "doc.html"
        src.write_text(html, encoding="utf-8")
        subprocess.run(
            [str(browser), "--headless", "--disable-gpu", "--no-pdf-header-footer",
             f"--user-data-dir={tmp}\\profile", f"--print-to-pdf={target}", src.as_uri()],
            check=True, capture_output=True, timeout=120,
        )
    print("erstellt:", target)


def make_scan(src: Path, target: Path, angle: float = 1.4) -> None:
    """Simuliert einen leicht schiefen Graustufen-Scan (200 dpi) als Bild-PDF."""
    import cv2
    import numpy as np
    import pymupdf

    page = pymupdf.open(src)[0]
    pix = page.get_pixmap(dpi=200, colorspace=pymupdf.csGRAY)
    img = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width)
    h, w = img.shape
    m = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0)
    img = cv2.warpAffine(img, m, (w, h), borderValue=255)
    rng = np.random.default_rng(7)
    img = np.clip(img.astype(np.int16) - 12 + rng.normal(0, 7, img.shape), 0, 255).astype(np.uint8)
    ok, jpg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 80])
    doc = pymupdf.open()
    p = doc.new_page(width=page.rect.width, height=page.rect.height)
    p.insert_image(p.rect, stream=jpg.tobytes())
    doc.save(target)
    print("erstellt:", target)


def make_photo(src: Path, target: Path) -> None:
    """Simuliert ein Handyfoto: Perspektive, Hintergrund, ungleichmäßiges Licht."""
    import cv2
    import numpy as np
    import pymupdf

    page = pymupdf.open(src)[0]
    pix = page.get_pixmap(dpi=170)
    img = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, 3)[:, :, ::-1]
    h, w = img.shape[:2]
    W, H = 1700, 2200
    rng = np.random.default_rng(3)
    bg = np.full((H, W, 3), (88, 104, 122), np.uint8)
    bg = np.clip(bg + rng.normal(0, 6, bg.shape), 0, 255).astype(np.uint8)
    srcq = np.float32([[0, 0], [w, 0], [w, h], [0, h]])
    dstq = np.float32([[230, 170], [1440, 120], [1530, 1960], [150, 1930]])
    m = cv2.getPerspectiveTransform(srcq, dstq)
    warped = cv2.warpPerspective(img, m, (W, H), borderMode=cv2.BORDER_TRANSPARENT, dst=bg.copy())
    yy, xx = np.mgrid[0:H, 0:W]
    light = 0.72 + 0.28 * (1 - ((xx - 400) ** 2 + (yy - 500) ** 2) / (W ** 2 + H ** 2)) ** 1.5
    shadow = np.where(xx + 0.4 * yy > 1900, 0.86, 1.0)
    out = np.clip(warped * (light * shadow)[..., None], 0, 255).astype(np.uint8)
    out = cv2.GaussianBlur(out, (3, 3), 0.6)
    cv2.imwrite(str(target), out, [cv2.IMWRITE_JPEG_QUALITY, 85])
    print("erstellt:", target)


def main() -> None:
    OUT.mkdir(exist_ok=True)
    browser = find_browser()
    html_to_pdf(browser, ANTRAG_REISEKOSTEN, OUT / "antrag_reisekosten.pdf")
    html_to_pdf(browser, ANTRAG_MITGLIED, OUT / "beitrittserklaerung.pdf")
    make_scan(OUT / "beitrittserklaerung.pdf", OUT / "scan_beitrittserklaerung.pdf")
    make_photo(OUT / "antrag_reisekosten.pdf", OUT / "foto_antrag_reisekosten.jpg")


if __name__ == "__main__":
    main()
