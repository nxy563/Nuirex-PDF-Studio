"""D-067: Ersatzschriften einheitlich statt gemischt.

Aufruf im Ordner `services/pdf-studio`:  python -m pytest -q tests
Die Tests nutzen ein künstliches Layout und sind unabhängig von installierten Schriften.
"""

from backend.pdf_engine import _FontPicker, _plans, font_summary, substituted_fonts


def layout() -> dict:
    span = lambda i, font, text, bold=False: {  # noqa: E731
        "id": f"p0s{i}", "text": text, "font": font, "fontname": "x", "bold": bold, "italic": False,
        "editable": True, "size": 10, "bbox": [0, 0, 10, 10], "origin": [0, 10], "color": "#000000",
        "block": f"p0b{i}",
    }
    return {
        "pages": [{"index": 0, "width": 600, "height": 800, "vrules": [], "hrules": [], "spans": [
            span(0, 1, "Beispiel, Erika"),   # Arial (Ersatz installiert)
            span(1, 1, "004711"),
            span(2, 2, "Stadtwerke"),        # Georgia (kein Ersatz installiert)
            span(3, 3, "LOGO", bold=True),   # Sonderschrift ohne Ersatz
        ]}],
        "fonts": {
            "1": {"basefont": "ArialMT", "embedded": "e1.ttf", "coverage": [ord(c) for c in "Beispil,Erka 0147"],
                  "system": "s1.ttf", "systemName": "Liberation Sans"},
            "2": {"basefont": "Georgia", "embedded": "e2.ttf", "coverage": [ord(c) for c in "Stadwerk"],
                  "system": None, "systemName": None},
            "3": {"basefont": "FancyLogo", "embedded": "e3.ttf", "coverage": [ord(c) for c in "LOG"],
                  "system": None, "systemName": None},
        },
    }


def test_original_font_is_kept_when_all_characters_exist():
    assert substituted_fonts(layout(), [{"id": "p0s0", "text": "Beispiel, Erik"}]) == set()


class StubPicker(_FontPicker):
    """Breiten ohne Schriftdateien: Ersatzschrift 20 % breiter als die Originalbreite."""

    def width(self, span, font_file, text, size):  # noqa: ANN001, ANN201
        return (span["bbox"][2] - span["bbox"][0]) * 1.2


def test_missing_characters_replace_the_whole_font_not_just_one_word():
    lay = layout()
    edits = [{"id": "p0s0", "text": "Beispiel, Zoë"}]
    forced = substituted_fonts(lay, edits)
    assert forced == {"1"}
    picker = StubPicker(None, lay, forced)  # type: ignore[arg-type]
    plans = _plans(lay, edits, forced, picker)
    # die unveränderte Stelle derselben Schrift wird an Ort und Stelle in der Ersatzschrift gesetzt
    in_place = [r for r in plans[0].runs if r["span"] == "p0s1"]
    assert len(in_place) == 1 and in_place[0]["font"] == "s1.ttf"
    assert in_place[0]["x"] == 0 and in_place[0]["baseline"] == 10  # Originalposition, kein Neuumbruch
    assert abs(in_place[0]["scaleX"] - 1 / 1.2) < 0.001  # breitere Ersatzschrift passt in den alten Platz
    assert "p0s1" in plans[0].cover
    assert font_summary(lay, forced) == [
        {"font": "1", "original": "ArialMT", "substitute": "Liberation Sans", "count": 2}
    ]


def test_without_installed_font_a_matching_standard_font_is_used_instead_of_gaps():
    lay = layout()
    forced = substituted_fonts(lay, [{"id": "p0s2", "text": "Quickborn"}])
    picker = _FontPicker(None, lay, forced)  # type: ignore[arg-type]
    font_file, label, warning = picker.pick(lay["pages"][0]["spans"][2], "Quickborn")
    assert font_file is None and warning is None and "Times" in label  # Serifenschrift bleibt Serif
    assert picker._builtin(lay["pages"][0]["spans"][2]) == "tiro"


def test_unify_replaces_fonts_with_substitute_but_keeps_logo_fonts():
    forced = substituted_fonts(layout(), [], unify=True)
    assert forced == {"1"}  # Georgia und Logo-Schrift ohne Ersatz bleiben unangetastet
