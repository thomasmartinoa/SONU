"""A mistyped command is said, not planned as a request (found on real hardware: `sonu setting preset`)."""

from __future__ import annotations

import io

import pytest
import typer.main

from sonu.cli.app import app
from sonu.daemon.client import _SUBCOMMANDS, mistyped_command, try_run


@pytest.mark.parametrize(
    ("words", "meant"),
    [
        (["setting", "preset", "balanced"], "sonu settings preset balanced"),
        (["memories", "list"], "sonu memory list"),
        (["journals", "show"], "sonu journal show"),
        (["conversation", "forget", "3"], "sonu conversations forget 3"),
        (["settng", "list"], "sonu settings list"),
        (["settings", "preset"], None),  # the real command
        (["setting", "up", "my", "editor"], None),  # a sentence: "up" is no subcommand of settings
        (["setting", "the", "volume", "to", "30"], None),
        (["open", "kitty"], None),
        (["memory"], None),
    ],
)
def test_mistyped_command(words: list[str], meant: str | None) -> None:
    assert mistyped_command(words) == meant


def test_the_subcommand_list_matches_the_real_cli() -> None:
    groups = typer.main.get_command(app).commands  # type: ignore[attr-defined]
    real = {name: set(group.commands) for name, group in groups.items() if hasattr(group, "commands")}
    assert real == _SUBCOMMANDS


def test_a_typo_is_said_and_nothing_is_sent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import socket

    def no_socket(*args: object, **kwargs: object) -> None:
        raise AssertionError("a typo must not reach the daemon")

    monkeypatch.setattr(socket, "socket", no_socket)
    assert try_run(["setting", "preset"], io.StringIO()) == 2
    assert "did you mean `sonu settings preset`" in capsys.readouterr().err
