"""离线配置包保密性、错误上下文与目录完整性。"""

import hashlib
import importlib.util
import os
from dataclasses import replace
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidSignature, InvalidTag
from pydantic import ValidationError

from app.api.admin_step_up import AdminStepUpRequest
from app.catalog_bundle import Catalog, seal
from app.catalog_import import Transfer
from app.services.admin_step_up import admin_intent
from app.services.template import render_template, to_vendor_template
from tests.catalog_samples import package, sample


def test_catalog_requires_right_signer_batch_and_recipient():
    catalog = sample()
    transfer = package(catalog)
    assert transfer.decode() == catalog
    for private in ("演示模板", "您好", "样例", "first-app", "草稿正文", "legacy-order-alpha"):
        assert private.encode() not in transfer.blob
        assert private not in repr(transfer)
    other = package(catalog)
    tampered = transfer.blob[:-1] + bytes([transfer.blob[-1] ^ 1])
    with pytest.raises(ValueError):
        replace(transfer, blob=tampered).decode()
    with pytest.raises(InvalidSignature):
        replace(transfer, blob=tampered, expected=hashlib.sha256(tampered).digest()).decode()
    with pytest.raises(InvalidSignature):
        replace(transfer, target_key=other.target_key).decode()
    with pytest.raises(ValueError):
        replace(transfer, batch=other.batch).decode()
    with pytest.raises(InvalidTag):
        replace(transfer, target_key=transfer.target_key[:32] + other.target_key[32:]).decode()
    assert transfer.intent() != other.intent()
    with pytest.raises(ValidationError):
        AdminStepUpRequest.model_validate({
            "operation": "catalog_import", "target_id": "first-app",
            "parameters": transfer.parameters(), "password": "irrelevant",
        })
    assert admin_intent("catalog_import", "first-app", transfer.parameters()) == transfer.intent()


@pytest.mark.parametrize("defect", [
    "sign_high", "template_high", "mapping", "duplicate", "ambiguous", "secret",
    "default", "position", "unresolved", "duplicate_request", "unsafe_request",
])
def test_invalid_catalog_rejected(defect):
    record = sample().model_dump()
    if defect in {"sign_high", "template_high"}:
        record[defect] = 3
    if defect == "mapping":
        record["signs"][0]["vendor_sign_id"] = "02"
    if defect == "duplicate":
        record["templates"][1]["id"] = 10
    if defect == "ambiguous":
        record["templates"][1].update(vendor_template_id="751", vendor_state="approved")
    if defect == "secret":
        record["policy"]["api_key_hash"] = "not allowed"
    if defect == "default":
        record["signs"][0]["vendor_state"] = "rejected"
    if defect == "position":
        record["templates"][0]["var_specs"][0]["pos"] = 3
    if defect == "duplicate_request":
        record["protected"].append(record["protected"][0])
    if defect == "unsafe_request":
        record["protected"][0]["biz_id"] = "1" + "0" * 10
    if defect == "unresolved":
        record["templates"][1]["vendor_state"] = "pending"
    with pytest.raises(ValidationError):
        Catalog.model_validate(record)


def test_preserved_rendering():
    template = package(sample()).decode().templates[0]
    specs = template.var_specs
    assert specs
    assert to_vendor_template(template.content, specs) == "您好{s12}，识别码为{s6}"
    assert render_template(template.content, specs, ["A" * 12, "B" * 6]).endswith("B" * 6)


def test_host_material_is_one_use_and_rejects_links(tmp_path, monkeypatch):
    script = Path(__file__).resolve().parents[2] / "deploy/scripts/catalog_transfer.py"
    spec = importlib.util.spec_from_file_location("catalog_transfer", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    root = tmp_path / "handoff"
    monkeypatch.setattr(module, "ROOT", root)
    monkeypatch.setattr(module, "ROOT_UID", os.getuid())
    monkeypatch.setattr(module, "CONTAINER_UID", os.getuid())
    monkeypatch.setattr(module.os, "fchown", lambda *_: None)
    monkeypatch.setattr(module.os, "chown", lambda *_: None)
    module.prepare()
    with pytest.raises(FileExistsError):
        module.prepare()
    catalog = sample()
    blob = seal(
        catalog, source_key=(root / "catalog_source").read_bytes(),
        batch=(root / "catalog_batch").read_bytes(),
    )
    out = root / "out/catalog.bin"
    out.write_bytes(blob)
    out.chmod(0o600)
    with pytest.raises(ValueError, match="digest mismatch"):
        module.receive("0" * 64)
    module.receive(hashlib.sha256(blob).hexdigest())
    module.check()
    material = (root / "target").read_bytes()
    assert Transfer(blob, material[:64], material[64:96], material[96:]).decode() == catalog
    with pytest.raises(FileExistsError):
        module.receive(hashlib.sha256(blob).hexdigest())
    (root / "received").unlink()
    (root / "received").symlink_to(out)
    with pytest.raises(OSError):
        module.check()
    (root / "received").unlink()
    (root / "received").hardlink_to(out)
    with pytest.raises(ValueError, match="unsafe transfer file"):
        module.check()
    root.chmod(0o755)
    with pytest.raises(ValueError, match="unsafe transfer directory"):
        module.check()
