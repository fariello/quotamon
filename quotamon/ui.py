"""Accessible framed terminal UI primitives for quotamon interactive flows.

Implements rounded box frames, Powerline-capped pill bubbles, framed step status
bars, structured question cards, and semantic feedback cards inspired by the
``aw`` runner visual language, with graceful degradation across 256-color,
16-color, monochrome (``NO_COLOR`` / non-TTY), Unicode, and ASCII terminals.

Accessibility invariants:
- Color is never the sole carrier of meaning; every pill or status prints an
  explicit word (``OK``, ``FOUND``, ``MISSING``, ``SKIP``, ``WARN``, ``FAIL``).
- Honors ``NO_COLOR``, ``FORCE_COLOR``, ``TERM=dumb``, and ``isatty()``.
- No blink and no load-bearing dim text.
- All borders align using ANSI-aware and zero-width-aware ``visible_width``.
"""

from __future__ import annotations

import functools
import os
import re
import shutil
import sys
import unicodedata
from collections.abc import Sequence
from typing import TextIO

DEPTH_NONE = "none"
DEPTH_16 = "16"
DEPTH_256 = "256"

MIN_BOX_WIDTH = 68
MAX_BOX_WIDTH = 116
DEFAULT_BOX_WIDTH = 96

_ANSI_RE = re.compile(r"\033\[[0-9;]*m")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_NON_ASCII_RE = re.compile(r"[^\x00-\x7f]")
_ZERO_WIDTH_CATEGORIES = frozenset(("Mn", "Me", "Cf"))
_WIDE_EAW = frozenset(("W", "F"))

_UNICODE_BOX_CHARS = "╭─╮│├┤╰╯█░✓▶·"
_POWERLINE_CAPS = "\ue0b6\ue0b4"

RESET = "\033[0m"
BOLD = "\033[1m"

# 256-color palette matching the steel-blue / sky-blue / semantic pill aesthetic.
COLOR_BORDER = 67
COLOR_PILL_HEADER = 110
COLOR_PILL_META = 67
COLOR_PILL_OK = 114
COLOR_PILL_INFO = 75
COLOR_PILL_WARN = 214
COLOR_PILL_ERROR = 203
COLOR_PILL_MUTED = 245
COLOR_TEXT_ACCENT = 117
COLOR_TEXT_OK = 114
COLOR_TEXT_WARN = 214
COLOR_TEXT_ERROR = 203
COLOR_TEXT_MUTED = 245

_COLOR_16_MAP: dict[int, int] = {
    COLOR_BORDER: 36,
    COLOR_PILL_HEADER: 36,
    COLOR_PILL_OK: 32,
    COLOR_PILL_INFO: 34,
    COLOR_PILL_WARN: 33,
    COLOR_PILL_ERROR: 31,
    COLOR_PILL_MUTED: 37,
    COLOR_TEXT_ACCENT: 36,
}

SEMANTIC_BG: dict[str, int] = {
    "header": COLOR_PILL_HEADER,
    "meta": COLOR_PILL_META,
    "ok": COLOR_PILL_OK,
    "done": COLOR_PILL_OK,
    "found": COLOR_PILL_OK,
    "active": COLOR_PILL_INFO,
    "info": COLOR_PILL_INFO,
    "plan": COLOR_PILL_INFO,
    "warn": COLOR_PILL_WARN,
    "missing": COLOR_PILL_WARN,
    "error": COLOR_PILL_ERROR,
    "fail": COLOR_PILL_ERROR,
    "skip": COLOR_PILL_MUTED,
    "muted": COLOR_PILL_MUTED,
    "recommended": COLOR_PILL_OK,
}


def strip_ansi(text: str) -> str:
    """Remove ANSI SGR escape sequences from ``text``."""
    if "\033" not in text:
        return text
    return _ANSI_RE.sub("", text)


