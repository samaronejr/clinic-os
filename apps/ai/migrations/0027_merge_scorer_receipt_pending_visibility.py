"""Join the independent evaluation-receipt and pending-visibility migration branches."""

from typing import ClassVar

from django.db import migrations


class Migration(migrations.Migration):
    """Preserve both reviewed branches without changing their operations."""

    dependencies: ClassVar = [
        ("ai", "0022_native_scorer_receipt"),
        ("ai", "0026_static_visibility_literals"),
    ]
    operations: ClassVar = []
