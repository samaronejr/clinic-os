"""Bind message attempt admission and sequence allocation to one snapshot."""

from typing import ClassVar

from django.db import migrations

from apps.comms.migrations._settled_attempt_sql import SQL as SETTLED_SQL

_GUARD_START = "CREATE OR REPLACE FUNCTION clinic_app.comms_message_attempt_guard()"
_ADMISSION_START = (
    "\n IF EXISTS (SELECT 1 FROM clinic_app.comms_integrationoperation o\n"
)
_PRIOR_GUARD = SETTLED_SQL[
    SETTLED_SQL.index(_GUARD_START) : SETTLED_SQL.index(
        "\nSET LOCAL ROLE clinic_resolver;"
    )
]
_PRIOR_ADMISSION = _PRIOR_GUARD[_PRIOR_GUARD.index(_ADMISSION_START) :]
_ADMISSION = """
 SELECT coalesce(max(o.attempt_sequence), 0) + 1,
        coalesce(bool_or(o.attempt_sequence IS NULL AND o.send_permit IS NULL), false),
        EXISTS (SELECT 1 FROM clinic_app.comms_message m
                  WHERE m.id = NEW.subject_id
                    AND m.provider_state IN ('delivered', 'read'))
          OR coalesce(bool_or(CASE
                  WHEN o.status IN ('pending', 'in_progress', 'delivered') THEN true
                  WHEN o.send_permit IN ('held', 'open')
                       OR o.provider_reference IS NOT NULL
                  THEN NOT clinic_app.comms_attempt_refuted(o)
                  ELSE false END), false)
   INTO NEW.attempt_sequence, awaits_reconciliation, has_open_attempt
   FROM clinic_app.comms_integrationoperation o
  WHERE o.subject_type = NEW.subject_type AND o.subject_id = NEW.subject_id;
 IF awaits_reconciliation THEN
  RAISE EXCEPTION USING
   ERRCODE = '23514',
   CONSTRAINT = 'comms_message_attempt_reconciliation_check',
   MESSAGE = 'message attempt order awaits staff reconciliation';
 END IF;
 IF has_open_attempt THEN
  RAISE EXCEPTION USING
   ERRCODE = '23514',
   CONSTRAINT = 'comms_message_attempt_open_check',
   MESSAGE = 'an attempt of this message has no negative outcome';
 END IF;
 RETURN NEW;
END $f$;
"""
_GUARD = _PRIOR_GUARD.replace(
    "AS $f$\nBEGIN",
    "AS $f$\nDECLARE\n awaits_reconciliation boolean;\n"
    " has_open_attempt boolean;\nBEGIN",
    1,
).replace(_PRIOR_ADMISSION, _ADMISSION, 1)


class Migration(migrations.Migration):
    """Any concurrent insert not seen by admission competes for the same sequence."""

    dependencies: ClassVar = [("comms", "0021_lock_role")]
    operations: ClassVar = [migrations.RunSQL(_GUARD, reverse_sql=_PRIOR_GUARD)]
