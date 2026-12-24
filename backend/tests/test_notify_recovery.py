"""恢复演练须同时绑定源端清单、快照、目标库、权限边界及目标密钥。"""

from __future__ import annotations

import io
import json
import runpy
import sys
from pathlib import Path
from uuid import UUID

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from app.notify import envelope
from scripts_support import notification_recovery as recovery

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy/scripts"))
from restore_drill import RestoreCommandFailure, notification_receipt  # noqa: E402

DB = "sms_restore_drill_qingluan"
DIGEST = "c" * 64
FIRST = UUID(int=1)
SECOND = UUID(int=2)
HEAD = f"d132-v1 {DB} {DIGEST} "
BODY = f"{FIRST} 1\n{SECOND} 4\n"
INVENTORY = f"{HEAD}2\n{BODY}end 2\n"
RECEIPT = dict(database=DB, snapshot_sha256=DIGEST, inventory=2, erased=1, absent=0)


def _read(data: str, db: str = DB, digest: str = DIGEST) -> list[tuple[UUID, int]]:
    return list(recovery.inventory(io.BytesIO(data.encode()), db, digest))


def test_verified_inventory() -> None:
    assert _read(INVENTORY) == [(FIRST, 1), (SECOND, 4)]
    assert _read(f"{HEAD}0\nend 0\n") == []


@pytest.mark.parametrize(
    "bad",
    [
        "",
        HEAD,
        HEAD + "0\n",
        f"{HEAD}2\n{BODY}",
        INVENTORY + " ",
        INVENTORY.replace("end 2", "end 1"),
        INVENTORY.replace(" 4\n", " 0\n"),
        INVENTORY.replace(" 4\n", " 9223372036854775808\n"),
        INVENTORY.replace(str(FIRST), str(SECOND)),
        INVENTORY.replace(str(FIRST), str(UUID(int=4))),
        INVENTORY.replace(str(FIRST), "wrong"),
        INVENTORY.replace(DB, "sms"),
        INVENTORY.replace(DIGEST, "1" * 64),
    ],
)
def test_reject_missing_or_unordered_inventory(bad: str) -> None:
    with pytest.raises(ValueError):
        _read(bad)


@pytest.mark.parametrize("db,digest", [("sms", DIGEST), (DB, "g" * 64), (DB, DIGEST[:-1])])
def test_forbid_production_drill(db: str, digest: str) -> None:
    with pytest.raises(ValueError):
        _read(f"d132-v1 {db} {digest} 0\nend 0\n", db, digest)


def _verification() -> dict[str, object]:
    key = X25519PrivateKey.generate()
    raw = recovery.challenge(dict(RECEIPT), key.public_key())
    return recovery.verify(raw, DB, DIGEST, key)


def test_private_confirmation_required() -> None:
    key = X25519PrivateKey.generate()
    raw = recovery.challenge(dict(RECEIPT), key.public_key())
    with pytest.raises(InvalidTag):
        recovery.verify(raw, DB, DIGEST, X25519PrivateKey.generate())
    with pytest.raises(ValueError):
        recovery.verify(raw, "sms", DIGEST, key)
    altered = json.loads(raw)
    altered["receipt"]["inventory"] = 9
    with pytest.raises(InvalidTag):
        recovery.verify(json.dumps(altered).encode(), DB, DIGEST, key)
    altered = json.loads(raw)
    altered["proof"] = "0" * 64
    with pytest.raises(ValueError):
        recovery.verify(json.dumps(altered).encode(), DB, DIGEST, key)
    result = _verification()
    assert notification_receipt(json.dumps(result), DB, DIGEST) == result
    with pytest.raises(ValueError):
        notification_receipt(json.dumps(result).replace('{"', '{"roles":8,"', 1), DB, DIGEST)


@pytest.mark.parametrize(
    "bad",
    [
        {"database": "sms"},
        {"snapshot_sha256": "f" * 64},
        {"inventory": False},
        {"inventory": 0},
        {"roles": 7},
        {"owners": 2},
        {"erased": -1},
        {"absent": 3},
        {"private_open": 1},
        {"public_denied": False},
        {"extra": True},
    ],
)
def test_reject_unbound_receipt(bad: dict[str, object]) -> None:
    with pytest.raises(RestoreCommandFailure):
        notification_receipt(json.dumps({**_verification(), **bad}), DB, DIGEST)


