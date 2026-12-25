"""Every kind of config document.

The console, the admin API, `tallyctl` and files in git all use these models. The text
under each field ends up in the generated reference, so it is written for operators.
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Annotated, Literal, Self, override
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from pydantic import (
    AfterValidator,
    Field,
    JsonValue,
    PositiveInt,
    StringConstraints,
    TypeAdapter,
    field_validator,
    model_validator,
)

from tallygate.config.types import ConfigModel, Name, NoDuplicates, Scope, SecretSource, Usd
from tallygate.core.errors import ErrorClass
from tallygate.core.money import LongContext, Money, Pricing

API_VERSION = "tallygate.dev/v1alpha1"

type PluginName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]*$", max_length=63)]
type EmailAddress = Annotated[str, Field(pattern=r"^[^@\s]+@[^@\s]+$")]
type OnStoreFailure = Literal["fail_open", "fail_closed"]


class Metadata(ConfigModel):
    name: Name
    """Unique among documents of the same kind."""


class Document[Kind: str, Spec: ConfigModel](ConfigModel):
    api_version: Literal["tallygate.dev/v1alpha1"]
    kind: Kind
    metadata: Metadata
    spec: Spec


# Providers


class CredentialSpec(ConfigModel):
    value_from: SecretSource
    """Where the secret is. It never appears in the document itself."""


class Credential(Document[Literal["Credential"], CredentialSpec]):
    """A provider's API key, by reference."""


_CREDENTIAL_HEADERS = {"api-key", "authorization", "cookie", "proxy-authorization", "x-api-key"}


def _not_a_credential(name: str) -> str:
    if name.lower() in _CREDENTIAL_HEADERS:
        raise ValueError(f"{name} usually holds a secret; use a Credential")
    return name


type HeaderName = Annotated[
    str, Field(pattern=r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$"), AfterValidator(_not_a_credential)
]
type HeaderValue = Annotated[str, Field(pattern=r"^[\x20-\x7e]*$")]


def _upstream_url(value: str) -> str:
    """Shape only. Whether the address is allowed is checked when it is saved and connected to."""
    url = urlsplit(value)
    if url.scheme not in ("http", "https") or not url.hostname:
        raise ValueError("expected an http or https URL with a host")
    if not value.isascii():
        raise ValueError("a URL can only have ASCII characters; write the host name in Punycode")
    if url.username is not None or url.password is not None:
        raise ValueError("a URL cannot hold a user name or password; use a Credential")
    if url.query or url.fragment:
        raise ValueError("a URL cannot have a query or a fragment")
    _ = url.port  # Raises ValueError if it is not a valid port.
    try:
        url.hostname.encode("idna")
    except UnicodeError:
        raise ValueError("the host name has an empty or too long part") from None
    return value


class ProviderSettings(ConfigModel):
    organization: str | None = None
    """Sent to OpenAI as the `OpenAI-Organization` header."""
    api_version: str | None = None
    """Sent to Anthropic as the `anthropic-version` header."""
    extra_headers: dict[HeaderName, HeaderValue] = {}
    """Added to every request. Headers that carry credentials are refused."""


class ProviderSpec(ConfigModel):
    type: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]
    """The adapter to use: `openai`, `anthropic`, `vllm`, `ollama`, `openai_compatible`, `fake`, or
    the name of one that an installed package adds."""
    base_url: Annotated[str, AfterValidator(_upstream_url)] | None = None
    """Where to send requests. Required for `vllm`, `openai_compatible` and `fake`; others know
    their own."""
    credential: Name | None = None
    """The name of a Credential. Leave it out for servers that need none."""
    settings: ProviderSettings = ProviderSettings()

    @model_validator(mode="after")
    def _has_an_address(self) -> Self:
        if self.type == "openai_compatible" and self.base_url is None:
            raise ValueError("an openai_compatible provider needs a baseUrl")
        return self


class Provider(Document[Literal["Provider"], ProviderSpec]):
    """An account with a model provider, or a model server of your own."""


# Models


