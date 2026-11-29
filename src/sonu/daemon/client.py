"""The thin client: `sonu <request>` hands the request to the running daemon.

Standard library only, so it starts in a few hundredths of a second (the full CLI takes ~0.5 s to
import). If the daemon isn't running, or the request needs something only the full CLI does
(``--deep``, ``--model``), :func:`try_run` returns None and the CLI runs the request itself.
"""

from __future__ import annotations

import difflib
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from typing import Any, TextIO

from sonu.daemon.protocol import ENV_KEYS, decode, encode, socket_path

CONNECT_TIMEOUT_S = 0.3
_COMMANDS = {
    "ask",
    "prompt",
    "eval",
    "doctor",
    "config",
    "settings",
    "control",
    "memory",
    "conversations",
    "audit",
    "desktop",
    "daemon",
    "voice",
    "journal",
    "mcp",
    "browser",
    "on",
    "off",
}
# What each command group does (checked against the real CLI in the tests): `sonu setting preset` is a typo
# for `sonu settings preset`, not a request to plan.
_SUBCOMMANDS = {
    "settings": {"key", "list", "models", "preset", "providers", "set"},
    "config": {"init", "path", "show"},
    "memory": {"forget", "list"},
    "conversations": {"forget", "list"},
    "audit": {"path", "tail", "verify"},
    "desktop": {"events", "monitors", "windows", "workspaces"},
    "daemon": {"install", "run", "status", "uninstall"},
    "voice": {"bench", "check", "setup", "status", "test", "train-wake"},
    "journal": {"forget", "path", "pause", "resume", "show"},
    "mcp": {"check", "serve", "setup", "tools"},
    "browser": {"host", "install", "status", "uninstall"},
}
_FLAGS = {"--dry-run", "--json", "--notify", "-v", "-vv", "-vvv", "--verbose"}
_COLOURS = {
    "done": "32",
    "planned": "34",
    "partial": "33",
    "unverified": "33",
    "declined": "33",
    "needs-input": "36",
}
SUCCESS = {"done", "planned", "reply", "ask"}  # exit 0, as the CLI (ask_cmd.SUCCESS_STATUSES)


def parse(argv: list[str]) -> dict[str, Any] | None:
    """`sonu [--dry-run] [--json] [--notify] [--confirm X] <request…>` → options; None: not for us."""
    options: dict[str, Any] = {
        "type": "request",
        "dry_run": False,
        "json": False,
        "notify": False,
        "confirm": "auto",
    }
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg in _FLAGS:
            key = arg.lstrip("-").replace("-", "_")
            if key in options:
                options[key] = True
        elif arg == "--confirm" and index + 1 < len(argv):
            options["confirm"] = argv[index + 1]
            index += 1
        elif arg.startswith("--confirm="):
            options["confirm"] = arg.partition("=")[2]
        elif arg.startswith("-"):
            return None  # --deep, --model, --help …: the full CLI handles those
        else:
            break
        index += 1
    words = argv[index:]
    if words == ["listen"]:  # push-to-talk: the SONU key runs `sonu listen`
        options["type"] = "listen"
        words = []
    elif not words or words[0] in _COMMANDS:
        return None
    if options["confirm"] not in ("auto", "terminal", "gui", "never"):
        return None
    if options["confirm"] == "auto":
        options["confirm"] = "terminal" if sys.stdin.isatty() else "gui"
    options["text"] = " ".join(words)
    return options


def _singular(word: str) -> str:
    return word[:-3] + "y" if word.endswith("ies") else word.rstrip("s")


def mistyped_command(words: list[str]) -> str | None:
    """`sonu setting preset` → "sonu settings preset": the first word is a near miss of a command group
    (setting, memories, journals) and the second is one of that group's own subcommands. Found on real
    hardware: it went to the planner as a request. Everyday sentences ("setting up my editor") don't match:
    the second word must be a subcommand, so a request is never taken for a typo."""
    if len(words) < 2 or words[0] in _COMMANDS:
        return None
    first = words[0].lower()
    for group, subcommands in _SUBCOMMANDS.items():
        near = (
            _singular(first) == _singular(group)
            or difflib.SequenceMatcher(None, first, group).ratio() >= 0.85
        )
        if near and words[1].lower() in subcommands:
            return f"sonu {group} {' '.join(words[1:])}"
    return None


