"""Textfluss: geänderte Absätze neu umbrechen, ausrichten oder einpassen.

Grundsatz "so wenig wie möglich anfassen":
  * Zeilen VOR der ersten geänderten Zeile eines Absatzes bleiben unberührt.
  * Ab der geänderten Zeile wird neu umbrochen. Sobald eine Zeile wieder genau ihren
    ursprünglichen Inhalt bekommt (nichts mehr übrig), bleibt der Rest des Absatzes unberührt.
  * Wörter rutschen bei längerem Text in die nächste Zeile; braucht der Absatz eine zusätzliche
    Zeile, wird sie nur angelegt, wenn darunter Platz ist.
  * Einzelne Felder (Tabellenzellen, Formularwerte) brechen nicht um: passt der Text nicht,
    wird er bis auf 80 % verkleinert, sonst gibt es eine Warnung.
  * Ausrichtung (links, Blocksatz, zentriert, rechts) wird pro Absatz erkannt und beibehalten.

Dieselbe Berechnung liefert die Vorschau im Editor und den Export -> was man sieht, kommt heraus.
"""
from __future__ import annotations

import re
import statistics
from dataclasses import dataclass, field

MIN_SHRINK = 0.8


@dataclass
class Line:
    spans: list[dict]            # nach x sortiert
    baseline: float
    x0: float
    x1: float
    segments: list[list[dict]]   # durch große Lücken getrennte Teile (Tabulatoren/Spalten)


@dataclass
class Block:
    id: str
    lines: list[Line]
    align: str = "left"          # left | justify | center | right
    pitch: float = 12.0          # Zeilenabstand (Grundlinie zu Grundlinie)
    tabular: bool = False
    left: float = 0.0            # Startposition für Folgezeilen
    right: float = 0.0           # rechte Grenze des Absatzes
    paragraph: bool = False      # darf in neue Zeilen umbrechen


@dataclass
class Word:
    pieces: list[tuple[str, dict]]   # (Text, Span) – ein Wort kann mehrere Stile haben
    hyphen: bool = False             # am Zeilenende getrenntes Wort ("Mitglied-")


@dataclass
class Plan:
    cover: list[str] = field(default_factory=list)      # Span-IDs, die neu gesetzt werden
    runs: list[dict] = field(default_factory=list)      # zu setzende Textstücke
    warnings: dict[str, str] = field(default_factory=dict)  # Span-ID -> Problem (Text überlappt)
    notes: dict[str, str] = field(default_factory=dict)     # Span-ID -> Hinweis (z. B. verkleinert)
    new_lines: list[list[float]] = field(default_factory=list)  # Bereiche zusätzlicher Zeilen


# --------------------------------------------------------------------------- Struktur

def build_blocks(page: dict) -> dict[str, Block]:
    spans = [s for s in page["spans"] if s.get("editable")]
    if not spans:
        return {}
    c_left = min(s["bbox"][0] for s in spans)
    c_right = max(s["bbox"][2] for s in spans)
    c_mid = (c_left + c_right) / 2

    by_block: dict[str, list[dict]] = {}
    for s in spans:
        by_block.setdefault(s.get("block", s["id"]), []).append(s)  # ältere Analysen: ohne Absatzinfo

    blocks = {}
    for bid, bspans in by_block.items():
        bspans.sort(key=lambda s: (s["origin"][1], s["bbox"][0]))
        lines: list[list[dict]] = []
        for s in bspans:
            if lines and abs(lines[-1][0]["origin"][1] - s["origin"][1]) < 0.35 * s["size"]:
                lines[-1].append(s)
            else:
                lines.append([s])
        out = []
        for ls in lines:
            ls.sort(key=lambda s: s["bbox"][0])
            segs, cur = [], [ls[0]]
            for a, b in zip(ls, ls[1:]):
                if b["bbox"][0] - a["bbox"][2] > 1.0 * max(a["size"], b["size"]):
                    segs.append(cur)
                    cur = []
                cur.append(b)
            segs.append(cur)
            base = statistics.median(s["origin"][1] for s in ls)
            out.append(Line(ls, base, ls[0]["bbox"][0], ls[-1]["bbox"][2], segs))
        blocks[bid] = Block(bid, out)

    # Die PDF-Bibliothek zerlegt Absätze manchmal in mehrere Blöcke -> wieder zusammenführen,
    # wenn die Zeilen direkt untereinander stehen, gleich beginnen und die obere Zeile voll ist.
    merged: list[Block] = []
    for b in sorted(blocks.values(), key=lambda b: (b.lines[0].baseline, b.lines[0].x0)):
        target = None
        for a in merged:
            if any(len(l.segments) > 1 for l in a.lines + b.lines):
                continue
            la, fb = a.lines[-1], b.lines[0]
            size = _size(a)
            if not 0.9 * size < fb.baseline - la.baseline < 1.9 * size:
                continue
            if abs(_size(b) - size) > 0.06 * size:
                continue
            starts = {round(l.x0, 0) for l in a.lines[1:]} | {round(a.lines[0].x0, 0)}
            if all(abs(fb.x0 - x) > 1.5 for x in starts):
                continue
            if max(l.x1 for l in a.lines + b.lines) - la.x1 > 3:
                continue  # obere Zeile endet früher -> Absatzende
            target = a
        if target:
            target.lines += b.lines
        else:
            merged.append(b)

    for blk in merged:
        out = blk.lines
        blk.tabular = any(len(l.segments) > 1 for l in out)
        gaps = [b.baseline - a.baseline for a, b in zip(out, out[1:]) if b.baseline > a.baseline]
        blk.pitch = statistics.median(gaps) if gaps else 1.2 * _size(blk)
        blk.left = statistics.median(l.x0 for l in out[1:]) if len(out) > 1 else out[0].x0
        blk.right = max(l.x1 for l in out)
        blk.align = _detect_align(out, c_left, c_right, c_mid)
        blk.paragraph = not blk.tabular and (len(out) > 1 or (out[0].x1 - out[0].x0) > 0.45 * (c_right - c_left))
    return {b.id: b for b in merged}