class RatesSpec(ConfigModel):
    """Prices in US dollars. Write 0 if something is free."""

    input_usd_per_million: Usd
    """Per million input tokens."""
    output_usd_per_million: Usd
    """Per million output tokens, including reasoning. Write 0 for embeddings."""
    cached_input_usd_per_million: Usd | None = None
    """Per million input tokens read from the provider's prompt cache. Without it, they cost the
    same as other input."""
    cache_write_usd_per_million: Usd | None = None
    """Per million input tokens written to the provider's prompt cache for its shortest
    lifetime. Without it, they cost the same as other input, which is too low for providers
    that charge extra."""
    cache_write_long_usd_per_million: Usd | None = None
    """Per million input tokens written to the prompt cache for a longer lifetime, such as one
    hour. Without it, a request that writes them cannot be priced."""
    audio_input_usd_per_million: Usd | None = None
    """Per million audio input tokens. Without it, a request with audio cannot be priced."""
    audio_output_usd_per_million: Usd | None = None
    """Per million audio output tokens. Without it, a spoken answer cannot be priced."""
    request_usd: Annotated[Usd, Field(json_schema_extra={"default": "0"})] = Money(0)
    """A fixed fee for every request."""

    def to_pricing(self) -> Pricing:
        return Pricing(
            input_per_mtok=self.input_usd_per_million,
            output_per_mtok=self.output_usd_per_million,
            cached_input_per_mtok=self.cached_input_usd_per_million,
            cache_write_per_mtok=self.cache_write_usd_per_million,
            cache_write_long_per_mtok=self.cache_write_long_usd_per_million,
            audio_input_per_mtok=self.audio_input_usd_per_million,
            audio_output_per_mtok=self.audio_output_usd_per_million,
            per_request=self.request_usd,
        )


class LongContextSpec(ConfigModel):
    """Higher prices for the whole request once its input is longer than a threshold."""

    above_input_tokens: PositiveInt
    """The higher prices apply when the input is more than this many tokens. Cached tokens and
    cache writes count. Write the number from the provider's price list: for "up to 272,000"
    and for "over 272,000", write 272000."""
    prices: RatesSpec | None = None
    """The prices above the threshold. Leave them out if you know the provider charges more
    but not how much: such requests then cannot be priced."""


class ServiceTierSpec(RatesSpec):
    long_context: LongContextSpec | None = None


type ServiceTierName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]*$", max_length=63)]


class PricingSpec(ServiceTierSpec):
    """What a deployment charges, in US dollars. Write 0 if something is free.

    Where these prices cannot tell what a request costs, the request cannot be priced. It is
    never recorded as cheaper than it was.
    """

    service_tiers: dict[ServiceTierName, ServiceTierSpec] = {}
    """Prices for the provider's other service tiers, such as `flex` or `priority`, by the name
    it reports in its answers. Each replaces all of the prices above. Answers from a tier that
    is not listed cannot be priced."""

    @field_validator("service_tiers")
    @classmethod
    def _not_the_ordinary_tier(
        cls, tiers: dict[str, ServiceTierSpec]
    ) -> dict[str, ServiceTierSpec]:
        if "default" in tiers:
            raise ValueError("default is the ordinary tier; its prices are the ones above")
        return tiers

    @override
    def to_pricing(self) -> Pricing:
        return replace(
            _with_long_context(self),
            service_tiers={
                name: _with_long_context(tier) for name, tier in self.service_tiers.items()
            },
        )


def _with_long_context(spec: ServiceTierSpec) -> Pricing:
    pricing = RatesSpec.to_pricing(spec)
    if spec.long_context is None:
        return pricing
    above = spec.long_context.prices
    return replace(
        pricing,
        long_context=LongContext(
            above_input_tokens=spec.long_context.above_input_tokens,
            pricing=None if above is None else above.to_pricing(),
        ),
    )


type Capability = Literal["chat", "tools", "vision", "embeddings", "json_schema"]


_NEVER_OPTIONAL = {"model", "messages", "stream", "stream_options"}


class DeploymentSpec(ConfigModel):
    provider: Name
    """The name of a Provider."""
    upstream_model: Annotated[str, StringConstraints(min_length=1)]
    """What the provider calls the model."""
    capabilities: Annotated[list[Capability], Field(min_length=1), NoDuplicates()]
    """What the model can do. Requests that need more are not sent to it."""
    context_window: PositiveInt | None = None
    """The most tokens a request and its answer can have together."""
    max_output_tokens: PositiveInt | None = None
    """The most tokens an answer can have. Required for `chat`, because budgets reserve this much
    when a caller sets no limit."""
    param_support: dict[str, Literal["allow", "drop", "reject"]] = {}
    """What to do with request parameters, by name, where this model differs from what the
    provider's adapter expects. `allow` sends a parameter, `drop` leaves it out and says so in the
    response, and `reject` refuses the request. `forced_tool_choice` and `prefill` stand for
    making the model call a tool, and for a last message from the assistant to continue."""
    pricing: PricingSpec
    tags: Annotated[list[str], NoDuplicates()] = []
    """Your own labels, such as a region."""
    enabled: bool = True

    @model_validator(mode="after")
    def _chat_has_an_output_limit(self) -> Self:
        if "chat" in self.capabilities and self.max_output_tokens is None:
            raise ValueError("a chat deployment needs maxOutputTokens")
        return self

    @field_validator("param_support")
    @classmethod
    def _only_what_can_be_left_out(cls, support: dict[str, str]) -> dict[str, str]:
        for name in support:
            if name in _NEVER_OPTIONAL:
                raise ValueError(f"{name} is always sent")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name):
                raise ValueError("a parameter's name has only letters, digits, _ and -")
        if support.get("prefill") == "drop":
            raise ValueError("prefill can only be allowed or rejected")
        return support


