"""`sonud`: SONU kept running, so a request costs planning time only.

* Built once: the Ollama client and planner (the model stays loaded while the daemon runs — no
  6-second cold start), the policy, the audit log, the tools. Per request it refreshes what can
  change: the Hyprland instance (from the client's environment, so a new login works), the app
  catalog and the rice's defaults.
* One request at a time. Questions (confirmations, "which one?") go back to the client that asked,
  or to the rofi/fuzzel picker when it has no terminal; if the client goes away (Ctrl+C), the
  request is cancelled — like the CLI's own Ctrl+C.
* Private socket: ``$XDG_RUNTIME_DIR/sonu/sonud.sock`` (directory 0700, socket 0600), and every
  connection's peer must be the same user (SO_PEERCRED). The client's process id comes from the
  kernel, so SONU finds the terminal a request was typed in, as the CLI does.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
import os
import re
import socket
import sqlite3
import struct
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from datetime import time as dt_time
from pathlib import Path
from typing import Any, cast

import httpx

from sonu.audit.log import AuditError, AuditLog
from sonu.browser.host import socket_folder
from sonu.config.paths import SonuPaths
from sonu.config.settings import Settings
from sonu.core.engine import ConfirmRequest, Engine, Observer
from sonu.core.heads_up import HeadsUp, Watch, busy, in_quiet_hours
from sonu.core.journal import FocusTracker
from sonu.core.notifications import NotificationLog
from sonu.core.notifications import watch as watch_notifications
from sonu.core.planning import Plan, PlanningError
from sonu.core.report import ICONS, StepRecord, TaskReport
from sonu.daemon.client import Notice, Progress
from sonu.daemon.protocol import ENV_KEYS, decode, encode, socket_path
from sonu.desktop.apps.catalog import AppCatalog
from sonu.desktop.apps.resolver import AppResolver
from sonu.desktop.hyprland.desktop import HyprlandDesktop
from sonu.desktop.hyprland.errors import HyprlandError, HyprlandNotFound
from sonu.desktop.hyprland.events import stream_events
from sonu.desktop.hyprland.instance import HyprlandInstance, discover_instance
from sonu.desktop.hyprland.ipc import HyprlandClient
from sonu.integrations.browser import Browsers
from sonu.integrations.hypr_theme import detect_hypr_theme
from sonu.integrations.mpv import SonuPlayer, music_folder
from sonu.integrations.research import WebAccess
from sonu.llm.ollama import OllamaClient, OllamaError
from sonu.mcp.outside import OutsideServers
from sonu.policy.engine import Policy
from sonu.runtime import (
    app_aliases,
    assistant_parts,
    load_layouts,
    load_memory,
    model_parts,
    open_journal,
    open_talks,
    outside_tools,
)
from sonu.system import SystemControl
from sonu.tools.base import Choices, Risk, StepStatus
from sonu.tools.briefing_tools import brief
from sonu.tools.context import ToolContext
from sonu.tools.registry import ToolRegistry
from sonu.ui.desktop_ui import Picker
from sonu.ui.hud import Hud, hud_chooser, hud_confirmer, hud_folder
from sonu.voice.audio import RECORD_ARGV, Endpointing
from sonu.voice.choosing import Picked, hint_for, pick, spoken_list
from sonu.voice.cloud_ears import CloudHearingError, request_ears, second_opinion_ears
from sonu.voice.cloud_voice import cloud_voice
from sonu.voice.echo import SINK as ECHO_SINK
from sonu.voice.echo import EchoCanceller
from sonu.voice.engines import (
    KokoroVoice,
    VoiceUnavailable,
    WhisperEars,
    missing_files,
    silero_detector,
    voice_dir,
    voice_installed,
)
from sonu.voice.interrupt import user_talked
from sonu.voice.meant import known_names
from sonu.voice.second_opinion import unmatched_name, worth_trying_again
from sonu.voice.session import VoiceSession
from sonu.voice.speech import shorten_list
from sonu.voice.wake import LEARNED_FILE, WakeListener, after_wake_word, fix_name, load_learned
from sonu.world.origin import ancestor_pids
from sonu.world.snapshot import WorldSnapshot

logger = logging.getLogger(__name__)

SAY = "» "  # how SONU's own words are marked, after the result lines
KEEP_LOADED = "-1m"  # Ollama: a negative duration keeps the model loaded for as long as the daemon runs


@dataclass
class _Session:
    """One connected client and the questions it's answering."""

    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    answers: dict[int, asyncio.Future[Any]]
    hud: Hud | None = None  # the HUD shows the same progress (D80)

    async def send(self, message: dict[str, Any]) -> None:
        if self.hud is not None:
            self.hud.feed(message)
        self.writer.write(encode(message))
        await self.writer.drain()


class _DesktopSession:
    """A spoken request nobody typed ("Hey Sonu"): progress goes to a desktop notification, and
    questions to the picker."""

    def __init__(self, progress: Progress | None) -> None:
        self.progress = progress
        self.answers: dict[int, asyncio.Future[Any]] = {}
        self.hud: Hud | None = None

    async def send(self, message: dict[str, Any]) -> None:
        if self.hud is not None:
            self.hud.feed(message)
            return  # the HUD shows it: no notification as well
        if self.progress is not None:
            await asyncio.to_thread(self.progress.update, message)


def _start_again() -> None:
    """The same process, started again (systemd sees no exit): reads the settings file anew."""
    os.execv(sys.executable, [sys.executable, *sys.argv])  # noqa: S606 — sonud itself, the same argv


def _said(task: asyncio.Task[bool]) -> None:
    """A "one moment" that couldn't be said is only logged: the request goes on."""
    if not task.cancelled() and task.exception() is not None:
        logger.warning("couldn't say 'one moment': %s", task.exception())