def _size(blk: Block) -> float:
    return statistics.median(s["size"] for l in blk.lines for s in l.spans)


def _detect_align(lines: list[Line], c_left: float, c_right: float, c_mid: float) -> str:
    if len(lines) >= 2:
        lefts = [l.x0 for l in lines]
        rights = [l.x1 for l in lines]
        mids = [(l.x0 + l.x1) / 2 for l in lines]
        rest_left = lefts[1:] if len(lefts) > 2 else lefts
        left_ok = max(rest_left) - min(rest_left) < 1.5
        if left_ok and len(lines) >= 3 and max(rights[:-1]) - min(rights[:-1]) < 1.5:
            return "justify"
        if left_ok:
            return "left"
        if max(mids) - min(mids) < 1.5:
            return "center"
        if max(rights) - min(rights) < 1.5:
            return "right"
        return "left"
    l = lines[0]
    if abs((l.x0 + l.x1) / 2 - c_mid) < 2.5 and l.x0 - c_left > 15:
        return "center"
    if abs(l.x1 - c_right) < 1.5 and l.x0 > c_mid:
        return "right"
    return "left"


# --------------------------------------------------------------------------- Wörter

def _words(spans: list[dict], edits: dict[str, str]) -> list[Word]:
    words: list[Word] = []
    prev, trailing_space = None, True
    for s in spans:
        text = edits.get(s["id"], s["text"])
        if not text:
            continue
        glue = (prev is not None and not trailing_space and not text[0].isspace()
                and s["bbox"][0] - prev["bbox"][2] < 0.15 * s["size"])
        for part in re.findall(r"\S+|\s+", text):
            if part.isspace():
                glue = False
                continue
            if glue and words:
                words[-1].pieces.append((part, s))
            else:
                words.append(Word([(part, s)]))
            glue = True
        trailing_space = text[-1].isspace()
        prev = s
    return words


def _is_hyphenated(w: Word) -> bool:
    t = w.pieces[-1][0]
    return len(t) > 2 and t.endswith("-") and t[-2].isalpha()


# --------------------------------------------------------------------------- Planung

class _Ctx:
    def __init__(self, picker, page: dict, edits: dict[str, str]):
        self.picker = picker
        self.page = page
        self.edits = edits
        self._font: dict[str, str | None] = {}

    def font(self, span: dict) -> str | None:
        if span["id"] not in self._font:
            text = self.edits.get(span["id"], span["text"])
            self._font[span["id"]] = self.picker.pick(span, text or span["text"])[0]
        return self._font[span["id"]]

    def w(self, text: str, span: dict, scale: float = 1.0) -> float:
        return self.picker.width(span, self.font(span), text, span["size"] * scale)

    def word_w(self, word: Word, scale: float = 1.0) -> float:
        return sum(self.w(t, s, scale) for t, s in word.pieces)

    def space_w(self, word: Word, scale: float = 1.0) -> float:
        _, s = word.pieces[-1]
        return self.w(" ", s, scale)


