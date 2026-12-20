import pytest
from pydantic import ValidationError

from app.api.messages import SendRequestModel
from app.api.reports import ExportFiltersModel
from app.api.web_messages import MessageSearchRequest, WebContentModel
from app.core.query_bounds import SIGNED_BIGINT_MAX, ensure_bigint_id, ensure_page_offset


def test_page_offset_rejects_values_that_cannot_bind_as_bigint() -> None:
    ensure_page_offset(1, 1)
    ensure_page_offset(1_000_000, 100)
    with pytest.raises(ValueError, match="out of bounds"):
        ensure_page_offset(9_223_372_036_854_775_809, 1)
    with pytest.raises(ValueError, match="out of bounds"):
        ensure_page_offset(1_000_001, 1)
    with pytest.raises(ValueError, match="out of bounds"):
        ensure_page_offset(0, 1)
    with pytest.raises(ValueError, match="out of bounds"):
        ensure_page_offset(True, 1)  # type: ignore[arg-type]


def test_bigint_id_keeps_values_above_int32_and_rejects_unsigned_overflow() -> None:
    ensure_bigint_id(2_147_483_648)
    ensure_bigint_id(SIGNED_BIGINT_MAX)
    ensure_bigint_id(None)
    with pytest.raises(ValueError, match="app_id"):
        ensure_bigint_id(SIGNED_BIGINT_MAX + 1)
    with pytest.raises(ValueError, match="app_id"):
        ensure_bigint_id(0)


def test_all_numeric_path_identifiers_have_database_bounds() -> None:
    from app.main import app

    paths = app.openapi()["paths"]
    seen = set()
    for path, operations in paths.items():
        for operation in operations.values():
            for param in operation.get("parameters", []):
                schema = param.get("schema", {})
                if param["in"] != "path" or schema.get("type") != "integer":
                    continue
                seen.add(param["name"])
                assert schema.get("minimum") == 1, path
                assert schema.get("maximum") == SIGNED_BIGINT_MAX, path
    assert {"id", "chunk_id", "resolution_id", "account_id"} <= seen


@pytest.mark.parametrize("value", [0, -1, SIGNED_BIGINT_MAX + 1, True, 1.0])
def test_template_and_export_ids_reject_invalid_json_numbers(value: object) -> None:
    payload = {"category": "notice", "template_id": value, "template_params": []}
    with pytest.raises(ValidationError):
        WebContentModel.model_validate(payload)
    with pytest.raises(ValidationError):
        SendRequestModel.model_validate(
            {**payload, "mobiles": ["13800138000"], "biz_id": "test-bounds"}
        )
    with pytest.raises(ValidationError):
        ExportFiltersModel.model_validate({"app_id": value})
    assert ExportFiltersModel(app_id=SIGNED_BIGINT_MAX).app_id == SIGNED_BIGINT_MAX


@pytest.mark.parametrize("value", ["1" + "０" * 10, "13800138000\n"])
def test_invalid_digits_are_rejected_before_phone_indexing(value: str) -> None:
    with pytest.raises(ValidationError):
        MessageSearchRequest(phone=value)
    with pytest.raises(ValidationError):
        SendRequestModel(category="notice", mobiles=[value], content="通知", biz_id="bad-number")
