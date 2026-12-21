"""The `tallygate` command finds its subcommands in whatever is installed."""

from __future__ import annotations

from importlib.metadata import EntryPoint

from typer.testing import CliRunner

from tallygate.cli.main import GROUP, build, installed_commands

GREET = EntryPoint("greet", "somewhere:greet", GROUP)
calls: list[tuple[str, int]] = []


def greet(name: str = "you", times: int = 1) -> None:
    """Say hello."""
    calls.append((name, times))


def test_a_command_is_a_function_with_type_hints() -> None:
    app = build([GREET], load=lambda _: greet)
    result = CliRunner().invoke(app, ["greet", "--name", "Ada", "--times", "2"])
    assert result.exit_code == 0, result.output
    assert calls == [("Ada", 2)]


def test_help_lists_commands_with_their_first_line() -> None:
    app = build([GREET], load=lambda _: greet)
    result = CliRunner().invoke(app, ["--help"])
    assert "greet" in result.output
    assert "Say hello" in result.output


def test_services_in_this_workspace_are_found() -> None:
    assert {"dataplane", "fake-provider"} <= {command.name for command in installed_commands()}