class _Relay(Observer):
    """Sends progress to the client as it happens."""

    def __init__(self, session: _Session | _DesktopSession, model: str) -> None:
        self.session, self.model = session, model
        self.pending: list[dict[str, Any]] = []
        self.step_started: float | None = None  # when the running step began (None: none running)

    def _queue(self, message: dict[str, Any]) -> None:
        self.pending.append(message)

    def on_plan(self, plan: Plan) -> None:
        self._queue(
            {
                "type": "plan",
                "kind": plan.kind,
                "model": plan.model,
                "duration_s": plan.duration_s,
                "steps": len(plan.steps),
                "fallback": plan.fallback,
            }
        )

    def on_step_start(self, index: int, description: str) -> None:
        self.step_started = time.monotonic()
        self._queue({"type": "step_start", "description": description})

    def on_step(self, record: StepRecord) -> None:
        self.step_started = None
        summary = record.outcome.summary
        if record.outcome.status is StepStatus.SKIPPED:
            summary = f"would: {record.description}"
        self._queue(
            {
                "type": "step",
                "line": f"{ICONS[record.outcome.status]} {summary}",
                "status": record.outcome.status.value,
            }
        )

    async def flush(self) -> None:
        while self.pending:
            await self.session.send(self.pending.pop(0))


# Said once when a spoken request's step is still running after STILL_WORKING_S (D85): a person says
# "one moment" instead of going quiet. Taking turns, like the greetings.
STILL_WORKING = ("One moment.", "Working on it.", "Give me a second.", "On it.")
STILL_WORKING_S = 1.5


def final_message(report: TaskReport) -> dict[str, Any]:
    """What the client prints at the end — the same lines the CLI prints (print_final)."""
    if report.error:
        return {
            "type": "final",
            "status": report.status,
            "before_headline": [f"✖ {report.error}"],
            "headline": "",
            "report": report.as_dict(),
        }
    streamed = report.plan is not None and report.plan.kind == "steps" and bool(report.steps)
    before = [*report.not_done, *(f"? {q}" for q in report.questions)] if streamed else report.lines()
    before = [line for line in before if line != report.reply]  # found on the laptop: said twice
    if report.reply:
        if report.plan is not None and report.plan.kind == "reply":
            before = []  # the natural reply replaces the planner's short one
        before = [*before, f"{SAY}{report.reply}"]
    headline = report.headline() if report.plan is not None and report.plan.kind == "steps" else ""
    return {
        "type": "final",
        "status": report.status,
        "before_headline": before,
        "headline": headline,
        "report": report.as_dict(),
    }


# The conversation ended with nothing more to show (silence, or "thanks" after a follow-up).
QUIET_END: dict[str, Any] = {
    "type": "final",
    "status": "reply",
    "before_headline": [],
    "headline": "",
    "report": {},
}
# A goodbye, said any way (found on real hardware: "Okay, bye.", "Okay. Thank you.", "Stop. Bye.", "No,
# nothing. Bye." went to the planner as requests): every phrase, without filler words, is a goodbye — and at
# least one is.
_GOODBYE = re.compile(
    r"(?:(?:thanks?|thank you|that'?s (?:all|it)|nothing(?: else)?|no thanks?|never ?mind|stop|bye"
    r"|good ?bye|cancel|i'?m (?:done|good)|all good|see you(?: later)?|good ?night|later)"
    r"(?: (?:very much|a lot|for now))?"
    r"(?: |$))+",
    re.I,
)
_FILLER = {
    "okay",
    "ok",
    "hey",
    "hi",
    "so",
    "well",
    "alright",
    "right",
    "yeah",
    "yes",
    "great",
    "guys",
    "sonu",
    "then",
    "now",
    "and",
    "no",
    "fine",
    "cool",
    "oh",
    "um",
    "uh",
    "hmm",
}


def briefing_due(now: datetime, at: str, last: str | None) -> bool:
    """Past today's time, and not shown yet today (D83)."""
    hour, minute = (int(part) for part in at.split(":"))
    return now.time() >= dt_time(hour, minute) and last != now.date().isoformat()


def ends_conversation(text: str) -> bool:
    said = False
    for phrase in re.split(r"[,.!?;]+", text):
        words = [w for w in re.findall(r"[a-z']+", phrase.lower()) if w not in _FILLER]
        if not words:
            continue
        if not _GOODBYE.fullmatch(" ".join(words) + " "):
            return False  # a phrase that asks for something: a request, not the end
        said = True
    return said


def holds_private(report: TaskReport) -> bool:
    """The reply carries a private result (a research answer, your messages): never to a cloud voice (D98)."""
    return any(record.outcome.private for record in report.steps)


def spoken_reply(report: TaskReport) -> str:
    """What SONU says out loud after a spoken request. Private results (the screen read, a song
    title) never go to a model — when they're all there is, SONU reads those lines out itself."""
    if report.reply:
        return report.reply
    private = [
        r.outcome.summary for r in report.steps if r.outcome.private and r.outcome.status is StepStatus.DONE
    ]
    if private and len(private) == len(report.steps):
        # A long list (files, tabs, history): its first few, then "and N more" (D79).
        return " ".join(shorten_list(line) for line in private)
    return report.headline() if report.plan is not None else report.error or ""


def speech_hint(catalog: AppCatalog) -> str:
    """What Whisper should expect to hear: SONU's name, short answers and the installed apps' names.
    Found on the laptop: a spoken "yes" came out as "Peace"."""
    names = sorted({entry.name for entry in catalog.entries if not entry.no_display}, key=len)[:40]
    return "Hey Sonu. Yes. No. Workspace, " + ", ".join(names)


