from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from app.tasks import TRANSIENT_TASK_ERRORS, celery_app, register_task_modules
from app.tasks.scheduler import build_beat_schedule


def test_worker_bounds_remain_and_import_tasks_are_unregistered() -> None:
    register_task_modules()
    assert celery_app.conf.task_acks_late is True
    assert celery_app.conf.task_reject_on_worker_lost is True
    assert celery_app.conf.worker_prefetch_multiplier == 1
    assert celery_app.conf.worker_max_tasks_per_child == 200
    assert celery_app.conf.worker_max_memory_per_child == 512_000
    assert celery_app.conf.broker_use_ssl is False
    assert celery_app.conf.redis_backend_use_ssl is None
    assert "app.tasks.process_import" not in celery_app.tasks
    assert "app.tasks.dispatch_imports" not in celery_app.tasks
    assert "dispatch-imports" not in build_beat_schedule({})


def test_production_celery_redis_transport_requires_verified_tls(
    tmp_path: Path,
) -> None:
    ca_file = tmp_path / "redis-ca.pem"
    ldap_ca_file = tmp_path / "ldap-ca.pem"
    broker_secret = tmp_path / "broker"
    auth_secret = tmp_path / "auth"
    control_secret = tmp_path / "control"
    for path, value in (
        (ca_file, "redis-ca"),
        (ldap_ca_file, "ldap-ca"),
        (broker_secret, "broker-pass"),
        (auth_secret, "auth-pass"),
        (control_secret, "control-pass"),
    ):
        path.write_text(value, encoding="utf-8")

    env = os.environ.copy()
    env.update(
        {
            "ENVIRONMENT": "production",
            "SMS_COMPONENT": "worker",
            "REDIS_BROKER_ROLE": "realtime",
            "DEBUG": "0",
            "AUTH_MOCK": "0",
            "VENDOR_MOCK": "0",
            "CHANNEL_MOCK": "0",
            "VENDOR_BASE_URL": "https://vendor.example.test",
                "REDIS_HA_MODE": "managed",
                "REDIS_BROKER_HOST": "broker.redis.example",
                "REDIS_AUTH_HOST": "auth.redis.example",
                "REDIS_CONTROL_HOST": "control.redis.example",
                "REDIS_CA_CERTS_FILE": str(ca_file),
            "LDAP_CA_CERTS_FILE": str(ldap_ca_file),
            "REDIS_BROKER_PASSWORD_FILE": str(broker_secret),
            "REDIS_AUTH_PASSWORD_FILE": str(auth_secret),
            "REDIS_CONTROL_PASSWORD_FILE": str(control_secret),
            "TRUSTED_HOSTS": "sms.example.test",
        }
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import ssl; from app.tasks import celery_app; "
                "expected={'ssl_ca_certs':r'"
                + str(ca_file)
                + "','ssl_cert_reqs':ssl.CERT_REQUIRED,'ssl_check_hostname':True}; "
                "assert celery_app.conf.broker_use_ssl == expected; "
                "assert celery_app.conf.redis_backend_use_ssl == expected"
            ),
        ],
        check=False,
        capture_output=True,
        cwd=Path(__file__).parents[1],
        env=env,
        text=True,
        timeout=15,
    )

    assert result.returncode == 0, result.stderr


def test_background_tasks_retry_only_transient_failures_with_hard_bounds() -> None:
    register_task_modules()

    expected_limits = {
        "app.tasks.anomaly_scan": (120, 150),
        "app.tasks.dispatch_exports": (120, 150),
        "app.tasks.cleanup_exports": (300, 360),
        "app.tasks.housekeeping": (900, 960),
    }
    for name, (soft_limit, hard_limit) in expected_limits.items():
        task = celery_app.tasks[name]
        assert task.autoretry_for == TRANSIENT_TASK_ERRORS
        assert task.retry_backoff is True
        assert task.retry_backoff_max == 300
        assert task.retry_jitter is True
        assert task.max_retries == 3
        assert task.soft_time_limit == soft_limit
        assert task.time_limit == hard_limit

    from sqlalchemy.exc import ProgrammingError

    assert ProgrammingError not in TRANSIENT_TASK_ERRORS