def _fit(ctx: _Ctx, queue: list[Word], width: float, scale: float = 1.0) -> tuple[list[Word], list[Word]]:
    placed, x = [], 0.0
    for i, w in enumerate(queue):
        ww = ctx.word_w(w, scale)
        if not placed:
            placed.append(w)
            x = ww
            continue
        if x + ctx.space_w(placed[-1], scale) + ww <= width + 0.5:
            x += ctx.space_w(placed[-1], scale) + ww
            placed.append(w)
        else:
            return placed, queue[i:]
    return placed, []


def _render_line(ctx: _Ctx, words: list[Word], baseline: float, x_start: float, width: float,
                 align: str, last: bool, scale: float = 1.0) -> list[dict]:
    if not words:
        return []
    widths = [ctx.word_w(w, scale) for w in words]
    spaces = [ctx.space_w(w, scale) for w in words[:-1]]
    natural = sum(widths) + sum(spaces)
    extra = 0.0
    if align == "justify" and not last and len(words) > 1 and natural < width:
        extra = (width - natural) / (len(words) - 1)
    if align == "center":
        x = x_start + (width - natural) / 2
    elif align == "right":
        x = x_start + width - natural
    else:
        x = x_start

    runs: list[dict] = []
    for i, w in enumerate(words):
        for j, (t, s) in enumerate(w.pieces):
            prev = runs[-1] if runs else None
            # gleiches Format wie davor -> ein Textstück; bei Blocksatz jedes Wort einzeln (eigener Abstand)
            if prev and prev["span"] == s["id"] and (j > 0 or extra == 0):
                prev["text"] += ("" if j > 0 else " ") + t
            else:
                runs.append({"span": s["id"], "text": t, "x": round(x, 3), "baseline": round(baseline, 3),
                             "size": round(s["size"] * scale, 3), "font": ctx.font(s), "color": s["color"],
                             "bold": s["bold"], "italic": s["italic"]})
            x += ctx.w(t, s, scale)
        if i < len(words) - 1:
            x += spaces[i] + extra
    return runs


def _room(ctx: _Ctx, seg: list[dict], line: Line, blk: Block) -> tuple[float, float]:
    """Freier Bereich (links, rechts) für ein einzelnes Feld: bis zum nächsten Text/zur nächsten Linie."""
    page = ctx.page
    x0, x1 = seg[0]["bbox"][0], seg[-1]["bbox"][2]
    size = max(s["size"] for s in seg)
    all_spans = [s for s in page["spans"] if s.get("editable")]
    c_left = min(s["bbox"][0] for s in all_spans)
    c_right = max(s["bbox"][2] for s in all_spans)
    right = max(c_right, x1)
    left = min(c_left, x0)
    ids = {s["id"] for s in seg}
    for s in all_spans:
        if s["id"] in ids or abs(s["origin"][1] - line.baseline) > 0.5 * size:
            continue
        if s["bbox"][0] >= x1 - 0.5:
            right = min(right, s["bbox"][0] - 0.3 * size)
        elif s["bbox"][2] <= x0 + 0.5:
            left = max(left, s["bbox"][2] + 0.3 * size)
    for x, y0, y1 in page.get("vrules", []):
        if y0 - 1 <= line.baseline <= y1 + 1:
            if x >= x1 - 0.5:
                right = min(right, x - 2)
            elif x <= x0 + 0.5:
                left = max(left, x + 2)
    return left, right


def _space_free(ctx: _Ctx, blk: Block, baseline: float, size: float, x0: float, x1: float) -> bool:
    top, bottom = baseline - 0.85 * size, baseline + 0.3 * size
    if bottom > ctx.page["height"] - 12:
        return False
    own = {s["id"] for l in blk.lines for s in l.spans}
    for s in ctx.page["spans"]:
        if s["id"] in own:
            continue
        bx0, by0, bx1, by1 = s["bbox"]
        if by1 > top and by0 < bottom and bx1 > x0 and bx0 < x1:
            return False
    for hx0, hy, hx1 in ctx.page.get("hrules", []):
        if top < hy < bottom and hx1 > x0 and hx0 < x1:
            return False
    return True


