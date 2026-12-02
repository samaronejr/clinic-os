"""The flush's blind spot is exactly the set the transactional teardown empties.

A transactional test's flush truncates only tables that have a Django model. A raw-SQL
table (no model) keeps whatever a test commits into it, and the upgrade-seed replay
fixture then refuses the worker's database. This reads the live catalog, so a new
model-less table fails here until it is added to ``UNFLUSHED_TABLES`` (cleaned after
each transactional test) or to ``RECORDER_TABLES`` (exempt, with its reason).
"""

from __future__ import annotations

import pytest
from django.db import connection

from conftest import RECORDER_TABLES, UNFLUSHED_TABLES

pytestmark = pytest.mark.django_db


def test_every_model_less_table_is_cleaned_after_transactional_tests_or_exempt() -> (
    None
):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT relname FROM pg_class "
            "WHERE relnamespace = 'clinic_app'::regnamespace AND relkind IN ('r', 'p')"
        )
        catalog = {name for (name,) in cursor.fetchall()}
    flushed = set(
        connection.introspection.django_table_names(
            only_existing=True, include_views=False
        )
    )
    model_less = catalog - flushed - set(RECORDER_TABLES)
    assert model_less == set(UNFLUSHED_TABLES), (
        f"not cleaned: {sorted(model_less - set(UNFLUSHED_TABLES))}; "
        f"listed but not model-less: {sorted(set(UNFLUSHED_TABLES) - model_less)}"
    )
