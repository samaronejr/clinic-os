"""The CI upgrade gate's approved base graph, derived one way for every test."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from django.db.migrations.loader import MigrationLoader

# The SQL-layout fixture enumerates the base's exact first-party graph.
FIXTURE = Path(__file__).with_name("migration_sql_at_4f8d2454.json")
# The CI upgrade gate's base (origin/main).
UPGRADE_BASE = "b39ae436590c8a9c00ad8fc93d619875d1822827"


def upgrade_base_nodes(loader: MigrationLoader) -> set[tuple[str, str]]:
    """Every third-party node plus the pinned first-party legacy graph.

    First party is decided by the migration's module (``apps.``), never by the
    fixture's app labels, so a later lane's new first-party app is not counted
    as a third-party dependency of the base.
    """
    pinned = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert pinned["schema_base"] == UPGRADE_BASE
    legacy = set(pinned["legacy"])
    base = {
        node
        for node, migration in loader.graph.nodes.items()
        if not type(migration).__module__.startswith("apps.")
        or ".".join(node) in legacy
    }
    assert legacy <= {".".join(node) for node in base}
    return base
