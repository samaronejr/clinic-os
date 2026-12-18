"""Require a fresh actual factor before privileged staff register a passkey."""

from __future__ import annotations

from typing import Any, ClassVar

from django.db import migrations

from apps.identity.migrations._passkey_registration_totp_sql import REVERSE_SQL, SQL


class Migration(migrations.Migration):
    """Replace one function in place; owner and grants carry over."""

    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("identity", "0060_totp_enroll_no_key_lock"),
    ]

    operations: ClassVar[list[Any]] = [migrations.RunSQL(SQL, REVERSE_SQL)]
