"""Small terminal toolkit: arrow-key choices, with a numbered list as fallback.

The fallback is used when keys cannot be read one by one: simple terminals
(TERM=dumb), an old Windows console, or `skillseal menu --plain`, which also suits
screen readers. Text from skills must go through text.printable first.
"""

from __future__ import annotations

import os
import sys
from contextlib import contextmanager
from dataclasses import dataclass

from rich.console import Console
from rich.text import Text

plain = False  # set by --plain
_STYLES = {"ok": "green", "warn": "yellow", "bad": "red", "dim": "dim", "title": "bold", "": ""}
_MARKS = {"ok": ("✓", "+"), "warn": ("!", "!"), "bad": ("✗", "x"), "": (" ", " ")}


@dataclass(frozen=True)
class Option:
    label: str
    hint: str = ""


def console() -> Console:
    return Console(file=sys.stdout, highlight=False, markup=False, emoji=False)


def prepare() -> None:
    """Make output safe on every console: unknown characters become '?', never an error."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    if os.name == "nt":
        try:  # older consoles need this switched on before they understand cursor movement
            import ctypes

            kernel = ctypes.windll.kernel32
            handle, mode = kernel.GetStdHandle(-11), ctypes.c_uint32()
            if kernel.GetConsoleMode(handle, ctypes.byref(mode)):
                kernel.SetConsoleMode(handle, mode.value | 4)
        except (AttributeError, OSError):
            pass


def _unicode() -> bool:
    try:
        "✓✗›…".encode(sys.stdout.encoding or "ascii")
        return True
    except (UnicodeEncodeError, LookupError):
        return False


def _keys_available() -> bool:
    if plain or os.environ.get("TERM") == "dumb" or console().legacy_windows:
        return False
    if os.name == "nt":
        return True
    try:
        import termios

        termios.tcgetattr(sys.stdin.fileno())
        return True
    except (ImportError, OSError, ValueError, termios.error):
        return False


def say(text: str = "", style: str = "") -> None:
    console().print(Text(text, style=_STYLES[style]), soft_wrap=not _wraps(text))


def _wraps(text: str) -> bool:
    """Wrap sentences at words, but keep long paths whole so they can be copied."""
    return " " in text.strip() and not any(len(word) > 60 for word in text.split())


def line(kind: str, text: str, detail: str = "") -> None:
    """A status line: mark, text and an optional dimmed detail."""
    mark = _MARKS[kind][0 if _unicode() else 1]
    whole = Text.assemble((f"  {mark} ", _STYLES[kind]), text, (f"  {detail}" if detail else "", "dim"))
    console().print(whole, soft_wrap=not _wraps(whole.plain))


def heading(text: str, detail: str = "") -> None:
    console().print()
    console().print(Text.assemble((text, "bold"), (f"  {detail}" if detail else "", "dim")), soft_wrap=True)


def clear() -> None:
    if _keys_available():
        sys.stdout.write("\x1b[2J\x1b[H")
        sys.stdout.flush()


def pause() -> None:
    """Let the user read a result before the start screen replaces it."""
    if _keys_available():
        console().print()
        input("Press Enter to continue ")


# --- keys -----------------------------------------------------------------------

@contextmanager
def _raw_keys():
    if os.name == "nt":
        yield _windows_key
        return
    import termios
    import tty

    fd = sys.stdin.fileno()
    before = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)  # Ctrl+C keeps working
        yield lambda: _posix_key(fd)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, before)


def _posix_key(fd: int) -> str:
    import termios

    first = os.read(fd, 1)
    if not first:
        raise EOFError
    if first != b"\x1b":
        return {b"\r": "enter", b"\n": "enter", b"\x04": "back"}.get(first, first.decode(errors="ignore"))
    # An arrow key sends more bytes at once; the Escape key does not. Wait 0.1 s to tell them apart.
    settings = termios.tcgetattr(fd)
    waiting = [*settings[:6], list(settings[6])]
    waiting[6][termios.VMIN], waiting[6][termios.VTIME] = 0, 1
    termios.tcsetattr(fd, termios.TCSANOW, waiting)
    try:
        kind = os.read(fd, 1)
        if not kind:
            return "back"
        if kind not in (b"[", b"O"):
            return ""
        # Read exactly one key: the next key press may already be waiting behind it.
        last = os.read(fd, 1)
        while last and not 0x40 <= last[0] <= 0x7E:
            last = os.read(fd, 1)
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, settings)
    return {b"A": "up", b"B": "down", b"D": "back"}.get(last, "")


def _windows_key() -> str:
    import msvcrt

    key = msvcrt.getwch()
    if key in ("\x00", "\xe0"):
        return {"H": "up", "P": "down", "K": "back"}.get(msvcrt.getwch(), "")
    if key == "\x03":
        raise KeyboardInterrupt
    return {"\r": "enter", "\n": "enter", "\x1b": "back", "\x1a": "back"}.get(key, key)


# --- choices ----------------------------------------------------------------------

def select(title: str, options: list[Option], default: int | None = 0, back: str = "Back") -> int | None:
    """Index of the chosen option, or None for back. Enter picks the default (None: back)."""
    if default is None:
        default = len(options)
    console().print()
    if title:
        say(title, "title")
    return _select_keys(options, default, back) if _keys_available() else _select_numbers(options, default, back)


def _select_numbers(options: list[Option], default: int, back: str) -> int | None:
    for number, option in enumerate(options, start=1):
        console().print(Text.assemble(f"  {number}. {option.label}", (f"  ({option.hint})" if option.hint else "", "dim")),
                        soft_wrap=True)
    console().print(f"  0. {back}")
    while True:
        enter = default + 1 if default < len(options) else 0
        answer = input(f"Choose a number [{enter}]: ").strip() or str(enter)
        if answer == "0":
            return None
        if answer.isascii() and answer.isdecimal() and 1 <= int(answer) <= len(options):
            return int(answer) - 1
        console().print(f"Enter a number from 0 to {len(options)}, or press Enter for {enter}.")


def _select_keys(options: list[Option], default: int, back: str) -> int | None:
    rows = [*options, Option(back)]
    current, top, out = default, 0, console()
    answer: int | None = None
    height = min(len(rows), max(4, out.height - 8))
    pointer = "›" if _unicode() else ">"

    def draw() -> None:
        for index in range(top, top + height):
            option, chosen = rows[index], index == current
            more = (index == top and top > 0) or (index == top + height - 1 and top + height < len(rows))
            text = Text.assemble((f"{pointer if chosen else ' '} ", "bold cyan"), (option.label, "bold cyan" if chosen else ""),
                                 (f"  {option.hint}" if option.hint else "", "dim"), ("  (more)" if more else "", "dim"))
            sys.stdout.write("\x1b[2K")
            out.print(text, no_wrap=True, overflow="ellipsis", crop=True)
        out.print("  Arrow keys to move, Enter to choose", style="dim", end="", no_wrap=True, overflow="crop")
        sys.stdout.flush()

    sys.stdout.write("\x1b[?25l")
    try:
        with _raw_keys() as read:
            draw()
            while True:
                key = read()
                if key in ("up", "k"):
                    current = (current - 1) % len(rows)
                elif key in ("down", "j", "\t"):
                    current = (current + 1) % len(rows)
                elif key.isascii() and key.isdecimal() and 1 <= int(key) <= len(options):
                    current = int(key) - 1
                elif key in ("back", "q"):
                    return None
                elif key == "enter":
                    answer = None if current == len(options) else current
                    return answer
                else:
                    continue
                top = min(max(top, current - height + 1), current)
                sys.stdout.write(f"\r\x1b[{height}A")
                draw()
    finally:
        # Replace the list by the answer, so a finished question takes one line.
        sys.stdout.write(f"\r\x1b[{height}A\x1b[J\x1b[?25h")
        chosen = rows[len(options) if answer is None else answer].label
        out.print(Text(f"{pointer} {chosen}", style="cyan"), no_wrap=True, overflow="ellipsis", crop=True)
        sys.stdout.flush()


def confirm(question: str, yes: str, no: str = "No, go back", default: bool = False) -> bool:
    return select(question, [Option(yes)], 0 if default else None, no) == 0


def checklist(title: str, labels: list[str], chosen: set[int]) -> set[int] | None:
    """Turn items on and off, then continue. None means back."""
    chosen = set(chosen)
    position = len(labels)
    while True:
        marks = ("[x]", "[ ]")
        options = [Option(f"{marks[0] if i in chosen else marks[1]} {label}") for i, label in enumerate(labels)]
        options.append(Option("Continue", f"{len(chosen)} selected"))
        picked = select(title, options, position)
        if picked is None:
            return None
        if picked == len(labels):
            if chosen:
                return chosen
            say("Select at least one.", "warn")
            continue
        chosen ^= {picked}
        position = len(labels)


def read_lines(title: str, lines: list[str]) -> None:
    """Show text one screen at a time."""
    heading(title)
    size = max(10, console().height - 4)
    for start in range(0, len(lines), size):
        for text in lines[start:start + size]:
            console().print(Text(text), soft_wrap=True)
        if start + size < len(lines):
            if input(f"-- {min(start + size, len(lines))} of {len(lines)} lines. Enter for more, q to stop: ").strip().lower() == "q":
                return
