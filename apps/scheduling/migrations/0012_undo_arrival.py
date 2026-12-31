"""Retain withdrawn waiting tickets and allow one guarded arrival correction."""

from typing import ClassVar

from django.db import migrations, models

from apps.scheduling.migrations._arrival_sql import REVERSE, SQL


class Migration(migrations.Migration):
    """Restore the prior guards on downgrade only before a correction exists."""

    dependencies: ClassVar = [
        ("scheduling", "0011_insurer_membership"),
        ("analytics", "0001_initial"),
    ]
    operations: ClassVar = [
        # AlterField alone restores uniqueness under a different index name,
        # breaking the exact preflight fingerprint on an empty rollback.
        migrations.RunSQL(
            "ALTER TABLE clinic_app.scheduling_queueentry DROP CONSTRAINT "
            "scheduling_queueentry_appointment_id_key",
            "ALTER TABLE clinic_app.scheduling_queueentry ADD CONSTRAINT "
            "scheduling_queueentry_appointment_id_key UNIQUE (appointment_id)",
            state_operations=[
                migrations.AlterField(
                    model_name="queueentry",
                    name="appointment",
                    field=models.ForeignKey(
                        "scheduling.Appointment",
                        on_delete=models.PROTECT,
                        related_name="+",
                        db_index=False,
                    ),
                ),
            ],
        ),
        migrations.AddConstraint(
            model_name="queueentry",
            constraint=models.UniqueConstraint(
                fields=("appointment",),
                condition=models.Q(state__in=("waiting", "called", "in_room")),
                name="scheduling_queue_active_visit",
            ),
        ),
        migrations.AlterField(
            model_name="queueentry",
            name="state",
            field=models.CharField(
                choices=[
                    ("waiting", "Waiting"),
                    ("called", "Called"),
                    ("in_room", "In room"),
                    ("done", "Done"),
                    ("withdrawn", "Arrival undone"),
                ],
                default="waiting",
                max_length=16,
            ),
        ),
        migrations.RemoveConstraint(
            model_name="queueentry", name="scheduling_queue_state"
        ),
        migrations.AddConstraint(
            model_name="queueentry",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    state__in=("waiting", "called", "in_room", "done", "withdrawn")
                ),
                name="scheduling_queue_state",
            ),
        ),
        migrations.RunSQL(SQL, REVERSE),
    ]