def _plan_field(ctx: _Ctx, blk: Block, line: Line, seg: list[dict], plan: Plan) -> None:
    """Einzelnes Feld (Tabellenzelle, Formularwert, Überschrift): nicht umbrechen, ggf. einpassen."""
    words = _words(seg, ctx.edits)
    plan.cover += [s["id"] for s in seg]
    if not words:
        return
    left, right = _room(ctx, seg, line, blk)
    x0, x1 = seg[0]["bbox"][0], seg[-1]["bbox"][2]
    align = blk.align if blk.align in ("center", "right") and len(line.segments) == 1 else "left"
    if align == "center":
        mid = (x0 + x1) / 2
        half = min(mid - left, right - mid)
        x_start, width = mid - half, 2 * half
    elif align == "right":
        x_start, width = left, x1 - left
    else:
        x_start, width = x0, right - x0

    def natural(scale):
        return sum(ctx.word_w(w, scale) for w in words) + sum(ctx.space_w(w, scale) for w in words[:-1])

    scale = 1.0
    if natural(1.0) > width + 0.5:
        scale = max(MIN_SHRINK, width / natural(1.0))
        edited = next((s["id"] for s in seg if s["id"] in ctx.edits), seg[0]["id"])
        if natural(scale) > width + 0.5:
            plan.warnings[edited] = ("Der Text ist zu lang für das Feld und überlappt angrenzenden Inhalt. "
                                     "Bitte kürzen.")
        else:
            plan.notes[edited] = f"Text wurde auf {round(scale * 100)} % verkleinert, damit er ins Feld passt."
    if align in ("center", "right"):
        # Ausrichtung am ursprünglichen Bezugspunkt (Mitte / rechter Rand) beibehalten
        nat = natural(scale)
        x_anchor = (x0 + x1) / 2 - nat / 2 if align == "center" else x1 - nat
        plan.runs += _render_line(ctx, words, line.baseline, x_anchor, nat, "left", True, scale)
    else:
        plan.runs += _render_line(ctx, words, line.baseline, x_start, width, "left", True, scale)


BREAK = None  # harter Zeilenumbruch im Wortstrom


def _fit_stream(ctx: _Ctx, stream: list, pos: int, width: float) -> tuple[list[Word], int, bool]:
    """Füllt eine Zeile ab Position pos. -> (Wörter, neue Position, endet_mit_hartem_Umbruch)"""
    placed, x = [], 0.0
    while pos < len(stream):
        w = stream[pos]
        if w is BREAK:
            return placed, pos + 1, True
        ww = ctx.word_w(w)
        if placed and x + ctx.space_w(placed[-1]) + ww > width + 0.5:
            return placed, pos, False
        x = ww if not placed else x + ctx.space_w(placed[-1]) + ww
        placed.append(w)
        pos += 1
    return placed, pos, True


