"""Let patients read their clinic's phone and e-mail through one resolver."""

from typing import ClassVar

from django.db import migrations
from django.db.migrations.operations.base import Operation

from apps.intake.migrations._clinic_contact_sql import REVERSE_SQL, SQL


class Migration(migrations.Migration):
    """Add one read-only resolver; no row, table grant or policy changes."""

    dependencies: ClassVar = [
        ("intake", "0029_membership_payer"),
        ("crm", "0001_initial"),
    ]
    operations: ClassVar[list[Operation]] = [migrations.RunSQL(SQL, REVERSE_SQL)]
