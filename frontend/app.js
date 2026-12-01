// Darstellung in NUIREX (D-066): Hell/Dunkel und eingebettete Ansicht über die Adresse,
// spätere Wechsel des Modus kommen als Nachricht der umgebenden NUIREX-Seite (gleiche Herkunft).
(() => {
  const params = new URLSearchParams(location.search);
  const root = document.documentElement;
  if (params.get("theme") === "dark") root.dataset.theme = "dark";
  if (params.get("embedded") === "1") root.dataset.embedded = "1";
  window.addEventListener("message", (event) => {
    if (event.origin !== location.origin || event.data?.type !== "nuirex-theme") return;
    if (event.data.theme === "dark") root.dataset.theme = "dark";
    else delete root.dataset.theme;
  });
})();

"use strict";

/* Nuirex PDF Studio – Oberfläche
 *
 * Prinzip: Jede Seite wird als Originalbild angezeigt. Darüber liegen unsichtbare, editierbare
 * Textfelder exakt an den Positionen der PDF-Texte – in der aus dem PDF extrahierten Schrift.
 * Sobald ein Feld geändert wird, wird darunter ein Stück "sauberer Hintergrund" (Seite ohne Text)
 * eingeblendet und der neue Text sichtbar. Unveränderte Stellen bleiben pixelgenau das Original.
 */

const WHITESPACE = new Set([0x20, 0xa0, 0x09, 0x2009, 0x202f]);
const ZOOMS = [0.5, 0.67, 0.75, 0.9, 1, 1.1, 1.25, 1.5, 1.75, 2, 2.5, 3];

const $ = (id) => document.getElementById(id);
const state = {
  doc: null,          // Layout vom Server
  zoom: 1,
  edits: new Map(),   // span-id -> neuer Text
  spans: new Map(),   // span-id -> {span, page, el, patch, scaleX}
  loadedFonts: new Set(),
  coverage: new Map(),
  selected: null,
  flow: {},            // Textfluss-Ergebnis je Seite
  flowCover: new Set(),
  flowWarnings: {},
  forced: new Set(),  // D-067: einheitlich ersetzte Schriften (xref)
  undo: [],           // D-068: Verlauf – jeder Schritt = Liste {id, before, after}
  redo: [],
  editStart: null,    // Text einer Stelle beim Betreten des Feldes
  unify: false,       // D-067: „Schrift vereinheitlichen“
};

/* ------------------------------------------------------------------ Hilfen */

function toast(msg, kind = "", ms = 4200) {
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = msg;
  $("toasts").appendChild(el);
  setTimeout(() => el.remove(), ms);
}

function busy(text) {
  $("busy").hidden = !text;
  if (text) $("busyText").textContent = text;
}

// API-Basis relativ zur Seite: allein "/api", in NUIREX "/api/pdf-studio/api" (D-066)
const API_BASE = new URL("../api", new URL(".", location.href)).pathname.replace(/\/$/, "");
// NUIREX verlangt bei schreibenden Anfragen den CSRF-Kopf; allein ist er wirkungslos
const call = (url, opts = {}) =>
  fetch(url, { ...opts, credentials: "same-origin", headers: { ...(opts.headers || {}), "X-NUIREX-CSRF": "1" } });
const api = (path) => `${API_BASE}/documents/${state.doc.id}${path}`;
// Seitenbild-URL; "v" verhindert, dass nach der Texterkennung alte Bilder aus dem Cache kommen
const pageUrl = (index, variant = "original") => api(`/pages/${index}.png?variant=${variant}&v=${state.version}`);
// Schriftnamen pro geöffnetem Dokument eindeutig, damit keine Schrift eines anderen Dokuments greift
const fontFamily = (file) => `pf${state.version}_${file.replace(".ttf", "")}`;
const UNCERTAIN = 0.9;
const isUncertain = (span) => span.conf != null && span.conf < UNCERTAIN;

/* ------------------------------------------------------------------ Upload */

async function upload(file) {
  if (!file) return;
  if (state.edits.size && !confirm("Ungespeicherte Änderungen verwerfen und neue Datei öffnen?")) return;
  if (!/\.(pdf|jpe?g|png)$/i.test(file.name) && !/^(application\/pdf|image\/(jpeg|png))$/.test(file.type)) {
    toast("Bitte eine PDF-Datei oder ein Foto (JPG/PNG) wählen.", "error");
    return;
  }
  busy("Dokument wird analysiert …");
  try {
    const body = new FormData();
    body.append("file", file);
    const res = await call(`${API_BASE}/documents`, { method: "POST", body });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Upload fehlgeschlagen");
    busy(null);
    if (data.needsOcr) {
      const mode = await askOcrMode(data);
      if (mode) {
        const done = await runOcr(data, mode);
        if (done) return;
      }
    }
    await openDocument(data);
  } catch (err) {
    toast(err.message, "error", 6000);
  } finally {
    busy(null);
  }
}

