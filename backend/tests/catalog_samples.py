"""签名模板迁移仅使用随机传输材料与合成应用配置。"""

import hashlib
import os
from datetime import UTC, datetime, timedelta

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.catalog_bundle import Catalog, Policy, ProtectedRequest, Sign, Template, seal
from app.catalog_import import Transfer


def sample() -> Catalog:
    stamp = datetime.now(UTC)
    return Catalog(
        policy=Policy(
            name="first-app", dept="operations", allowed_categories="verify",
            daily_quota=400, allowed_ips=[], rate_limit_per_min=23, default_sign="样例",
            blacklist_check=True, freq_override={"verify_per_minute": 2},
        ),
        signs=[Sign(
            id=7, name="样例", vendor_sign_id="311", vendor_state="approved",
            vendor_reject_reason=None, created_by="test", created_at=stamp,
        )],
        templates=[
            Template(
                id=10, name="演示模板", content="您好{1}，识别码为{2}",
                var_specs=[{"pos": 1, "max_len": 12}, {"pos": 2, "max_len": 6}],
                dept="", vendor_template_id="751", vendor_state="approved",
                vendor_reject_reason=None, created_by="fixture", created_at=stamp,
                updated_at=stamp,
            ),
            Template(
                id=19, name="未提交草稿", content="草稿正文", var_specs=None, dept="legacy",
                vendor_template_id=None, vendor_state="draft", vendor_reject_reason=None,
                created_by="fixture", created_at=stamp, updated_at=stamp,
            ),
        ],
        sign_high=40, template_high=55,
        protected=[ProtectedRequest(
            biz_id="legacy-order-alpha", expires_at=stamp + timedelta(hours=2),
        )],
    )


def package(catalog: Catalog) -> Transfer:
    key, aes, batch = Ed25519PrivateKey.generate(), os.urandom(32), os.urandom(32)
    encrypted = seal(catalog, source_key=key.private_bytes_raw() + aes, batch=batch)
    return Transfer(
        encrypted, key.public_key().public_bytes_raw() + aes, batch,
        hashlib.sha256(encrypted).digest(),
    )
