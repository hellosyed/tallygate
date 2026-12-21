"""The temporary configuration file."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tallygate.core.clock import ManualClock
from tallygate.dataplane.static_config import ConfigError, StaticConfig, load_config, read_config
from tallygate.providers.adapter import Endpoint
from tallygate.providers.openai_compatible import OpenAICompatibleAdapter
from tallygate.providers.param_support import Handling

EXAMPLES = Path(__file__).parents[3] / "examples" / "config"
CLOCK = ManualClock(datetime(2026, 12, 21, tzinfo=UTC))

PROVIDER = "{type: openai_compatible, baseUrl: 'http://vllm:8000/v1/'}"
DEPLOYMENT = (
    "{provider: p, upstreamModel: big, capabilities: [chat], maxOutputTokens: 9, "
    "pricing: {inputUsdPerMillion: 0, outputUsdPerMillion: 0}%s}"
)
ROUTE = "{targets: [{deployment: d}]}"


def document(kind: str, name: str, spec: str) -> str:
    metadata = f"metadata: {{name: {name}}}"
    return f"apiVersion: tallygate.dev/v1alpha1\nkind: {kind}\n{metadata}\nspec: {spec}\n"


def config(
    *more: str, provider: str = PROVIDER, deployment: str = DEPLOYMENT % "", route: str = ROUTE
) -> StaticConfig:
    documents = [
        document("Provider", "p", provider),
        document("Deployment", "d", deployment),
        document("Route", "chat", route),
        *more,
    ]
    return read_config("---\n".join(documents), CLOCK)


def test_a_route_leads_to_a_model_at_a_provider() -> None:
    target = config().targets["chat"]
    assert target.adapter is OpenAICompatibleAdapter
    assert target.endpoint == Endpoint(name="p", base_url="http://vllm:8000/v1")
    assert (target.deployment.model, target.deployment.max_output_tokens) == ("big", 9)
    assert (target.deployment.timeouts.connect, target.deployment.timeouts.total) == (2, 300)
    assert target.capabilities == {"chat"}


def test_the_example_can_be_loaded() -> None:
    loaded = load_config(EXAMPLES / "local.yaml", CLOCK)
    assert set(loaded.targets) == {"chat-default", "embeddings-default"}


def test_openai_has_a_known_address() -> None:
    assert config(provider="{type: openai}").targets["chat"].endpoint.base_url == (
        "https://api.openai.com/v1"
    )


def test_the_first_enabled_target_by_priority_is_used() -> None:
    targets = ", ".join(
        f"{{deployment: {name}, priority: {priority}}}"
        for name, priority in [("a", 3), ("b", 1), ("d", 2)]
    )
    route = f"{{targets: [{targets}]}}"
    disabled = document("Deployment", "b", DEPLOYMENT % ", enabled: false")
    other = document("Deployment", "a", (DEPLOYMENT % "").replace("big", "other"))
    assert config(disabled, other, route=route).targets["chat"].deployment.model == "big"


def test_a_deployment_can_differ_from_its_adapter() -> None:
    support = ", paramSupport: {user: allow, seed: reject}"
    ollama = config(provider="{type: ollama}", deployment=DEPLOYMENT % support).targets["chat"]
    assert ollama.param_support.of("user") is Handling.ALLOW
    assert ollama.param_support.of("seed") is Handling.REJECT
    assert ollama.param_support.of("n") is Handling.REJECT


def test_a_disabled_route_is_not_served() -> None:
    more = document("Route", "unused", "{targets: [{deployment: d}], enabled: false}")
    assert set(config(more).targets) == {"chat"}


def test_credentials_from_the_environment_and_from_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = (
        "{type: openai, credential: key, settings: {organization: org-1, extraHeaders: {X-A: b}}}"
    )
    monkeypatch.setenv("SOME_KEY", "from-env")
    (tmp_path / "key").write_text("from-file\n")
    for source, expected in [
        ("{env: SOME_KEY}", "from-env"),
        (f"{{file: {tmp_path}/key}}", "from-file"),
    ]:
        loaded = config(
            document("Credential", "key", f"{{valueFrom: {source}}}"), provider=provider
        )
        endpoint = loaded.targets["chat"].endpoint
        assert endpoint.credential == expected
        assert endpoint.organization == "org-1"
        assert endpoint.headers == {"X-A": "b"}
        assert expected not in repr(loaded)


@pytest.mark.parametrize("value", ["", "two\nlines", "sp ace", "naïve"])
def test_a_bad_credential_is_an_error_that_does_not_show_it(
    value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SOME_KEY", value)
    credential = document("Credential", "key", "{valueFrom: {env: SOME_KEY}}")
    with pytest.raises(ConfigError, match="SOME_KEY") as caught:
        config(credential, provider="{type: openai, credential: key}")
    assert not value or value not in str(caught.value)


def test_a_missing_credential_file_is_an_error(tmp_path: Path) -> None:
    credential = document("Credential", "key", f"{{valueFrom: {{file: {tmp_path}/none}}}}")
    with pytest.raises(ConfigError, match="none"):
        config(credential, provider="{type: openai, credential: key}")


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        ({"provider": "{type: gemini}"}, "Provider p: there is no provider type gemini"),
        ({"provider": "{type: fake}"}, "needs a baseUrl"),
        ({"provider": "{type: openai, credential: none}"}, "Credential none"),
        ({"deployment": DEPLOYMENT.replace("provider: p", "provider: x") % ""}, "Provider x"),
        ({"deployment": DEPLOYMENT % ", enabled: false"}, "disabled"),
        ({"route": "{targets: [{deployment: x}]}"}, "Deployment x"),
        ({"route": "{targets: [{deployment: d}], strategy: weighted}"}, "priority"),
        ({"route": "{targets: [{deployment: d}], cache: {enabled: true}}"}, "no cache"),
        ({"route": "{targets: [{deployment: d}], enabled: false}"}, "nothing to serve"),
        ({"route": "{targets: []}"}, "document 3: Route.spec.targets"),
    ],
)
def test_mistakes(changes: dict[str, str], problem: str) -> None:
    with pytest.raises(ConfigError, match=re.escape(problem)):
        config(**changes)


def test_a_document_that_would_have_no_effect_is_refused() -> None:
    budget = document("Budget", "b", "{scope: {org: true}, period: day, limitUsd: 5}")
    with pytest.raises(ConfigError, match="Budget b"):
        config(budget)


def test_two_documents_with_the_same_name_are_refused() -> None:
    with pytest.raises(ConfigError, match="Route chat is defined twice"):
        config(document("Route", "chat", ROUTE))


@pytest.mark.parametrize(
    "text",
    [
        "a: 1\na: 2",
        "a: {b: 1, b: 2}",
        "- {b: 1, b: 2}",
        "a: [1",
        "a: !!python/object:os.system {}",
    ],
)
def test_yaml_that_is_wrong_or_ambiguous_is_refused(text: str) -> None:
    """PyYAML would keep the last of two equal keys without a word."""
    with pytest.raises(ConfigError, match="YAML"):
        read_config(text, CLOCK)


def test_yaml_merge_keys_still_work() -> None:
    text = "x: &base {a: 1}\ny: {<<: *base, b: 2}"
    with pytest.raises(ConfigError, match="document 1"):
        read_config(text, CLOCK)


def test_a_file_that_cannot_be_read(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot read"):
        load_config(tmp_path / "none.yaml", CLOCK)
