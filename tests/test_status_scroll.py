"""`dop status` scrolls a live frame that is taller than the terminal."""

from __future__ import annotations

import os

import pytest
from rich.console import Console

from dopflow.status_scroll import ScrollView, read_key


def _render(view: ScrollView, height: int) -> list[str]:
    console = Console(width=60, height=height, force_terminal=True, color_system=None)
    with console.capture() as cap:
        console.print(view, end="")
    return cap.get().splitlines()


def _frame(n: int) -> str:
    return "\n".join(f"line {i}" for i in range(1, n + 1))


def test_short_frame_shows_whole_without_hint() -> None:
    lines = _render(ScrollView(_frame(3)), height=10)
    assert [ln.strip() for ln in lines] == ["line 1", "line 2", "line 3"]


def test_tall_frame_is_cropped_with_hint() -> None:
    lines = _render(ScrollView(_frame(30)), height=10)
    assert len(lines) == 10
    assert lines[0].strip() == "line 1"
    assert lines[8].strip() == "line 9"
    assert "lines 1-9 of 30" in lines[9]


@pytest.mark.parametrize(
    ("commands", "first", "span"),
    [
        (["down", "down"], "line 3", "3-11"),
        (["pgdn"], "line 9", "9-17"),
        (["end"], "line 22", "22-30"),
        (["end", "pgup"], "line 14", "14-22"),
        (["up"], "line 1", "1-9"),
        (["end", "home"], "line 1", "1-9"),
        (["end", "down", "down"], "line 22", "22-30"),
    ],
)
def test_scroll_commands(commands: list[str], first: str, span: str) -> None:
    view = ScrollView(_frame(30))
    _render(view, height=10)
    for command in commands:
        view.scroll(command)
    lines = _render(view, height=10)
    assert lines[0].strip() == first
    assert f"lines {span} of 30" in lines[-1]


def test_offset_clamps_when_the_frame_shrinks() -> None:
    view = ScrollView(_frame(30))
    _render(view, height=10)
    view.scroll("end")
    view.frame = _frame(12)
    lines = _render(view, height=10)
    assert lines[0].strip() == "line 4"
    view.frame = _frame(5)
    assert _render(view, height=10)[0].strip() == "line 1"


@pytest.mark.parametrize(
    ("data", "command"),
    [
        (b"\x1b[A", "up"),
        (b"\x1b[B", "down"),
        (b"\x1b[5~", "pgup"),
        (b"\x1b[6~", "pgdn"),
        (b"\x1b[H", "home"),
        (b"\x1b[F", "end"),
        (b"j", "down"),
        (b"d", "toggle_done"),
        (b"u", "toggle_unfinished"),
        (b"t", "toggle_tail"),
        (b"e", "toggle_events"),
        (b"s", "toggle_stop"),
        (b"q", "quit"),
        (b"x", None),
    ],
)
def test_read_key_maps_sequences(data: bytes, command: str | None) -> None:
    r, w = os.pipe()
    try:
        os.write(w, data)
        assert read_key(r, 0.5) == command
    finally:
        os.close(r)
        os.close(w)


def test_short_frame_with_footer_anchors_footer_at_bottom() -> None:
    lines = _render(ScrollView(_frame(3), footer="[d] done:off · q quit"), height=6)
    assert len(lines) == 6
    assert lines[0].strip() == "line 1"
    assert lines[2].strip() == "line 3"
    assert lines[5].strip() == "[d] done:off · q quit"


def test_tall_frame_with_footer_combines_span_and_footer() -> None:
    lines = _render(ScrollView(_frame(30), footer="[d] done:off · q quit"), height=10)
    assert len(lines) == 10
    assert "lines 1-9 of 30 · [d] done:off · q quit" in lines[9]


def test_read_key_times_out_and_ctrl_c_interrupts() -> None:
    r, w = os.pipe()
    try:
        assert read_key(r, 0.01) is None
        os.write(w, b"\x03")
        with pytest.raises(KeyboardInterrupt):
            read_key(r, 0.5)
    finally:
        os.close(r)
        os.close(w)
