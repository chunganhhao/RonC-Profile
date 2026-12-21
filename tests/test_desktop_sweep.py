"""Regressions found while sweeping the real desktop dialogs on macOS."""

from types import SimpleNamespace
from unittest.mock import Mock

import flet as ft
import pytest

from src.core.strings import current_language, set_language
from src.models.profile import Profile
from src.ui.dialogs.profile import open_profile_dialog
from src.ui.theme.colors import COLORS, current_theme_mode, set_theme_mode


def _walk(control):
    yield control
    for child in getattr(control, "controls", None) or []:
        yield from _walk(child)
    content = getattr(control, "content", None)
    if isinstance(content, ft.Control):
        yield from _walk(content)


@pytest.fixture(params=[("light", "vi"), ("light", "en"), ("dark", "vi"), ("dark", "en")])
def editor(request):
    theme, language = request.param
    original_theme, original_language = current_theme_mode(), current_language()
    set_theme_mode(theme)
    set_language(language)
    page = SimpleNamespace(
        width=900, height=600, on_resize=None, update=Mock(), pop_dialog=Mock(), show_dialog=Mock()
    )
    open_profile_dialog(page, Mock(), Mock(), Profile("Demo Shop 01", engine="chrome"))
    dialog = page.show_dialog.call_args.args[0]
    try:
        yield dialog
    finally:
        dialog.on_dismiss(None)
        set_theme_mode(original_theme)
        set_language(original_language)


def test_fingerprint_summary_icon_is_visible_on_its_panel(editor):
    icon = next(
        c
        for c in _walk(editor.content)
        if isinstance(c, ft.Icon) and c.icon == ft.Icons.FINGERPRINT
    )
    assert icon.color == COLORS["accent"]
    assert icon.color not in (COLORS["sidebar"], COLORS["bg"])


def test_no_visible_editor_content_is_painted_in_the_sidebar_surface_color(editor):
    painted = [
        c
        for c in _walk(editor.content)
        if isinstance(c, (ft.Text, ft.Icon)) and c.visible and c.color == COLORS["sidebar"]
    ]
    assert painted == []
