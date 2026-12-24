"""D132 脚本身份、AOF 恢复和通道节拍失败关闭。"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import yaml
from redis.exceptions import NoScriptError, RedisError

from app.channels.pacer import MARKER, SCRIPT, SCRIPT_ID, PacerOffline, preload, reserve

ROOT = Path(__file__).resolve().parents[2]
KEY = "a" * 64


def test_only_transient_loader_and_host_maintenance() -> None:
    base = yaml.safe_load((ROOT / "deploy/docker-compose.yml").read_text())
    for service, spec in base["services"].items():
        for secret in spec.get("secrets", []):
            name = secret if isinstance(secret, str) else secret["source"]
            path = base["secrets"][name]["file"]
            assert "/maintenance/" not in path and "_reload_key" not in path
            assert "maintainer" not in path
            if "channel_loader" in path:
                assert service == "channel-loader" and "profiles" in spec
            if "channel_ctrl" in path:
                assert service == "worker-channel"
            if "_reload.acl" in path:
                assert service in {"redis", "redis-auth", "redis-control"}
        assert "admin.sock" not in repr(spec.get("volumes", []))


def test_scripts_and_replay_selectors_are_frozen() -> None:
    contracts = ROOT / "docs/d132/original/contracts"
    assert (contracts / "pacer.lua").read_bytes() == SCRIPT
    replay = (contracts / "redis-replay.acl.in").read_text().strip()
    assert replay in (ROOT / "deploy/redis-domain-entrypoint.sh").read_text()


@pytest.mark.parametrize(
    "steps",
    [
        [None],
        [b"stale"],
        [SCRIPT_ID, NoScriptError()],
        [SCRIPT_ID, 1, "rebuilding"],
        [SCRIPT_ID, RedisError()],
        [SCRIPT_ID, None],
        [SCRIPT_ID, True],
        [SCRIPT_ID, 2],
    ],
)
async def test_pacer_closed_on_control_failures(steps: list[object]) -> None:
    ctrl = AsyncMock()
    ctrl.execute_command.side_effect = steps
    with pytest.raises(PacerOffline):
        await reserve(ctrl, KEY, uuid4())
    assert ctrl.execute_command.await_count == len(steps)
    assert all(call.args[0] != "SCRIPT" for call in ctrl.execute_command.await_args_list)


async def test_pacer_deadline_includes_marker_lookup() -> None:
    async def slow(command: str, *_args: object) -> object:
        await asyncio.sleep(0.115)
        return SCRIPT_ID if command == "GET" else 1

    ctrl = AsyncMock()
    ctrl.execute_command.side_effect = slow
    with pytest.raises(PacerOffline, match="^$") as error:
        await reserve(ctrl, KEY, uuid4())
    assert isinstance(error.value.__cause__, TimeoutError)
    assert ctrl.execute_command.await_count <= 2


async def test_preload_is_a_barrier_and_not_used_for_noscript() -> None:
    redis = AsyncMock()
    rebuild = AsyncMock(side_effect=RuntimeError)
    redis.execute_command.side_effect = ["OK", SCRIPT_ID]
    with pytest.raises(RuntimeError):
        await preload(redis, rebuild)
    assert redis.execute_command.await_args_list[0].args == ("SET", MARKER, "rebuilding")
    assert redis.execute_command.await_count == 2
    redis.execute_command.side_effect = ["OK", b"other"]
    with pytest.raises(PacerOffline):
        await preload(redis, AsyncMock())
    rebuild = AsyncMock()
    redis.execute_command.side_effect = ["OK", SCRIPT_ID, "OK", "mismatch"]
    with pytest.raises(PacerOffline):
        await preload(redis, rebuild)
    rebuild.assert_awaited_once()
    redis.execute_command.side_effect = ["OK", SCRIPT_ID, "OK", SCRIPT_ID.encode()]
    await preload(redis, AsyncMock())
    for value in (0, 1):
        redis.execute_command.side_effect = [SCRIPT_ID, value, SCRIPT_ID]
        assert await reserve(redis, KEY, uuid4()) == bool(value)
    with pytest.raises(ValueError):
        await reserve(redis, "outside", uuid4())


def test_separate_broker_producer_and_channel_controller(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(ROOT / "deploy/scripts"))
    import prepare_runtime_secrets as runtime
    import secret_primitives as slots

    seed = b"x" * 64
    assert len(slots.CANONICAL_SLOTS) == 26
    broker = runtime.broker_runtime_material(seed)
    for role in ("realtime", "report", "bulk", "callback", "beat", "dispatcher"):
        old = hmac.digest(seed, f"sms-platform:broker-acl:v1:{role}".encode(), "sha256")
        assert broker[f"redis_broker_{role}_password"] == old.hex().encode()
    acl = broker[slots.BROKER_ACL_NAME].decode().splitlines()
    assert set(line.split()[1] for line in acl if "~channel " in line) == {
        "default",
        "sms_broker_dispatcher",
        "sms_broker_channel",
    }
    ctrl = runtime.control_runtime_material(seed, b"z" * 32)
    assert ctrl != runtime.control_runtime_material(b"y" * 64, b"z" * 32)
    assert ctrl != runtime.control_runtime_material(seed, b"k" * 32)
    assert len({ctrl[key] for key in slots.CONTROL_DERIVED_SLOTS}) == 2
    expected = (ROOT / "docs/d132/original/contracts/redis.acl.in").read_text()
    for role in ("channel_ctrl", "channel_loader"):
        key = ctrl[f"redis_control_{role}_password"]
        expected = expected.replace(f"><{role}_secret>", "#" + hashlib.sha256(key).hexdigest())
    assert ctrl[slots.CONTROL_ACL_NAME].decode().strip() == expected.strip()
    with pytest.raises(runtime.RuntimeSecretsError):
        runtime.control_runtime_material(seed, b"bad")
    material = {
        name: index.to_bytes(32).hex().encode() for index, name in enumerate(slots.REDIS_ACL_SLOTS)
    }
    generation = runtime.maintenance_material(material)
    assert generation.keys() == slots.RELOAD_HASH_FILES | slots.RELOAD_HOST_FILES
    assert len(set(generation.values())) == 6
    assert generation == runtime.maintenance_material(material)
    for name in slots.REDIS_ACL_SLOTS:
        assert generation != runtime.maintenance_material({**material, name: b"y" * 32})


def test_redis_runtime_material_preserves_role_keys_without_returning_roots(monkeypatch):
    """三域使用不同合成根，核对旧职责、通道控制和热载的槽位及换行处理。"""
    monkeypatch.syspath_prepend(str(ROOT / "deploy/scripts"))
    import prepare_runtime_secrets as runtime
    import secret_primitives as slots

    broker, auth, control = b"b" * 64, b"a" * 64, b"c" * 64
    roots = {
        "redis_broker_password": broker,
        "redis_auth_password": auth,
        "redis_control_password": control,
    }
    assert set(roots) == set(slots.REDIS_ACL_SLOTS)
    expected = {
        **runtime.broker_runtime_material(broker),
        **runtime.control_runtime_material(broker, control),
        **runtime.maintenance_material(roots),
    }
    derived = runtime.redis_runtime_material({k: v + b"\r\n" for k, v in roots.items()})
    assert derived == expected
    assert roots.keys().isdisjoint(derived)
    assert not any(seed in value for seed in roots.values() for value in derived.values())
    for role in ("channel_ctrl", "channel_loader"):
        message = b"sms-platform:control-acl:v1:" + role.encode() + b":" + control
        assert derived[f"redis_control_{role}_password"] == hmac.digest(
            broker, message, "sha256"
        ).hex().encode()