def sanitize_text(value: object, *, single_line: bool = False) -> str:
    """Strip ANSI escapes and unsafe control characters from untrusted text."""
    raw = "" if value is None else str(value)
    cleaned = _CONTROL_RE.sub("", strip_ansi(raw)).expandtabs(4)
    if single_line:
        return " ".join(cleaned.replace("\r", " ").replace("\n", " ").split())
    return cleaned.replace("\r\n", "\n").replace("\r", "\n")


def is_zero_width(ch: str) -> bool:
    """Return True when ``ch`` occupies zero terminal columns."""
    if ch < "\x80":
        return False
    return unicodedata.category(ch) in _ZERO_WIDTH_CATEGORIES


@functools.lru_cache(maxsize=4096)
def visible_width(text: str) -> int:
    """Return visible terminal column count, ignoring ANSI escapes and zero-width marks."""
    clean = text if "\033" not in text else _ANSI_RE.sub("", text)
    if clean.isascii():
        return len(clean)
    cat = unicodedata.category
    eaw = unicodedata.east_asian_width
    delta = 0
    for ch in _NON_ASCII_RE.findall(clean):
        if cat(ch) in _ZERO_WIDTH_CATEGORIES:
            delta -= 1
        elif eaw(ch) in _WIDE_EAW:
            delta += 1
    return len(clean) + delta


def pad_visible(text: str, width: int, *, align: str = "left") -> str:
    """Pad ``text`` to ``width`` visible columns without truncating."""
    pad = " " * max(0, width - visible_width(text))
    if align == "left":
        return text + pad
    if align == "right":
        return pad + text
    if align == "center":
        left = len(pad) // 2
        right = len(pad) - left
        return (" " * left) + text + (" " * right)
    raise ValueError(f"Unknown align {align!r}; expected 'left', 'right', or 'center'")


def truncate_visible(text: str, limit: int, *, ellipsis: str = "...") -> str:
    """Truncate ``text`` to ``limit`` visible columns without splitting graphemes."""
    if limit <= 0:
        return ""
    if visible_width(text) <= limit:
        return text
    ell_w = visible_width(ellipsis)
    budget = limit - ell_w
    if budget <= 0:
        return ellipsis[:limit]

    clean = strip_ansi(text)
    out: list[str] = []
    used = 0
    for ch in clean:
        cw = 0 if is_zero_width(ch) else (2 if unicodedata.east_asian_width(ch) in _WIDE_EAW else 1)
        if cw == 0:
            if out:
                out.append(ch)
            continue
        if used + cw > budget:
            break
        out.append(ch)
        used += cw
    return "".join(out) + ellipsis


def _split_graphemes(text: str) -> list[str]:
    units: list[str] = []
    for ch in text:
        if units and is_zero_width(ch):
            units[-1] += ch
        else:
            units.append(ch)
    return units


def _split_overlong_word(word: str, limit: int) -> list[str]:
    if limit <= 0:
        return [word]
    chunks: list[str] = []
    cur: list[str] = []
    cur_w = 0
    for unit in _split_graphemes(word):
        uw = visible_width(unit)
        if cur and cur_w + uw > limit:
            chunks.append("".join(cur))
            cur = [unit]
            cur_w = uw
        else:
            cur.append(unit)
            cur_w += uw
    if cur:
        chunks.append("".join(cur))
    return chunks or [""]