class Deployment(Document[Literal["Deployment"], DeploymentSpec]):
    """One model at one provider, with its limits and prices."""


# Routes


class Target(ConfigModel):
    deployment: Name
    """The name of a Deployment."""
    priority: PositiveInt = 1
    """For the `priority` strategy: lower numbers first, equal numbers in the order listed."""
    weight: PositiveInt = 1
    """For the `weighted` strategy: this target's share of traffic, relative to the others."""


class Backoff(ConfigModel):
    initial_ms: PositiveInt = 200
    """The wait before a deployment is tried again in the same request. It doubles each time
    after that. Moving to a deployment not yet tried does not wait."""
    max_ms: PositiveInt = 2_000
    """The longest wait."""
    jitter: Literal["full", "none"] = "full"
    """`full` waits a random part of the time, so that clients do not retry in step."""

    @model_validator(mode="after")
    def _starts_below_its_maximum(self) -> Self:
        if self.initial_ms > self.max_ms:
            raise ValueError("initialMs cannot be above maxMs")
        return self


# Strict validation would only take an ErrorClass, but documents hold plain strings.
type ErrorClassName = Annotated[ErrorClass, Field(strict=False)]


class Retry(ConfigModel):
    max_attempts: Annotated[int, Field(ge=1, le=10)] = 3
    """The most attempts for one request over all targets, including the first."""
    retry_on: Annotated[list[ErrorClassName], NoDuplicates()] = [
        ErrorClass.RATE_LIMITED,
        ErrorClass.OVERLOADED,
        ErrorClass.TIMEOUT,
        ErrorClass.SERVER_ERROR,
    ]
    """The kinds of failure worth another attempt."""
    backoff: Backoff = Backoff()


class Timeouts(ConfigModel):
    connect_ms: PositiveInt = 2_000
    """To open a connection to the provider."""
    first_byte_ms: PositiveInt = 30_000
    """Until the provider starts to answer."""
    idle_ms: PositiveInt = 60_000
    """Between two chunks of a stream."""
    total_ms: PositiveInt = 300_000
    """For the whole request, including retries."""

    @model_validator(mode="after")
    def _fit_in_the_total(self) -> Self:
        if max(self.connect_ms, self.first_byte_ms, self.idle_ms) > self.total_ms:
            raise ValueError("no timeout can be longer than totalMs")
        return self


class Cache(ConfigModel):
    enabled: bool = False
    """Answer identical requests from the cache."""
    ttl_seconds: PositiveInt = 300
    """How long an answer can be reused."""


def _targets_are_different(targets: list[Target]) -> list[Target]:
    NoDuplicates.check([target.deployment for target in targets])
    return targets


class RouteSpec(ConfigModel):
    strategy: Literal["priority", "weighted"] = "priority"
    """How to choose among the targets."""
    targets: Annotated[list[Target], AfterValidator(_targets_are_different), Field(min_length=1)]
    """The deployments that can answer. Each can be listed once."""
    retry: Retry = Retry()
    timeouts: Timeouts = Timeouts()
    cache: Cache = Cache()
    enabled: bool = True


class Route(Document[Literal["Route"], RouteSpec]):
    """A model alias. Callers send the route's name as `model`."""


# Tenants


class TeamSpec(ConfigModel):
    display_name: str | None = None
    """Shown in the console in place of the name."""
    labels: dict[str, str] = {}
    """Your own labels, such as a cost centre."""


class Team(Document[Literal["Team"], TeamSpec]):
    """A group of people who share projects, budgets and limits."""


class BodyLogging(ConfigModel):
    mode: Literal["none", "metadata", "redacted", "full"] = "none"
    """How much of prompts and answers to store. `metadata` stores their sizes but no text, and
    `redacted` removes what the guardrails find."""
    sample_rate: Annotated[float, Field(ge=0, le=1)] = 1.0
    """The share of requests to store, from 0 to 1."""
    ttl_days: PositiveInt = 30
    """Days until stored bodies are deleted."""


class ProjectSpec(ConfigModel):
    team: Name
    """The name of the Team that owns the project."""
    display_name: str | None = None
    """Shown in the console in place of the name."""
    body_logging: BodyLogging = BodyLogging()


