from __future__ import annotations

import copy
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
import yaml
from pydantic import ValidationError

from tallygate.config.documents import (
    API_VERSION,
    KINDS,
    Budget,
    Deployment,
    Project,
    Route,
    parse_document,
)
from tallygate.core.errors import ErrorClass
from tallygate.core.money import LongContext, Money, Pricing

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pydantic import JsonValue

EXAMPLE = Path(__file__).parents[3] / "examples" / "config" / "acme.yaml"
EXAMPLES: list[dict[str, JsonValue]] = list(yaml.safe_load_all(EXAMPLE.read_text()))


def example(kind: str) -> dict[str, JsonValue]:
    return copy.deepcopy(next(item for item in EXAMPLES if item["kind"] == kind))


def with_spec(kind: str, **changes: JsonValue) -> dict[str, JsonValue]:
    """The example of this kind with some fields replaced."""
    document = example(kind)
    spec = document["spec"]
    assert isinstance(spec, dict)
    document["spec"] = {**spec, **changes}
    return document


def without(kind: str, field: str) -> dict[str, JsonValue]:
    document = example(kind)
    spec = document["spec"]
    assert isinstance(spec, dict)
    del spec[field]
    return document


def test_the_kinds() -> None:
    assert set(KINDS) == {
        "AlertSink",
        "Budget",
        "Credential",
        "Deployment",
        "Policy",
        "Project",
        "Provider",
        "RateLimit",
        "Route",
        "Team",
    }


def test_the_example_uses_every_kind() -> None:
    assert {item["kind"] for item in EXAMPLES} == set(KINDS)


@pytest.mark.parametrize("raw", EXAMPLES, ids=lambda raw: raw["kind"])
def test_examples_are_valid_and_survive_a_round_trip(raw: dict[str, JsonValue]) -> None:
    document = parse_document(raw)
    assert document.kind == raw["kind"]
    written = document.model_dump(mode="json", exclude_none=True)
    assert list(written) == ["apiVersion", "kind", "metadata", "spec"]
    assert parse_document(written) == document
    assert parse_document(yaml.safe_load(yaml.safe_dump(written))) == document


