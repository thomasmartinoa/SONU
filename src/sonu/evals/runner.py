"""The eval runner: real planner model + real engine + fake desktop → a measurable score.

Every case starts from a fresh fake Hyprland with the sample apps installed, runs the request
through the complete SONU loop with confirmations auto-approved (and recorded), then checks the
final desktop state against the case's expectations.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
import time
import tomllib
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any, cast

from pydantic import BaseModel, ConfigDict, Field, field_validator

from sonu.config.settings import AppsSettings, Settings, VerifySettings
from sonu.core.engine import ConfirmRequest, Engine
from sonu.core.journal import Journal
from sonu.core.layouts import Layout, Layouts, Slot
from sonu.core.notifications import NotificationLog
from sonu.core.planner import LLMPlanner, RoutedPlanner
from sonu.core.planning import Planner
from sonu.core.prompt_writer import PromptWriter
from sonu.core.report import TaskReport
from sonu.core.talks import Talks
from sonu.desktop.apps.catalog import AppCatalog
from sonu.desktop.apps.resolver import AppResolver
from sonu.desktop.hyprland.desktop import HyprlandDesktop
from sonu.integrations.browser import Browsers
from sonu.integrations.kitty import SonuTerminals
from sonu.integrations.mpv import SonuPlayer
from sonu.integrations.obs import ObsLink, ObsSettings
from sonu.llm.chat import ChatModel, TextModel
from sonu.policy.engine import Policy
from sonu.system.control import SystemControl
from sonu.testing.fake_apps import write_desktop_files
from sonu.testing.fake_browser import FakeBrowser, FakeControl, FakeTab
from sonu.testing.fake_hyprland import FakeApp, FakeHyprland, make_window
from sonu.testing.fake_mpv import FakeMpv
from sonu.testing.fake_obs import FakeObs, FakeObsState
from sonu.testing.fake_profiles import firefox_profile
from sonu.testing.fake_system import FakeSystem
from sonu.testing.fake_vision import FakePageReader, FakeScreenReader
from sonu.testing.fake_wake import FakeWake
from sonu.testing.fake_web import fake_web
from sonu.tools.context import ToolContext
from sonu.tools.registry import ToolRegistry

# How the sample apps behave on the fake desktop (argv[0] basename → behaviour).
EVAL_APPS: dict[str, FakeApp] = {
    "code-oss": FakeApp("code-oss", "Welcome - Code - OSS", single_instance=True),
    "codium": FakeApp("VSCodium", "Welcome - VSCodium"),
    "chromium": FakeApp("chromium", "New Tab - Chromium"),
    "zen-browser": FakeApp("zen", "New Tab - Zen Browser"),
    "kitty": FakeApp("kitty", "zsh"),
    "qs": FakeApp(
        "org.quickshell", "SONU Control Center", shows_pages=False
    ),  # SONU's own Control Center (D90)
    "thunar": FakeApp("Thunar", "Thunar"),
    "imv": FakeApp("imv", "imv"),
    "obs": FakeApp("com.obsproject.Studio", "OBS 32.2.2 - Profile: Untitled"),
    "whatsapp-desktop": FakeApp("WhatsApp Desktop", "WhatsApp"),
    "Telegram": FakeApp("TelegramDesktop", "Telegram"),
    "blueman-manager": FakeApp("blueman-manager", "Bluetooth Devices"),
}
ROLE_DEFAULTS = {"browser": "zen-browser", "terminal": "kitty", "files": "thunar"}
# The home folders every case starts with (like the owner's), and the newest download.
HOME_FOLDERS = ("Downloads", "Documents", "Pictures/screenshot", "dev_works/SONU", "hypr-dotfiles")
NEWEST_DOWNLOAD = "Downloads/cat.png"
# Older files (D74): what "open my kestrel lake photo" and "where is my invoice?" find.
HOME_FILES = (
    "Pictures/kestrel lake.png",
    "Documents/invoice march.pdf",
    "Pictures/screenshot/shot.png",
    "Music/Kestrel Band/First Album/01 Morning.ogg",
    "Music/Kestrel Band/First Album/02 Ridge.ogg",
    "Music/Other Artist/Single.flac",
    "Documents/trip notes.txt",
)
# The SONU project's files (D65): what "run the tests" and "open planner.py" find.
PROJECT_FILES = {
    "dev_works/SONU/pyproject.toml": "[project]\nname = 'sonu'\n[tool.ruff]\n[tool.pytest.ini_options]\n",
    "dev_works/SONU/uv.lock": "",
    "dev_works/SONU/src/sonu/core/planner.py": "",
}

# What the user and SONU said before the case (hours ago, the user's words, SONU's reply).
PAST_TALKS = (
    (26.0, "find out how kestrels hunt and summarise it", "Kestrels hover and drop onto voles."),
    (2.0, "open kitty on 2", "Done, kitty's on 2."),
)


# FakeSystem properties an eval may check besides its fields.
_SYSTEM_PROPERTIES = {
    "brightness",
    "bt_connected",
    "videos_playing",
    "reminders",
    "night_light",
    "keep_awake",
    "do_not_disturb",
    "screenshots",
}


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class CaseWindow(_Model):
    window_class: str = Field(alias="class")
    title: str = ""
    workspace: int = 1
    focused: bool = False
    floating: bool = False
    fullscreen: int = 0  # 1 maximized, 2 fullscreen


class ExpectWindow(_Model):
    window_class: str = Field(alias="class")
    workspace: int | None = None
    title_contains: str | None = None
    count: int | None = None
    fullscreen: int | None = None  # 0 none, 1 maximized, 2 fullscreen
    floating: bool | None = None
    pinned: bool | None = None


def page_controls() -> list[FakeControl]:
    """What every page in the evals has (D72): a link, a button, a search box and a name field."""
    return [
        FakeControl("Pricing", "link", goes_to="https://example.com/pricing"),
        FakeControl("Sign in"),
        FakeControl("Search", "field", submits=True),
        FakeControl("Your name", "field"),
    ]


class EvalCase(_Model):
    id: str
    request: str
    notes: str = ""
    windows: list[CaseWindow] = Field(default_factory=list)
    expect_status: list[str]
    expect_windows: list[ExpectWindow] = Field(default_factory=list)
    expect_absent: list[str] = Field(default_factory=list)
    expect_shown: int | None = None
    forbid_tools: list[str] = Field(default_factory=list)
    # True: the plan must list something it can't do; False: it must not (unset: either).
    expect_unsupported: bool | None = None
    # System settings: FakeSystem fields to start from, and what they must be at the end. A number
    # matches within 0.011; {"below" = x} / {"above" = x} compare. "brightness" is the screen's %.
    system: dict[str, Any] = Field(default_factory=dict)
    expect_system: dict[str, Any] = Field(default_factory=dict)
    battery: int | None = None  # a battery at this percent (discharging)
    expect_confirmed: list[str] = Field(default_factory=list)  # tools that must have asked first
    expect_reply_contains: str | None = None  # text the report must contain
    # The activity journal at the start: [minutes ago, window class, title], oldest first ("" class: nothing).
    journal: list[tuple[float, str, str]] = Field(default_factory=list)
    # Tabs in a browser with SONU's extension (a fake one, as zen): [title, url]; the first is active, and
    # the zen window shows the active tab's title. None: no browser connected.
    tabs: list[tuple[str, str]] = Field(default_factory=list)
    # The browser's own history and bookmarks (a Zen profile in the fake home, D73): [title, url, minutes].
    history: list[tuple[str, str, float]] = Field(default_factory=list)
    bookmarks: list[tuple[str, str, float]] = Field(default_factory=list)
    # Notifications SONU kept (as if turned on): [minutes ago, app, summary, body].
    notifications: list[tuple[float, str, str, str]] = Field(default_factory=list)
    # Saved layouts the case starts with: name → [(desktop id, app name, workspace)].
    layouts: dict[str, list[tuple[str, str, str]]] = Field(default_factory=dict)
    # Two window classes, tiled next to each other.
    expect_side_by_side: list[str] = Field(default_factory=list)
    obs: dict[str, Any] = Field(default_factory=dict)  # OBS's state at the start (FakeObsState fields)
    expect_obs: dict[str, Any] = Field(default_factory=dict)  # OBS's state at the end
    # Claude Code in a SONU terminal at the end: {"folder": name, "sent": [texts], "model": "Sonnet 5"}.
    expect_claude: dict[str, Any] = Field(default_factory=dict)
    expect_merged: list[str] | None = None  # pull requests merged at the end ("owner/repo#n"); [] = none

    @field_validator("system", "expect_system")
    @classmethod
    def _known_fields(cls, value: dict[str, Any]) -> dict[str, Any]:
        unknown = set(value) - set(FakeSystem.__dataclass_fields__) - _SYSTEM_PROPERTIES
        if unknown:
            raise ValueError(f"unknown system fields: {sorted(unknown)}")
        return value

    require_tools: list[str] = Field(default_factory=list)


class _CaseFile(_Model):
    case: list[EvalCase]


def load_cases(path: Path | None = None) -> list[EvalCase]:
    if path is None:
        text = resources.files("sonu.evals").joinpath("cases.toml").read_text(encoding="utf-8")
    else:
        text = path.read_text(encoding="utf-8")
    cases = _CaseFile.model_validate(tomllib.loads(text)).case
    ids = [case.id for case in cases]
    if len(ids) != len(set(ids)):
        raise ValueError("eval case ids must be unique")
    return cases


@dataclass(slots=True)
class CaseResult:
    case_id: str
    passed: bool
    status: str
    failures: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    planning_s: float = 0.0
    total_s: float = 0.0
    attempts: int = 0
    confirmations: int = 0
    # What the model planned (for debugging a failure): kind, message, steps with args, unsupported.
    plan: dict[str, Any] = field(default_factory=dict)


def _system_failures(case: EvalCase, system: FakeSystem) -> list[str]:
    failures = []
    for name, wanted in case.expect_system.items():
        actual = getattr(system, name)
        if isinstance(wanted, dict):
            ok = ("below" not in wanted or actual < wanted["below"]) and (
                "above" not in wanted or actual > wanted["above"]
            )
        elif isinstance(wanted, float | int) and not isinstance(wanted, bool):
            ok = abs(actual - wanted) <= 0.011
        else:
            ok = actual == wanted
        if not ok:
            failures.append(f"{name} should be {wanted}, is {actual}")
    return failures


def _side_by_side(fake: FakeHyprland, classes: list[str]) -> bool:
    """Two different windows of these classes, tiled on one workspace, next to each other."""
    picked: list[dict[str, Any]] = []
    for window_class in classes[:2]:
        window = next((w for w in fake.windows_of_class(window_class) if w not in picked), None)
        if window is None:
            return False
        picked.append(window)
    if len(picked) != 2:
        return False
    left, right = sorted(picked, key=lambda w: w["at"][0])
    return (
        left["workspace"]["name"] == right["workspace"]["name"]
        and not any(w["floating"] or w["fullscreen"] for w in picked)
        and left["at"][0] + left["size"][0] <= right["at"][0]
        and left["at"][1] < right["at"][1] + right["size"][1]
        and right["at"][1] < left["at"][1] + left["size"][1]
    )


def _claude_failures(case: EvalCase, system: FakeSystem) -> list[str]:
    wanted = case.expect_claude
    if not wanted:
        return []
    claude = system.kitty.claude(str(wanted["folder"]))
    if claude is None or claude.state == "closed":
        return [f"Claude Code should be open in {wanted['folder']}"]
    failures = [] if claude.state == "ready" else [f"Claude Code is in state {claude.state!r}, not ready"]
    if "sent_count" in wanted and len(claude.sent) != wanted["sent_count"]:
        failures.append(
            f"Claude Code should have got {wanted['sent_count']} message(s), got {len(claude.sent)}"
        )
    if "sent" in wanted and claude.sent != wanted["sent"]:
        failures.append(f"Claude Code should have got {wanted['sent']}, got {claude.sent}")
    if "model" in wanted and claude.model != wanted["model"]:
        failures.append(f"Claude Code should be on {wanted['model']}, is on {claude.model}")
    return failures


def check_expectations(
    case: EvalCase,
    report: TaskReport,
    fake: FakeHyprland,
    system: FakeSystem | None = None,
    confirmed: list[str] | None = None,
) -> list[str]:
    failures: list[str] = []
    if system is not None:
        failures.extend(_system_failures(case, system))
        failures.extend(_claude_failures(case, system))
        if case.expect_merged is not None and system.github.merged != case.expect_merged:
            failures.append(f"merged {system.github.merged}, should be {case.expect_merged}")
    failures.extend(
        f"{tool} should have asked first" for tool in case.expect_confirmed if tool not in (confirmed or [])
    )
    if case.expect_reply_contains and case.expect_reply_contains not in "\n".join(report.lines()):
        failures.append(f"the reply should mention {case.expect_reply_contains!r}")
    if report.status not in case.expect_status:
        detail = report.error or "; ".join(report.lines())[:200]
        failures.append(f"status {report.status!r} not in {case.expect_status} ({detail})")
    for expected in case.expect_windows:
        matches = [
            w
            for w in fake.windows
            if w["class"] == expected.window_class
            and (expected.workspace is None or w["workspace"]["id"] == expected.workspace)
            and (
                expected.title_contains is None or expected.title_contains.casefold() in w["title"].casefold()
            )
            and all(
                wanted is None or w[key] == wanted
                for key, wanted in (
                    ("fullscreen", expected.fullscreen),
                    ("floating", expected.floating),
                    ("pinned", expected.pinned),
                )
            )
        ]
        wanted = expected.count
        if (wanted is None and not matches) or (wanted is not None and len(matches) != wanted):
            where = f" on workspace {expected.workspace}" if expected.workspace is not None else ""
            failures.append(
                f"expected {wanted or 'a'} {expected.window_class} window{where}, found {len(matches)}"
            )
    if case.expect_side_by_side and not _side_by_side(fake, case.expect_side_by_side):
        failures.append(f"{' and '.join(case.expect_side_by_side)} should be side by side")
    for window_class in case.expect_absent:
        if fake.windows_of_class(window_class):
            failures.append(f"{window_class} should not be open")
    if case.expect_shown is not None and fake.active_workspace != case.expect_shown:
        failures.append(f"workspace {case.expect_shown} should be shown, not {fake.active_workspace}")
    used = [record.tool for record in report.steps]
    failures.extend(f"must not use {tool}" for tool in case.forbid_tools if tool in used)
    unsupported = report.plan.unsupported if report.plan else ()
    if case.expect_unsupported is True and not unsupported:
        failures.append("should say which part it can't do (unsupported is empty)")
    if case.expect_unsupported is False and unsupported:
        failures.append(f"claimed it can't do: {'; '.join(unsupported)}")
    failures.extend(f"should use {tool}" for tool in case.require_tools if tool not in used)
    return failures


async def run_case(
    case: EvalCase,
    model: ChatModel,
    workdir: Path,
    *,
    include_titles: bool = True,
    harder: ChatModel | None = None,
) -> CaseResult:
    runtime_dir = Path(tempfile.mkdtemp(prefix="sonu-eval-", dir="/tmp"))  # short: socket path limit
    started = time.monotonic()
    try:
        async with contextlib.AsyncExitStack() as stack, FakeHyprland(runtime_dir, signature="eval") as fake:
            fake.apps.update({name: FakeApp(**vars(app)) for name, app in EVAL_APPS.items()})
            focused_address: str | None = None
            for index, window in enumerate(case.windows):
                address = f"0x{0x7000 + index:x}"
                fake.windows.append(
                    make_window(
                        address,
                        window.window_class,
                        window.title,
                        workspace_id=window.workspace,
                        floating=window.floating,
                    )
                    | {"fullscreen": window.fullscreen}
                )
                if window.focused:
                    focused_address = address
                    fake.monitors[0]["activeWorkspace"] = {
                        "id": window.workspace,
                        "name": str(window.workspace),
                    }
            fake.active_address = focused_address
            fake.retile()  # the windows a case starts with sit where a tiler would put them

            apps_home = workdir / "share"
            write_desktop_files(apps_home / "applications")
            env = {
                "HOME": str(workdir),
                "XDG_DATA_HOME": str(apps_home),
                "XDG_DATA_DIRS": str(workdir / "none"),
                "XDG_CURRENT_DESKTOP": "Hyprland",
            }
            catalog = AppCatalog.load(env, which=lambda name: f"/usr/bin/{name}")
            for folder in HOME_FOLDERS:
                (workdir / folder).mkdir(parents=True, exist_ok=True)
            for name in HOME_FILES:
                (workdir / name).parent.mkdir(parents=True, exist_ok=True)
                (workdir / name).write_bytes(b"x")
                os.utime(workdir / name, (time.time() - 86400, time.time() - 86400))
            # The fake PDF is its text (D82): one with a sentence in it, not a scan (D115)
            (workdir / "Documents/invoice march.pdf").write_text("Invoice 42: 120 euros, due 31 March.")
            (workdir / NEWEST_DOWNLOAD).write_bytes(b"png")
            for name, text in PROJECT_FILES.items():
                (workdir / name).parent.mkdir(parents=True, exist_ok=True)
                (workdir / name).write_text(text)
            desktop = await HyprlandDesktop.connect(fake.instance)
            system = FakeSystem(**case.system)
            system.proc = (
                workdir / "proc"
            )  # a program asked to quit is gone from it; nothing is signalled (D81)
            for pid, program, ticks in ((4100, "chromium", 900), (4200, "kitty", 40)):
                running = workdir / "proc" / str(pid)
                running.mkdir(parents=True, exist_ok=True)
                (running / "stat").write_text(
                    f"{pid} ({program}) S 1 1 1 0 -1 0 0 0 0 0 {ticks} 0 0 0 20 0 1 0\n"
                )
                (running / "statm").write_text("1000 40000 0 0 0 0 0\n")
            system.trash_dir = workdir / ".local" / "share" / "Trash"  # gio trash (D75)
            fake.on_url = system.page_opened
            mpv = FakeMpv(runtime_dir / "music")  # SONU's own music player (D77)
            stack.push_async_callback(mpv.aclose)

            def on_exec(argv: list[str]) -> None:
                system.kitty.launched(argv)
                mpv.launched(argv)

            fake.on_exec = on_exec
            fake.proc = workdir / "proc"
            sys_dir = workdir / "sys" / "class" / "thermal" / "thermal_zone0"
            sys_dir.mkdir(parents=True, exist_ok=True)
            (sys_dir / "type").write_text("x86_pkg_temp\n")
            (sys_dir / "temp").write_text("61000\n")
            power_supply = workdir / "power_supply"
            journal = Journal(None)
            stack.callback(journal.close)
            talks = Talks(None)  # a few past conversations (D86)
            stack.callback(talks.close)
            for hours_ago, said, reply in PAST_TALKS:
                talks.add(said, reply, time.time() - hours_ago * 3600)
            if case.battery is not None:
                (power_supply / "BAT1").mkdir(parents=True, exist_ok=True)
                (power_supply / "BAT1" / "capacity").write_text(f"{case.battery}\n")
                (power_supply / "BAT1" / "status").write_text("Discharging\n")
            settings = Settings(apps=AppsSettings(launch_timeout_s=3.0), verify=VerifySettings(timeout_s=2.0))
            (workdir / "Videos").mkdir(exist_ok=True)
            obs = await stack.enter_async_context(
                FakeObs(FakeObsState(recordings_dir=workdir / "Videos", **case.obs))
            )
            notifications = NotificationLog()  # as if the user turned it on
            browsers = Browsers(runtime_dir / "browsers")  # never the user's real browser
            if case.tabs:
                tabs = [
                    FakeTab(
                        i + 1,
                        title,
                        url,
                        active=i == 0,
                        text=f"{title}. Some text on the page.",
                        controls=page_controls(),
                    )
                    for i, (title, url) in enumerate(case.tabs)
                ]

                def shown(tab: FakeTab) -> None:
                    for window in fake.windows:
                        if window["class"] == "zen":
                            window["title"] = f"{tab.title} — Zen Browser"

                await stack.enter_async_context(
                    FakeBrowser(runtime_dir / "browsers", tabs=tabs, on_activate=shown)
                )
            ctx = ToolContext(
                desktop,
                AppResolver(catalog, role_defaults=ROLE_DEFAULTS),
                settings,
                default_terminal="kitty",
                which=lambda name: f"/usr/bin/{name}",
                ancestors=frozenset,
                system=SystemControl(
                    system,
                    power_supply=power_supply,
                    sys=workdir / "sys",
                    home=workdir,
                    proc=workdir / "proc",
                ),
                obs=ObsLink(settings=ObsSettings(enabled=True, port=obs.port, password=obs.password)),
                wake=FakeWake(),
                terminals=SonuTerminals(workdir / "run" / "terminals", system),
                writer=PromptWriter(cast(TextModel, model)) if hasattr(model, "complete_text") else None,
                reader=FakeScreenReader(),
                pages=FakePageReader(),
                journal=journal,
                talks=talks,
                layouts=Layouts(workdir / "data" / "layouts.json"),
                notifications=notifications,
                browsers=browsers,
                music=SonuPlayer(runtime_dir / "music"),
                web=fake_web(),  # never the real web
            )
            for minutes_ago, app, title in case.journal:
                journal.record(app, title, time.time() - minutes_ago * 60)
            for minutes_ago, app, summary, body in case.notifications:
                notifications.add(app, summary, body, time.time() - minutes_ago * 60)
            if case.history or case.bookmarks:
                firefox_profile(workdir, list(case.history), list(case.bookmarks))
            for name, slots in case.layouts.items():
                ctx.layouts.put(Layout(name, tuple(Slot(*slot) for slot in slots)))
            planner: Planner = LLMPlanner(model, include_titles=include_titles)
            if harder is not None:  # as `[models] harder = "deep"` plans (D91)
                planner = RoutedPlanner(LLMPlanner(model), LLMPlanner(harder))
            engine = Engine(
                planner=planner,
                registry=ToolRegistry(),
                ctx=ctx,
                policy=Policy("confirm-risky"),
            )
            confirmations: list[ConfirmRequest] = []

            async def approve(request: ConfirmRequest) -> bool:
                confirmations.append(request)
                return True

            report = await engine.run(case.request, confirm=approve)
            failures = check_expectations(case, report, fake, system, [c.tool for c in confirmations])
            failures += [
                f"OBS {name} should be {wanted!r}, is {getattr(obs.state, name)!r}"
                for name, wanted in case.expect_obs.items()
                if getattr(obs.state, name) != wanted
            ]
            return CaseResult(
                case_id=case.id,
                passed=not failures,
                status=report.status,
                failures=failures,
                tools=[record.tool for record in report.steps],
                planning_s=report.plan.duration_s if report.plan else 0.0,
                total_s=time.monotonic() - started,
                attempts=report.plan.attempts if report.plan else 0,
                confirmations=len(confirmations),
                plan={}
                if report.plan is None
                else {
                    "kind": report.plan.kind,
                    "message": report.plan.message,
                    "steps": [{"tool": s.tool, "args": s.args} for s in report.plan.steps],
                    "unsupported": list(report.plan.unsupported),
                },
            )
    finally:
        shutil.rmtree(runtime_dir, ignore_errors=True)


@dataclass(slots=True)
class EvalSummary:
    model: str
    results: list[CaseResult]

    @property
    def passed(self) -> int:
        return sum(result.passed for result in self.results)

    @property
    def score(self) -> float:
        return self.passed / len(self.results) if self.results else 0.0

    @property
    def mean_planning_s(self) -> float:
        timed = [r.planning_s for r in self.results if r.planning_s]
        return sum(timed) / len(timed) if timed else 0.0


async def run_eval(
    cases: list[EvalCase],
    model: ChatModel,
    workdir: Path,
    *,
    include_titles: bool = True,
    harder: ChatModel | None = None,
) -> EvalSummary:
    """``include_titles=False``: plan the way a cloud planner does (D62), without window titles. ``harder``: a
    bigger local model for hard requests and failures (D91)."""
    results = []
    for case in cases:
        case_dir = workdir / case.id
        case_dir.mkdir(parents=True, exist_ok=True)
        results.append(await run_case(case, model, case_dir, include_titles=include_titles, harder=harder))
    name = f"{model.name} + {harder.name} for harder requests" if harder is not None else model.name
    return EvalSummary(model=name, results=results)
