import ast
from pathlib import Path

import flet as ft

from src.ui.theme import (
    COLORS,
    DLG_FIELD_KWARGS,
    current_theme_mode,
    refresh_styles,
    set_theme_mode,
)
from src.ui.theme.styles import field_border

# Loose border properties Flet deprecated in 1.0.0 and removes in 1.3.0.
DEPRECATED_BORDER_PROPS = {
    "border_radius",
    "border_width",
    "border_color",
    "focused_border_width",
    "focused_border_color",
}
UI_DIR = Path(__file__).resolve().parents[1] / "src" / "ui"


def test_field_border_matches_legacy_look():
    border = field_border("#111111", "#222222", 6)
    rest, focused = border[ft.ControlState.DEFAULT], border[ft.ControlState.FOCUSED]
    assert (rest.side.width, rest.side.color, rest.border_radius) == (1, "#111111", 6)
    assert (focused.side.width, focused.side.color, focused.border_radius) == (2, "#222222", 6)


def test_dialog_field_border_follows_theme_tokens():
    orig = current_theme_mode()
    try:
        for mode in ("dark", "light"):
            set_theme_mode(mode)
            refresh_styles()
            assert not DEPRECATED_BORDER_PROPS & DLG_FIELD_KWARGS.keys()
            border = DLG_FIELD_KWARGS["border"]
            assert border[ft.ControlState.DEFAULT].side.color == COLORS["rule_strong"]
            assert border[ft.ControlState.FOCUSED].side.color == COLORS["accent"]
    finally:
        set_theme_mode(orig)
        refresh_styles()


def test_ui_fields_do_not_use_deprecated_border_props():
    offenders = []
    for path in sorted(UI_DIR.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr not in {"TextField", "Dropdown", "DropdownM2"}:
                continue
            used = sorted(DEPRECATED_BORDER_PROPS & {kw.arg for kw in node.keywords})
            if used:
                offenders.append(f"{path.relative_to(UI_DIR)}:{node.lineno} {', '.join(used)}")
    assert not offenders, "Use border=field_border(...) instead:\n" + "\n".join(offenders)
