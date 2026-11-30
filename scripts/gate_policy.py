"""本地与 CI 共用的测试分区、静态检查及廉价合同清单。"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType

CRITICAL_MARKERS = ("property", "concurrency", "fault_injection", "authorization", "idempotency")
ISOLATED_EXTRA_NODES = frozenset(
    f"tests/test_auth_transition_integrity.py::{name}"
    for name in (
        "test_real_redis_wrong_type_does_not_block_pending_hash_tail",
        "test_real_redis_due_only_orphan_never_writes_lock_audit",
        "test_real_redis_pending_hash_persists_until_ack",
    )
)
# 实测占用整片的大用例独占 runner；其余用例仍自动分配，新增测试不会遗漏。
UNIT_COSTLY_NODES = frozenset({
    "tests/test_raw_spill_frames.py::test_fragmented_64mib_is_complete_too_large_not_truncated[1]",
})
POSTGRES_COSTLY_MODULES = frozenset({"tests/integration/test_idempotency_claim_lease_postgres.py"})
FRONTEND_CONTRACT_TESTS = ("tests/test_frontend_contract.py",)
GATE_CONTRACT_TESTS = (
    *FRONTEND_CONTRACT_TESTS,
    "tests/test_ci_workflows.py",
    "tests/test_ci_change_classifier.py",
    "tests/test_pre_vcs_gates.py",
    "tests/test_gate_execution.py",
    "tests/test_gate_evidence.py",
    "tests/test_coverage_gates.py",
    "tests/test_frontend_coverage_gates.py",
    "tests/test_operations_coverage.py",
    "tests/test_call_order.py",
    "tests/test_single_implementation.py",
    "tests/test_size_budget.py",
    "tests/test_any_budget.py",
    "tests/test_gate_scripts.py",
)
ORDINARY_ROOT_DOCS = frozenset({"README.md", "CONTRIBUTING.md"})

# 受控源码与运维脚本体积预算例外（size_budget.py）：新文件 .vue ≤600 行、其余 ≤1200 行。
# 存量超限文件按 max(1200, D122 当时行数) 或纳管当时精确行数封顶；上限只许下调，
# 文件回到默认上限内时必须删除条目。新增条目需要写明理由并经评审。
_CSS_LAYER_CONTRACT = "样式分层契约：每页一个分片，跨页共享组只在 shared.css"
SIZE_BUDGET_EXCEPTIONS: Mapping[str, tuple[int, str]] = MappingProxyType(
    {
        "frontend/src/styles/workspace/shared.css": (1612, _CSS_LAYER_CONTRACT),
        "frontend/src/styles/theme/public-shell.css": (1216, _CSS_LAYER_CONTRACT),
    }
)

# backend/app 显式 Any 棘轮（any_budget.py，D123）：登记值必须等于当前计数，只许下调；
# 清零即删除条目。新文件不得使用显式 Any，新增条目或上调需经评审并写明理由。
EXPLICIT_ANY_BUDGET: Mapping[str, int] = MappingProxyType(
    {
        "backend/app/core/apikey.py": 1,  # services 侧通过 pop + **policy 解包构造 ApiAppContext
        "backend/app/core/redis_eval.py": 1,  # Lua EVAL 返回形状由各脚本决定
    }
)


def isolated_node(nodeid: str) -> bool:
    """所有 integration 用例及显式真实 Redis 用例必须进入隔离依赖分区。"""
    return nodeid.startswith("tests/integration/") or nodeid in ISOLATED_EXTRA_NODES


def partition_name(kind: str, index: int, count: int) -> str:
    """单机入口保留原名，多机证据显式绑定分片编号与总数。"""
    if kind not in {"unit", "postgres"} or not 1 <= index <= count <= 16:
        raise ValueError("invalid backend partition")
    return kind if count == 1 else f"{kind}-{index}-of-{count}"


def partition_index(nodeid: str, kind: str, count: int) -> int:
    """数据库用例按模块隔离，普通用例按 nodeid 均分，新增测试自动入片。"""
    partition_name(kind, 1, count)
    key = nodeid.split("::", 1)[0] if kind == "postgres" else nodeid
    if kind == "unit" and count == 5:
        if nodeid in UNIT_COSTLY_NODES:
            return 5
        count = 4
    elif kind == "postgres" and count == 4:
        if key in POSTGRES_COSTLY_MODULES:
            return 4
        count = 3
    return int.from_bytes(hashlib.sha256(key.encode()).digest()[:8], "big") % count + 1


def isolated_paths(root: Path) -> frozenset[str]:
    """从测试源树收集隔离文件，不依赖 shell 中易遗漏的文件枚举。"""
    return frozenset(
        [
            str(path.relative_to(root))
            for path in (root / "backend/tests/integration").glob("test_*.py")
        ]
        + [f"backend/{node.split('::')[0]}" for node in ISOLATED_EXTRA_NODES]
    )
