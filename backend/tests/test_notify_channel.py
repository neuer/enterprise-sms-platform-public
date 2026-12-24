"""冻结旧队列注册集合，新增进程只消费无敏引用。"""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import pytest
import yaml
from celery.exceptions import Reject

from app.channels.reference import CHANNEL_TASK, Reference
from app.channels.worker import WORKER_ARGS, ChannelDelivery, build_worker
from app.core.broker_authorization import (
    PRODUCER_QUEUES,
    TASK_ROLES,
    WORKER_QUEUES,
    TaskBoundaryError,
    check_producer,
    check_task_boundary,
)
from app.core.worker_probe import PROBE_TASK, channel_ready
from app.settings import Settings

ROOT = Path(__file__).resolve().parents[2]
REF = Reference(UUID(int=1), UUID(int=2), 1)


def channel_settings(tmp_path: Path) -> Settings:
    path = tmp_path / "broker"
    path.write_bytes(b"synthetic")
    path.chmod(0o600)
    return Settings(
        _env_file=None,
        sms_component="channel",
        redis_broker_role="channel",
        db_runtime_role="channel",
        redis_broker_password_file=path,
    )


def test_dedicated_registry_and_parameters(tmp_path: Path) -> None:
    from app.tasks import celery_app

    before = set(celery_app.tasks)
    app = build_worker(channel_settings(tmp_path))
    assert set(app.tasks) == {CHANNEL_TASK}
    assert set(celery_app.tasks) == before and CHANNEL_TASK not in before
    assert app.conf.worker_concurrency == app.conf.worker_prefetch_multiplier == 1
    assert app.conf.worker_max_memory_per_child == 327680
    assert app.conf.worker_enable_remote_control is False
    assert app.conf.broker_transport_options["unacked_key"] == "unacked:channel"
    assert app.conf.result_backend_transport_options["global_keyprefix"] == "result:channel:"
    assert app.conf.broker_transport_options["ack_emulation"] is False
    assert app.conf.task_ignore_result
    assert tuple(app.amqp.queues) == ("channel",)
    assert app.amqp.queues["channel"].no_declare
    assert WORKER_ARGS[WORKER_ARGS.index("-c") + 1] == "1"
    assert "--prefetch-multiplier=1" in WORKER_ARGS
    assert "--max-memory-per-child=327680" in WORKER_ARGS
    with pytest.raises(ValueError):
        build_worker(Settings(_env_file=None))


def test_bound_reference_and_producer() -> None:
    assert Reference.parse(REF.wire()) == REF
    assert set(PRODUCER_QUEUES["beat"]) == set(WORKER_QUEUES.values())
    check_producer("dispatcher", "channel", CHANNEL_TASK)
    check_task_boundary("channel", CHANNEL_TASK, args=(), kwargs=REF.wire(), routing_key="channel")
    for role in ("beat", "channel", "", *WORKER_QUEUES):
        with pytest.raises(TaskBoundaryError):
            check_producer(role, "channel", CHANNEL_TASK)
    for role in ("beat", "dispatcher", "", *WORKER_QUEUES):
        with pytest.raises(TaskBoundaryError):
            check_task_boundary(
                role, CHANNEL_TASK, args=(), kwargs=REF.wire(), routing_key="channel"
            )
    for other in (*TASK_ROLES, "celery.accumulate", "app.tasks.unknown"):
        with pytest.raises(TaskBoundaryError):
            check_producer("dispatcher", "channel", other)
        with pytest.raises(TaskBoundaryError):
            check_task_boundary("channel", other, args=(), kwargs=REF.wire(), routing_key="channel")
    for bad in [
        {"phone": "redacted"},
        {"address": "synthetic"},
        {"id": None},
        {"id": "not-an-id"},
        {"resource_id": str(UUID(int=0))},
        {"generation": True},
        {"generation": 0},
        {"generation": 1.2},
        {"generation": 2**31},
        {"args": []},
        {"resource_id": "X" * 36},
        {"id": "{" + str(REF.id) + "}"},
    ]:
        with pytest.raises(TaskBoundaryError):
            check_task_boundary(
                "channel", CHANNEL_TASK, args=(), kwargs=REF.wire() | bad, routing_key="channel"
            )
    for args, route in [((REF.wire(),), "channel"), ((), "callback")]:
        with pytest.raises(TaskBoundaryError):
            check_task_boundary(
                "channel", CHANNEL_TASK, args=args, kwargs=REF.wire(), routing_key=route
            )


def test_channel_task_refuses_business_in_dark_mode(tmp_path: Path, monkeypatch) -> None:
    from app import settings
    from app.channels import worker

    config = channel_settings(tmp_path)
    app = build_worker(config)
    task = app.tasks[CHANNEL_TASK]
    assert isinstance(task, ChannelDelivery)
    monkeypatch.setattr(worker, "get_settings", lambda: config)
    monkeypatch.setattr(settings, "get_settings", lambda: config)
    task.push_request(
        id=str(REF.id),
        called_directly=False,
        is_eager=False,
        delivery_info={"routing_key": "channel"},
    )
    try:
        task.before_start(str(REF.id), (), REF.wire())
        with pytest.raises(Reject):
            task.before_start("bad", (), REF.wire())
        with pytest.raises(Reject):
            task.run(**REF.wire())
        task.request.callbacks = ["x"]
        with pytest.raises(Reject):
            task.before_start(str(REF.id), (), REF.wire())
    finally:
        task.pop_request()


@pytest.mark.parametrize(
    "pong,depth,ready",
    [
        (True, 0, True),
        (True, 5, True),
        (1, 0, False),
        (False, 1, False),
        (True, False, False),
        (True, -1, False),
    ],
)
def test_channel_probe_is_read_only(pong: object, depth: object, ready: bool) -> None:
    calls = []

    class Client:
        def execute_command(self, *args: str) -> object:
            calls.append(args)
            return pong if args == ("PING",) else depth

    assert channel_ready(Client()) is ready
    assert calls == [("PING",), ("LLEN", "channel")]
    assert PROBE_TASK not in {CHANNEL_TASK}


def test_compose_channel_probe_and_limits() -> None:
    config = yaml.safe_load((ROOT / "deploy/docker-compose.yml").read_text())
    service = config["services"]["worker-channel"]
    assert service["command"] == "python -m app.channels.worker"
    assert service["healthcheck"]["test"] == [
        "CMD",
        "python",
        "-m",
        "app.core.worker_probe",
        "--channel",
    ]
    assert service["deploy"]["replicas"] == 1
    assert service["read_only"] and service["cap_drop"] == ["ALL"]
    assert service["mem_limit"] == "768m" and service["pids_limit"] == 256
    assert "no-new-privileges:true" in service["security_opt"]


def test_channel_broker_uses_derived_filename(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(ROOT / "deploy/scripts"))
    from secret_primitives import BROKER_DERIVED_SLOTS

    config = yaml.safe_load((ROOT / "deploy/docker-compose.yml").read_text())
    actual = Path(config["secrets"]["redis_broker_channel_client_password"]["file"]).name
    assert actual == "redis_broker_channel_password"
    assert actual in BROKER_DERIVED_SLOTS