/** Zeigt die Auswahl "Original bewahren" / "Komplett neu aufbauen". -> Modus oder null */
function askOcrMode(doc) {
  const scanned = doc.pages.filter((p) => p.scanned).length;
  $("ocrIntro").textContent = `${scanned === doc.pageCount ? "Das Dokument besteht" : `${scanned} von ${doc.pageCount} Seiten bestehen`} ` +
    "nur aus einem Bild. Der Text wird jetzt lokal auf diesem Server erkannt, die Seite entzerrt und die Schrift bestimmt. Wie soll das Ergebnis aussehen?";
  $("ocrDialog").hidden = false;
  return new Promise((resolve) => {
    const close = (mode) => {
      $("ocrDialog").hidden = true;
      document.querySelectorAll("#ocrDialog .choice").forEach((b) => (b.onclick = null));
      $("ocrCancel").onclick = null;
      resolve(mode);
    };
    document.querySelectorAll("#ocrDialog .choice").forEach((b) => (b.onclick = () => close(b.dataset.mode)));
    $("ocrCancel").onclick = () => close(null);
  });
}

async function runOcr(doc, mode) {
  const pages = doc.pages.filter((p) => p.scanned || p.ocr).length || 1;
  busy(`Texterkennung läuft … (${pages} Seite${pages > 1 ? "n" : ""}, ca. ${pages * 10} Sekunden)`);
  try {
    const res = await call(`${API_BASE}/documents/${doc.id}/ocr`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ mode }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Texterkennung fehlgeschlagen");
    await openDocument({ ...data, name: doc.name });
    const unsure = data.pages.flatMap((p) => p.spans).filter(isUncertain).length;
    toast(unsure ? `Texterkennung fertig. ${unsure} Stelle(n) bitte prüfen (rechts unter „Zu prüfen“).`
                 : "Texterkennung fertig. Alle Stellen sicher erkannt.", unsure ? "warn" : "", 7000);
    return true;
  } catch (err) {
    toast(err.message, "error", 7000);
    return false;
  } finally {
    busy(null);
  }
}

async function openDocument(doc) {
  state.doc = doc;
  state.version = Date.now().toString(36);
  state.edits.clear();
  state.spans.clear();
  state.reviewed = new Set();
  state.flow = {};
  state.flowCover = new Set();
  state.flowWarnings = {};
  state.forced = new Set();
  state.undo = [];
  state.redo = [];
  state.editStart = null;
  state.selected = null;
  busy("Schriften werden geladen …");
  await loadFonts();
  busy(null);
  $("dropzone").hidden = true;
  $("workspace").hidden = false;
  $("tools").hidden = false;
  $("docName").textContent = doc.name || "";
  const modeBtn = $("ocrModeBtn");
  modeBtn.hidden = !doc.ocrMode;
  modeBtn.textContent = doc.ocrMode === "keep" ? "Scan: Original bewahren ⇄" : "Scan: Neu aufgebaut ⇄";
  fitWidth();
  renderPages();
  refreshSidebar();
  renderFontSummary([]);
  updateHistoryButtons();
  if (state.unify) scheduleReflow(0); // gewählte Vereinheitlichung gleich zeigen
}

async function switchOcrMode() {
  const next = state.doc.ocrMode === "keep" ? "rebuild" : "keep";
  const label = next === "keep" ? "„Original bewahren“" : "„Komplett neu aufbauen“";
  if (!confirm(`Zu ${label} wechseln?${state.edits.size ? " Ihre Änderungen gehen dabei verloren." : ""}`)) return;
  state.edits.clear();
  await runOcr(state.doc, next);
}

/* ------------------------------------------------------------------ Schriften */

async function loadFonts() {
  const files = new Set();
  for (const f of Object.values(state.doc.fonts)) {
    if (f.embedded) files.add(f.embedded);
    if (f.system) files.add(f.system);
  }
  await Promise.allSettled([...files].map(async (file) => {
    const face = new FontFace(fontFamily(file), `url(${api(`/fonts/${file}?v=${state.version}`)})`);
    await face.load();
    document.fonts.add(face);
    state.loadedFonts.add(file);
  }));
  for (const [xref, f] of Object.entries(state.doc.fonts)) state.coverage.set(xref, new Set(f.coverage));
}

