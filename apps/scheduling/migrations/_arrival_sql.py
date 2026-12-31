"""A reversible correction before the first call, without any new grant."""

from apps.analytics.migrations._sources_v1_sql import SOURCES_SQL
from apps.insurance.migrations._scheduling_sql import _LIFECYCLE
from apps.scheduling.migrations._lifecycle_sql import _GUARD_V1_V2
from apps.scheduling.migrations._reception_sql import GUARD_SQL

DROP_VISIT_UNIQUENESS = (
    "ALTER TABLE clinic_app.scheduling_queueentry DROP CONSTRAINT "
    "scheduling_queueentry_appointment_id_key"
)
RESTORE_VISIT_UNIQUENESS = (
    "ALTER TABLE clinic_app.scheduling_queueentry ADD CONSTRAINT "
    "scheduling_queueentry_appointment_id_key UNIQUE (appointment_id)"
)

_ROOM = (
    "CREATE OR REPLACE FUNCTION clinic_app.reception_guard()"
    + GUARD_SQL.split("CREATE FUNCTION clinic_app.reception_guard()", 1)[1].split(
        "END $f$;", 1
    )[0]
    + "END $f$;\n"
)
_BEFORE = " IF edge NOT IN ("
_CHECK = """
 IF edge='arrived>scheduled' AND (
  NEW.last_command_id IS NULL
  OR NEW.last_command_id IS NOT DISTINCT FROM OLD.last_command_id
  OR patient OR NOT EXISTS (
   SELECT 1 FROM clinic_app.scheduling_queueentry q
    WHERE q.appointment_id=OLD.id AND q.clinic_id=OLD.clinic_id
     AND q.organization_id=OLD.organization_id AND q.state='waiting'
     AND q.room_id IS NULL AND q.room_unit IS NULL AND q.called_at IS NULL)
  OR EXISTS (SELECT 1 FROM clinic_app.ehr_encounter e WHERE e.appointment_id=OLD.id)
  OR EXISTS (SELECT 1 FROM clinic_app.billing_invoice i WHERE i.appointment_id=OLD.id
   AND i.created_at>=OLD.transitioned_at)
 ) THEN
  RAISE EXCEPTION 'arrival is not reversible' USING ERRCODE='23514',
   CONSTRAINT='scheduling_appointment_transition_check';
 END IF;
"""
_ALLOWED = "   'arrived>cancelled','in_progress>completed')"
_MOVE = "   'scheduled>no_show','arrived>cancelled') THEN"
_NEXT = (
    _LIFECYCLE.replace(_BEFORE, _CHECK + _BEFORE)
    .replace(_ALLOWED, "   'arrived>scheduled'," + _ALLOWED)
    .replace(_MOVE, "   'arrived>scheduled'," + _MOVE)
)

# The existing invoker trigger has UPDATE(state) through the acting role.
# An unchanged time may already have passed: this is not a new booking.
_WINDOW = "    IF NEW.status IN ('requested', 'held', 'scheduled') THEN"
_RETIRE = """
    IF TG_OP='UPDATE' AND OLD.status='arrived' AND NEW.status='scheduled' THEN
        UPDATE clinic_app.scheduling_queueentry SET state='withdrawn'
         WHERE appointment_id=OLD.id AND clinic_id=OLD.clinic_id
          AND organization_id=OLD.organization_id AND state='waiting';
        IF NOT FOUND THEN
            RAISE EXCEPTION 'arrival changed' USING ERRCODE='23514',
             CONSTRAINT='scheduling_appointment_transition_check';
        END IF;
        RETURN NEW;
    END IF;
"""
_VISIT = _GUARD_V1_V2.replace(_WINDOW, _RETIRE + _WINDOW)
_CALL = "  IF OLD.state='waiting' AND NEW.state='called' THEN"
_WITHDRAW = """
  IF OLD.state='waiting' AND NEW.state='withdrawn'
   AND pg_trigger_depth()=2 AND a.status='arrived'
   AND OLD.called_at IS NULL AND OLD.room_id IS NULL
   AND NEW.called_at IS NULL AND NEW.room_id IS NULL AND NEW.room_unit IS NULL THEN
   NEW.revision := OLD.revision+1;
   RETURN NEW;
  END IF;
"""
_TICKET = _ROOM.replace(_CALL, _WITHDRAW + _CALL)
# A withdrawn ticket is retained history, not an uncalled arrival. Preserve
# the v1 formula, security barrier and grants; replace only its source view.
_FACTS = SOURCES_SQL.split("CREATE VIEW clinic_app.analytics_usagefact", 1)[0].replace(
    "CREATE VIEW", "CREATE OR REPLACE VIEW"
)
_QUEUE = " FROM clinic_app.scheduling_queueentry q\n"
_ACTIVE_FACTS = _FACTS.replace(_QUEUE, _QUEUE + " WHERE q.state<>'withdrawn'\n")
if (
    _LIFECYCLE.count(_BEFORE) != 1
    or _LIFECYCLE.count(_ALLOWED) != 1
    or _LIFECYCLE.count(_MOVE) != 1
    or _GUARD_V1_V2.count(_WINDOW) != 1
    or _ROOM.count(_CALL) != 1
    or _FACTS.count(_QUEUE) != 1
    or _FACTS.count("CREATE OR REPLACE VIEW") != 1
):
    message = "arrival correction guard source changed"
    raise RuntimeError(message)

SQL = (
    _VISIT
    + "SET LOCAL ROLE clinic_resolver;\n"
    + _NEXT
    + _TICKET
    + _ACTIVE_FACTS
    + "RESET ROLE;\n"
)
_REFUSE = """
DO $f$ BEGIN
 IF EXISTS (SELECT 1 FROM clinic_app.scheduling_queueentry WHERE state='withdrawn')
 THEN RAISE EXCEPTION 'withdrawn ticket history exists; rollback requires restore';
 END IF;
END $f$;
"""
REVERSE = (
    _REFUSE
    + _GUARD_V1_V2
    + "SET LOCAL ROLE clinic_resolver;\n"
    + _LIFECYCLE
    + _ROOM
    + _FACTS
    + "RESET ROLE;\n"
)
