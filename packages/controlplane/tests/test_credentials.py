"""Credentials, providers and deployments. A credential's secret is never read back."""

from __future__ import annotations

import logging
import secrets
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select

from tallygate.config import crypto
from tallygate.store import schema
from tallygate.store.guard import ORG_OPTION

from .conftest import encodings

if TYPE_CHECKING:
    import httpx2
    from sqlalchemy.ext.asyncio import AsyncConnection

    from tallygate.controlplane.context import Services

    from .conftest import Recorder, World

pytestmark = [pytest.mark.integration, pytest.mark.anyio]

V1 = "/admin/v1"
DEPLOYMENT = {
    "provider": "openai",
    "upstreamModel": "gpt-4o-2024-08-06",
    "capabilities": ["chat", "tools"],
    "contextWindow": 128_000,
    "maxOutputTokens": 16_384,
    "paramSupport": {"logprobs": "drop"},
    "pricing": {
        "inputUsdPerMillion": "2.5",
        "outputUsdPerMillion": "10",
        "cachedInputUsdPerMillion": "1.25",
        "serviceTiers": {"flex": {"inputUsdPerMillion": "1.25", "outputUsdPerMillion": "5"}},
    },
    "tags": ["eu"],
    "enabled": True,
}


async def audit_rows(connection: AsyncConnection, world: World) -> str:
    table = schema.audit_events
    statement = select(table).where(table.c.org_id == world.org.id)
    result = await connection.execute(statement, execution_options={ORG_OPTION: world.org.id})
    return "\n".join(str(dict(row)) for row in result.mappings())


async def test_a_secret_is_never_read_back(
    recorded: httpx2.AsyncClient,
    recorder: Recorder,
    signed_in_admin: dict[str, str],
    world: World,
    connection: AsyncConnection,
    services: Services,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    admin = signed_in_admin
    first, second = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    made = await recorded.post(
        f"{V1}/credentials", headers=admin, json={"name": "openai", "secret": first}
    )
    assert made.status_code == 201, made.text
    url = f"{V1}/credentials/{made.json()['id']}"
    await recorded.get(url, headers=admin)
    await recorded.get(f"{V1}/credentials", headers=admin)
    await recorded.patch(url, headers=admin, json={"secret": second})
    # Errors that carry a secret in the request: a taken name, a stale version, a bad body.
    await recorded.post(
        f"{V1}/credentials", headers=admin, json={"name": "openai", "secret": first}
    )
    await recorded.patch(url, headers=admin | {"if-match": '"1"'}, json={"secret": first})
    await recorded.post(f"{V1}/credentials", headers=admin, json={"name": "Bad!", "secret": first})
    await recorded.post(f"{V1}/credentials", headers=admin, json={"secret": first, "extra": first})
    await recorded.post(
        f"{V1}/credentials", headers=admin, json={"name": "x", "secret": first * 400}
    )
    provider = {"type": "openai", "credential": "openai"}
    await recorded.post(f"{V1}/providers", headers=admin, json={"name": "openai", "spec": provider})
    await recorded.get(f"{V1}/providers", headers=admin)
    await recorded.get(f"{V1}/audit-events", headers=admin)
    statuses = [answer.split("\n", 1)[0] for answer in recorder.answers]
    assert statuses.count("422") == 3
    assert statuses.count("409") == 1
    assert statuses.count("412") == 1

    stored = (
        (
            await connection.execute(
                select(schema.credentials).where(schema.credentials.c.org_id == world.org.id),
                execution_options={ORG_OPTION: world.org.id},
            )
        )
        .mappings()
        .one()
    )
    sealed = crypto.Sealed(stored["ciphertext"], stored["wrapped_dek"], stored["kek_id"])
    opened = crypto.unseal(
        sealed, org_id=world.org.id, credential_id=stored["id"], keyring=services.keyring
    )
    assert opened.get_secret_value() == second

    places = {
        "answers": "\n".join(recorder.answers),
        "audit events": await audit_rows(connection, world),
        "logs": caplog.text,
    }
    material = [first, second]
    for secret in (first, second):
        material += encodings(secret.encode())
    for column in (stored["ciphertext"], stored["wrapped_dek"]):
        material += encodings(column)
    for where, text in places.items():
        for found in material:
            assert found not in text, f"credential material in the {where}"


async def test_providers_and_deployments(
    client: httpx2.AsyncClient, signed_in_admin: dict[str, str]
) -> None:
    admin = signed_in_admin
    secret = {"name": "openai", "secret": secrets.token_urlsafe(32)}
    assert (await client.post(f"{V1}/credentials", headers=admin, json=secret)).status_code == 201
    spec = {
        "type": "openai",
        "credential": "openai",
        "settings": {"organization": "org-1", "extraHeaders": {"x-team": "search"}},
    }
    made = await client.post(
        f"{V1}/providers", headers=admin, json={"name": "openai", "spec": spec}
    )
    assert made.status_code == 201, made.text
    assert made.json()["spec"] == {
        "type": "openai",
        "baseUrl": None,
        "credential": "openai",
        "settings": {
            "organization": "org-1",
            "apiVersion": None,
            "extraHeaders": {"x-team": "search"},
        },
    }
    for wrong in (
        {"type": "openai", "credential": "missing"},
        {"type": "openai_compatible"},
        {"type": "openai", "settings": {"extraHeaders": {"Authorization": "x"}}},
        {"type": "openai", "baseUrl": "ftp://example.com"},
        {"type": "openai_compatible", "baseUrl": "http://10.0.0.5:8000"},
        {"type": "openai_compatible", "baseUrl": "http://169.254.169.254"},
    ):
        answer = await client.post(
            f"{V1}/providers", headers=admin, json={"name": "other", "spec": wrong}
        )
        assert answer.status_code == 422, wrong

    # Replacing a provider is checked the same way, and changes nothing when refused.
    inside = spec | {"baseUrl": "http://10.0.0.5:8000"}
    replaced = await client.put(
        f"{V1}/providers/{made.json()['id']}", headers=admin, json={"spec": inside}
    )
    assert (replaced.status_code, replaced.json()["error"]["type"]) == (422, "forbidden_address")
    kept = await client.get(f"{V1}/providers/{made.json()['id']}", headers=admin)
    assert kept.json()["spec"]["baseUrl"] is None

    deployment = await client.post(
        f"{V1}/deployments", headers=admin, json={"name": "gpt-4o", "spec": DEPLOYMENT}
    )
    assert deployment.status_code == 201, deployment.text
    got = (await client.get(f"{V1}/deployments/{deployment.json()['id']}", headers=admin)).json()
    assert got["spec"]["pricing"]["inputUsdPerMillion"] == "2.5"
    assert got["spec"]["pricing"]["serviceTiers"]["flex"]["outputUsdPerMillion"] == "5"
    assert got["spec"]["paramSupport"] == {"logprobs": "drop"}
    no_limit = DEPLOYMENT | {"maxOutputTokens": None}
    refused = await client.post(
        f"{V1}/deployments", headers=admin, json={"name": "other", "spec": no_limit}
    )
    assert refused.status_code == 422

    in_use = await client.delete(f"{V1}/providers/{made.json()['id']}", headers=admin)
    assert (in_use.status_code, in_use.json()["error"]["type"]) == (409, "conflict")
    credentials = (await client.get(f"{V1}/credentials", headers=admin)).json()["items"]
    still_used = await client.delete(f"{V1}/credentials/{credentials[0]['id']}", headers=admin)
    assert still_used.status_code == 409