def _plan_paragraph(ctx: _Ctx, blk: Block, edited_lines: list[int], plan: Plan) -> None:
    """Absatz ab der ersten geänderten Zeile neu umbrechen (Wörter rutschen weiter oder nach oben)."""
    first = edited_lines[0]
    n = len(blk.lines)
    if n == 1:
        _, right_edge = _room(ctx, blk.lines[0].spans, blk.lines[0], blk)
    else:
        right_edge = blk.right

    # Wortstrom ab der ersten geänderten Zeile; harte Umbrüche (gewollte Zeilenenden) bleiben erhalten
    stream: list = []
    starts: dict[int, int] = {}
    joined: set[int] = set()
    for k in range(first, n):
        words = _words(blk.lines[k].spans, ctx.edits)
        if k > first:
            prev_line = blk.lines[k - 1]
            prev_words = [w for w in stream if w is not BREAK]
            hard = _hard_break(ctx, blk, prev_line, blk.lines[k], right_edge)
            if hard:
                stream.append(BREAK)
            elif prev_words and words and _is_hyphenated(prev_words[-1]) \
                    and words[0].pieces[0][0][:1].islower() and stream[-1] is prev_words[-1]:
                t, s = prev_words[-1].pieces[-1]  # "Mitglied-" + "schaft" -> "Mitgliedschaft"
                prev_words[-1].pieces[-1] = (t[:-1], s)
                prev_words[-1].pieces += words[0].pieces
                words = words[1:]
                joined.add(k)
        starts[k] = len(stream)
        stream += words

    out: list[tuple[list[Word], float, float, bool]] = []  # (Wörter, Grundlinie, x, hart beendet)
    pos, k = 0, first
    while k < n and pos < len(stream):
        if k > first and pos == starts[k] and k not in joined and not any(j >= k for j in edited_lines):
            break  # Rest des Absatzes ist unverändert -> nicht anfassen
        line = blk.lines[k]
        placed, pos, hard = _fit_stream(ctx, stream, pos, right_edge - line.x0)
        out.append((placed, line.baseline, line.x0, hard))
        k += 1
    stopped_early = k < n and pos < len(stream) or (k < n and pos == starts.get(k, -1))
    # alle Originalzeilen, aus denen Wörter verbraucht wurden, werden neu gesetzt -
    # auch solche, die durch nachgerückte Wörter jetzt leer bleiben
    for j in range(first, n):
        if j < k or starts.get(j, len(stream)) < pos:
            plan.cover += [s["id"] for s in blk.lines[j].spans]
    if k == n:  # alle Zeilen verbraucht: übrige Wörter brauchen neue Zeilen
        stopped_early = False

    rest_pos = pos if k == n else len(stream)
    size = _size(blk)
    baseline = out[-1][1] if out else blk.lines[first].baseline
    if rest_pos < len(stream) and n == 1 and \
            not _space_free(ctx, blk, baseline + blk.pitch, size, blk.left, right_edge):
        # einzeilige Zeile (z. B. Überschrift) ohne Platz darunter -> lieber einpassen als überdecken
        plan.cover = [c for c in plan.cover if c not in {s["id"] for s in blk.lines[0].spans}]
        _plan_field(ctx, blk, blk.lines[0], blk.lines[0].spans, plan)
        return
    guard = 0
    while rest_pos < len(stream) and guard < 30:
        guard += 1
        placed, rest_pos, hard = _fit_stream(ctx, stream, rest_pos, right_edge - blk.left)
        if not placed and hard:
            continue
        baseline += blk.pitch
        if not _space_free(ctx, blk, baseline, size, blk.left, right_edge):
            edited = next((s["id"] for l in blk.lines for s in l.spans if s["id"] in ctx.edits), None)
            if edited:
                plan.warnings[edited] = ("Der Absatz ist länger geworden, aber darunter ist kein Platz für eine "
                                         "weitere Zeile. Der Text überlappt nachfolgenden Inhalt – bitte kürzen.")
        out.append((placed, baseline, blk.left, hard))
        plan.new_lines.append([blk.left, baseline - 0.85 * size, right_edge, baseline + 0.3 * size])

    align = blk.align if blk.align in ("justify", "left") else "left"
    for idx, (words, base, x_start, hard) in enumerate(out):
        last = hard or (idx == len(out) - 1 and not stopped_early)
        plan.runs += _render_line(ctx, words, base, x_start, right_edge - x_start, align, last)


def _hard_break(ctx: _Ctx, blk: Block, prev: Line, nxt: Line, right_edge: float) -> bool:
    """War das Zeilenende gewollt? Ja, wenn das erste Wort der nächsten Zeile noch gepasst hätte
    oder die Zeilen unterschiedlich groß gesetzt sind."""
    words = _words(nxt.spans, {})  # Originaltext entscheidet über das ursprüngliche Layout
    if not words:
        return True
    if abs(statistics.median(s["size"] for s in prev.spans) - statistics.median(s["size"] for s in nxt.spans)) > 0.5:
        return True
    first_w = sum(ctx.picker.width(s, ctx.picker.pick(s, s["text"])[0], t, s["size"]) for t, s in words[0].pieces)
    space = ctx.picker.width(prev.spans[-1], ctx.picker.pick(prev.spans[-1], prev.spans[-1]["text"])[0], " ",
                             prev.spans[-1]["size"])
    return prev.x1 + space + first_w < right_edge - 1


def plan_page(page: dict, edits: dict[str, str], picker) -> Plan:
    """Berechnet für alle geänderten Absätze einer Seite, was neu gesetzt wird."""
    plan = Plan()
    if not edits:
        return plan
    ctx = _Ctx(picker, page, edits)
    for blk in build_blocks(page).values():
        edited_lines = [i for i, l in enumerate(blk.lines) if any(s["id"] in edits for s in l.spans)]
        if not edited_lines:
            continue
        if blk.paragraph and blk.align in ("left", "justify"):
            _plan_paragraph(ctx, blk, edited_lines, plan)
            continue
        for i in edited_lines:
            line = blk.lines[i]
            for seg in line.segments:
                if any(s["id"] in edits for s in seg):
                    _plan_field(ctx, blk, line, seg, plan)
    return plan