class Notice:
    """One desktop notification, updated in place (``notify-send -p`` / ``--replace-id``).

    Found on the laptop: the SONU key runs `sonu listen` with no terminal, so nothing showed that
    SONU was listening, what it heard, or what it did.
    """

    def __init__(self, program: str | None = None) -> None:
        self.program = program if program is not None else shutil.which("notify-send")
        self.id = ""

    def show(self, title: str, body: str = "", *, seconds: float = 8.0, limit: int = 300) -> None:
        if not self.program:
            return
        argv = [self.program, "--app-name=SONU", "--transient", "-p", f"--expire-time={int(seconds * 1000)}"]
        if self.id:
            argv.append(f"--replace-id={self.id}")
        try:  # "--": the heard words can never be read as a flag
            done = subprocess.run(
                [*argv, "--", title, body[:limit]], capture_output=True, text=True, timeout=2, check=False
            )
        except (OSError, subprocess.TimeoutExpired):
            return
        if done.stdout.strip().isdigit():
            self.id = done.stdout.strip()


class Progress:
    """A spoken request on the desktop (no terminal): one notification, updated as it goes —
    listening → what was heard → the result. Used by the key's client and by "Hey Sonu" in sonud."""

    def __init__(self, notice: Notice) -> None:
        self.notice = notice
        self.lines: list[str] = []  # the step lines so far

    def update(self, message: dict[str, Any]) -> None:
        kind = message.get("type")
        if kind == "listening" and message.get("follow_up"):
            said = "\n".join(self.lines[-2:]) if self.lines else ""
            self.notice.show("🎙 Still listening…", said or "Anything else? (“thanks” to finish)", seconds=20)
        elif kind == "listening":
            self.notice.show("🎙 Listening…", "Say what you need", seconds=20)
        elif kind == "heard":
            self.lines = []
            self.notice.show(f"You: {message.get('text') or '(nothing)'}", "Working on it…", seconds=30)
        elif kind == "step":
            self.lines.append(str(message.get("line", "")))
        elif kind == "error":
            self.notice.show("SONU", f"✖ {message.get('message')}")
        elif kind == "show":  # long text to read before answering, kept up longer
            self.notice.show(
                str(message.get("title", "SONU")), str(message.get("text", "")), seconds=90, limit=2000
            )
        elif kind == "final":
            self.lines = [*self.lines, *message.get("before_headline", []), message.get("headline") or ""]
            self.lines = [line for line in self.lines if line]
            if self.lines:
                self.notice.show("SONU", "\n".join(self.lines))


def _style(text: str, code: str, out: TextIO) -> str:
    return f"\033[{code}m{text}\033[0m" if out.isatty() else text


def _show(message: dict[str, Any], out: TextIO) -> None:
    out.write(f"{_style('┌─ ' + str(message.get('title', '')), '2', out)}\n{message.get('text', '')}\n")
    out.write(_style("└─", "2", out) + "\n")


def _ask_yes_no(message: dict[str, Any], out: TextIO) -> bool:
    if message.get("details"):
        _show({"title": "", "text": message["details"]}, out)
    risk = message.get("risk", "")
    out.write(
        f"{_style('?', '33', out)} {message.get('description')} ({risk} risk: {message.get('reason')})\n"
    )
    try:
        answer = input("  Allow it? [y/N] ")
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes")


def _ask_choice(message: dict[str, Any], out: TextIO) -> str | None:
    options = message.get("options", [])
    out.write(f"{_style('?', '36', out)} {message.get('title')}\n")
    for number, (label, _) in enumerate(options, 1):
        out.write(f"  {number}. {label}\n")
    try:
        answer = input("  Number (Enter to cancel): ").strip()
    except EOFError:
        return None
    if answer.isdigit() and 1 <= int(answer) <= len(options):
        return str(options[int(answer) - 1][1])
    return None


