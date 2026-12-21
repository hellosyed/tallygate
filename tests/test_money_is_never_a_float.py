"""A lint check ruff has no rule for: nothing named like money may be typed as a float.

The type checker already keeps floats out of `Money`. This catches the other way in, a
new field or argument such as `cost: float` that never touches `Money` at all.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

ROOT = Path(__file__).parent.parent
MONEY_WORDS = {
    "cost",
    "costs",
    "fee",
    "micros",
    "money",
    "price",
    "prices",
    "spend",
    "spent",
    "usd",
}


def annotated_names(tree: ast.AST) -> Iterator[tuple[int, str, ast.expr]]:
    for node in ast.walk(tree):
        match node:
            case ast.AnnAssign(target=ast.Name(id=name) | ast.Attribute(attr=name)):
                yield node.lineno, name, node.annotation
            case ast.arg(arg=name, annotation=ast.expr() as annotation):
                yield node.lineno, name, annotation
            case (
                ast.FunctionDef(name=name, returns=ast.expr() as annotation)
                | ast.AsyncFunctionDef(name=name, returns=ast.expr() as annotation)
            ):
                yield node.lineno, name, annotation


def float_money(source: str) -> list[str]:
    return [
        f"line {line}: {name}"
        for line, name, annotation in annotated_names(ast.parse(source))
        if MONEY_WORDS & set(name.lower().split("_"))
        and any(isinstance(node, ast.Name) and node.id == "float" for node in ast.walk(annotation))
    ]


@pytest.mark.parametrize(
    "source",
    [
        "cost: float = 0",
        "self.total_cost: float = 0",
        "class A:\n    limit_usd: float | None = None",
        "def charge(price: float) -> None: ...",
        "def request_cost() -> float: ...",
        "async def total_spend() -> dict[str, float]: ...",
    ],
)
def test_the_check_finds_float_money(source: str) -> None:
    assert len(float_money(source)) == 1


def test_the_check_allows_other_floats() -> None:
    assert (
        float_money("sample_rate: float = 1.0\ncost: Money\ndef feed(x: float) -> int: ...") == []
    )


def test_no_package_uses_float_money() -> None:
    found = {
        str(path.relative_to(ROOT)): problems
        for path in sorted(ROOT.glob("packages/*/src/**/*.py"))
        if (problems := float_money(path.read_text()))
    }
    assert found == {}
