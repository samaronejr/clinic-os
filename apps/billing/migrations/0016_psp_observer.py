"""Give claimed PSP effects an independent, lookup-only observer."""

from typing import ClassVar

from django.db import migrations, models

from apps.ai.migrations._state_batch import SchemaStateBatch
from apps.billing.migrations._psp_observer_sql import SQL

_OBSERVER = [
    migrations.AddField(
        model_name="psppolicy",
        name="observer_verifier",
        field=models.BinaryField(max_length=32, null=True, editable=False),
    ),
]


class Migration(migrations.Migration):
    """Preserve all requester, outbox, evidence and audit identities on upgrade."""

    dependencies: ClassVar = [
        ("billing", "0015_transfer_confirmation"),
        ("comms", "0011_agent_replies"),
    ]
    operations: ClassVar = [
        # One scalar field: re-render only the policy model.
        SchemaStateBatch(database_operations=_OBSERVER, state_operations=_OBSERVER),
        migrations.RunSQL(SQL),
    ]
