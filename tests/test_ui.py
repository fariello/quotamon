"""Behavioral tests for quotamon.ui framed terminal rendering primitives."""

from __future__ import annotations

import io

import pytest

from quotamon import ui

pytestmark = pytest.mark.core


def test_visible_width_and_wrapping_handle_ansi_and_combining_marks() -> None:
    styled = "\033[1;38;5;114mOK\033[0m"
    assert ui.visible_width(styled) == 2
    assert ui.visible_width("\u26a0\ufe0e") == 1
    assert ui.visible_width("hello") == 5

    padded = ui.pad_visible(styled, 6)
    assert ui.visible_width(padded) == 6
    assert padded.endswith("    ")

    wrapped = ui.wrap_visible(
        "This is a long line that should wrap neatly across terminal columns without overflowing.",
        width=30,
        first_prefix="- ",
        subsequent_indent="  ",
    )
    assert len(wrapped) >= 3
    for line in wrapped:
        assert ui.visible_width(line) <= 30


def test_theme_honors_no_color_and_force_color(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = io.StringIO()
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")

    # Non-TTY StringIO defaults to monochrome.
    t_plain = ui.TerminalTheme(stream)
    assert t_plain.color is False
    assert t_plain.pills is False
    assert t_plain.pill("OK", tone="ok") == "[OK]"

    # FORCE_COLOR enables 256-color and Powerline pills.
    monkeypatch.setenv("FORCE_COLOR", "1")
    t_color = ui.TerminalTheme(stream)
    assert t_color.color is True
    assert t_color.depth == ui.DEPTH_256
    pill = t_color.pill("OK", tone="ok")
    assert "\033[" in pill
    assert "\ue0b6" in pill and "\ue0b4" in pill
    assert "OK" in ui.strip_ansi(pill)

    # Explicit --no-color overrides FORCE_COLOR.
    t_no = ui.TerminalTheme(stream, no_color=True)
    assert t_no.color is False
    assert "\033[" not in t_no.pill("OK", tone="ok")

    # NO_COLOR disables colors when --color is not forced.
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.setenv("NO_COLOR", "1")
    assert ui.should_color(stream) is False
    assert ui.should_color(stream, force_color=True) is True


@pytest.mark.parametrize("width", [68, 88, 108])
@pytest.mark.parametrize("ascii_only", [False, True])
def test_framed_components_align_right_border_exactly(
    width: int, ascii_only: bool
) -> None:
    stream = io.StringIO()
    theme = ui.TerminalTheme(
        stream,
        force_color=not ascii_only,
        no_color=ascii_only,
        ascii_only=ascii_only,
        width=width,
    )

    statusbar = ui.render_step_statusbar(
        theme,
        steps=("Discover", "Storage", "Collector", "Sync", "Apply"),
        current_index=2,
        meta_items=[
            ("agy", "ready", "ok"),
            ("codex", "42 logs", "ok"),
            ("db", "~/.local/share/quotamon/quota_history.db", "meta"),
        ],
    )
    qbox = ui.render_question_box(
        theme,
        header="Step 2 of 5: Storage & Database Location",
        subject="Choose where quotamon should store longitudinal SQLite quota history.",
        evidence=["Legacy DB detected at ~/.local/share/agy-quota/quota_history.db (120 polls)."],
        options=[
            ("Migrate legacy DB to ~/.local/share/quotamon/quota_history.db", "Checkpoints WAL and links symlink."),
            ("Keep legacy path", "Leaves existing path untouched."),
        ],
        recommended_index=1,
        recommendation_reason="Consolidates data cleanly under ~/.local/share/quotamon/.",
    )
    card = ui.render_card(
        theme,
        title="Environment Discovery",
        tone="info",
        items=[
            ("FOUND", "found", "Antigravity CLI at ~/.local/bin/agy"),
            ("WARN", "warn", "No systemd timer installed yet"),
        ],
        body_lines=["Run quotamon to view live status."],
        footer_badge="quotamon",
        right_badge="linux",
    )

    for block in (statusbar, qbox, card):
        for line in block.splitlines():
            assert ui.visible_width(line) == width
            if ascii_only:
                assert "\033[" not in line
                assert line.isascii()
