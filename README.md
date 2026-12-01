# Nuirex PDF Studio (Prototyp)

<img src="frontend/brand/nuirex-mark-128.png" alt="Nuirex" width="64">

Teil der NUIREX-Produktfamilie. Logo und Farben stammen aus dem NUIREX-Designsystem
(`Nuirex - AI Career Intelligence Platform`: `frontend/public/brand/nuirex-mark.png`, `frontend/src/app/globals.css`).

Weboberfläche zum Bearbeiten von PDF-Anträgen: PDF hochladen, Text anklicken, ändern, herunterladen.
Geänderter Text erscheint **in der Originalschrift, -größe und -farbe**, alles Unveränderte bleibt
unangetastet (Bilder, Logos, Unterschriften, Linien, übriger Text).

## Lizenz

**AGPL-3.0** (siehe `LICENSE`). Wer diesen Dienst über ein Netzwerk anbietet, muss den Nutzerinnen und
Nutzern den Quellcode – einschließlich eigener Änderungen – zugänglich machen. Grund ist die Abhängigkeit von
PyMuPDF/MuPDF (AGPL). Name und Logo „NUIREX“ sind Marke und nicht Teil der Lizenz (siehe `NOTICE.md`).

## Starten

**Allein (Entwicklung, ohne Anmeldung):**

```powershell
python -m venv .venv
.venvScriptspython -m pip install -r requirements.txt
.venvScriptspython -m uvicorn backend.app:app --port 8010
```

Danach http://localhost:8010 öffnen. Test-PDFs erzeugen (fiktive Anträge in `samples/`):

```powershell
.venvScriptspython toolsmake_samples.py
```

**Als Dienst (Docker):** `docker build -t nuirex-pdf-studio .` – im Container werden freie, metrisch gleiche
Schriften genutzt (Liberation statt Arial/Times/Courier, Carlito statt Calibri, Caladea statt Cambria);
die OCR-Modelle werden beim Bauen geladen.

### Einstellungen (Umgebungsvariablen)

| Variable | Standard | Bedeutung |
|---|---|---|
| `PDF_STUDIO_TOKEN` | leer | Gemeinsamer Schlüssel mit der vorgeschalteten Plattform. Gesetzt: Zugriff nur mit `X-NUIREX-Token` und `X-NUIREX-User`, Dateien je Person getrennt. Leer: Einzelbetrieb. |
| `PDF_STUDIO_STORAGE` | `./storage` | Ablage der Arbeitsdateien |
| `PDF_STUDIO_TTL_HOURS` | 24 | Dokumente werden danach automatisch gelöscht |
| `PDF_STUDIO_MAX_MB` / `PDF_STUDIO_MAX_PAGES` / `PDF_STUDIO_MAX_DOCS` | 25 / 30 / 20 | Grenzen je Upload bzw. Person |

Die Oberfläche versteht `?theme=dark` und `?embedded=1` (ohne eigenes Logo) sowie die Nachricht
`{type: "nuirex-theme", theme}` der umgebenden Seite (gleiche Herkunft).

## Bedienung

- Text anklicken und tippen. **Enter** übernimmt, **Esc** setzt die Stelle zurück.
- **Felder zeigen** umrandet alle bearbeitbaren Textstellen.
- **Nebeneinander** (Standard): links das unveränderte Original, rechts die Bearbeitung. Geänderte
  Stellen sind links orange markiert. Fährt man rechts über einen Text, leuchtet links die passende Stelle auf.
  Ein Klick auf eine Markierung links springt zum Feld rechts.
- **Nur Bearbeitung**: eine Seite in voller Breite. **Original vergleichen** (gedrückt halten) blendet dort das Original ein.
- Die rechte Leiste zeigt Schrift, Größe, Farbe und ob exakt die Originalschrift verwendet wird.
- Orange Umrandung: fehlende Zeichen in der Schrift oder Text passt nicht in den verfügbaren Platz.
- **Textfluss:** Beim Tippen sieht man die Stelle einzeilig; nach dem Verlassen des Feldes (Enter/Klick daneben)
  erscheint der Absatz neu umbrochen. Links sind verschobene Zeilen hell-orange markiert.

## Wie es funktioniert

| Teil | Datei | Aufgabe |
|---|---|---|
| Analyse | `backend/pdf_engine.py` → `analyze` | Liest jede Textstelle mit Schrift, Größe, Farbe und Grundlinie (PyMuPDF). |
| Schriften | `backend/fonts.py` | Extrahiert eingebettete Teilschriften, repariert ihre Unicode-Tabelle (fontTools) und sucht die vollständige installierte Schrift. |
| Editor | `frontend/app.js` | Legt unsichtbare editierbare Felder exakt über das Seitenbild. Geänderte Stellen bekommen den „sauberen“ Hintergrund (Seite ohne Text). |
| Textfluss | `backend/reflow.py` | Berechnet für geänderte Absätze Umbruch, Ausrichtung und Einpassung (siehe unten). Dieselbe Berechnung liefert Vorschau und Export. |
| Export | `backend/pdf_engine.py` → `export` | Entfernt nur den alten Text der betroffenen Zeilen und setzt sie in derselben Schrift neu. |

### Textfluss (`backend/reflow.py`)

- Absätze, Zeilen, Spalten und Tabellenränder werden aus dem PDF erkannt; von der PDF-Bibliothek
  zerteilte Absätze werden wieder zusammengeführt.
