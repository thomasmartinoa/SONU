"""Copying to the clipboard by voice (D76): "copy the path of my invoice", "copy my kestrel lake photo", "copy
my last screenshot", "copy this page's link", "copy hello world".

What's copied comes from somewhere SONU reads itself — a file found from the user's words, the newest
screenshot, the address of the page in front (SONU's browser extension), or the user's own words — never
from a model. It stays on the laptop (``wl-copy``); file names and addresses are private results. Done when
the clipboard reads back as what was copied.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from sonu.desktop.hyprland.errors import HyprlandError
from sonu.desktop.hyprland.models import Window
from sonu.system.commands import CommandError, ProgramMissing
from sonu.tools.base import Effect, Prepared, Risk, StepStatus, Tool, ToolOutcome
from sonu.tools.browser_tools import _closed, _in_front, _tabs
from sonu.tools.context import ToolContext
from sonu.tools.file_change_tools import _ask, find_sources, protected
from sonu.tools.file_tools import home_relative, newest_file
from sonu.tools.grounding import not_own_words
from sonu.tools.screen_tools import SETTLE_S, _picture, _show, sonus_own
from sonu.tools.targets import WindowTarget, find_windows
from sonu.verify.checks import Check
from sonu.world.snapshot import WorldSnapshot

MAX_TEXT_FILE = 1_000_000  # bytes: a text file bigger than this is copied as its path instead
MAX_PICTURE = 50_000_000
SOURCE = "src:"
What = Literal["path", "file", "screenshot", "link", "text"]


# "copy" anywhere in the request (found on the laptop: "can you copy the path of resume pdf and open claude
# code in dev works" found no name — only a request starting with "copy" did).
_COPY_OF = re.compile(
    r"\bcopy\s+(?:the\s+)?(?:(?:full\s+)?(?:path|location)\s+(?:of|to|for)\s+)?(.+)$",
    re.I,
)
_TO_CLIPBOARD = re.compile(r"\s+(?:to|onto|into)\s+(?:the|my)\s+clipboard$", re.I)


# A next step after the copy: "… then paste it somewhere", "… and paste it in kitty" (found on the laptop: the
# name became "parking notes then paste it in somewhere"). A plain "and" stays: "copy salt and pepper".
_NEXT_STEP = re.compile(r"\s*,?\s+(?:and\s+then|then|and\s+(?=(?:paste|put|send|open|show|type)\b)).*$", re.I)


def _name_said(request: str) -> str | None:
    """ "can you copy the path of my invoice and open kitty" → "my invoice"."""
    said = _COPY_OF.search(" ".join(request.split()))
    if not said:
        return None
    name = _NEXT_STEP.sub("", said.group(1)).rstrip(" .!?")
    return _TO_CLIPBOARD.sub("", name) or None


class CopyArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    what: What = Field(
        description=(
            "path: a file's location; file: a picture's or text file's contents; screenshot: the newest one; "
            "link: the address of the web page in front; text: the user's own words"
        )
    )
    name: str | None = Field(
        default=None, max_length=160, description="for path / file: the user's words for it"
    )
    text: str | None = Field(default=None, max_length=2000, description="for text: exactly the user's words")


class CopyToClipboard(Tool):
    name = "clipboard.copy"
    description = (
        "Copy to the clipboard: a file's path, a picture or text file, the newest screenshot, the web page's "
        "link, or the user's own words."
    )
    risk = Risk.LOW  # it replaces what was copied before
    effects = frozenset({Effect.SETTINGS_CHANGE})
    Args = CopyArgs
    grounded = ("name", "text")

    async def prepare(
        self, args: BaseModel, ctx: ToolContext, snapshot: WorldSnapshot, *, choice: str | None = None
    ) -> Prepared | ToolOutcome:
        a = cast(CopyArgs, args)
        if problem := not_own_words(ctx, a.name, a.text):
            return problem
        if not ctx.system.available("wl-copy"):
            return ToolOutcome(StepStatus.FAILED, "wl-copy isn't installed (sudo pacman -S wl-clipboard)")
        home = ctx.system.home
        if a.what == "text":
            # Found on the laptop (dry run): "copy hello from sonu" was planned with no text.
            text = a.text or _name_said(ctx.request_text)
            if not text:
                return ToolOutcome(StepStatus.FAILED, "What should I copy? Say the words")
            return Prepared(f"Copy “{text}”", (text.encode(), "text/plain;charset=utf-8", text, "your words"))
        if a.what == "link":
            found = await _tabs(ctx, None)
            if isinstance(found, ToolOutcome):
                return found
            tabs = _in_front(found.tabs, snapshot)
            if len(tabs) != 1 or _closed(tabs[0]):
                return ToolOutcome(StepStatus.FAILED, "Which page? Bring its window to the front first")
            url = tabs[0].url
            return Prepared(
                f"Copy the link of the page in {tabs[0].browser}",
                (url.encode(), "text/plain", url, "the link"),
            )
        if a.what == "screenshot":
            folder = ctx.system.screenshot_dir()
            shot = newest_file(folder) if folder and folder.is_dir() else None
            if shot is None:
                return ToolOutcome(StepStatus.FAILED, "There's no screenshot to copy")
            return await _file_contents(ctx, shot, "the newest screenshot")
        # Found in the evals (v37): "copy the path of my invoice" was planned as files.find, then a copy with
        # no name. The file the user's words name decides.
        name = a.name or _name_said(ctx.request_text)
        if not name:
            return ToolOutcome(StepStatus.FAILED, "Which file? Say its name")
        if choice and choice.startswith(SOURCE):
            sources = [Path(choice.removeprefix(SOURCE))]
        else:
            sources = await asyncio.to_thread(
                find_sources, name, ctx.request_text, home, ctx.system.screenshot_dir()
            )
        if not sources:
            return ToolOutcome(StepStatus.FAILED, f"There's no file or folder called '{name}' in your home")
        if len(sources) > 1:
            return _ask(f"'{name}'", sources, home, SOURCE)
        source = sources[0]
        if a.what == "path":
            path = str(source)
            label = f"the path of '{source.name}' ({home_relative(source.parent, home)})"
            return Prepared(f"Copy {label}", (path.encode(), "text/plain", path, label))
        if (why := protected(source, home)) and why.startswith("hidden"):
            return ToolOutcome(StepStatus.FAILED, f"SONU won't copy '{source.name}': {why}")
        return await _file_contents(ctx, source, f"'{source.name}'")

    async def execute(self, prepared: Prepared, ctx: ToolContext) -> ToolOutcome:
        data, mime, expected, label = cast("tuple[bytes, str, str | None, str]", prepared.payload)
        try:
            await ctx.system.copy(data, mime)
            if expected is None:  # a picture: its type is on the clipboard
                copied = mime in await ctx.system.clipboard_types()
            else:
                copied = (await ctx.system.clipboard_text() or "").strip() == expected.strip()
        except (CommandError, ProgramMissing) as exc:
            return ToolOutcome(StepStatus.FAILED, f"Couldn't copy {label}: {exc}")
        check = Check("the clipboard has it", copied)
        if not copied:
            return ToolOutcome(
                StepStatus.FAILED, f"The clipboard doesn't have {label}", (check,), private=True
            )
        return ToolOutcome(StepStatus.DONE, f"Copied {label}", (check,), private=True)


def _size(file: Path) -> int | None:
    """The file's size; None for a folder."""
    return None if file.is_dir() else file.stat().st_size


