"""`/providers` and `/deployments`: where requests go, and the models there.

Everyone signed in reads them, to choose the routes a key may use. Only organisation admins
change them. A provider names its credential, and a deployment its provider, as documents do.
"""

from __future__ import annotations

import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Response

from tallygate.config.documents import DeploymentSpec, ProviderSpec
from tallygate.controlplane.context import Services, ServicesDep
from tallygate.controlplane.pages import DEFAULT_LIMIT, Cursor, Limit, Page, paged
from tallygate.controlplane.pricing import columns, pricing_of
from tallygate.controlplane.resources import (
    IfMatch,
    NewResource,
    Resource,
    ResourceChange,
    expected_version,
    found,
    named,
    stored,
    tag,
)
from tallygate.controlplane.roles import Access, allow
from tallygate.controlplane.upstreams import check_upstream
from tallygate.store import records
from tallygate.store.repositories import OrgScope

providers = APIRouter(prefix="/providers", tags=["providers"])
deployments = APIRouter(prefix="/deployments", tags=["deployments"])


class Provider(Resource[ProviderSpec]):
    """An account with a model provider, or a model server of your own."""


class ProviderPage(Page[Provider]):
    pass


class NewProvider(NewResource[ProviderSpec]):
    pass


class ProviderChange(ResourceChange[ProviderSpec]):
    pass


class Deployment(Resource[DeploymentSpec]):
    """A model at a provider, with its prices."""


class DeploymentPage(Page[Deployment]):
    pass


class NewDeployment(NewResource[DeploymentSpec]):
    pass


class DeploymentChange(ResourceChange[DeploymentSpec]):
    pass


async def _names(scope_list: list[records.Credential] | list[records.Provider]) -> dict[UUID, str]:
    return {row.id: row.name for row in scope_list}


def provider_of(row: records.Provider, credential: str | None) -> Provider:
    document = {
        "type": row.type,
        "baseUrl": row.base_url,
        "credential": credential,
        "settings": row.settings,
    }
    spec = ProviderSpec.model_validate_json(json.dumps(document))
    return Provider.model_validate({**stored(row), "name": row.name, "spec": spec})


async def _provider_columns(
    scope: OrgScope, services: Services, spec: ProviderSpec
) -> dict[str, object]:
    if spec.base_url is not None:
        await check_upstream(
            spec.base_url,
            allow_private=services.settings.allow_private_upstreams,
            resolver=services.resolver,
        )
    credential = None
    if spec.credential is not None:
        credential = await named(scope.credentials, spec.credential, kind="credential")
    return {
        "type": spec.type,
        "base_url": spec.base_url,
        "credential_id": None if credential is None else credential.id,
        "settings": spec.settings.model_dump(mode="json"),
    }


async def _credential_names(scope: OrgScope, rows: list[records.Provider]) -> dict[UUID, str]:
    ids = {row.credential_id for row in rows if row.credential_id is not None}
    if not ids:
        return {}
    return await _names(await scope.credentials.list(among={"id": ids}, limit=500))


async def _one_provider(scope: OrgScope, row: records.Provider) -> Provider:
    names = await _credential_names(scope, [row])
    return provider_of(row, None if row.credential_id is None else names[row.credential_id])


@providers.get("")
async def list_providers(
    access: Annotated[Access, allow("read", "providers")],
    cursor: Cursor = None,
    limit: Limit = DEFAULT_LIMIT,
) -> ProviderPage:
    rows = await access.scope.providers.list(after=cursor, limit=limit)
    names = await _credential_names(access.scope, rows)
    items, next_cursor = paged(
        rows,
        limit,
        lambda row: provider_of(row, names.get(row.credential_id) if row.credential_id else None),
        lambda row: row.id,
    )
    return ProviderPage(items=items, next_cursor=next_cursor)


@providers.post("", status_code=201)
async def create_provider(
    access: Annotated[Access, allow("write", "providers")],
    services: ServicesDep,
    new: NewProvider,
    response: Response,
) -> Provider:
    values = await _provider_columns(access.scope, services, new.spec)
    row = await access.scope.providers.add(
        records.Provider.from_row({"id": services.ids.new(), "name": new.name, **values})
    )
    provider = provider_of(row, new.spec.credential)
    await access.record(
        "create provider", ("provider", row.id), after=provider.model_dump(mode="json")
    )
    tag(response, row.version)
    return provider


@providers.get("/{provider_id}")
async def get_provider(
    access: Annotated[Access, allow("read", "providers")], provider_id: UUID, response: Response
) -> Provider:
    row = await found(access.scope.providers, provider_id)
    tag(response, row.version)
    return await _one_provider(access.scope, row)


@providers.put("/{provider_id}")
async def update_provider(
    access: Annotated[Access, allow("write", "providers")],
    services: ServicesDep,
    provider_id: UUID,
    change: ProviderChange,
    response: Response,
    if_match: IfMatch = None,
) -> Provider:
    old = await found(access.scope.providers, provider_id)
    before = await _one_provider(access.scope, old)
    row = await access.scope.providers.update(
        provider_id,
        await _provider_columns(access.scope, services, change.spec),
        expected_version=expected_version(if_match),
    )
    after = provider_of(row, change.spec.credential)
    await access.record(
        "update provider",
        ("provider", provider_id),
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
    )
    tag(response, row.version)
    return after