- **Absätze:** Ab der ersten geänderten Zeile wird neu umbrochen. Wörter rutschen in die nächste Zeile
  oder (bei kürzerem Text) nach oben. Getrennte Wörter („Mitglied-“ / „schaft“) werden dabei zusammengefügt.
  Gewollte Zeilenenden (z. B. Adresszeilen) bleiben erhalten. Zeilen davor und unveränderte Zeilen danach
  werden nicht angefasst.
- **Ausrichtung** wird erkannt und beibehalten: linksbündig, Blocksatz, zentriert, rechtsbündig.
- **Zusätzliche Zeilen** werden nur angelegt, wenn darunter Platz ist (kein Text, keine Linie).
  Sonst gibt es eine Warnung.
- **Felder** (Tabellenzellen, Formularwerte, Überschriften) brechen nicht um. Längerer Text wird bis
  zur nächsten Linie/zum nächsten Text eingepasst und notfalls auf bis zu 80 % verkleinert (Hinweis);
  passt er dann immer noch nicht, gibt es eine Warnung.
- Bei Scans im Modus „Original bewahren“ wird unter neu gesetzten Zeilen der bereinigte Hintergrund eingesetzt.

### Gescannte PDFs und Handyfotos (`backend/scan.py`, komplett lokal)

Wird ein Bild-PDF oder ein Foto (JPG/PNG) hochgeladen, fragt der Editor nach dem Modus:

- **Original bewahren:** Die Seite bleibt das (entzerrte) Scanbild mit unsichtbarem, durchsuchbarem Text.
  Nur geänderte Stellen werden auf bereinigtem Hintergrund in der erkannten Schrift neu gesetzt.
- **Komplett neu aufbauen:** Aller Text wird sichtbar neu gesetzt. Hintergrund, Linien, Logos,
  Ankreuzfelder und Unterschriften bleiben als Bild erhalten.

Ablauf pro Seite:
1. Blattkanten finden, Perspektive entzerren (Fotos), Licht und Schatten ausgleichen (OpenCV)
2. OCR mit RapidOCR (PaddleOCR-Modelle, Deutsch, CPU), Schräglage messen, begradigen, erneut erkennen
3. Schrift bestimmen: Kandidatenschriften rendern und mit dem Bild vergleichen. Dokumentweit werden
   höchstens 3 Familien gewählt, Kursiv aus der Form, Fett aus der Strichbreite (relativ zum Dokument).
   Unterschriften/Handschrift passen zu keiner Druckschrift und bleiben Bild.
4. Größen vereinheitlichen, Farbe messen, Text aus dem Bild entfernen (Inpainting)
5. Unsichere Wörter (< 90 %) werden markiert und in der Liste **Zu prüfen** gesammelt.

Erkannte Schriftfamilien (müssen installiert sein): Arial, Times New Roman, Courier New, Verdana,
Georgia, Calibri, Tahoma, Trebuchet MS, Segoe UI (`FAMILIES` in `scan.py`).
Dauer: ca. 7–12 Sekunden pro Seite auf der CPU.

Schriftwahl (identisch in Editor und Export):
1. eingebettete Originalschrift, wenn sie alle Zeichen enthält
2. sonst dieselbe Schrift vollständig installiert (Windows-Fonts, Benutzer-Fonts oder `PDF_EDITOR_FONT_DIR`)
3. sonst Ersatzschrift mit Warnung

Kundenspezifische Schriften: Ordner mit TTF/OTF-Dateien per Umgebungsvariable `PDF_EDITOR_FONT_DIR` angeben.

## Stand und nächste Schritte

Fertig:
- Upload, Analyse, Editor im Browser, Export
- Originalschrift inkl. Subset-Reparatur und Systemschrift-Abgleich
- Mehrseitige Dokumente, Zoom, Vergleichsansicht, Änderungsliste
- Gescannte PDFs und Fotos: Entzerrung, lokale OCR, Schrifterkennung, beide Modi, Prüfliste

Getestet nur mit selbst erzeugten Testdokumenten (`tools/make_samples.py`); echte Kundendokumente stehen aus.

Offen:
- **Textfluss:** Passt ein längerer Absatz nicht mehr, wird nachfolgender Inhalt nicht nach unten
  geschoben (Formulare haben feste Positionen) – es gibt eine Warnung. Silbentrennung beim Neuumbruch fehlt.
  Absätze mit nur zwei Zeilen werden nicht als Blocksatz erkannt (werden linksbündig gesetzt).
- **Scans:** Ankreuzfelder mit Text in derselben Zeile werden teils nicht erkannt (bleiben Bild);
  einzelne Wörter können fälschlich kursiv werden; Handschrift wird nicht erkannt; gedrehte Seiten (90°) fehlen.
- **Tempo:** OCR läuft pro Seite nacheinander; für große Mengen Warteschlange/Fortschrittsanzeige nötig.
- Schriften im CFF/Type1-Format (z. B. aus LaTeX/InDesign) als Webfont; aktuell Fallback auf installierte Schrift
- Neue Textfelder hinzufügen, Bilder/Unterschriften verschieben, AcroForm-Formularfelder
- Mehrbenutzerbetrieb: Login, automatisches Löschen von `storage/`, Hosting (DSGVO)