async def _file_contents(ctx: ToolContext, file: Path, label: str) -> Prepared | ToolOutcome:
    """A picture as a picture, a text file as text; anything else: its path is what can be copied."""
    size = await asyncio.to_thread(_size, file)
    if size is None:
        return ToolOutcome(StepStatus.FAILED, f"{label} is a folder — SONU can copy its path")
    try:
        mime = await ctx.system.mime_type(file) if ctx.system.available("xdg-mime") else None
    except CommandError:
        mime = None
    if mime and mime.startswith("image/") and size <= MAX_PICTURE:
        data = await asyncio.to_thread(file.read_bytes)
        return Prepared(f"Copy {label} (the picture)", (data, mime, None, label))
    if mime and mime.startswith("text/") and size <= MAX_TEXT_FILE:
        data = await asyncio.to_thread(file.read_bytes)
        try:
            text = data.decode()
        except UnicodeDecodeError:
            text = None
        if text is not None:
            return Prepared(
                f"Copy the text of {label}", (data, "text/plain;charset=utf-8", text, f"the text of {label}")
            )
    return ToolOutcome(
        StepStatus.FAILED, f"SONU copies pictures and text files; for {label} it can copy its path instead"
    )


# ---------------------------------------------------------------------------- clipboard.paste
# A terminal pastes with Ctrl+Shift+V (Ctrl+V is a control character there); everything else with Ctrl+V.
_TERMINALS = frozenset(
    {"kitty", "foot", "footclient", "alacritty", "wezterm", "org.wezfurlong.wezterm", "konsole", "xterm"}
)


class PasteArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    window: WindowTarget | None = Field(
        default=None, description="the app's window to paste into; none: the focused one"
    )


class PasteClipboard(Tool):
    name = "clipboard.paste"
    description = (
        "Paste what is on the clipboard into an app (the window the user names, else the focused one) with "
        "its paste shortcut — after clipboard.copy: 'copy the path of X then paste it in kitty'. Never types "
        "anything of its own and never presses Enter."
    )
    risk = Risk.HIGH  # keys go to wherever the focus is, with whatever was copied: always shown and asked
    effects = frozenset({Effect.UI_INPUT})
    Args = PasteArgs

    async def prepare(
        self, args: BaseModel, ctx: ToolContext, snapshot: WorldSnapshot, *, choice: str | None = None
    ) -> Prepared | ToolOutcome:
        a = cast(PasteArgs, args)
        if not ctx.which("wtype"):
            return ToolOutcome(StepStatus.FAILED, "wtype isn't installed (it presses the paste keys)")
        opened = [w for a_ in reversed(ctx.task_windows) for w in snapshot.windows if w.address == a_]
        into_new = a.window is None or (a.window.focused and not a.window.app)
        if into_new and not opened and ctx.task_would_open:
            # A dry run of "open kitty and paste it": the window this request would open, not the focused one.
            return Prepared(f"Paste the clipboard into the window from “{ctx.task_would_open[-1]}”", None)
        if opened and into_new:
            window = opened[0]
        else:
            match = find_windows(a.window or WindowTarget(focused=True), snapshot, ctx)
            if match.problem or not match.windows:
                return ToolOutcome(
                    StepStatus.FAILED, f"Can't paste there: {match.problem or 'no such window'}"
                )
            window = match.windows[0]
        if refused := sonus_own(window):
            return refused
        return Prepared(
            f"Paste the clipboard into {window.window_class}",
            window,
            spoken=f"paste what's copied into {window.window_class}",
        )

    async def execute(self, prepared: Prepared, ctx: ToolContext) -> ToolOutcome:
        window = cast("Window", prepared.payload)
        try:
            text = await ctx.system.clipboard_text()
        except (CommandError, ProgramMissing) as exc:
            return ToolOutcome(StepStatus.FAILED, f"Couldn't read the clipboard: {exc}")
        if not text:
            return ToolOutcome(
                StepStatus.FAILED, "There's nothing to paste — the clipboard is empty or isn't text"
            )
        shown = await _show(ctx, window)
        if isinstance(shown, ToolOutcome):
            return shown
        keys: tuple[str, ...] = ("-M", "ctrl", "-k", "v", "-m", "ctrl")
        if shown.window_class.lower() in _TERMINALS:
            keys = ("-M", "ctrl", "-M", "shift", "-k", "v", "-m", "shift", "-m", "ctrl")
        try:
            await ctx.desktop.focus(shown)
            snapshot = await ctx.desktop.snapshot()
            # Keys go to the focused window: checked right before pressing them (D58).
            if snapshot.active_address != shown.address:
                return ToolOutcome(StepStatus.FAILED, f"{window.window_class} isn't focused — nothing pasted")
            before = await _picture(ctx, shown)
            pressed = await ctx.system.runner.run(("wtype", *keys), timeout_s=10.0)
            if not pressed.ok:
                raise CommandError(pressed.problem())
            await asyncio.sleep(SETTLE_S)
            after = await _picture(ctx, shown)
        except (HyprlandError, CommandError, ProgramMissing, OSError) as exc:
            return ToolOutcome(StepStatus.FAILED, f"Couldn't paste: {exc}")
        check = Check("the window changed", after != before)
        if not check.passed:
            return ToolOutcome(
                StepStatus.UNVERIFIED,
                f"Pressed paste in {window.window_class}, but nothing changed on screen",
                (check,),
                private=True,
            )
        return ToolOutcome(
            StepStatus.DONE, f"Pasted the clipboard into {window.window_class}", (check,), private=True
        )


CLIPBOARD_TOOLS: tuple[Tool, ...] = (CopyToClipboard(), PasteClipboard())