/** Gleiche Auswahl-Logik wie beim Export im Backend (pdf_engine._FontPicker). */
function chooseFont(span, text) {
  const f = span.font != null ? state.doc.fonts[span.font] : null;
  const needed = [...text].map((c) => c.codePointAt(0)).filter((c) => !WHITESPACE.has(c));
  const serif = /times|georgia|garamond|cambria|serif|book|antiqua|palatino|caladea/i.test(f?.basefont || span.fontname || "");
  const fallback = serif ? `"Times New Roman", Times, serif` : `Arial, Helvetica, sans-serif`;
  // D-067: einheitlich ersetzte Schrift -> überall die Ersatzschrift (wie beim Export)
  if (f && state.forced.has(String(span.font))) {
    if (f.system && state.loadedFonts.has(f.system))
      return { css: `"${fontFamily(f.system)}"`, synth: false, source: "unified", f };
    return { css: fallback, synth: true, source: "unified", f };
  }
  if (f) {
    const cov = state.coverage.get(String(span.font));
    const missing = needed.filter((c) => !cov.has(c));
    if (f.embedded && state.loadedFonts.has(f.embedded) && missing.length === 0)
      return { css: `"${fontFamily(f.embedded)}"`, synth: false, source: "embedded", f };
    if (f.system && state.loadedFonts.has(f.system))
      return { css: `"${fontFamily(f.system)}"`, synth: false, source: "system", f };
    if (f.embedded && state.loadedFonts.has(f.embedded))
      return { css: `"${fontFamily(f.embedded)}", ${fallback}`, synth: false, source: "partial", f,
               missing: [...new Set(missing)].map((c) => String.fromCodePoint(c)).join("") };
  }
  return { css: fallback, synth: true, source: "fallback", f };
}

const canvas = document.createElement("canvas").getContext("2d");
function measure(text, fontCss) {
  canvas.font = fontCss;
  const m = canvas.measureText(text || " ");
  return { width: m.width, ascent: m.fontBoundingBoxAscent, descent: m.fontBoundingBoxDescent };
}

/* ------------------------------------------------------------------ Seiten */

function fitWidth() {
  const split = !document.body.classList.contains("single");
  const avail = ($("viewer").clientWidth - 48 - (split ? 28 : 0)) / (split ? 2 : 1);
  const w = Math.max(...state.doc.pages.map((p) => p.width));
  const fit = Math.min(1.5, Math.max(0.5, avail / w));
  state.zoom = ZOOMS.reduce((a, b) => (Math.abs(b - fit) < Math.abs(a - fit) && b <= fit ? b : a), ZOOMS[0]);
}

function pageElement(page, kind) {
  const el = document.createElement("div");
  el.className = `page ${kind}`;
  el.dataset.index = page.index;
  const img = document.createElement("img");
  // links die Vorlage (bei Scans: entzerrter Scan), rechts das bearbeitbare Dokument
  img.src = pageUrl(page.index, kind === "orig" ? "source" : "original");
  img.alt = `Seite ${page.index + 1}`;
  img.loading = page.index < 2 ? "eager" : "lazy";
  el.append(img);
  const label = document.createElement("div");
  label.className = "label";
  const what = kind === "orig"
    ? (page.ocr ? (page.photo ? "Foto (entzerrt)" : "Scan (begradigt)") : "Original")
    : (page.ocr === "rebuild" ? "Neu aufgebaut" : "Bearbeitet");
  label.innerHTML = `<b>${what}</b> · Seite ${page.index + 1} von ${state.doc.pageCount}`;
  el.append(label);
  return el;
}

function renderPages() {
  const viewer = $("viewer");
  viewer.innerHTML = "";
  state.spans.clear();
  for (const page of state.doc.pages) {
    // Links: unverändertes Original mit Markierungen, rechts: bearbeitbare Seite
    const row = document.createElement("div");
    row.className = "row";
    const orig = pageElement(page, "orig");
    const el = pageElement(page, "edit");
    row.append(orig, el);
    if (page.scanned) {
      const n = document.createElement("div");
      n.className = "notice";
      n.innerHTML = "Gescannte Seite: Der Text ist nur ein Bild. ";
      const b = document.createElement("button");
      b.className = "ghost small";
      b.textContent = "Texterkennung starten";
      b.onclick = async () => { const m = await askOcrMode(state.doc); if (m) runOcr(state.doc, m); };
      n.append(b);
      el.append(n);
    }
    for (const span of page.spans) {
      const [patch, tx, mark] = createSpan(span, page);
      el.append(patch, tx);
      orig.append(mark);
    }
    viewer.append(row);
    // Hintergrund ohne Text vorab laden, damit geänderte Stellen sofort sauber erscheinen
    if (page.spans.length) setTimeout(() => { new Image().src = pageUrl(page.index, "clean"); }, 400);
  }
  layoutAll();
}