def references(value: JsonValue) -> Iterator[tuple[str, str]]:
    """Every `team: search` and the like in a document, as a kind and a name."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key.capitalize() in KINDS and isinstance(item, str):
                yield key.capitalize(), item
            yield from references(item)
    elif isinstance(value, list):
        for item in value:
            yield from references(item)


def test_names_in_the_example_exist() -> None:
    """Nothing checks this for real until snapshots are compiled, so the example is checked here."""
    documents = [parse_document(raw) for raw in EXAMPLES]
    defined = {(document.kind, document.metadata.name) for document in documents}
    used = {reference for raw in EXAMPLES for reference in references(raw["spec"])}
    assert {kind for kind, _ in used} == {
        "Credential",
        "Deployment",
        "Project",
        "Provider",
        "Team",
    }
    assert used <= defined


class TestEnvelope:
    @pytest.mark.parametrize("field", ["apiVersion", "kind", "metadata", "spec"])
    def test_every_part_is_required(self, field: str) -> None:
        document = example("Team")
        del document[field]
        with pytest.raises(ValidationError):
            parse_document(document)

    def test_other_versions_and_kinds_are_refused(self) -> None:
        assert API_VERSION == "tallygate.dev/v1alpha1"
        for change in ({"apiVersion": "tallygate.dev/v2"}, {"kind": "Tenant"}):
            with pytest.raises(ValidationError):
                parse_document({**example("Team"), **change})

    @pytest.mark.parametrize("raw", [None, [], "Team", 1], ids=str)
    def test_a_document_is_a_mapping(self, raw: JsonValue) -> None:
        with pytest.raises(ValidationError):
            parse_document(raw)

    @pytest.mark.parametrize("kind", ["Team", "Route", "Budget", "AlertSink"])
    def test_unknown_fields_are_refused(self, kind: str) -> None:
        with pytest.raises(ValidationError, match="Extra inputs"):
            parse_document(with_spec(kind, limitUSD=1))
        with pytest.raises(ValidationError, match="Extra inputs"):
            parse_document({**example(kind), "status": {}})

    def test_fields_have_one_spelling(self) -> None:
        raw = with_spec("Budget", limit_usd=5)
        with pytest.raises(ValidationError, match="Extra inputs"):
            parse_document(raw)

    def test_an_unquoted_yaml_date_is_an_error_and_not_a_crash(self) -> None:
        raw = yaml.safe_load(EXAMPLE.read_text().split("---")[6].replace('"4711"', "2026-01-02"))
        assert raw["kind"] == "Team"
        with pytest.raises(ValidationError, match="valid string"):
            parse_document(raw)


REFUSED: dict[str, dict[str, JsonValue]] = {
    "credential with a value in it": with_spec("Credential", value="sk-123"),
    "credential from two places": with_spec("Credential", valueFrom={"env": "A", "file": "/a"}),
    "credential from nowhere": with_spec("Credential", valueFrom={}),
    "credential from a relative path": with_spec("Credential", valueFrom={"file": "a/b"}),
    "compatible provider without an address": with_spec("Provider", type="openai_compatible"),
    "address with a password": with_spec("Provider", baseUrl="https://user:pw@example.com/v1"),
    "address with a query": with_spec("Provider", baseUrl="https://example.com/v1?key=1"),
    "address without a host": with_spec("Provider", baseUrl="https:///v1"),
    "address with a bad port": with_spec("Provider", baseUrl="https://example.com:port/v1"),
    "address that is not ASCII": with_spec("Provider", baseUrl="https://exämple.com/v1"),
    "address that is a file": with_spec("Provider", baseUrl="file:///etc/passwd"),
    "address with an empty part": with_spec("Provider", baseUrl="https://api..example.com/v1"),
    "address with a long part": with_spec("Provider", baseUrl=f"https://{'a' * 64}.example.com"),
    "credential in a header": with_spec(
        "Provider", settings={"extraHeaders": {"Authorization": "Bearer sk-1"}}
    ),
    "header with a line break": with_spec(
        "Provider", settings={"extraHeaders": {"x-a": "1\r\nx-b: 2"}}
    ),
    "header with a bad name": with_spec("Provider", settings={"extraHeaders": {"x a": "1"}}),
    "deployment without prices": without("Deployment", "pricing"),
    "deployment without an output price": with_spec(
        "Deployment", pricing={"inputUsdPerMillion": 1}
    ),
    "chat without an output limit": without("Deployment", "maxOutputTokens"),
    "deployment that can do nothing": with_spec("Deployment", capabilities=[]),
    "unknown capability": with_spec("Deployment", capabilities=["telepathy"]),
    "unknown way to handle a parameter": with_spec(
        "Deployment", paramSupport={"temperature": "ignore"}
    ),
    "parameter that is always sent": with_spec("Deployment", paramSupport={"messages": "drop"}),
    "parameter with a strange name": with_spec("Deployment", paramSupport={"a b": "drop"}),
    "leaving out a message": with_spec("Deployment", paramSupport={"prefill": "drop"}),
    "route without targets": with_spec("Route", targets=[]),
    "route with a target twice": with_spec(
        "Route", targets=[{"deployment": "a"}, {"deployment": "a", "priority": 2}]
    ),
    "strategy that is not built yet": with_spec("Route", strategy="least_cost"),
    "target without any weight": with_spec("Route", targets=[{"deployment": "a", "weight": 0}]),
    "retry on an unknown error": with_spec("Route", retry={"retryOn": ["bad_luck"]}),
    "no attempts": with_spec("Route", retry={"maxAttempts": 0}),
    "backoff that starts above its maximum": with_spec(
        "Route", retry={"backoff": {"initialMs": 500, "maxMs": 100}}
    ),
    "timeout longer than the total": with_spec(
        "Route", timeouts={"firstByteMs": 2000, "totalMs": 1000}
    ),
    "project without a team": without("Project", "team"),
    "sampling more than everything": with_spec("Project", bodyLogging={"sampleRate": 1.5}),
    "policy without a plugin": without("Policy", "plugin"),
    "policy bound to nothing": with_spec("Policy", bindings=[{"scope": {}}]),
    "rate limit without a limit": with_spec(
        "RateLimit", requestsPerMinute=None, maxConcurrent=None
    ),
    "rate limit of zero": with_spec("RateLimit", requestsPerMinute=0),
    "rate limit with two routes": with_spec("RateLimit", scope={"route": "a"}, route="b"),
    "budget without a limit": without("Budget", "limitUsd"),
    "negative budget": with_spec("Budget", limitUsd=-1),
    "unknown time zone": with_spec("Budget", timezone="Mars/Olympus"),
    "time zone that is a path": with_spec("Budget", timezone="../../etc/passwd"),
    "alert above the limit": with_spec("Budget", alertAt=[101]),
    "same alert twice": with_spec("Budget", alertAt=[50, 50]),
    "number as a string": with_spec("RateLimit", requestsPerMinute="600"),
    "service tier named default": with_spec(
        "Deployment",
        pricing={
            "inputUsdPerMillion": 1,
            "outputUsdPerMillion": 1,
            "serviceTiers": {"default": {"inputUsdPerMillion": 1, "outputUsdPerMillion": 1}},
        },
    ),
    "service tier inside a service tier": with_spec(
        "Deployment",
        pricing={
            "inputUsdPerMillion": 1,
            "outputUsdPerMillion": 1,
            "serviceTiers": {
                "flex": {"inputUsdPerMillion": 1, "outputUsdPerMillion": 1, "serviceTiers": {}}
            },
        },
    ),
    "threshold of zero": with_spec(
        "Deployment",
        pricing={
            "inputUsdPerMillion": 1,
            "outputUsdPerMillion": 1,
            "longContext": {"aboveInputTokens": 0},
        },
    ),
    "threshold inside a threshold": with_spec(
        "Deployment",
        pricing={
            "inputUsdPerMillion": 1,
            "outputUsdPerMillion": 1,
            "longContext": {
                "aboveInputTokens": 10,
                "prices": {
                    "inputUsdPerMillion": 2,
                    "outputUsdPerMillion": 2,
                    "longContext": {"aboveInputTokens": 20},
                },
            },
        },
    ),
    "unknown sink": with_spec("AlertSink", type="pager"),
    "sink with its address in the open": with_spec("AlertSink", urlFrom="https://example.com"),
    "email to nobody": {**example("AlertSink"), "spec": {"type": "email", "to": []}},
    "email to something else": {**example("AlertSink"), "spec": {"type": "email", "to": ["me"]}},
}


@pytest.mark.parametrize("raw", REFUSED.values(), ids=REFUSED.keys())
def test_mistakes_are_refused(raw: dict[str, JsonValue]) -> None:
    with pytest.raises(ValidationError):
        parse_document(raw)


class TestMeaning:
    def test_deployment_prices_become_the_type_costs_are_computed_from(self) -> None:
        deployment = parse_document(example("Deployment"))
        assert isinstance(deployment, Deployment)
        assert deployment.spec.pricing.to_pricing() == Pricing(
            input_per_mtok=Money(2_000_000),
            output_per_mtok=Money(8_000_000),
            cached_input_per_mtok=Money(200_000),
            cache_write_per_mtok=Money(2_500_000),
            per_request=Money(0),
            long_context=LongContext(
                above_input_tokens=200_000,
                pricing=Pricing(
                    input_per_mtok=Money(4_000_000),
                    output_per_mtok=Money(12_000_000),
                    cached_input_per_mtok=Money(400_000),
                    cache_write_per_mtok=Money(5_000_000),
                ),
            ),
            service_tiers={
                "flex": Pricing(
                    input_per_mtok=Money(1_000_000),
                    output_per_mtok=Money(4_000_000),
                    cached_input_per_mtok=Money(100_000),
                )
            },
        )

    def test_a_threshold_can_be_declared_without_its_prices(self) -> None:
        raw = with_spec(
            "Deployment",
            pricing={
                "inputUsdPerMillion": 1,
                "outputUsdPerMillion": 5,
                "audioInputUsdPerMillion": "32",
                "longContext": {"aboveInputTokens": 100_000},
            },
        )
        deployment = parse_document(raw)
        assert isinstance(deployment, Deployment)
        pricing = deployment.spec.pricing.to_pricing()
        assert pricing.long_context == LongContext(above_input_tokens=100_000, pricing=None)
        assert pricing.audio_input_per_mtok == Money(32_000_000)
        assert pricing.cache_write_long_per_mtok is None

    def test_an_embeddings_deployment_needs_no_output_limit(self) -> None:
        raw = without("Deployment", "maxOutputTokens")
        assert isinstance(raw["spec"], dict)
        raw["spec"]["capabilities"] = ["embeddings"]
        assert isinstance(parse_document(raw), Deployment)

    def test_route_defaults(self) -> None:
        raw = {**example("Route"), "spec": {"targets": [{"deployment": "a"}]}}
        route = parse_document(raw)
        assert isinstance(route, Route)
        assert route.spec == parse_document(with_spec("Route", targets=[{"deployment": "a"}])).spec
        assert ErrorClass.BAD_REQUEST not in route.spec.retry.retry_on

    def test_bodies_are_not_logged_unless_asked(self) -> None:
        project = parse_document({**example("Project"), "spec": {"team": "search"}})
        assert isinstance(project, Project)
        assert project.spec.body_logging.mode == "none"

    def test_budget_defaults_keep_traffic_flowing_without_redis(self) -> None:
        raw: JsonValue = {
            **example("Budget"),
            "spec": {"scope": {"org": True}, "period": "day", "limitUsd": "0.5"},
        }
        budget = parse_document(raw)
        assert isinstance(budget, Budget)
        assert budget.spec.limit_usd == Money(500_000)
        assert budget.spec.on_store_failure == "fail_open"
        assert budget.spec.action == "block"
        assert budget.spec.alert_at == [50, 80, 100]
        assert budget.spec.timezone == "UTC"