def try_run(argv: list[str], out: TextIO = sys.stdout, notice: Notice | None = None) -> int | None:
    """Run the request through the daemon; the exit code, or None if the full CLI should do it."""
    options = parse(argv)
    if options is None:
        return None
    if notice is None and options["type"] == "listen" and not out.isatty():
        notice = Notice()  # started from the SONU key: show it on the desktop
    if options["type"] == "request" and (meant := mistyped_command(options["text"].split())) is not None:
        print(
            f"✖ That isn't a command — did you mean `{meant}`? (Nothing was sent to SONU.)", file=sys.stderr
        )
        return 2
    path = socket_path()
    if not path.exists():
        return None
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(CONNECT_TIMEOUT_S)
    try:
        conn.connect(str(path))
    except OSError:
        conn.close()
        return None  # a stale socket: the daemon isn't running
    conn.settimeout(None)
    as_json = options["json"]
    request = {
        "type": "request",
        **options,
        "env": {key: os.environ[key] for key in ENV_KEYS if key in os.environ},
    }
    progress = Progress(notice) if notice is not None else None
    code: int | None = None
    with conn, conn.makefile("rb") as reader:
        conn.sendall(encode(request))
        # Found on real hardware: "plan in 1.1 s" read as the whole wait, when the answer took ~3 s. The
        # whole time is shown with the result: from the request (by voice: from when SONU heard you).
        started = time.monotonic()
        for raw in reader:
            message = decode(raw)
            kind = message["type"]
            if kind == "hud":  # SONU's HUD shows this request: no notification as well (D80)
                progress = None
                continue
            if progress is not None:
                progress.update(message)
            if kind == "plan" and message.get("fallback") and not as_json:
                out.write(_style(f"⚠ {message['fallback']}", "33", out) + "\n")
            if kind == "plan" and message.get("kind") == "steps" and not as_json:
                steps = message["steps"]
                out.write(
                    _style(
                        f"plan by {message['model']} in {message['duration_s']:.1f}s · {steps} step"
                        f"{'s' if steps != 1 else ''}",
                        "2",
                        out,
                    )
                    + "\n"
                )
            elif kind == "listening" and not as_json:
                still = (
                    "🎙 Still listening… (“thanks” to finish)" if message.get("follow_up") else "🎙 Listening…"
                )
                out.write(_style(still, "36", out) + "\n")
            elif kind == "heard" and not as_json:
                started = time.monotonic()  # by voice: from when SONU had heard you
                out.write(_style(f"You: {message['text'] or '(nothing)'}", "2", out) + "\n")
            elif kind == "show" and not as_json:
                _show(message, out)
            elif kind == "step" and not as_json:
                out.write(message["line"] + "\n")
            elif kind == "confirm":
                conn.sendall(
                    encode({"type": "answer", "id": message["id"], "value": _ask_yes_no(message, out)})
                )
            elif kind == "choose":
                conn.sendall(
                    encode({"type": "answer", "id": message["id"], "value": _ask_choice(message, out)})
                )
            elif kind == "error":
                out.write(_style(f"✖ {message['message']}", "31", out) + "\n")
                return 1
            elif kind == "final":
                if as_json:
                    out.write(json.dumps(message["report"], indent=2, ensure_ascii=False) + "\n")
                else:
                    for line in message.get("before_headline", []):
                        out.write(line + "\n")
                    headline = message.get("headline")
                    if headline:
                        took = _style(f" · {time.monotonic() - started:.1f} s", "2", out)
                        out.write(_style(headline, _COLOURS.get(message["status"], "31"), out) + took + "\n")
                out.flush()
                if message.get("report"):  # a quiet end (silence after a follow-up) keeps the last code
                    code = 0 if message["status"] in SUCCESS else 1
                if not message.get("more"):  # "more": SONU keeps listening for a follow-up
                    return code if code is not None else 0
            out.flush()
    if code is not None:
        return code
    out.write(_style("✖ The SONU daemon stopped before answering", "31", out) + "\n")
    return 1


def ask_reload() -> bool | None:
    """Ask sonud to restart for new settings (it waits for a running request). None: it isn't running;
    True: it's busy and will restart after the request."""
    path = socket_path()
    if not path.exists():
        return None
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(CONNECT_TIMEOUT_S)
    try:
        conn.connect(str(path))
        with conn, conn.makefile("rb") as reader:
            conn.sendall(encode({"type": "reload"}))
            reply = decode(reader.readline())
    except (OSError, ValueError):
        return None
    return bool(reply.get("busy"))