def wrap_visible(
    text: str,
    width: int,
    *,
    first_prefix: str = "",
    styled_first_prefix: str | None = None,
    subsequent_indent: str = "",
) -> list[str]:
    """Wrap sanitized text to ``width`` visible columns using ``visible_width``."""
    first_render = first_prefix if styled_first_prefix is None else styled_first_prefix
    first_avail = max(1, width - visible_width(first_prefix))
    sub_avail = max(1, width - visible_width(subsequent_indent))

    stripped = text.strip("\n")
    if not stripped.strip():
        return [first_render.rstrip()] if first_prefix else [""]

    lines: list[str] = []
    is_first = True

    def _emit(content: str) -> None:
        nonlocal is_first
        if is_first:
            lines.append(f"{first_render}{content}" if content else first_render.rstrip())
            is_first = False
        else:
            lines.append(
                f"{subsequent_indent}{content}" if content else subsequent_indent.rstrip()
            )

    for para in stripped.split("\n"):
        words = para.split()
        if not words:
            _emit("")
            continue
        cur_words: list[str] = []
        cur_w = 0
        for word in words:
            budget = first_avail if is_first else sub_avail
            ww = visible_width(word)
            if cur_words:
                if cur_w + 1 + ww <= budget:
                    cur_words.append(word)
                    cur_w += 1 + ww
                    continue
                _emit(" ".join(cur_words))
                cur_words = []
                cur_w = 0
                budget = sub_avail

            if ww <= budget:
                cur_words = [word]
                cur_w = ww
            elif is_first and ww <= sub_avail:
                _emit("")
                cur_words = [word]
                cur_w = ww
            else:
                chunks = _split_overlong_word(word, budget)
                for chunk in chunks[:-1]:
                    _emit(chunk)
                cur_words = [chunks[-1]]
                cur_w = visible_width(chunks[-1])
        if cur_words:
            _emit(" ".join(cur_words))
    return lines


def should_color(
    stream: TextIO | None = None,
    *,
    no_color: bool = False,
    force_color: bool = False,
) -> bool:
    """Return True when ANSI colors should be emitted for ``stream``."""
    if no_color:
        return False
    if force_color:
        return True
    if "NO_COLOR" in os.environ and os.environ.get("NO_COLOR", "") != "":
        return False
    if os.environ.get("FORCE_COLOR", "").strip() not in ("", "0", "false", "False"):
        return True
    if os.environ.get("TERM", "").strip().lower() == "dumb":
        return False
    target = sys.stdout if stream is None else stream
    return bool(hasattr(target, "isatty") and target.isatty())


def resolve_color_depth(
    stream: TextIO | None = None,
    *,
    no_color: bool = False,
    force_color: bool = False,
) -> str:
    """Resolve effective color tier (``256``, ``16``, or ``none``)."""
    if not should_color(stream, no_color=no_color, force_color=force_color):
        return DEPTH_NONE
    colorterm = os.environ.get("COLORTERM", "").strip().lower()
    term_name = os.environ.get("TERM", "").strip().lower()
    if colorterm in ("truecolor", "24bit") or "256color" in term_name or force_color:
        return DEPTH_256
    if term_name in ("", "linux", "vt100", "ansi"):
        return DEPTH_16
    return DEPTH_256


def should_unicode(stream: TextIO | None = None, *, ascii_only: bool = False) -> bool:
    """Return True when ``stream`` can safely render Unicode box-drawing characters."""
    if ascii_only:
        return False
    if os.environ.get("TERM", "").strip().lower() == "dumb":
        return False
    target = sys.stdout if stream is None else stream
    enc = getattr(target, "encoding", None) or sys.getdefaultencoding()
    try:
        _UNICODE_BOX_CHARS.encode(enc)
    except (UnicodeEncodeError, LookupError):
        return False
    return True


def should_powerline(
    stream: TextIO | None = None,
    *,
    use_unicode: bool = True,
    depth: str = DEPTH_256,
) -> bool:
    """Return True when Powerline rounded pill caps can be rendered safely."""
    if not use_unicode or depth == DEPTH_NONE:
        return False
    target = sys.stdout if stream is None else stream
    enc = getattr(target, "encoding", None) or sys.getdefaultencoding()
    try:
        _POWERLINE_CAPS.encode(enc)
    except (UnicodeEncodeError, LookupError):
        return False
    return True


def resolve_box_width(width: int | None = None) -> int:
    """Resolve and clamp frame width to ``[MIN_BOX_WIDTH, MAX_BOX_WIDTH]``."""
    if width is not None:
        raw = int(width)
    else:
        raw = shutil.get_terminal_size(fallback=(DEFAULT_BOX_WIDTH, 24)).columns
    return max(MIN_BOX_WIDTH, min(MAX_BOX_WIDTH, raw))