function createSpan(span, page) {
  const patch = document.createElement("div");
  patch.className = "patch";

  const el = document.createElement("div");
  el.className = "tx";
  el.textContent = span.text;
  el.spellcheck = false;
  el.dataset.id = span.id;
  el.style.setProperty("--tx-color", span.color);
  if (span.editable) {
    el.contentEditable = "plaintext-only";
    if (el.contentEditable !== "plaintext-only") el.contentEditable = "true";
  } else {
    el.classList.add("locked");
    el.title = "Gedrehter Text – in diesem Prototyp nicht bearbeitbar";
  }
  // Gegenstück auf der Original-Seite: zeigt, wo geändert wurde bzw. was gerade bearbeitet wird
  const mark = document.createElement("div");
  mark.className = "mark";
  mark.title = `Original: ${span.text}`;
  if (isUncertain(span)) {
    el.classList.add("uncertain");
    mark.classList.add("uncertain");
    mark.title += ` – unsicher erkannt (${Math.round(span.conf * 100)} %)`;
  }
  mark.addEventListener("click", () => el.focus());

  el.addEventListener("focus", () => {
    state.editStart = { id: span.id, text: currentText(span.id) };
    select(span.id);
    mark.classList.add("active");
    // beim Tippen die Stelle einzeilig zeigen; der umbrochene Absatz erscheint nach dem Verlassen
    document.querySelectorAll(`.fr[data-span="${span.id}"]`).forEach((r) => r.classList.add("hidden"));
  });
  el.addEventListener("blur", () => {
    // D-068: was beim Verlassen des Feldes anders ist als beim Betreten, wird ein Schritt im Verlauf
    const start = state.editStart;
    if (start && start.id === span.id && start.text !== currentText(span.id))
      pushStep([{ id: span.id, before: start.text, after: currentText(span.id) }]);
    state.editStart = null;
    mark.classList.remove("active");
    if (state.edits.size || state.flowCover.size) scheduleReflow(0);
  });
  el.addEventListener("mouseenter", () => mark.classList.add("hover"));
  el.addEventListener("mouseleave", () => mark.classList.remove("hover"));
  mark.addEventListener("mouseenter", () => el.classList.add("hover"));
  mark.addEventListener("mouseleave", () => el.classList.remove("hover"));
  el.addEventListener("keydown", onKey);
  el.addEventListener("input", () => onInput(span.id));
  el.addEventListener("paste", onPaste);
  state.spans.set(span.id, { span, page, el, patch, mark, scaleX: null });
  return [patch, el, mark];
}

function layoutAll() {
  const z = state.zoom;
  $("zoomLabel").textContent = `${Math.round(z * 100)} %`;
  for (const pageEl of document.querySelectorAll(".page")) {
    const p = state.doc.pages[pageEl.dataset.index];
    pageEl.style.width = `${p.width * z}px`;
    pageEl.style.height = `${p.height * z}px`;
  }
  for (const entry of state.spans.values()) entry.scaleX = null, layoutSpan(entry);
  renderFlow();
}

function layoutSpan(entry) {
  const { span, page, el, patch } = entry;
  const z = state.zoom;
  const text = state.edits.has(span.id) ? state.edits.get(span.id) : span.text;
  const font = chooseFont(span, text);
  const size = span.size * z;
  const weight = font.synth && span.bold ? "bold" : "normal";
  const style = font.synth && span.italic ? "italic" : "normal";
  const css = `${style} ${weight} ${size}px ${font.css}`;
  el.style.font = css;
  el.style.lineHeight = "1";

  // Grundlinie exakt auf die PDF-Grundlinie setzen
  const m = measure(text, css);
  const baseline = (size - (m.ascent + m.descent)) / 2 + m.ascent;
  el.style.left = `${span.origin[0] * z}px`;
  el.style.top = `${span.origin[1] * z - baseline}px`;

  // Horizontale Feinanpassung, damit der Originaltext deckungsgleich liegt
  if (entry.scaleX == null) {
    const orig = measure(span.text, css).width;
    const target = (span.bbox[2] - span.bbox[0]) * z;
    const k = orig > 0 ? target / orig : 1;
    entry.scaleX = k > 0.85 && k < 1.15 ? k : 1;
  }
  el.style.transform = entry.scaleX !== 1 ? `scaleX(${entry.scaleX})` : "";

  // sauberer Hintergrund unter geänderten Stellen
  const [x0, y0, x1, y1] = span.bbox;
  const pad = 0.6;
  Object.assign(patch.style, {
    left: `${(x0 - pad) * z}px`, top: `${(y0 - pad) * z}px`,
    width: `${(x1 - x0 + 2 * pad) * z}px`, height: `${(y1 - y0 + 2 * pad) * z}px`,
    backgroundSize: `${page.width * z}px ${page.height * z}px`,
    backgroundPosition: `${-(x0 - pad) * z}px ${-(y0 - pad) * z}px`,
  });
  const edited = state.edits.has(span.id);
  // "flowed": Stelle wird vom Textfluss neu gesetzt (geändert oder durch Umbruch verschoben)
  const flowed = state.flowCover.has(span.id);
  if ((edited || flowed) && !patch.style.backgroundImage)
    patch.style.backgroundImage = `url(${pageUrl(page.index, "clean")})`;
  patch.classList.toggle("on", edited || flowed);
  el.classList.toggle("edited", edited);
  el.classList.toggle("flowed", flowed);
  Object.assign(entry.mark.style, {
    left: `${(x0 - 1) * z}px`, top: `${(y0 - 1) * z}px`,
    width: `${(x1 - x0 + 2) * z}px`, height: `${(y1 - y0 + 2) * z}px`,
  });
  entry.mark.classList.toggle("changed", edited);
  entry.mark.classList.toggle("moved", flowed && !edited);
  entry.overflow = state.flowWarnings[span.id] || null;
  el.classList.toggle("missing", !!entry.overflow || font.source === "partial" || (edited && font.source === "fallback"));
  entry.font = font;
}