class Daemon:
    def __init__(
        self,
        settings: Settings,
        paths: SonuPaths,
        env: Mapping[str, str],
        *,
        ollama_transport: httpx.AsyncBaseTransport | None = None,  # tests plug in a fake Ollama here
    ) -> None:
        self.settings, self.paths, self.env = settings, paths, dict(env)
        self.lock = asyncio.Lock()
        self.ollama = OllamaClient(
            settings.ollama.host, timeout_s=settings.ollama.timeout_s, transport=ollama_transport
        )
        self.ollama_settings = settings.ollama.model_copy(update={"keep_alive": KEEP_LOADED})
        self.model = settings.models.planner.model
        self.audit = AuditLog(paths.audit_file) if settings.audit.enabled else None
        # Local, or Ollama Cloud for what the user allowed (D62); a cloud model in [models] stops here.
        self.models = model_parts(
            settings, self.ollama, self.ollama_settings, self.audit, state_dir=paths.state_dir
        )
        self.planner = self.models.planner
        self.registry = ToolRegistry()
        self.outside: OutsideServers | None = None  # the MCP servers the user added (D63), started in warm_up
        self.policy = Policy(settings.policy.autonomy)
        self._ids = itertools.count(1)
        self._server: asyncio.Server | None = None
        self._warming: asyncio.Task[None] | None = None
        self._voice: VoiceSession | None = None
        self._voice_warming = asyncio.Lock()  # held while the ears and voice load: only voice waits for it
        self._waited = 0  # which "one moment" line is next
        self.wake = _WakeWord(self)
        self.echo = EchoCanceller()
        self.notice: Callable[[], Notice] = Notice  # tests record instead of showing
        self._client_env: dict[str, str] = {}  # the latest client's (for requests nobody typed)
        self._waking = False  # a "Hey Sonu" request is starting
        self._wake_request_task: asyncio.Task[None] | None = None
        self._quiet_until = 0.0  # SONU just spoke: its own voice isn't a wake word
        self.journal = open_journal(settings, paths)
        self.talks = open_talks(settings, paths)
        self._journaling: asyncio.Task[None] | None = None
        self.journal_retry_s = 5.0  # Hyprland restarted or isn't up yet: try again this often
        notes = settings.notifications
        self.notifications = (
            NotificationLog(notes.keep_minutes, notes.exclude_apps) if notes.remember else None
        )
        self._watching: asyncio.Task[None] | None = None
        # SONU's HUD (D80), started in start(); None: turned off or no Quickshell
        self.hud: Hud | None = None
        self._briefing: asyncio.Task[None] | None = None  # the daily briefing (D83), when it's on
        # Heads-ups (D88), when they're on: the battery, the disk, the heat — and who records the mic.
        self.system = SystemControl()
        self.watch = Watch(settings.heads_up)
        self._heads_up: asyncio.Task[None] | None = None
        # New settings (D90): sonud restarts in place once idle — the model stays loaded on the GPU.
        self._reloading: asyncio.Task[None] | None = None
        self._stopped = False
        self.restart: Callable[[], None] = _start_again  # tests record instead

    # -------------------------------------------------------------- lifetime
    async def start(self, path: Path | None = None) -> Path:
        path = path or socket_path(self.env)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.parent.chmod(0o700)
        with contextlib.suppress(FileNotFoundError):
            path.unlink()  # a socket left by a daemon that didn't stop cleanly
        self._server = await asyncio.start_unix_server(self._serve, path=str(path))
        path.chmod(0o600)
        self.path = path
        self._warming = asyncio.create_task(self.warm_up())
        if self.journal is not None:
            self._journaling = asyncio.create_task(self.keep_journal())
        if self.notifications is not None:
            self._watching = asyncio.create_task(watch_notifications(self.notifications, self.env))
        if self.settings.briefing.daily:
            self._briefing = asyncio.create_task(self._brief_every_day())
        if self.settings.heads_up.enabled:
            self._heads_up = asyncio.create_task(self._heads_up_every_minute())
        if self.settings.hud.enabled and self.env.get("WAYLAND_DISPLAY"):  # a desktop to show it on
            hud = Hud(hud_folder(self.env), self.settings.hud.hide_after_s)
            try:
                started = await hud.start(env=self.env)
            except OSError as exc:
                logger.warning("SONU's HUD didn't start: %s", exc)
                started = False
            self.hud = hud if started else None
        return path

    # -------------------------------------------------------------- the daily briefing (D83)
    async def _brief_every_day(self) -> None:
        while True:
            with contextlib.suppress(Exception):  # a failed briefing never stops the daemon
                await self.brief_if_due(datetime.now())
            await asyncio.sleep(60)

    async def _heads_up_every_minute(self) -> None:
        while True:
            try:
                await self.heads_up_now(datetime.now())
            except Exception:  # a failed check never stops the daemon
                logger.exception("heads-up check failed")
            await asyncio.sleep(60)

    async def heads_up_now(self, now: datetime) -> list[tuple[HeadsUp, str]]:
        """Check once (D88): show each new heads-up, and say it when the user isn't busy. Returns each one
        with what became of it ("said", or why it was only shown)."""
        if self.lock.locked():
            return []  # in the middle of a request: next minute
        done: list[tuple[HeadsUp, str]] = []
        for heads_up in await asyncio.to_thread(self.watch.check, self.system, now):
            if self.hud is not None:
                self.hud.begin("heads-up", "done")
                self.hud.show(result=heads_up.text)
            else:
                with contextlib.suppress(Exception):
                    self.notice().show("SONU", heads_up.text, seconds=20)
            what = await self._say_heads_up(heads_up, now)
            if self.audit is not None:
                with contextlib.suppress(OSError, AuditError):
                    self.audit.append(
                        "heads_up", {"key": heads_up.key, "text": heads_up.text, "spoken": what}
                    )
            done.append((heads_up, what))
        return done

    async def _say_heads_up(self, heads_up: HeadsUp, now: datetime) -> str:
        """ "said", or why it wasn't."""
        settings = self.settings.heads_up
        if not settings.speak:
            return "shown only (speak = false)"
        try:
            mic = await self.system.mic_users()
        except Exception:  # can't tell whether a call is on: don't talk over one
            return "shown only (couldn't check the microphone)"
        reason = busy(mic, await self._fullscreen(), in_quiet_hours(settings.quiet, now), heads_up)
        if reason is not None:
            return f"shown only ({reason})"
        try:
            voice = self.voice_session()
        except VoiceUnavailable as exc:
            return f"shown only (voice: {exc})"
        if self.lock.locked():
            return "shown only (a request started)"
        async with self.lock:  # never over a request; "Hey Sonu" doesn't hear SONU itself
            await voice.say(heads_up.text)
            self._quiet_until = time.monotonic() + 0.8
        return "said"

    async def _fullscreen(self) -> bool:
        """A fullscreen window has the focus (a film, a game)."""
        try:
            desktop = await HyprlandDesktop.connect(
                discover_instance({**self.env, **self._client_env}),
                timeout_s=self.settings.hyprland.request_timeout_s,
            )
            window = (await desktop.snapshot()).active_window
        except Exception:
            return False
        return window is not None and window.fullscreen >= 2

    async def brief_if_due(self, now: datetime) -> bool:
        """Show today's briefing if it's past ``[briefing] at`` and it wasn't shown today. True: shown."""
        record = self.paths.data_dir / "briefing.json"
        try:
            last = json.loads(record.read_text()).get("last")
        except (OSError, ValueError, AttributeError):
            last = None
        if not briefing_due(now, self.settings.briefing.at, last):
            return False
        async with self.lock:  # never in the middle of a request
            engine = await self._engine({**self.env, **self._client_env}, os.getpid())
            outcome = await brief(engine.ctx)
        if outcome.status is not StepStatus.DONE:
            return False
        if self.hud is not None:
            self.hud.begin("your briefing", "done")
            self.hud.show(result=outcome.summary)
        else:
            with contextlib.suppress(Exception):
                self.notice().show("SONU — your briefing", outcome.summary, seconds=30, limit=1000)
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(json.dumps({"last": now.date().isoformat()}) + "\n")
        return True

    def _journal_instance(self) -> HyprlandInstance:
        env = {**self.env, **self._client_env}
        try:
            return discover_instance(env)
        except HyprlandNotFound:  # started before the session's environment: the newest Hyprland
            return discover_instance({k: v for k, v in env.items() if k != "HYPRLAND_INSTANCE_SIGNATURE"})

    async def keep_journal(self) -> None:
        """Record which window has the focus (D6) for as long as sonud runs; Hyprland's events say
        when it changes. A new Hyprland (log out and in) is found again."""
        if self.journal is None:
            return
        tracker = FocusTracker(self.journal)
        try:
            while True:
                try:
                    instance = self._journal_instance()
                    client = HyprlandClient(instance, timeout_s=self.settings.hyprland.request_timeout_s)
                    active = await client.active_window()
                    if active is None:
                        tracker.start("", "", None)
                    else:
                        tracker.start(active.window_class, active.title, active.address)
                    async for event in stream_events(instance):
                        tracker.feed(event)
                except (HyprlandError, OSError, sqlite3.Error) as exc:
                    logger.info("activity journal: %s", exc)
                tracker.stop()
                await asyncio.sleep(self.journal_retry_s)
        finally:
            tracker.stop()

    async def _let_go_of_the_last_model(self) -> None:
        """SONU holds its planner in the GPU for as long as it runs (KEEP_LOADED). Found on real hardware:
        after switching planners, the old one (qwen3.6:35b-a3b) stayed loaded — sonud restarts in place
        without unloading. The model SONU held is noted; a different one at the next start is let go first.
        Only a model SONU itself loaded: never one the user runs in Ollama themselves."""
        note = self.paths.state_dir / "held-model"
        try:
            previous = note.read_text(encoding="utf-8").strip()
        except OSError:
            previous = ""
        if previous and previous != self.model:
            logger.info("unloading %s: the planner is now %s", previous, self.model)
            with contextlib.suppress(OllamaError):
                await self.ollama.load(previous, keep_alive="0")
        with contextlib.suppress(OSError):
            note.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            note.write_text(self.model + "\n", encoding="utf-8")

    async def warm_up(self) -> None:
        """Load the planner model and plan once, holding requests until then.

        Found on the owner's laptop: the first request took 12 s — the model was still loading and
        then had to read SONU's long instructions. A practice plan leaves them cached in Ollama
        (the desktop part comes last in the prompt, so every real request reuses the rest).

        The ears and the voice load after, without holding requests: found on the owner's laptop, Whisper's
        loading hung on the network after a reinstall and no request was answered, typed ones too.
        """
        async with self.lock:
            # First, so the practice plan below already has their tools (a server that fails is left out).
            self.outside = await outside_tools(self.settings, self.registry)
            try:
                await self._let_go_of_the_last_model()
                await self.ollama.load(self.model, keep_alive=KEEP_LOADED)
                await self.models.local_planner.plan(
                    "what's open right now?", WorldSnapshot(windows=()), self.registry
                )
            except (OllamaError, PlanningError) as exc:  # Ollama may start later: the first request pays
                logger.warning("couldn't warm up %s: %s", self.model, exc)
            if not voice_installed() or missing_files(voice_dir(self.paths.data_dir)):
                return
            await self._voice_warming.acquire()  # before requests go on: the key waits for the voice
        try:  # the ears and voice too, so the first press of the key answers at once
            await self.voice_session().warm_up(self._user_name())
        except VoiceUnavailable as exc:
            logger.warning("voice isn't ready: %s", exc)
            return
        finally:
            self._voice_warming.release()
        async with self.lock:  # the user turned "Hey Sonu" on earlier (not while a request turns it off)
            if self.wake.file.exists() and (problem := await self.wake.set(True)):
                logger.warning("couldn't listen for 'Hey Sonu': %s", problem)

    async def serve_forever(self) -> None:
        if self._server is None:
            raise RuntimeError("start() first")
        async with self._server:
            await self._server.serve_forever()

    async def restart_when_idle(self) -> None:
        """After the current request (if any), stop and start again with the new settings."""
        async with self.lock:
            logger.info("restarting for new settings")
            await self.stop(unload=False)
            self.restart()

    async def stop(self, *, unload: bool = True) -> None:
        """``unload``: give the GPU memory back (not when sonud restarts for new settings). Once only."""
        if self._stopped:
            return
        self._stopped = True
        if self._warming is not None:
            self._warming.cancel()
        if self.hud is not None:
            await self.hud.stop()
        for task in (self._journaling, self._watching, self._briefing, self._heads_up):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        if self.journal is not None:
            self.journal.close()
        if self.talks is not None:
            self.talks.close()
        if self.outside is not None:
            await self.outside.aclose()
        await self.wake.stop()
        self.echo.close()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        with contextlib.suppress(FileNotFoundError, AttributeError):
            self.path.unlink()
        if unload:
            with contextlib.suppress(OllamaError):
                await self.ollama.load(self.model, keep_alive="0")  # give the GPU memory back
        await self.ollama.aclose()

    # -------------------------------------------------------------- one client
    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        session = _Session(reader, writer, {})
        try:
            pid = self._peer(writer)
            if pid is None:
                return
            request = decode(await reader.readline())
            if request.get("type") == "reload":  # the settings changed (D90): restart once idle
                await session.send({"type": "reloading", "busy": self.lock.locked()})
                if self._reloading is None:
                    self._reloading = asyncio.create_task(self.restart_when_idle())
                return
            if request.get("type") not in ("request", "listen"):
                return
            if request["type"] == "listen" and self._voice is not None:
                self._voice.stop_talking()  # pressing the key while SONU talks cuts it short
            async with self.lock:
                await self._handle(session, request, pid)
        except (ConnectionError, ValueError, asyncio.IncompleteReadError) as exc:
            logger.info("client went away: %s", exc)
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()

    @staticmethod
    def _peer(writer: asyncio.StreamWriter) -> int | None:
        """The client's pid, if it runs as this user (SO_PEERCRED); None refuses the connection."""
        sock = writer.get_extra_info("socket")
        if sock is None:
            return None
        pid, uid, _ = struct.unpack(
            "3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        )
        return pid if uid == os.getuid() else None

    async def _handle(self, session: _Session | _DesktopSession, request: dict[str, Any], pid: int) -> None:
        client_env = {k: str(v) for k, v in request.get("env", {}).items() if k in ENV_KEYS}
        if isinstance(session, _Session):
            self._client_env = client_env
        env = {**self.env, **client_env}
        try:
            engine = await self._engine(env, pid)
        except HyprlandError as exc:
            await session.send({"type": "error", "message": f"{exc} — is Hyprland running?"})
            return
        relay = _Relay(session, self.model)
        mode = request.get("confirm", "terminal")
        if self.hud is not None:
            session.hud = self.hud
            if mode == "gui" and isinstance(session, _Session):
                await session.send({"type": "hud"})  # the key's client: the HUD shows it, no notification
        confirm, choose = self._askers(session, relay, mode)
        if request["type"] != "listen":
            report = await self._run(
                engine, session, relay, str(request.get("text", "")), confirm, choose, request
            )
            if report is not None:
                await session.send(final_message(report))
            return
        async with self._voice_warming:  # still loading: the models aren't loaded twice at once
            pass
        try:
            voice = self.voice_session()
        except VoiceUnavailable as exc:
            await session.send({"type": "error", "message": f"Voice isn't ready: {exc}"})
            return
        voice.hint = speech_hint(engine.ctx.resolver.catalog)
        confirm = self._voice_confirmer(voice, confirm, session)
        choose = self._voice_chooser(voice, choose, buttons=mode == "gui" and self.hud is not None)
        if self.settings.voice.password_by_voice:  # D57: this spoken request's install may ask
            engine.ctx.ask_secret = voice.hear_secret
        text = str(request.get("heard") or "")  # "Hey Sonu, open kitty": already heard
        voice.last_audio = None  # (a "Hey Sonu" request has no recording to listen to again)
        if not text:
            if self.settings.voice.greet:
                await voice.greet(self._user_name())
            await session.send({"type": "listening"})
            text = fix_name(await voice.hear())
        text = self._meant(engine, text)
        await session.send({"type": "heard", "text": text})
        if not text:
            await session.send(final_message(TaskReport(request="", error="I didn't hear anything")))
            return
        while True:
            speaks = self.settings.voice.speak_replies and not request.get("dry_run")
            heard_audio = voice.last_audio  # kept for a second opinion; the run may listen for answers
            report = await self._run(
                engine, session, relay, text, confirm, choose, request, voice=voice if speaks else None
            )
            if report is None:
                return
            better = await self._second_opinion(engine, voice, text, report, heard_audio)
            if better is not None:  # a name matched nothing: Gemini heard it another way (D111)
                await session.send({"type": "heard", "text": better})
                text = better
                report = await self._run(
                    engine, session, relay, text, confirm, choose, request, voice=voice if speaks else None
                )
                if report is None:
                    return
            follow_up = self.settings.voice.follow_up_s > 0 and not request.get("dry_run")
            await session.send({**final_message(report), "more": follow_up})
            if self.settings.voice.speak_replies:
                await voice.say(  # something private in it: Kokoro on this laptop says it (D98)
                    spoken_reply(report), interruptible=follow_up, local=holds_private(report)
                )  # talked over: it stops and listens
            if not follow_up:
                return
            follow = await self._follow_up(session, voice, engine)
            if follow is None:
                return
            text = follow

    async def _second_opinion(
        self, engine: Engine, voice: VoiceSession, text: str, report: TaskReport, audio: bytes | None
    ) -> str | None:
        """A spoken request stopped at its first step because a name matched nothing: Gemini 3.5 Transcribe
        listens to that recording again (opt-in, audited as a cloud send), and what it heard is matched by
        sound like any request (D111). The new words, or None to keep the first answer."""
        if audio is None or unmatched_name(report) is None:
            return None
        ears = second_opinion_ears(self.settings, self.audit)
        if ears is None:
            return None
        try:  # the same app names as any cloud hearing (D96), never the user's folder or file names
            heard = await asyncio.to_thread(ears.transcribe, audio, voice.hint)
        except CloudHearingError as exc:
            logger.info("second opinion: %s — keeping what was heard", exc)
            return None
        better = self._meant(engine, after_wake_word(fix_name(heard)) or fix_name(heard))
        if not worth_trying_again(text, better):
            return None
        if self.audit is not None:
            with contextlib.suppress(OSError, AuditError):
                self.audit.append("voice.second_opinion", {"heard": text, "then": better})
        return better

    def _meant(self, engine: Engine, heard: str) -> str:
        """The names the user meant, matched by sound against what exists ("Cloud Code" → Claude Code,
        D107). What changed goes in the audit log."""
        if not heard:
            return heard
        text, changes = known_names(engine.ctx.resolver, engine.ctx.system.home).meant(heard)
        if changes and self.audit is not None:
            with contextlib.suppress(OSError, AuditError):
                self.audit.append("voice.meant", {"heard": heard, "meant": text})
        return text

    async def _follow_up(
        self, session: _Session | _DesktopSession, voice: VoiceSession, engine: Engine
    ) -> str | None:
        """After a spoken request, keep listening a little: the next request needs no key and no
        "Hey Sonu". Silence, or "thanks" / "that's all", ends the conversation (None).

        The owner: "I need it to keep hearing me after one command … like a conversation flow."
        """
        await session.send({"type": "listening", "follow_up": True})
        heard = fix_name(await voice.hear(Endpointing(start_timeout_s=self.settings.voice.follow_up_s)))
        text = self._meant(
            engine, after_wake_word(heard) or heard if heard else ""
        )  # "Hey Sonu, …" again too
        if not text:
            await session.send(QUIET_END)
            return None
        await session.send({"type": "heard", "text": text})
        if ends_conversation(text):
            await session.send(QUIET_END)
            await voice.say("You're welcome." if re.match(r"\W*thank", text, re.I) else "Okay.")
            return None
        return text

    async def _run(
        self,
        engine: Engine,
        session: _Session | _DesktopSession,
        relay: _Relay,
        text: str,
        confirm: Any,
        choose: Any,
        request: dict[str, Any],
        *,
        voice: VoiceSession | None = None,
    ) -> TaskReport | None:
        """One request through the engine, streaming progress; None if the client went away. ``voice``: a
        spoken request — a step that takes a while gets a "one moment" (said once)."""
        if session.hud is not None:
            session.hud.begin(text)

        async def run() -> TaskReport:
            return await engine.run(
                text, confirm=confirm, choose=choose, dry_run=bool(request.get("dry_run")), observer=relay
            )

        task = asyncio.create_task(run())
        watcher = (
            asyncio.create_task(self._read_answers(session, task)) if isinstance(session, _Session) else None
        )
        waiting: asyncio.Task[bool] | None = None
        try:
            while not task.done():
                await relay.flush()
                await asyncio.wait({task}, timeout=0.05)
                started = relay.step_started
                if voice and waiting is None and started and time.monotonic() - started > STILL_WORKING_S:
                    line = STILL_WORKING[self._waited % len(STILL_WORKING)]
                    self._waited += 1
                    waiting = asyncio.create_task(voice.say(line, keep=True))  # the reply waits its turn
                    waiting.add_done_callback(_said)
            report = task.result()
        except asyncio.CancelledError:
            return None  # the client left (Ctrl+C): stop, like the CLI does
        finally:
            if watcher is not None:
                watcher.cancel()
        await relay.flush()
        return report

    # -------------------------------------------------------------- voice
    def voice_session(self) -> VoiceSession:
        """The ears and the voice, built once (the models load on first use, then stay)."""
        if self._voice is None:
            if not voice_installed():
                raise VoiceUnavailable("the voice extra isn't installed — see `sonu voice setup`")
            settings = self.settings.voice
            folder = voice_dir(self.paths.data_dir)
            if missing_files(folder):
                raise VoiceUnavailable("the voice's model files aren't downloaded — run `sonu voice setup`")
            ears, detector = WhisperEars(settings.stt_model, settings.device), silero_detector()
            self._voice = VoiceSession(
                ears, KokoroVoice(folder, settings.voice, settings.speed), detector=detector
            )
            self._voice.speaking = self._hud_speaking
            self._voice.request_ears = request_ears(self.settings, ears, self.audit)
            self._voice.cloud_voice = cloud_voice(self.settings, self._voice.voice, self.audit)
            if settings.barge_in and self.echo.ensure():  # D50: SONU's voice through its echo canceller
                self._voice.speaker_argv = ("pw-play", "--target", ECHO_SINK)
                self._voice.interruptions = lambda spoken: user_talked(spoken, detector, ears.transcribe)
        return self._voice

    def _hud_speaking(self, on: bool) -> None:
        """The HUD stays up while SONU talks, and hides after (found on the laptop: it went mid-sentence)."""
        if self.hud is not None:
            self.hud.show(speaking=on)

    # -------------------------------------------------------------- "Hey Sonu"
    def _busy(self) -> bool:
        """SONU is working, talking, or just finished: what the mic hears isn't a wake word."""
        return self.lock.locked() or self._waking or time.monotonic() < self._quiet_until

    async def _on_wake(self, words: str) -> None:
        """SONU's name was said: handle it like a press of the key (in its own task, so turning
        "Hey Sonu" off by voice doesn't cancel the request doing it)."""
        if self._busy():
            return
        self._waking = True
        self._wake_request_task = asyncio.create_task(self._wake_request(words))

    async def _wake_request(self, words: str) -> None:
        try:
            async with self.lock:
                self._waking = False
                session = _DesktopSession(Progress(self.notice()))
                request = {"type": "listen", "confirm": "gui", "heard": words, "env": self._client_env}
                await self._handle(session, request, os.getpid())
        except Exception:  # never let a failed request stop the listening
            logger.exception("a 'Hey Sonu' request failed")
        finally:
            self._waking = False
            self._quiet_until = time.monotonic() + 0.8

    def _user_name(self) -> str | None:
        return load_memory(self.paths).name() or self.settings.assistant.user_name

    def _voice_confirmer(
        self, voice: VoiceSession, physical: Any, session: _Session | _DesktopSession
    ) -> Any:
        """Medium risk: a spoken yes. High risk: said aloud, answered only on the desktop (D42). Long
        text (a prompt SONU wrote) is put on the screen first — it's never approved unseen."""

        async def confirm(request: ConfirmRequest) -> bool:
            if request.details:
                await session.send({"type": "show", "title": "Read this first", "text": request.details})
            if request.risk is Risk.HIGH:
                await voice.say(f"This one needs your OK on screen: {request.description}.")
                return bool(await physical(request))
            if session.hud is not None:
                session.hud.show(
                    state="asking",
                    question={"id": 0, "text": f"{request.description}?", "note": "Say yes or no"},
                )
            try:
                return await voice.confirm_by_voice(request)
            finally:
                if session.hud is not None:
                    session.hud.show(state="acting", question=None)

        return confirm

    def _voice_chooser(self, voice: VoiceSession, physical: Any, *, buttons: bool) -> Any:
        """By voice, a choice is said and listened for, while the HUD's buttons (``buttons``) work too: the
        first answer wins. Found on the laptop: only the buttons were shown — "2 packages could be 'cozy' — no
        answer given". A choice says which; the step's own risk is still asked about afterwards."""

        async def choose(choices: Choices) -> str | None:
            by_hand = asyncio.create_task(physical(choices)) if physical and buttons else None
            by_voice = asyncio.create_task(self._choose_by_voice(voice, choices))
            try:
                waiting: set[asyncio.Task[Any]] = {by_voice} | ({by_hand} if by_hand else set())
                while waiting:
                    done, waiting = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                    if by_hand in done:
                        return cast("str | None", by_hand.result())  # clicked (or nobody answered)
                    picked = by_voice.result()
                    if picked.kind != "unclear":
                        return picked.value
                # Unclear, and no buttons beside it: the terminal or the desktop picker, after
                return cast("str | None", await physical(choices)) if physical and by_hand is None else None
            finally:
                for task in (by_hand, by_voice):
                    if task is not None and not task.done():
                        task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await task

        return choose

    async def _choose_by_voice(self, voice: VoiceSession, choices: Choices) -> Picked:
        """Say the choices, listen twice at most. Heard with the local ears only: a choice's labels (the
        hearing hint) can be window titles, and window content never leaves the machine."""
        await voice.say(spoken_list(choices))
        for attempt in range(2):
            heard = await voice.hear(
                Endpointing(start_timeout_s=8.0, silence_s=0.8, max_s=8.0), hint=hint_for(choices), local=True
            )
            picked = pick(heard, choices.options)
            if picked.kind != "unclear":
                return picked
            if attempt == 0:
                await voice.say("Sorry, which one? Say first, second, the last one — or none.")
        await voice.say("I'll leave the choices on the screen.")
        return Picked("unclear")

    async def _read_answers(self, session: _Session, task: asyncio.Task[TaskReport]) -> None:
        """Answers from the client; if it disconnects, the request is cancelled."""
        while True:
            line = await session.reader.readline()
            if not line:
                task.cancel()
                return
            message = decode(line)
            future = session.answers.pop(int(message.get("id", -1)), None)
            if message.get("type") == "answer" and future is not None and not future.done():
                future.set_result(message.get("value"))

    def _askers(self, session: _Session | _DesktopSession, relay: _Relay, mode: str) -> tuple[Any, Any]:
        """Confirm/choose through the client's terminal, the desktop picker, or nobody (refuse)."""
        if mode == "terminal":

            async def ask(message: dict[str, Any]) -> Any:
                await relay.flush()  # the question comes after the lines before it
                ask_id = next(self._ids)
                future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
                session.answers[ask_id] = future
                await session.send({**message, "id": ask_id})
                return await future

            async def confirm(request: ConfirmRequest) -> bool:
                answer = await ask(
                    {
                        "type": "confirm",
                        "description": request.description,
                        "risk": request.risk.value,
                        "reason": request.reason,
                        "details": request.details,
                    }
                )
                return answer is True

            async def choose(choices: Choices) -> str | None:
                offered = [[option.label, option.value] for option in choices.options]
                answer = await ask({"type": "choose", "title": choices.prompt, "options": offered})
                return (
                    answer if any(answer == value for _, value in offered) else None
                )  # only an offered answer

            return confirm, choose
        from sonu.cli.ask_cmd import gui_chooser, gui_confirmer  # the same dialogs the CLI uses

        if mode == "gui" and self.hud is not None:
            return hud_confirmer(self.hud), hud_chooser(self.hud)  # buttons on SONU's HUD (D80)
        picker = Picker.detect() if mode == "gui" else None
        if picker is None:

            async def refuse(request: ConfirmRequest) -> bool:
                return False

            return refuse, None
        return gui_confirmer(picker), gui_chooser(picker)

    async def _engine(self, env: Mapping[str, str], pid: int) -> Engine:
        """An engine for this request: fresh Hyprland connection, app catalog and rice defaults."""
        desktop = await HyprlandDesktop.connect(
            discover_instance(env), timeout_s=self.settings.hyprland.request_timeout_s
        )
        catalog = await asyncio.to_thread(AppCatalog.load, env)
        rice = detect_hypr_theme(Path(env.get("HOME") or Path.home()))
        role_defaults = {kind: app.command for kind, app in rice.defaults.items()}
        memory = load_memory(self.paths)  # read per request: "remember …" takes effect at once
        resolver = AppResolver(
            catalog, role_defaults=role_defaults, aliases=app_aliases(self.settings, memory)
        )
        ctx = ToolContext(
            desktop,
            resolver,
            self.settings,
            default_terminal=role_defaults.get("terminal"),
            ancestors=lambda: ancestor_pids(pid),  # the terminal the request was typed in
            memory=memory,
            layouts=load_layouts(self.paths),
            browsers=Browsers(socket_folder({**self.env, **env})),
            music=SonuPlayer(music_folder({**self.env, **env})),
            web=WebAccess(),
            wake=self.wake,
            journal=self.journal,
            talks=self.talks,
            notifications=self.notifications,
            writer=self.models.writer,
            reader=self.models.reader,
            scans=self.models.scans,
            pages=self.models.pages,
        )
        conversation, responder = assistant_parts(
            self.settings, self.paths, self.ollama, self.ollama_settings, memory, model=self.models.replies
        )
        return Engine(
            planner=self.planner,
            registry=self.registry,
            ctx=ctx,
            policy=self.policy,
            audit=self.audit,
            conversation=conversation,
            responder=responder,
        )


class _WakeWord:
    """Listening for "Hey Sonu" (D47): on only when the user turns it on; remembered across restarts
    (a file in the voice folder); its state is in ``$XDG_RUNTIME_DIR/sonu/state.json`` for a bar."""

    def __init__(self, daemon: Daemon) -> None:
        self.daemon = daemon
        self.file = voice_dir(daemon.paths.data_dir) / "wake-word"
        # how the owner's "Hey Sonu" sounds, learned by `sonu voice train-wake` (D100) — for requests too
        load_learned(voice_dir(daemon.paths.data_dir) / LEARNED_FILE)
        self.task: asyncio.Task[None] | None = None
        self.argv: Sequence[str] = RECORD_ARGV  # the microphone (tests read a file)

    @property
    def listening(self) -> bool:
        return self.task is not None and not self.task.done()

    async def set(self, on: bool) -> str | None:
        if not on:
            await self.stop()
            self.file.unlink(missing_ok=True)
            self._publish()
            return None
        if self.listening:
            return None
        try:
            voice = self.daemon.voice_session()
        except VoiceUnavailable as exc:
            return f"voice isn't ready: {exc}"
        if voice.detector is None:
            return "no speech detector"
        listener = WakeListener(
            voice.ears.transcribe,
            voice.detector,
            self.daemon._on_wake,
            busy=self.daemon._busy,
            hint=lambda: voice.hint,
            argv=self.argv,
        )
        self.task = asyncio.create_task(listener.run())
        self.task.add_done_callback(self._ended)
        for _ in range(60):  # the check: audio really arrives from the microphone
            if listener.heard_frames or self.task.done():
                break
            await asyncio.sleep(0.05)
        if not listener.heard_frames:
            await self.stop()
            return "the microphone didn't start (pw-record)"
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.file.write_text("on\n")
        self._publish()
        return None

    async def stop(self) -> None:
        if self.task is not None:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.task
        self.task = None

    def _ended(self, task: asyncio.Task[None]) -> None:
        if not task.cancelled() and task.exception() is not None:
            logger.warning("stopped listening for 'Hey Sonu': %s", task.exception())
        self._publish()

    def _publish(self) -> None:
        path = getattr(self.daemon, "path", socket_path(self.daemon.env)).parent / "state.json"
        with contextlib.suppress(OSError):
            path.write_text(json.dumps({"wake_word": self.listening}) + "\n")


async def run_daemon(settings: Settings, paths: SonuPaths, env: Mapping[str, str]) -> None:
    daemon = Daemon(settings, paths, env)
    path = await daemon.start()
    logger.info("sonud listening on %s (planner %s kept loaded)", path, daemon.model)
    try:
        await daemon.serve_forever()
    finally:
        await daemon.stop()
