"""The `tallygate` command: one subcommand for each service that is installed.

A package adds a subcommand by registering a function in the `tallygate.commands` entry point
group. Its docstring is the help text and its arguments are the options (ADR 0002).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from importlib.metadata import EntryPoint, entry_points

import typer

GROUP = "tallygate.commands"

type Command = Callable[[], None]
"""Its arguments are not part of the type, because they differ from one command to the next."""


def installed_commands() -> list[EntryPoint]:
    return sorted(entry_points(group=GROUP), key=lambda command: command.name)


def _load(command: EntryPoint) -> Command:
    function: Command = command.load()
    return function


def build(
    commands: Iterable[EntryPoint], load: Callable[[EntryPoint], Command] = _load
) -> typer.Typer:
    app = typer.Typer(no_args_is_help=True, add_completion=False)

    @app.callback()
    def services() -> None:
        """Run a TallyGate service."""

    for command in commands:
        app.command(command.name)(load(command))
    return app


def main() -> None:
    build(installed_commands())()