/* ------------------------------------------------------------------ Textfluss */

/* Der Server berechnet (mit denselben Schriftmetriken wie beim Export), wie geänderte Absätze neu
 * umbrechen. Das Ergebnis wird als eigene Ebene über der Seite gezeigt. Beim Bearbeiten einer Stelle
 * sieht man sie einzeilig; nach dem Verlassen des Feldes erscheint der neu umbrochene Absatz. */

let reflowTimer = null;
let reflowSeq = 0;

function scheduleReflow(delay = 350) {
  clearTimeout(reflowTimer);
  reflowTimer = setTimeout(requestReflow, delay);
}

async function requestReflow() {
  const seq = ++reflowSeq;
  const edits = [...state.edits].map(([id, text]) => ({ id, text }));
  let data = { pages: {}, fontSummary: [] };
  if (edits.length || state.unify) {
    try {
      const res = await call(api("/reflow"), {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ edits, unify: state.unify }),
      });
      if (!res.ok) return;
      data = await res.json();
    } catch { return; }
  }
  if (seq !== reflowSeq) return; // inzwischen weitergetippt -> veraltetes Ergebnis verwerfen
  state.flow = data.pages;
  state.forced = new Set((data.fontSummary || []).map((x) => x.font));
  renderFontSummary(data.fontSummary || []);
  state.flowCover = new Set(Object.values(data.pages).flatMap((p) => p.cover));
  state.flowWarnings = Object.assign({}, ...Object.values(data.pages).map((p) => p.warnings));
  state.flowNotes = Object.assign({}, ...Object.values(data.pages).map((p) => p.notes || {}));
  renderFlow();
  for (const entry of state.spans.values()) layoutSpan(entry);
  refreshSidebar();
}

/** D-067: welche Originalschrift wird im ganzen Dokument durch welche Ersatzschrift ersetzt */
function renderFontSummary(summary) {
  const list = $("fontList");
  list.innerHTML = "";
  for (const x of summary) {
    const li = document.createElement("li");
    li.innerHTML = `${esc(x.original || "?")}<span class="arrow">→</span><strong>${esc(x.substitute)}</strong>
      <div class="n">${x.count} Textstelle${x.count === 1 ? "" : "n"}</div>`;
    list.append(li);
  }
  $("fontPanel").hidden = summary.length === 0;
}

function renderFlow() {
  const z = state.zoom;
  document.querySelectorAll(".flow").forEach((el) => el.remove());
  for (const [pno, plan] of Object.entries(state.flow || {})) {
    const pageEl = document.querySelector(`.page.edit[data-index="${pno}"]`);
    const page = state.doc.pages[pno];
    if (!pageEl) continue;
    const layer = document.createElement("div");
    layer.className = "flow";
    // zusätzliche Zeilen: sauberen Hintergrund darunterlegen (wichtig bei Scans)
    for (const [x0, y0, x1, y1] of plan.newLines) {
      const p = document.createElement("div");
      p.className = "patch on";
      Object.assign(p.style, {
        left: `${x0 * z}px`, top: `${y0 * z}px`, width: `${(x1 - x0) * z}px`, height: `${(y1 - y0) * z}px`,
        backgroundImage: `url(${pageUrl(page.index, "clean")})`,
        backgroundSize: `${page.width * z}px ${page.height * z}px`,
        backgroundPosition: `${-x0 * z}px ${-y0 * z}px`,
      });
      layer.append(p);
    }
    for (const run of plan.runs) {
      const entry = state.spans.get(run.span);
      const r = document.createElement("div");
      r.className = "fr";
      if (state.edits.has(run.span)) r.classList.add("edited");
      if (plan.warnings[run.span]) r.classList.add("warn");
      r.dataset.span = run.span;
      r.textContent = run.text;
      const loaded = run.font && state.loadedFonts.has(run.font);
      const family = loaded ? `"${fontFamily(run.font)}"` : "Arial, Helvetica, sans-serif";
      const css = `${!loaded && run.italic ? "italic" : "normal"} ${!loaded && run.bold ? "bold" : "normal"} ${run.size * z}px ${family}`;
      r.style.font = css;
      r.style.color = run.color;
      const m = measure(run.text, css);
      const size = run.size * z;
      r.style.left = `${run.x * z}px`;
      // D-067: an Ort und Stelle gesetzte Ersatzschrift ggf. waagerecht gestaucht (wie im Export)
      if (run.scaleX && run.scaleX < 0.999) {
        r.style.transform = `scaleX(${run.scaleX})`;
        r.style.transformOrigin = "0 0";
      }
      r.style.top = `${run.baseline * z - ((size - (m.ascent + m.descent)) / 2 + m.ascent)}px`;
      r.title = "Klicken zum Bearbeiten";
      r.addEventListener("mousedown", (ev) => { ev.preventDefault(); entry && entry.el.focus(); });
      layer.append(r);
    }
    pageEl.append(layer);
  }
}