@pytest.mark.parametrize("label", [envelope.HOST, envelope.CHANNEL])
def test_frozen_envelope_interoperability(label: bytes) -> None:
    ref = runpy.run_path(str(ROOT / "docs/d132/original/contracts/envelope.py"))
    key = X25519PrivateKey.generate()
    context: dict[str, object] = dict.fromkeys(envelope.TARGET_FIELDS, "synthetic")
    context.update(aad_version=1, app_id=7, policy_version=8, recipient_ref="合成")
    aad = envelope.target_aad(context)
    assert ref["target_aad"](context) == aad
    synthetic = b"local challenge"
    sample = envelope.seal(key.public_key(), synthetic, aad, label)
    assert ref["unseal"](key, sample, aad, label) == synthetic
    second = envelope.Envelope(*ref["seal"](key.public_key(), synthetic, aad, label))
    assert second != sample and envelope.unseal(key, second, aad, label) == synthetic
    other = envelope.HOST if label == envelope.CHANNEL else envelope.CHANNEL
    with pytest.raises(InvalidTag):
        envelope.unseal(key, sample, aad, other)
    for field in envelope.TARGET_FIELDS:
        wrong = envelope.target_aad({**context, field: "different"})
        with pytest.raises(InvalidTag):
            envelope.unseal(key, sample, wrong, label)
        with pytest.raises(ValueError):
            envelope.target_aad({**context, field: None})
    with pytest.raises(ValueError):
        envelope.unseal(key, sample._replace(wrapped=sample.wrapped[:-1]), aad, label)


def test_two_exact_column_sets() -> None:
    import importlib
    import re

    from scripts_support.recovery_crypto_probe import (
        RecoveryCryptoProbeError,
        _verify_encrypted_column_inventory,
    )

    baseline = importlib.import_module("migrations.versions.0001_schema_v16")
    rows: list[tuple[str, str]] = []
    for statement in baseline.split_sql_statements((ROOT / "schema.sql").read_text()):
        table = re.search(r"^CREATE TABLE\s+(?:public\.)?(\w+)\s*\(", statement, re.MULTILINE)
        if table is not None:
            rows.extend(
                (table[1], column)
                for column in re.findall(r"^\s*(\w+_enc)\s+", statement, re.MULTILINE)
            )
    assert _verify_encrypted_column_inventory(rows, notify=True) == 19
    legacy = [item for item in rows if not item[0].startswith("notify_")]
    assert _verify_encrypted_column_inventory(legacy) == 15
    for invalid in [legacy, rows[:-1], rows + [("other", "raw_enc")]]:
        with pytest.raises(RecoveryCryptoProbeError):
            _verify_encrypted_column_inventory(invalid, notify=True)
    with pytest.raises(RecoveryCryptoProbeError):
        _verify_encrypted_column_inventory(rows)


def test_bound_material_scope() -> None:
    from app.notify.material import sms_context, template_context
    from app.services.crypto import CryptoService
    from scripts_support.recovery_crypto_probe import (
        RecoveryCryptoProbeError,
        _verify_packed_text_samples,
    )

    service = CryptoService(aes_keys={1: b"a" * 32}, hmac_keys={1: b"b" * 32}, active_version=1)
    for scope in [
        template_context(1, "group_v2", 1, 2, "wecom_app", "notice", "c" * 64),
        sms_context(FIRST, SECOND, FIRST, "recipient"),
    ]:
        data = service.encrypt_bound_packed_text("synthetic", scope)
        assert service.decrypt_bound_packed_text(data, scope) == "synthetic"
        assert (
            _verify_packed_text_samples(
                [(1, data, scope.object_id)],
                service,
                domain=scope.domain,
                table=scope.table,
                column=scope.column,
            )
            == 1
        )
        with pytest.raises(RecoveryCryptoProbeError):
            _verify_packed_text_samples(
                [(1, data, scope.object_id + "0")],
                service,
                domain=scope.domain,
                table=scope.table,
                column=scope.column,
            )
