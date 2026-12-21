"""How the fake provider reads its instructions."""

from __future__ import annotations

from dataclasses import fields
from datetime import timedelta
from pathlib import Path

import pytest

from tallygate.testing.fake_provider.script import Failure, Script, ScriptError, parse_script

GUIDE = Path(__file__).parents[3] / "docs" / "guides" / "fake-provider.md"


def test_an_empty_script_is_a_fast_short_answer() -> None:
    assert parse_script("") == Script()


def test_every_instruction() -> None:
    text = (
        "latency=300ms,ttft=1.5s,gap=20ms,tokens=200,fail=429@0.1,retry_after=2s,"
        "stall_after=5,drop_after=6,error_after=7"
    )
    assert parse_script(text) == Script(
        latency=timedelta(milliseconds=300),
        ttft=timedelta(milliseconds=1500),
        gap=timedelta(milliseconds=20),
        tokens=200,
        fail=Failure(status=429, probability=0.1),
        retry_after=timedelta(seconds=2),
        stall_after=5,
        drop_after=6,
        error_after=7,
    )


def test_a_failure_without_a_probability_always_happens() -> None:
    assert parse_script("fail=503").fail == Failure(status=503, probability=1.0)


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("tokns=5", "tokns"),
        ("tokens", "tokens"),
        ("tokens=many", "tokens"),
        ("tokens=-1", "tokens"),
        ("latency=300", "latency"),
        ("fail=200", "fail"),
        ("fail=429@2", "fail"),
        ("tokens=1,tokens=2", "tokens"),
    ],
)
def test_mistakes_are_reported_and_not_ignored(text: str, problem: str) -> None:
    with pytest.raises(ScriptError, match=problem):
        parse_script(text)


def test_the_guide_lists_every_instruction_with_a_working_example() -> None:
    documented = {
        example.partition("=")[0]: example
        for line in GUIDE.read_text().splitlines()
        if line.startswith("| `") and "=" in (example := line.split("`")[1])
    }
    assert set(documented) == {field.name for field in fields(Script)}
    parse_script(",".join(documented.values()))