class TerminalTheme:
    """Terminal style authority for rounded frames, pill bubbles, and semantic badges."""

    def __init__(
        self,
        stream: TextIO | None = None,
        *,
        no_color: bool = False,
        force_color: bool = False,
        ascii_only: bool = False,
        width: int | None = None,
    ) -> None:
        self.stream = sys.stdout if stream is None else stream
        self.depth = resolve_color_depth(
            self.stream, no_color=no_color, force_color=force_color
        )
        self.color = self.depth != DEPTH_NONE
        self.unicode = should_unicode(self.stream, ascii_only=ascii_only)
        self.pills = should_powerline(
            self.stream, use_unicode=self.unicode, depth=self.depth
        )
        self.width = resolve_box_width(width)

    @property
    def inner_width(self) -> int:
        return self.width - 4

    def sgr_fg(self, code256: int, *, bold: bool = False) -> str:
        if not self.color:
            return ""
        prefix = "1;" if bold else ""
        if self.depth == DEPTH_16:
            return f"\033[{prefix}{_COLOR_16_MAP.get(code256, 37)}m"
        return f"\033[{prefix}38;5;{code256}m"

    def sgr_bg(self, code256: int) -> str:
        if not self.color:
            return ""
        if self.depth == DEPTH_16:
            return f"\033[{_COLOR_16_MAP.get(code256, 37) + 10}m"
        return f"\033[48;5;{code256}m"

    def sgr_dark_fg(self) -> str:
        if not self.color:
            return ""
        if self.depth == DEPTH_16:
            return "\033[1;30m"
        return "\033[38;5;16;1m"

    def fg(self, text: str, code256: int, *, bold: bool = False) -> str:
        if not self.color:
            return text
        return f"{self.sgr_fg(code256, bold=bold)}{text}{RESET}"

    def bold(self, text: str) -> str:
        if not self.color:
            return text
        return f"{BOLD}{text}{RESET}"

    def border(self, text: str) -> str:
        return self.fg(text, COLOR_BORDER)

    def pill(self, label: str, *, tone: str = "header", bg_code: int | None = None) -> str:
        """Render a rounded Powerline-capped pill bubble (or ASCII ``[label]`` fallback)."""
        clean = sanitize_text(label, single_line=True)
        code = SEMANTIC_BG.get(tone, COLOR_PILL_HEADER) if bg_code is None else bg_code
        if self.pills:
            fg_cap = self.sgr_fg(code)
            bg_fill = self.sgr_bg(code)
            fg_dark = self.sgr_dark_fg()
            return f"{fg_cap}\ue0b6{bg_fill}{fg_dark} {clean} {RESET}{fg_cap}\ue0b4{RESET}"
        if self.color:
            return f"{self.sgr_fg(code, bold=True)}[{clean}]{RESET}"
        return f"[{clean}]"

    def _box_chars(self) -> tuple[str, str, str, str, str, str, str, str]:
        if self.unicode:
            return "╭", "╮", "╰", "╯", "─", "│", "├", "┤"
        return "+", "+", "+", "+", "-", "|", "+", "+"

    def border_top(
        self,
        title: str,
        *,
        tone: str = "header",
        right_label: str | None = None,
        right_tone: str = "meta",
    ) -> str:
        """Render a top border with a left pill header and optional right pill badge."""
        tl, tr, _bl, _br, h, _v, _ml, _mr = self._box_chars()
        overhead = 4 if self.pills else 2

        right_pill = ""
        right_w = 0
        if right_label:
            clipped_r = truncate_visible(
                sanitize_text(right_label, single_line=True),
                max(8, self.width // 3),
                ellipsis="..." if not self.unicode else "…",
            )
            right_pill = self.pill(clipped_r, tone=right_tone)
            right_w = visible_width(right_pill) + 1  # plus trailing dash before tr

        max_left = max(10, self.width - 4 - right_w - overhead)
        clipped_l = truncate_visible(
            sanitize_text(title, single_line=True),
            max_left,
            ellipsis="..." if not self.unicode else "…",
        )
        left_pill = self.pill(clipped_l, tone=tone)
        left_w = visible_width(left_pill)

        if right_pill:
            mid_fill = max(1, self.width - 4 - left_w - visible_width(right_pill))
            return (
                self.border(tl + h)
                + left_pill
                + self.border(h * mid_fill)
                + right_pill
                + self.border(h + tr)
            )
        fill = max(1, self.width - 3 - left_w)
        return self.border(tl + h) + left_pill + self.border(h * fill + tr)

    def border_mid(self, label: str | None = None, *, tone: str = "header") -> str:
        """Render a horizontal divider with an optional embedded section pill."""
        _tl, _tr, _bl, _br, h, _v, ml, mr = self._box_chars()
        if not label:
            return self.border(ml + (h * (self.width - 2)) + mr)
        overhead = 4 if self.pills else 2
        clipped = truncate_visible(
            sanitize_text(label, single_line=True),
            max(8, self.width - 6 - overhead),
            ellipsis="..." if not self.unicode else "…",
        )
        sec_pill = self.pill(clipped, tone=tone)
        fill = max(1, self.width - 3 - visible_width(sec_pill))
        return self.border(ml + h) + sec_pill + self.border(h * fill + mr)

    def border_bottom(self, right_label: str | None = None, *, right_tone: str = "meta") -> str:
        """Render a bottom border with an optional right-aligned footer pill."""
        _tl, _tr, bl, br, h, _v, _ml, _mr = self._box_chars()
        if not right_label:
            return self.border(bl + (h * (self.width - 2)) + br)
        clipped = truncate_visible(
            sanitize_text(right_label, single_line=True),
            max(10, self.width // 2),
            ellipsis="..." if not self.unicode else "…",
        )
        foot_pill = self.pill(clipped, tone=right_tone)
        fill = max(1, self.width - 3 - visible_width(foot_pill))
        return self.border(bl + (h * fill)) + foot_pill + self.border(h + br)

    def row(self, content: str) -> str:
        """Render one bordered content row padded cleanly to ``inner_width``."""
        _tl, _tr, _bl, _br, _h, v, _ml, _mr = self._box_chars()
        if visible_width(content) > self.inner_width:
            content = truncate_visible(
                content,
                self.inner_width,
                ellipsis="…" if self.unicode else "...",
            )
        return f"{self.border(v)} {pad_visible(content, self.inner_width)} {self.border(v)}"


def render_step_statusbar(
    theme: TerminalTheme,
    *,
    steps: Sequence[str],
    current_index: int,
    title: str = "quotamon setup",
    meta_items: Sequence[tuple[str, str, str]] = (),
) -> str:
    """Render a framed wizard status bar with step breadcrumbs, progress meter, and live context.

    ``meta_items`` is a sequence of ``(label, value, tone)`` status pills shown on the
    second compact row inside the frame.
    """
    total = max(1, len(steps))
    clamped = max(0, min(total, int(current_index)))
    pct = round((clamped / total) * 100) if clamped <= total else 100
    step_badge = (
        f"Step {min(clamped + 1, total)} of {total}"
        if clamped < total
        else f"Complete ({total}/{total})"
    )

    done_ch = "✓" if theme.unicode else "x"
    cur_ch = "▶" if theme.unicode else ">"
    wait_ch = "·" if theme.unicode else "."
    bar_fill = "█" if theme.unicode else "#"
    bar_empty = "░" if theme.unicode else "-"

    bar_cells = 10
    filled = round((clamped / total) * bar_cells)
    bar_str = (bar_fill * filled) + (bar_empty * (bar_cells - filled))
    bar_colored = (
        theme.fg(bar_fill * filled, COLOR_TEXT_OK)
        + theme.fg(bar_empty * (bar_cells - filled), COLOR_TEXT_MUTED)
        + f" {pct:3d}%"
        if theme.color
        else f"[{bar_str}] {pct:3d}%"
    )

    crumbs: list[str] = []
    for idx, label in enumerate(steps):
        clean_lbl = sanitize_text(label, single_line=True)
        if idx < clamped:
            crumbs.append(theme.fg(f"{done_ch} {clean_lbl}", COLOR_TEXT_OK))
        elif idx == clamped:
            crumbs.append(theme.fg(f"{cur_ch} {clean_lbl}", COLOR_TEXT_ACCENT, bold=True))
        else:
            crumbs.append(theme.fg(f"{wait_ch} {clean_lbl}", COLOR_TEXT_MUTED))

    sep = "  "
    crumb_line = sep.join(crumbs)
    right_w = visible_width(bar_colored)
    left_budget = max(12, theme.inner_width - right_w - 2)
    if visible_width(crumb_line) > left_budget:
        # Compact fallback: numbered steps only
        compact: list[str] = []
        for idx, label in enumerate(steps):
            short = sanitize_text(label, single_line=True).split()[0]
            if idx < clamped:
                compact.append(theme.fg(f"{done_ch}{idx + 1}:{short}", COLOR_TEXT_OK))
            elif idx == clamped:
                compact.append(
                    theme.fg(f"{cur_ch}{idx + 1}:{short}", COLOR_TEXT_ACCENT, bold=True)
                )
            else:
                compact.append(theme.fg(f"{wait_ch}{idx + 1}:{short}", COLOR_TEXT_MUTED))
        crumb_line = " ".join(compact)

    gap = max(1, theme.inner_width - visible_width(crumb_line) - right_w)
    row1 = f"{crumb_line}{' ' * gap}{bar_colored}"

    lines = [
        theme.border_top(title, tone="header", right_label=step_badge, right_tone="meta"),
        theme.row(row1),
    ]

    if meta_items:
        pills = [
            f"{theme.pill(lbl, tone=tone)} {sanitize_text(val, single_line=True)}"
            for lbl, val, tone in meta_items
        ]
        meta_line = "   ".join(pills)
        if visible_width(meta_line) > theme.inner_width:
            meta_line = "  ".join(
                f"{theme.pill(lbl, tone=tone)} {truncate_visible(sanitize_text(val, single_line=True), 20)}"
                for lbl, val, tone in meta_items
            )
        lines.append(theme.border_mid())
        lines.append(theme.row(meta_line))

    lines.append(theme.border_bottom())
    return "\n".join(lines)


def render_question_box(
    theme: TerminalTheme,
    *,
    header: str,
    subject: str,
    evidence: Sequence[str],
    options: Sequence[tuple[str, str]],
    recommended_index: int | None = None,
    recommendation_reason: str = "",
    right_badge: str | None = None,
) -> str:
    """Render a framed interactive decision box with pill section headers."""
    rows: list[str] = [
        theme.border_top(
            header,
            tone="header",
            right_label=right_badge,
            right_tone="meta",
        )
    ]

    subj_prefix = "Subject:"
    for line in wrap_visible(
        sanitize_text(subject),
        theme.inner_width,
        first_prefix=f"{subj_prefix} ",
        styled_first_prefix=f"{theme.bold(subj_prefix)} ",
        subsequent_indent="",
    ):
        rows.append(theme.row(line))

    if evidence:
        rows.append(theme.border_mid("Detected", tone="meta"))
        for item in evidence:
            for line in wrap_visible(
                sanitize_text(item),
                theme.inner_width,
                first_prefix="- ",
                subsequent_indent="  ",
            ):
                rows.append(theme.row(line))

    if options:
        rows.append(theme.border_mid("Options", tone="header"))
        for idx, (label, description) in enumerate(options, 1):
            is_rec = recommended_index == idx
            opt_word = f"Option {idx}:"
            badge = f" {theme.pill('Recommended', tone='recommended')}" if is_rec else ""
            plain_badge = (
                " [Recommended]"
                if not theme.pills
                else " \ue0b6 Recommended \ue0b4"
            ) if is_rec else ""
            styled_head = f"{theme.bold(opt_word)} {sanitize_text(label, single_line=True)}{badge}"
            plain_head = f"{opt_word} {sanitize_text(label, single_line=True)}{plain_badge}"
            if visible_width(plain_head) <= theme.inner_width:
                rows.append(theme.row(styled_head))
            else:
                for line in wrap_visible(
                    sanitize_text(label),
                    theme.inner_width,
                    first_prefix=f"{opt_word} ",
                    styled_first_prefix=f"{theme.bold(opt_word)} ",
                    subsequent_indent="  ",
                ):
                    rows.append(theme.row(line))
                if is_rec:
                    rows.append(theme.row(f"  {theme.pill('Recommended', tone='recommended')}"))
            if description:
                for line in wrap_visible(
                    sanitize_text(description),
                    theme.inner_width,
                    first_prefix="    ",
                    subsequent_indent="    ",
                ):
                    rows.append(theme.row(line))

    if recommendation_reason:
        rows.append(theme.border_mid("Recommendation", tone="ok"))
        for line in wrap_visible(sanitize_text(recommendation_reason), theme.inner_width):
            rows.append(theme.row(line))

    rows.append(theme.border_bottom())
    return "\n".join(rows)


def render_card(
    theme: TerminalTheme,
    *,
    title: str,
    tone: str = "info",
    items: Sequence[tuple[str, str, str]] = (),
    body_lines: Sequence[str] = (),
    footer_badge: str | None = None,
    right_badge: str | None = None,
) -> str:
    """Render a framed summary or feedback card with optional status-pill rows.

    ``items`` is a sequence of ``(status_word, tone, description)`` tuples rendered
    with fixed-width semantic pills followed by wrapped descriptions.
    """
    rows: list[str] = [
        theme.border_top(title, tone=tone, right_label=right_badge, right_tone="meta")
    ]

    if items:
        rendered_items: list[tuple[str, str]] = []
        for word, item_tone, desc in items:
            clean_word = sanitize_text(word, single_line=True)
            rendered_items.append((theme.pill(clean_word, tone=item_tone), desc))
        max_pill_w = max(visible_width(p) for p, _ in rendered_items)
        for styled_pill, desc in rendered_items:
            aligned_pill = pad_visible(styled_pill, max_pill_w)
            first_prefix = (" " * max_pill_w) + "  "
            sub_indent = " " * (max_pill_w + 2)
            wrapped = wrap_visible(
                sanitize_text(desc),
                theme.inner_width,
                first_prefix=first_prefix,
                styled_first_prefix=f"{aligned_pill}  ",
                subsequent_indent=sub_indent,
            )
            for line in wrapped:
                rows.append(theme.row(line))

    if items and body_lines:
        rows.append(theme.border_mid())

    for raw_line in body_lines:
        cleaned_line = sanitize_text(raw_line)
        if not cleaned_line.strip():
            rows.append(theme.row(""))
            continue
        if "\n" not in cleaned_line and visible_width(cleaned_line) <= theme.inner_width:
            rows.append(theme.row(cleaned_line))
        else:
            for line in wrap_visible(cleaned_line, theme.inner_width):
                rows.append(theme.row(line))

    rows.append(theme.border_bottom(right_label=footer_badge, right_tone="meta"))
    return "\n".join(rows)


def render_step_feedback(
    theme: TerminalTheme,
    *,
    status: str,
    tone: str,
    label: str,
    detail: str = "",
) -> str:
    """Render a single live feedback line with a colored pill badge."""
    pill = theme.pill(status.upper(), tone=tone)
    clean_label = sanitize_text(label, single_line=True)
    if detail:
        clean_detail = sanitize_text(detail, single_line=True)
        return f"  {pill}  {theme.bold(clean_label)} - {clean_detail}"
    return f"  {pill}  {theme.bold(clean_label)}"
