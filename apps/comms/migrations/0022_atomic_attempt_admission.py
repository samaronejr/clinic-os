"""Bind message attempt admission and sequence allocation to one snapshot."""

from typing import ClassVar

from django.db import migrations

from apps.comms.migrations._atomic_attempt_admission_sql import REVERSE_SQL, SQL


class Migration(migrations.Migration):
    """Any concurrent insert not seen by admission competes for the same sequence."""

    dependencies: ClassVar = [("comms", "0021_lock_role")]
    operations: ClassVar = [migrations.RunSQL(SQL, reverse_sql=REVERSE_SQL)]
