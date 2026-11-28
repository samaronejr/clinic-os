"""Seal only human-decided protected rows into portable exports."""

from typing import ClassVar

from django.db import migrations

from apps.interop.migrations import _portable_export_sql


class Migration(migrations.Migration):
    """Replace the existing export guard without changing model state or grants."""

    dependencies: ClassVar = [
        ("interop", "0006_export_finalize"),
        ("ai", "0026_static_visibility_literals"),
    ]
    operations: ClassVar = [
        migrations.RunSQL(_portable_export_sql.FORWARD, _portable_export_sql.REVERSE),
    ]
