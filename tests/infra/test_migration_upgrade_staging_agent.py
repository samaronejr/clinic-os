"""The stager gets the same dial target without opting out of agent URL checks."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PROBE = """
import json, os
from django.db import connections
from ops.testing.migration_upgrade_stages import main
agent = connections["agent"].get_connection_params()
owner = connections["default"].get_connection_params()
print(json.dumps([
    agent["user"],
    [agent[k] == owner[k] for k in ("host", "port", "dbname")],
    "hostaddr" in agent,
    agent.get("sslmode"),
    agent.get("sslrootcert"),
    os.environ.get("PGHOSTADDR"),
]))
"""


def _launch(owner_query: str, *, host: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed guarded test workload.
        (
            "/usr/bin/bash",
            str(ROOT / "ops/testing/migration_upgrade_staging_agent.sh"),
            sys.executable,
            str(ROOT / "ops/testing/pidfd_preflight.py"),
            "--manage",
            "shell",
            "--no-imports",
            "-c",
            PROBE,
        ),
        env={
            "PATH": "/usr/bin:/bin",
            "PYTHONPATH": str(ROOT),
            "CLINIC_DATA_MODE": "synthetic",
            "DJANGO_SETTINGS_MODULE": "config.settings.base",
            "APP_DATABASE_URL": (
                f"postgresql://clinic_owner:synthetic@{host}:55432/domains{owner_query}"
            ),
            "CLINIC_AGENT_PASSWORD": "synthetic-agent",
            "PGHOSTADDR": "127.0.0.2",
        },
        cwd=ROOT,
        capture_output=True,
        check=False,
        text=True,
        timeout=20,
    )


def test_hosted_upgrade_agent_keeps_verified_tls_on_the_owned_address() -> None:
    result = _launch(
        "?hostaddr=127.0.0.1&sslmode=verify-full&sslrootcert=%2Fsynthetic%2Fca.pem",
        host="phase1a-db.qa.clinic-os.dev",
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [
        "clinic_agent",
        [True, True, True],
        False,
        "verify-full",
        "/synthetic/ca.pem",
        "127.0.0.1",
    ]


def test_local_upgrade_agent_drops_ambient_routing() -> None:
    result = _launch("", host="127.0.0.1")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [
        "clinic_agent",
        [True, True, True],
        False,
        None,
        None,
        None,
    ]


@pytest.mark.parametrize(
    "routing",
    ["hostaddr=127.0.0.2", "hostaddr=127.0.0.1&hostaddr=127.0.0.1"],
    ids=["foreign-address", "duplicate-address"],
)
def test_upgrade_agent_does_not_accept_other_routing(routing: str) -> None:
    result = _launch(
        f"?{routing}&sslmode=verify-full&sslrootcert=%2Fsynthetic%2Fca.pem",
        host="phase1a-db.qa.clinic-os.dev",
    )
    assert result.returncode == 1
    assert (
        "database settings violate the fail-closed database contract" in result.stderr
    )
    assert "synthetic-agent" not in result.stderr