/* ------------------------------------------------------------------ Bearbeiten */

function onKey(e) {
  const id = e.currentTarget.dataset.id;
  if (e.key === "Enter") {
    e.preventDefault();
    e.currentTarget.blur();
  } else if (e.key === "Escape") {
    e.preventDefault();
    revert(id);
    e.currentTarget.blur();
  }
}

function onPaste(e) {
  e.preventDefault();
  const text = (e.clipboardData.getData("text/plain") || "").replace(/\s*[\r\n]+\s*/g, " ");
  document.execCommand("insertText", false, text);
}

function onInput(id) {
  const entry = state.spans.get(id);
  const text = entry.el.textContent.replace(/[\r\n]+/g, " ");
  if (text === entry.span.text) state.edits.delete(id);
  else state.edits.set(id, text);
  layoutSpan(entry);
  refreshSidebar();
  scheduleReflow();
}

function revert(id) {
  const entry = state.spans.get(id);
  entry.el.textContent = entry.span.text;
  state.edits.delete(id);
  layoutSpan(entry);
  refreshSidebar();
  scheduleReflow(0);
}

/* ------------------------------------------------------------------ Verlauf (D-068) */

function currentText(id) {
  return state.edits.has(id) ? state.edits.get(id) : state.spans.get(id).span.text;
}

/** Text einer Stelle setzen (ohne Verlauf) – gleiche Wirkung wie Tippen. */
function applyText(id, text) {
  const entry = state.spans.get(id);
  entry.el.textContent = text;
  if (text === entry.span.text) state.edits.delete(id);
  else state.edits.set(id, text);
  layoutSpan(entry);
}

function pushStep(changes) {
  if (!changes.length) return;
  state.undo.push(changes);
  if (state.undo.length > 200) state.undo.shift();
  state.redo = [];
  updateHistoryButtons();
}

function replay(changes, field) {
  for (const c of changes) applyText(c.id, c[field]);
  refreshSidebar();
  scheduleReflow(0);
}

function undo() {
  const step = state.undo.pop();
  if (!step) return;
  replay([...step].reverse(), "before");
  state.redo.push(step);
  updateHistoryButtons();
  toast(step.length > 1 ? `${step.length} Änderungen rückgängig gemacht.` : "Rückgängig gemacht.");
}

function redo() {
  const step = state.redo.pop();
  if (!step) return;
  replay(step, "after");
  state.undo.push(step);
  updateHistoryButtons();
}

/** Eine einzelne Änderung zurücknehmen (aus der Liste rechts) – als eigener Schritt. */
function undoOne(id) {
  const before = currentText(id);
  const original = state.spans.get(id).span.text;
  if (before === original) return;
  applyText(id, original);
  pushStep([{ id, before, after: original }]);
  refreshSidebar();
  scheduleReflow(0);
}

function updateHistoryButtons() {
  $("undoBtn").disabled = state.undo.length === 0;
  $("redoBtn").disabled = state.redo.length === 0;
}

function select(id) {
  state.selected = id;
  refreshSpanInfo();
}

/* ------------------------------------------------------------------ Seitenleiste */

function sourceBadge(font) {
  const name = font.f ? font.f.basefont : "unbekannt";
  switch (font.source) {
    case "embedded": return `<div class="badge ok">✓ Originalschrift aus dem PDF</div>`;
    case "system": return `<div class="badge ok">✓ Originalschrift (vollständig installiert: ${esc(font.f.systemName)})</div>`;
    case "partial": return `<div class="badge warn">⚠ Zeichen „${esc(font.missing)}“ fehlen in der eingebetteten Schrift ${esc(name)}. Schrift installieren oder hinterlegen für exakte Darstellung.</div>`;
    default: return `<div class="badge warn">⚠ Schrift ${esc(name)} nicht verfügbar – Ersatzschrift.</div>`;
  }
}

