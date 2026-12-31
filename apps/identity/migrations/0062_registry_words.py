"""Match all typed words inside the authorized registry."""

from typing import Any, ClassVar

from django.db import migrations

from ._registry_words_sql import REVERSE_SQL, SQL


class Migration(migrations.Migration):
    """Replace only the two search bodies, preserving ownership and grants."""

    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("identity", "0061_passkey_registration_totp"),
    ]
    operations: ClassVar[list[Any]] = [migrations.RunSQL(SQL, REVERSE_SQL)]
