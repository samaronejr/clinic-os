"""Freeze human-decided protected rows for ordinary organization exports."""

from apps.ai.migrations._care_sql import _edit
from apps.interop.migrations._export_finalize_sql import _GUARDED, _KEYS, _UNUSED

DECIDED = {
    "ai_careproposal": "t.state IN ('accepted','approved','rejected')",
    "ai_extractioncandidate": "t.status IN ('confirmed','rejected')",
    "scribe_transcriptsegment": """(t.text_reviewed OR EXISTS (
      SELECT 1 FROM clinic_app.scribe_transcriptversion v
      WHERE v.id=t.version_id AND v.organization_id=t.organization_id
        AND v.state='final'))""",
    "scribe_transcriptversion": (
        "(t.state='final' OR t.mutation IN ('corrected','speaker_relabeled'))"
    ),
    "ai_frontdeskturn": "t.reply_id IS NOT NULL",
    "comms_suggestedreply": "t.state<>'proposed'",
    "analytics_analystreview": "true",
}
WITHHELD = frozenset(
    {
        "ai_aiartifact",
        "ai_agentrun",
        "ai_actionproposal",
        "ai_extractionjob",
        "scribe_aidraft",
        "scribe_draftsectionsuggestion",
        "scribe_draftactionproposal",
    }
)

_ARM = (
    "SELECT '__TABLE__/'||t.id::text AS k FROM clinic_app.__TABLE__ t "
    "WHERE t.organization_id=NEW.organization_id AND __DECISION__ "
    "AND clinic_app.ai_pending_choice('__TABLE__',t.id)"
)
_DECIDED_KEYS = "\nUNION ALL\n".join(
    _ARM.replace("__TABLE__", table).replace("__DECISION__", DECIDED[table])
    for table in DECIDED
)
_SEAL = """SELECT coalesce(jsonb_agg(jsonb_build_array(split_part(k,'/',1),
      split_part(k,'/',2)) ORDER BY k COLLATE "C"),'[]'::jsonb)
     INTO NEW.pending_origins FROM jsonb_object_keys(OLD.build_origins) k;"""
_IDLE = """LOCK TABLE clinic_app.interop_organizationexport IN SHARE ROW EXCLUSIVE MODE;
SET LOCAL ROLE clinic_resolver;
DO $portable$ BEGIN
 IF EXISTS(SELECT 1 FROM clinic_app.interop_organizationexport WHERE state='building')
 THEN RAISE EXCEPTION 'organization export build in progress' USING ERRCODE='55000';
 END IF;
END $portable$;
"""
FORWARD = (
    _IDLE
    + _edit(
        _edit(_GUARDED, _KEYS, _DECIDED_KEYS),
        _SEAL,
        "NEW.pending_origins:='[]'::jsonb;",
    )
    + "\nRESET ROLE;\n"
)
# Refuse populated rollback before a deeper plan can leave the old guard active.
REVERSE = _UNUSED + _IDLE + _GUARDED + "\nRESET ROLE;\n"