function esc(s) {
  return String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
}

function refreshSpanInfo() {
  const box = $("spanInfo");
  const entry = state.selected && state.spans.get(state.selected);
  if (!entry) {
    box.className = "muted";
    box.textContent = "Klicken Sie auf einen Text im Dokument.";
    return;
  }
  const { span, font } = entry;
  const f = span.font != null ? state.doc.fonts[span.font] : null;
  box.className = "";
  box.innerHTML = `
    <dl class="props">
      <dt>Schrift</dt><dd>${esc(f ? f.basefont : span.fontname)}</dd>
      <dt>Größe</dt><dd>${span.size.toLocaleString("de-DE", { maximumFractionDigits: 1 })} pt</dd>
      <dt>Farbe</dt><dd><span class="swatch" style="background:${span.color}"></span>${span.color}</dd>
      <dt>Seite</dt><dd>${entry.page.index + 1}</dd>
      ${span.conf != null ? `<dt>Erkennung</dt><dd>${Math.round(span.conf * 100)} % sicher</dd>` : ""}
    </dl>
    ${span.conf != null ? `<div class="badge ${isUncertain(span) && !state.reviewed.has(span.id) ? "warn" : "ok"}">${
      isUncertain(span) && !state.reviewed.has(span.id)
        ? "⚠ Unsicher erkannt: bitte links mit dem Scan vergleichen."
        : "✓ Per Texterkennung aus dem Scan; Schrift anhand der Buchstabenformen bestimmt."}</div>` : ""}
    ${sourceBadge(font)}
    ${entry.overflow ? `<div class="badge warn">⚠ ${esc(entry.overflow)}</div>` : ""}
    ${state.flowNotes && state.flowNotes[span.id] ? `<div class="badge ok">ⓘ ${esc(state.flowNotes[span.id])}</div>` : ""}
    ${state.flowCover.has(span.id) && !entry.overflow && state.edits.has(span.id)
      ? `<div class="badge ok">↵ Absatz wird automatisch neu umbrochen und ausgerichtet.</div>` : ""}`;
}

function refreshSidebar() {
  const list = $("editList");
  list.innerHTML = "";
  for (const [id, text] of state.edits) {
    const { span, page, el } = state.spans.get(id);
    const li = document.createElement("li");
    li.innerHTML = `<div class="pg">Seite ${page.index + 1}</div>
      <div class="old">${esc(span.text)}</div>
      <div class="new ${text.trim() ? "" : "empty"}">${text.trim() ? esc(text) : "(Text entfernt)"}</div>`;
    li.title = "Klicken zum Anzeigen";
    li.addEventListener("click", () => {
      el.scrollIntoView({ behavior: "smooth", block: "center" });
      el.focus();
    });
    const back = document.createElement("button");
    back.className = "undo-one";
    back.textContent = "↶";
    back.title = "Diese Änderung zurücknehmen";
    back.setAttribute("aria-label", `Änderung auf Seite ${page.index + 1} zurücknehmen`);
    back.addEventListener("click", (ev) => { ev.stopPropagation(); undoOne(id); });
    li.append(back);
    list.append(li);
  }
  const n = state.edits.size;
  $("editCount").textContent = n;
  $("noEdits").hidden = n > 0;
  $("resetAll").hidden = n === 0;
  // ein erkannter Scan ist auch ohne Änderungen ein Ergebnis (durchsuchbar bzw. neu aufgebaut)
  $("downloadBtn").disabled = n === 0 && !state.doc.ocrMode;
  refreshReview();
  refreshSpanInfo();
}

/** Liste der unsicher erkannten Stellen, die noch niemand geprüft hat. */
function refreshReview() {
  const open = [...state.spans.values()].filter((e) => isUncertain(e.span) && !state.reviewed.has(e.span.id));
  $("reviewPanel").hidden = !state.doc.ocrMode || open.length === 0;
  $("reviewCount").textContent = open.length;
  const list = $("reviewList");
  list.innerHTML = "";
  for (const entry of open) {
    const { span, page, el, mark } = entry;
    const text = state.edits.has(span.id) ? state.edits.get(span.id) : span.text;
    const li = document.createElement("li");
    li.innerHTML = `<div class="pg">Seite ${page.index + 1} · ${Math.round(span.conf * 100)} % sicher</div>
      <div class="new">${esc(text)}</div>`;
    const ok = document.createElement("button");
    ok.className = "check";
    ok.title = "Geprüft – stimmt";
    ok.textContent = "✓";
    ok.addEventListener("click", (ev) => {
      ev.stopPropagation();
      state.reviewed.add(span.id);
      el.classList.remove("uncertain");
      mark.classList.remove("uncertain");
      refreshSidebar();
    });
    li.append(ok);
    li.addEventListener("click", () => {
      el.scrollIntoView({ behavior: "smooth", block: "center" });
      el.focus();
    });
    list.append(li);
  }
}

