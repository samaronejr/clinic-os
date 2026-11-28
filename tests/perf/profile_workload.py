"""Bootstrap just the private DB-backed fairness workload, not a nested pytest."""

import json
import os
import sys
from importlib import import_module
from pathlib import Path
from urllib.parse import urlsplit

import django
from django.conf import settings

_SYNTHETIC_FILE = "synthetic-file"


def _private_endpoint(url: str, role: str) -> None:
    value = urlsplit(url)
    assert value.hostname in {"127.0.0.1", "localhost", "::1"}
    assert value.port not in {None, 5432, 6379}
    if role:
        assert value.scheme == "postgresql"
        assert value.username == role
        assert value.path.startswith("/test_")
    else:
        assert value.scheme == "redis"
        assert value.username is None
        assert value.password is None
    assert not value.fragment


def main() -> None:
    request = json.load(sys.stdin)
    assert set(request) == {"migration", "application", "broker", "secrets", "withhold"}
    assert type(request["withhold"]) is bool
    for key, role in (
        ("migration", "clinic_owner"),
        ("application", "clinic_app"),
        ("broker", ""),
    ):
        _private_endpoint(request[key], role)
    secret = Path(request["secrets"])
    assert secret.resolve() == secret
    assert secret.stat().st_uid == os.getuid()
    assert secret.stat().st_mode & 0o777 == 0o700
    assert (secret / "tenant-kek.secret").is_file()
    broker = request["broker"]
    os.environ.update(
        DJANGO_SETTINGS_MODULE="config.settings.test",
        CLINIC_DATA_MODE="synthetic",
        MIGRATION_DATABASE_URL=request["migration"],
        APP_DATABASE_URL=request["application"],
        CELERY_BROKER_URL=broker,
        REALTIME_REDIS_URL=broker.rsplit("/", 1)[0] + "/1",
        REALTIME_ENABLED="true",
        CLINIC_SECRET_DIR=str(secret),
    )
    os.environ["CLINIC_SECRET_BACKEND"] = _SYNTHETIC_FILE
    django.setup()
    settings.CELERY_BROKER_URL = broker
    settings.REALTIME_REDIS_URL = os.environ["REALTIME_REDIS_URL"]
    settings.REALTIME_ENABLED = True
    settings.ALLOWED_HOSTS = [*settings.ALLOWED_HOSTS, "testserver", "localhost"]
    json.dump(
        import_module("perf.profile_scenarios").run_tiny_profile(
            withhold=request["withhold"]
        ),
        sys.stdout,
        allow_nan=False,
        separators=(",", ":"),
    )


if __name__ == "__main__":
    main()