class Project(Document[Literal["Project"], ProjectSpec]):
    """An application. Gateway keys belong to a project."""


# Controls


class Binding(ConfigModel):
    scope: Scope
    enabled: bool = True


class PolicySpec(ConfigModel):
    plugin: PluginName
    """The name of an installed plugin."""
    config: dict[str, JsonValue] = {}
    """Settings for the plugin, which checks them itself. Do not put secrets here."""
    order: int = 100
    """Policies with lower numbers run first."""
    bindings: list[Binding] = []
    """Where the policy applies. Without any, it does nothing."""


class Policy(Document[Literal["Policy"], PolicySpec]):
    """A plugin, such as a guardrail, with its settings and where it applies."""


class RateLimitSpec(ConfigModel):
    """Set at least one of the four limits."""

    scope: Scope
    """What shares the limit."""
    route: Name | None = None
    """Count only requests to this route."""
    requests_per_minute: PositiveInt | None = None
    input_tokens_per_minute: PositiveInt | None = None
    output_tokens_per_minute: PositiveInt | None = None
    max_concurrent: PositiveInt | None = None
    """The most requests in progress at the same time."""
    on_store_failure: OnStoreFailure = "fail_open"
    """When Redis is unavailable: `fail_open` applies approximate local limits, `fail_closed`
    refuses requests."""

    @model_validator(mode="after")
    def _limits_something(self) -> Self:
        limits = (
            self.requests_per_minute,
            self.input_tokens_per_minute,
            self.output_tokens_per_minute,
            self.max_concurrent,
        )
        if all(limit is None for limit in limits):
            raise ValueError("a rate limit needs at least one limit")
        if self.route is not None and self.scope.route is not None:
            raise ValueError("route cannot be set when the scope is a route")
        return self


class RateLimit(Document[Literal["RateLimit"], RateLimitSpec]):
    """How fast something can send requests."""


def _time_zone(value: str) -> str:
    try:
        ZoneInfo(value)
    except (KeyError, OSError, ValueError) as error:  # Unknown, unreadable, or a path.
        raise ValueError("expected an IANA time zone, such as Europe/Oslo") from error
    return value


class BudgetSpec(ConfigModel):
    scope: Scope
    """What spends from the budget."""
    period: Literal["day", "week", "month"]
    """How often the budget starts again."""
    limit_usd: Usd
    action: Literal["block", "alert"] = "block"
    """At the limit: `block` refuses requests, `alert` only reports it."""
    alert_at: Annotated[list[Annotated[int, Field(ge=1, le=100)]], NoDuplicates()] = [50, 80, 100]
    """The percentages of the limit to report."""
    timezone: Annotated[str, AfterValidator(_time_zone)] = "UTC"
    """The IANA time zone in which a period starts at midnight."""
    on_store_failure: OnStoreFailure = "fail_open"
    """When Redis is unavailable: `fail_open` keeps serving with approximate local limits,
    `fail_closed` refuses requests."""


class Budget(Document[Literal["Budget"], BudgetSpec]):
    """How much something can spend in a period."""


class WebhookSink(ConfigModel):
    type: Literal["slack", "webhook"]
    url_from: SecretSource
    """Where the URL is. Anyone who knows it can post to it, so it counts as a secret."""


class EmailSink(ConfigModel):
    type: Literal["email"]
    to: Annotated[list[EmailAddress], Field(min_length=1), NoDuplicates()]


type AlertSinkSpec = Annotated[WebhookSink | EmailSink, Field(discriminator="type")]


class AlertSink(ConfigModel):
    """Where to send budget alerts."""

    api_version: Literal["tallygate.dev/v1alpha1"]
    kind: Literal["AlertSink"]
    metadata: Metadata
    spec: AlertSinkSpec


type AnyDocument = Annotated[
    Credential
    | Provider
    | Deployment
    | Route
    | Team
    | Project
    | Policy
    | RateLimit
    | Budget
    | AlertSink,
    Field(discriminator="kind"),
]

_adapter: TypeAdapter[AnyDocument] = TypeAdapter(AnyDocument)

KINDS: dict[str, type[ConfigModel]] = {
    model.__name__: model
    for model in (
        Credential,
        Provider,
        Deployment,
        Route,
        Team,
        Project,
        Policy,
        RateLimit,
        Budget,
        AlertSink,
    )
}
"""Every kind, in the order in which they build on each other."""


def parse_document(raw: object) -> AnyDocument:
    """Check one document, as a YAML or JSON reader returns it.

    Raises pydantic's `ValidationError` with every problem found.
    """
    return _adapter.validate_python(raw)
