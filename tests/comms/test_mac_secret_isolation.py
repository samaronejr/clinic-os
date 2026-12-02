"""A provider MAC secret does not outlive the test that provisioned it.

``comms_providermacsecret`` has no Django model, so a transactional test's flush
never empties it; the teardown in ``tests/conftest.py`` does. The second test
runs after the first in this file on one worker, which is how a leak reaches the
next file on that worker.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import psycopg
import pytest

from comms.support import inbox_account

if TYPE_CHECKING:
    from pytest_django.fixtures import SettingsWrapper

    from rbac_fixtures import RbacGraph

pytestmark = pytest.mark.django_db(transaction=True)


def _secret_count(database_url: str) -> int:
    with psycopg.connect(database_url) as admin:
        row = admin.execute(
            "SELECT count(*) FROM clinic_app.comms_providermacsecret"
        ).fetchone()
    assert row is not None
    return int(row[0])


def test_the_provisioned_secret_exists_while_its_test_runs(
    rbac_graph: RbacGraph, settings: SettingsWrapper, superuser_database_url: str
) -> None:
    inbox_account(rbac_graph, settings)
    assert _secret_count(superuser_database_url) == 1


def test_the_next_test_starts_without_that_secret(superuser_database_url: str) -> None:
    assert _secret_count(superuser_database_url) == 0