/* ------------------------------------------------------------------ Export */

async function download() {
  busy("PDF wird erstellt …");
  try {
    const edits = [...state.edits].map(([id, text]) => ({ id, text }));
    const res = await call(api("/export"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ edits, unify: state.unify }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Export fehlgeschlagen");
    const replaced = (data.fontSummary || []).reduce((n, x) => n + x.count, 0);
    if (replaced) toast(`${replaced} Textstellen stehen einheitlich in Ersatzschrift (${data.fontSummary.map((x) => `${x.original} → ${x.substitute}`).join(", ")}).`, "info", 8000);
    const base = (state.doc.name || "dokument.pdf").replace(/\.pdf$/i, "");
    const a = document.createElement("a");
    a.href = `${API_BASE}/${data.download}?name=${encodeURIComponent(`${base}_bearbeitet.pdf`)}&t=${Date.now()}`;
    a.download = `${base}_bearbeitet.pdf`;
    document.body.append(a);
    a.click();
    a.remove();
    if (data.warnings.length) data.warnings.forEach((w) => toast(w, "warn", 8000));
    else toast(edits.length ? `PDF mit ${edits.length} Änderung(en) erstellt.` : "PDF erstellt.");
  } catch (err) {
    toast(err.message, "error", 6000);
  } finally {
    busy(null);
  }
}

/* ------------------------------------------------------------------ Verdrahtung */

function setZoom(dir) {
  const i = ZOOMS.findIndex((z) => z >= state.zoom - 1e-6);
  const next = ZOOMS[Math.min(ZOOMS.length - 1, Math.max(0, i + dir))];
  if (next !== state.zoom) {
    state.zoom = next;
    layoutAll();
  }
}

$("fileInput").addEventListener("change", (e) => { upload(e.target.files[0]); e.target.value = ""; });
$("openOther").addEventListener("click", () => $("fileInput").click());
$("zoomIn").addEventListener("click", () => setZoom(1));
$("zoomOut").addEventListener("click", () => setZoom(-1));
$("downloadBtn").addEventListener("click", download);
$("ocrModeBtn").addEventListener("click", switchOcrMode);
for (const btn of document.querySelectorAll("[data-view]")) {
  btn.addEventListener("click", () => {
    document.body.classList.toggle("single", btn.dataset.view === "single");
    document.querySelectorAll("[data-view]").forEach((b) => b.classList.toggle("on", b === btn));
    $("compareBtn").hidden = btn.dataset.view !== "single";
    if (state.doc) { fitWidth(); layoutAll(); }
  });
}
$("unifyFonts").addEventListener("change", (e) => { state.unify = e.target.checked; scheduleReflow(0); });
$("showFields").addEventListener("change", (e) => document.body.classList.toggle("show-fields", e.target.checked));
$("resetAll").addEventListener("click", () => {
  if (!confirm("Alle Änderungen verwerfen? (Lässt sich mit Rückgängig wiederherstellen.)")) return;
  const step = [...state.edits].map(([id, text]) => ({ id, before: text, after: state.spans.get(id).span.text }));
  replay(step, "after");
  pushStep(step); // als ein Schritt rückgängig zu machen
});
$("undoBtn").addEventListener("click", undo);
$("redoBtn").addEventListener("click", redo);
// Strg+Z / Strg+Y (bzw. ⌘) außerhalb eines Feldes; im Feld gilt das normale Rückgängig beim Tippen
document.addEventListener("keydown", (e) => {
  if (!state.doc || !(e.ctrlKey || e.metaKey) || e.target.isContentEditable) return;
  const key = e.key.toLowerCase();
  if (key === "z" && !e.shiftKey) { e.preventDefault(); undo(); }
  else if (key === "y" || (key === "z" && e.shiftKey)) { e.preventDefault(); redo(); }
});

const compare = $("compareBtn");
const setCompare = (on) => { document.body.classList.toggle("comparing", on); compare.classList.toggle("active", on); };
compare.addEventListener("pointerdown", () => setCompare(true));
["pointerup", "pointerleave"].forEach((ev) => compare.addEventListener(ev, () => setCompare(false)));

for (const target of [document.body]) {
  target.addEventListener("dragover", (e) => { e.preventDefault(); $("dropzone").classList.add("over"); });
  target.addEventListener("dragleave", (e) => { if (!e.relatedTarget) $("dropzone").classList.remove("over"); });
  target.addEventListener("drop", (e) => {
    e.preventDefault();
    $("dropzone").classList.remove("over");
    upload(e.dataTransfer.files[0]);
  });
}

window.addEventListener("beforeunload", (e) => { if (state.edits.size) e.preventDefault(); });
