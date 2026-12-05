"""No test rewinds a database across an irreversible migration (decision D1).

``tests/conftest.py`` installs ``migration_rewind_guard`` for every test: a
backward plan holding an irreversible node is refused before Django unapplies
any of it, so a test can no longer leave its worker's database half rewound.
"""

from __future__ import annotations

import pytest
from django.db import connection
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder

from migration_rewind_guard import is_irreversible

# The irreversible nodes r5's two rewinds crossed (final-wave/r5/triage.md, B12).
R5_REWIND_BLOCKERS = {
    ("ai", "0022_native_scorer_receipt"),
    ("interop", "0001_import_framework"),
}


def test_every_irreversible_idiom_of_the_graph_is_named() -> None:
    migrations = MigrationLoader(None, ignore_no_migrations=True).disk_migrations
    irreversible = {key for key, value in migrations.items() if is_irreversible(value)}
    assert irreversible >= R5_REWIND_BLOCKERS
    # A RunSQL without reverse_sql, and a RunPython reversed by ``irreversible``.
    assert ("comms", "0013_attempt_sequence") in irreversible
    assert ("intake", "0011_protected_fields") in irreversible
    assert ("analytics", "0001_initial") not in irreversible


@pytest.mark.django_db(transaction=True)
def test_a_rewind_across_an_irreversible_migration_unapplies_nothing() -> None:
    executor = MigrationExecutor(connection)
    leaves = executor.loader.graph.leaf_nodes()
    before = set(MigrationRecorder(connection).applied_migrations())
    try:
        # At the leaf, analytics' rewind crosses F5-eval's ai.0022.
        with pytest.raises(IrreversibleError, match=r"ai\.0022_native_scorer_receipt"):
            executor.migrate([("analytics", None)])
        assert set(MigrationRecorder(connection).applied_migrations()) == before
    finally:
        # Only an unguarded rewind unapplies anything; restore the worker then.
        if set(MigrationRecorder(connection).applied_migrations()) != before:
            MigrationExecutor(connection).migrate(leaves)