@providers.delete("/{provider_id}", status_code=204)
async def delete_provider(
    access: Annotated[Access, allow("write", "providers")],
    provider_id: UUID,
    if_match: IfMatch = None,
) -> None:
    """Only a provider without deployments can be deleted."""
    old = await found(access.scope.providers, provider_id)
    before = await _one_provider(access.scope, old)
    await access.scope.providers.delete(provider_id, expected_version=expected_version(if_match))
    await access.record(
        "delete provider", ("provider", provider_id), before=before.model_dump(mode="json")
    )


def deployment_of(row: records.Deployment, provider: str) -> Deployment:
    document = {
        "provider": provider,
        "upstreamModel": row.upstream_model,
        "capabilities": row.capabilities,
        "contextWindow": row.context_window,
        "maxOutputTokens": row.max_output_tokens,
        "paramSupport": row.param_support,
        "pricing": pricing_of(row).model_dump(mode="json"),
        "tags": row.tags,
        "enabled": row.enabled,
    }
    spec = DeploymentSpec.model_validate_json(json.dumps(document))
    return Deployment.model_validate({**stored(row), "name": row.name, "spec": spec})


async def _deployment_columns(scope: OrgScope, spec: DeploymentSpec) -> dict[str, object]:
    provider = await named(scope.providers, spec.provider, kind="provider")
    return {
        "provider_id": provider.id,
        "upstream_model": spec.upstream_model,
        "capabilities": list(spec.capabilities),
        "context_window": spec.context_window,
        "max_output_tokens": spec.max_output_tokens,
        "param_support": dict(spec.param_support),
        "tags": list(spec.tags),
        "enabled": spec.enabled,
        **columns(spec.pricing),
    }


async def _provider_name(scope: OrgScope, row: records.Deployment) -> str:
    return (await found(scope.providers, row.provider_id)).name


@deployments.get("")
async def list_deployments(
    access: Annotated[Access, allow("read", "deployments")],
    cursor: Cursor = None,
    limit: Limit = DEFAULT_LIMIT,
) -> DeploymentPage:
    rows = await access.scope.deployments.list(after=cursor, limit=limit)
    ids = {row.provider_id for row in rows}
    names = await _names(await access.scope.providers.list(among={"id": ids}, limit=500))
    items, next_cursor = paged(
        rows, limit, lambda row: deployment_of(row, names[row.provider_id]), lambda row: row.id
    )
    return DeploymentPage(items=items, next_cursor=next_cursor)


@deployments.post("", status_code=201)
async def create_deployment(
    access: Annotated[Access, allow("write", "deployments")],
    services: ServicesDep,
    new: NewDeployment,
    response: Response,
) -> Deployment:
    values = await _deployment_columns(access.scope, new.spec)
    row = await access.scope.deployments.add(
        records.Deployment.from_row({"id": services.ids.new(), "name": new.name, **values})
    )
    deployment = deployment_of(row, new.spec.provider)
    await access.record(
        "create deployment", ("deployment", row.id), after=deployment.model_dump(mode="json")
    )
    tag(response, row.version)
    return deployment


@deployments.get("/{deployment_id}")
async def get_deployment(
    access: Annotated[Access, allow("read", "deployments")],
    deployment_id: UUID,
    response: Response,
) -> Deployment:
    row = await found(access.scope.deployments, deployment_id)
    tag(response, row.version)
    return deployment_of(row, await _provider_name(access.scope, row))


@deployments.put("/{deployment_id}")
async def update_deployment(
    access: Annotated[Access, allow("write", "deployments")],
    deployment_id: UUID,
    change: DeploymentChange,
    response: Response,
    if_match: IfMatch = None,
) -> Deployment:
    old = await found(access.scope.deployments, deployment_id)
    before = deployment_of(old, await _provider_name(access.scope, old))
    row = await access.scope.deployments.update(
        deployment_id,
        await _deployment_columns(access.scope, change.spec),
        expected_version=expected_version(if_match),
    )
    after = deployment_of(row, change.spec.provider)
    await access.record(
        "update deployment",
        ("deployment", deployment_id),
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
    )
    tag(response, row.version)
    return after


@deployments.delete("/{deployment_id}", status_code=204)
async def delete_deployment(
    access: Annotated[Access, allow("write", "deployments")],
    deployment_id: UUID,
    if_match: IfMatch = None,
) -> None:
    """Only a deployment that no route sends requests to can be deleted."""
    old = await found(access.scope.deployments, deployment_id)
    before = deployment_of(old, await _provider_name(access.scope, old))
    await access.scope.deployments.delete(
        deployment_id, expected_version=expected_version(if_match)
    )
    await access.record(
        "delete deployment", ("deployment", deployment_id), before=before.model_dump(mode="json")
    )
