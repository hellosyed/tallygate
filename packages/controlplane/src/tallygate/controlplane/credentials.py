"""`/credentials`: providers' API keys. Organisation admins only.

A credential's secret can be written, and never read back: it is sealed with envelope encryption
(ADR 0017) before it is stored, and no answer, error or audit event holds it. Providers refer to
a credential by name.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Response
from pydantic import Field, SecretStr

from tallygate.config import crypto
from tallygate.config.types import Name
from tallygate.controlplane.context import ServicesDep
from tallygate.controlplane.models import ApiModel
from tallygate.controlplane.pages import DEFAULT_LIMIT, Cursor, Limit, Page, paged
from tallygate.controlplane.resources import IfMatch, expected_version, found, tag
from tallygate.controlplane.roles import Access, allow
from tallygate.store import records

router = APIRouter(prefix="/credentials", tags=["credentials"])

Secret = Annotated[SecretStr, Field(min_length=1, max_length=16_384)]


class Credential(ApiModel):
    id: UUID
    name: str
    kind: Literal["api_key"]
    kek_id: str
    """The key-encryption key its data key is wrapped with."""
    rotated_at: datetime | None
    """When its secret was last replaced."""
    version: int
    created_at: datetime
    updated_at: datetime


class CredentialPage(Page[Credential]):
    pass


class NewCredential(ApiModel):
    name: Name
    kind: Literal["api_key"] = "api_key"
    secret: Secret
    """Written, never read back."""


class CredentialChange(ApiModel):
    secret: Secret
    """The new secret. Providers that use the credential switch to it."""


def credential_of(row: records.Credential) -> Credential:
    return Credential.model_validate(
        {
            "id": row.id,
            "name": row.name,
            "kind": row.kind,
            "kek_id": row.kek_id,
            "rotated_at": row.rotated_at,
            "version": row.version,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }
    )


def _seal(
    services: ServicesDep, access: Access, credential_id: UUID, secret: SecretStr
) -> crypto.Sealed:
    return crypto.seal(
        secret, org_id=access.caller.org, credential_id=credential_id, keyring=services.keyring
    )


@router.get("")
async def list_credentials(
    access: Annotated[Access, allow("read", "credentials")],
    cursor: Cursor = None,
    limit: Limit = DEFAULT_LIMIT,
) -> CredentialPage:
    rows = await access.scope.credentials.list(after=cursor, limit=limit)
    items, next_cursor = paged(rows, limit, credential_of, lambda row: row.id)
    return CredentialPage(items=items, next_cursor=next_cursor)


@router.post("", status_code=201)
async def create_credential(
    access: Annotated[Access, allow("write", "credentials")],
    services: ServicesDep,
    new: NewCredential,
    response: Response,
) -> Credential:
    credential_id = services.ids.new()
    sealed = _seal(services, access, credential_id, new.secret)
    row = await access.scope.credentials.add(
        records.Credential(
            id=credential_id,
            name=new.name,
            kind=new.kind,
            ciphertext=sealed.ciphertext,
            wrapped_dek=sealed.wrapped_dek,
            kek_id=sealed.kek_id,
        )
    )
    credential = credential_of(row)
    await access.record(
        "create credential", ("credential", row.id), after=credential.model_dump(mode="json")
    )
    tag(response, row.version)
    return credential


@router.get("/{credential_id}")
async def get_credential(
    access: Annotated[Access, allow("read", "credentials")],
    credential_id: UUID,
    response: Response,
) -> Credential:
    row = await found(access.scope.credentials, credential_id)
    tag(response, row.version)
    return credential_of(row)


@router.patch("/{credential_id}")
async def update_credential(
    access: Annotated[Access, allow("write", "credentials")],
    services: ServicesDep,
    credential_id: UUID,
    change: CredentialChange,
    response: Response,
    if_match: IfMatch = None,
) -> Credential:
    """Replace the secret, sealed under a new data key."""
    old = await found(access.scope.credentials, credential_id)
    sealed = _seal(services, access, credential_id, change.secret)
    row = await access.scope.credentials.update(
        credential_id,
        {
            "ciphertext": sealed.ciphertext,
            "wrapped_dek": sealed.wrapped_dek,
            "kek_id": sealed.kek_id,
            "rotated_at": datetime.now(UTC),
        },
        expected_version=expected_version(if_match),
    )
    before, after = credential_of(old), credential_of(row)
    await access.record(
        "replace credential secret",
        ("credential", credential_id),
        before=before.model_dump(mode="json"),
        after=after.model_dump(mode="json"),
    )
    tag(response, row.version)
    return after


@router.delete("/{credential_id}", status_code=204)
async def delete_credential(
    access: Annotated[Access, allow("write", "credentials")],
    credential_id: UUID,
    if_match: IfMatch = None,
) -> None:
    """Only a credential that no provider uses can be deleted."""
    old = await found(access.scope.credentials, credential_id)
    await access.scope.credentials.delete(
        credential_id, expected_version=expected_version(if_match)
    )
    await access.record(
        "delete credential",
        ("credential", credential_id),
        before=credential_of(old).model_dump(mode="json"),
    )
