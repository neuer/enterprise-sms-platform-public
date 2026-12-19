"""发送、查询和管理接口共用的输入边界。"""

from typing import Annotated

from pydantic import Field

from app.core.query_bounds import SIGNED_BIGINT_MAX
from app.services.crypto import PHONE_PATTERN

BigintId = Annotated[int, Field(ge=1, le=SIGNED_BIGINT_MAX)]
# FastAPI 的请求体 Schema 会把上界转换为浮点数，2**63 可精确表示。
JsonBigintId = Annotated[int, Field(strict=True, ge=1, lt=SIGNED_BIGINT_MAX + 1)]
Phone = Annotated[str, Field(pattern=PHONE_PATTERN, max_length=11)]
