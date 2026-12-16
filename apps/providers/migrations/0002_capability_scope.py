"""Fence provider overrides and bound history without changing stored rows."""

from typing import ClassVar

from django.db import migrations
from django.db.migrations.operations.base import Operation

from apps.providers.migrations._capability_scope_sql import REVERSE_SQL, SQL


class Migration(migrations.Migration):
    """Install FORCE RLS and limited non-staff status projections."""

    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("providers", "0001_initial"),
        ("identity", "0051_enterprise_governance"),
        ("intake", "0014_delegate_sessions"),
    ]
    operations: ClassVar[list[Operation]] = [migrations.RunSQL(SQL, REVERSE_SQL)]
