"""The snapshot's form: one set of bytes for one config (ADR 0021)."""

from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError

from tallygate.config.snapshot import Snapshot, SnapshotConfig, SnapshotCredential, canonical_json

ORG = uuid.UUID(int=1)


def credential(number: int) -> SnapshotCredential:
    return SnapshotCredential(
        id=uuid.UUID(int=number), name=f"c{number}", kek_id="k1", wrapped_dek="00", ciphertext="ff"
    )


def config(*credentials: SnapshotCredential) -> SnapshotConfig:
    return SnapshotConfig(
        org=ORG,
        keys=(),
        credentials=credentials,
        providers=(),
        deployments=(),
        routes=(),
        policies=(),
        rate_limits=(),
        budgets=(),
    )


def test_lists_are_in_order_of_id_once_each() -> None:
    config(credential(1), credential(2))
    for wrong in ((credential(2), credential(1)), (credential(1), credential(1))):
        with pytest.raises(ValidationError, match="in order of id, once each"):
            config(*wrong)


def test_the_bytes_do_not_depend_on_how_it_was_made() -> None:
    made = config(credential(1), credential(2))
    read = SnapshotConfig.model_validate_json(made.canonical())
    assert read.canonical() == made.canonical()
    assert canonical_json({"b": 1, "a": [2, 1]}) == b'{"a":[2,1],"b":1}'


def test_the_version_is_positive_and_the_format_known() -> None:
    snapshot = Snapshot.of(config(), 1)
    data = snapshot.canonical()
    for wrong in (
        data.replace(b'"version":1', b'"version":0'),
        data.replace(b'"format":1', b'"format":2'),
    ):
        with pytest.raises(ValidationError):
            Snapshot.model_validate_json(wrong)
