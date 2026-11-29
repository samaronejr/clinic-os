"""Freeze human-decided protected rows for ordinary organization exports."""

from apps.ai.migrations._care_sql import _edit
from apps.interop.migrations._export_finalize_sql import _GUARDED, _KEYS, _UNUSED
from apps.interop.migrations._export_v5_sql import EXPORT_V5

# Each outcome: decision column, human values, actor column, allowed columns.
# Segment text is explicitly supplied by the review command; a segment records
# the version link, not a separate reviewer column. Finalization alone is not
# evidence of a segment text edit.
type Outcome = tuple[str, tuple[str, ...], str, tuple[str, ...]]
_ANALYST = (
    "id",
    "organization_id",
    "clinic_id",
    "user_id",
    "invocation_id",
    "authorization_version",
    "decision",
    "created_at",
)
_RESTRICTED: tuple[tuple[str, tuple[Outcome, ...]], ...] = (
    (
        "ai_careproposal",
        (
            (
                "state",
                ("accepted", "approved", "rejected"),
                "decided_by_id",
                (
                    "id",
                    "organization_id",
                    "clinic_id",
                    "created_at",
                    "invocation_id",
                    "plan_id",
                    "enrollment_id",
                    "source_version_id",
                    "plan_revision",
                    "requested_by_id",
                    "position",
                    "state",
                    "reason_code",
                    "action_proposal_id",
                    "care_action_id",
                    "decided_by_id",
                    "decided_at",
                    "revision",
                ),
            ),
        ),
    ),
    (
        "ai_extractioncandidate",
        (
            (
                "status",
                ("confirmed", "rejected"),
                "reviewed_by_id",
                (
                    "id",
                    "organization_id",
                    "clinic_id",
                    "job_id",
                    "position",
                    "status",
                    "reviewed_by_id",
                    "reviewed_at",
                    "observation_id",
                    "created_at",
                ),
            ),
        ),
    ),
    (
        "comms_suggestedreply",
        (
            (
                "state",
                ("used", "edited", "discarded"),
                "decided_by_id",
                (
                    "id",
                    "organization_id",
                    "conversation_id",
                    "in_reply_to_id",
                    "state",
                    "drafter",
                    "invocation_ref",
                    "decided_by_id",
                    "used_message_id",
                    "created_at",
                ),
            ),
        ),
    ),
    (
        "scribe_transcriptversion",
        (
            (
                "mutation",
                ("finalized", "corrected", "speaker_relabeled"),
                "created_by_id",
                (
                    "id",
                    "organization_id",
                    "session_id",
                    "predecessor_id",
                    "revision",
                    "state",
                    "mutation",
                    "incomplete_acknowledged",
                    "created_by_id",
                    "created_at",
                    "coverage",
                    "request_id",
                    "recognition_index",
                    "latency_ms",
                    "write_transaction_id",
                ),
            ),
        ),
    ),
    (
        "scribe_transcriptsegment",
        (
            (
                "text_reviewed",
                ("true",),
                "version_id",
                (
                    "id",
                    "organization_id",
                    "session_id",
                    "version_id",
                    "source_id",
                    "chunk_id",
                    "start_ms",
                    "end_ms",
                    "text",
                    "text_reviewed",
                    "speaker",
                    "confidence_milli",
                    "uncertainty",
                    "language",
                    "speaker_reviewed",
                ),
            ),
        ),
    ),
    (
        "analytics_analystreview",
        (
            (
                "decision",
                ("accepted",),
                "user_id",
                (*_ANALYST, "descriptor", "window_start", "window_end"),
            ),
            ("decision", ("rejected",), "user_id", _ANALYST),
        ),
    ),
    (
        "ai_frontdeskthread",
        (
            (
                "",
                (),
                "",
                (
                    "id",
                    "organization_id",
                    "clinic_id",
                    "conversation_id",
                    "state",
                    "handoff_reason",
                    "verified_enrollment_id",
                    "verified_until",
                    "verified_contact_id",
                    "verified_contact_version",
                    "session_id",
                    "challenge_attempts",
                    "challenge_until",
                    "automation_after",
                    "handoff_turn_id",
                    "resolved_by_id",
                    "revision",
                    "created_at",
                    "updated_at",
                ),
            ),
        ),
    ),
    ("ai_frontdeskturn", ()),
    ("ai_aiartifact", ()),
    ("ai_agentrun", ()),
    ("ai_actionproposal", ()),
    ("ai_extractionjob", ()),
    ("scribe_aidraft", ()),
    ("scribe_draftsectionsuggestion", ()),
    ("scribe_draftactionproposal", ()),
)
PORTABLE = (
    *_RESTRICTED,
    *(
        (entry[0], None)
        for entry in EXPORT_V5
        if entry[0] not in tuple(relation for relation, _ in _RESTRICTED)
    ),
)

_ARM = (
    "SELECT '__TABLE__/'||t.id::text AS k FROM clinic_app.__TABLE__ t "
    "WHERE t.organization_id=NEW.organization_id AND __DECISION__ "
    "AND clinic_app.ai_pending_choice('__TABLE__',t.id)"
)
_DECIDED_KEYS = "\nUNION ALL\n".join(
    _ARM.replace("__TABLE__", table).replace(
        "__DECISION__",
        "("
        + " OR ".join(
            "(t."
            + column
            + " IN ('"
            + "','".join(values)
            + "')"
            + (" AND t." + actor + " IS NOT NULL" if actor else "")
            + ")"
            for column, values, actor, _columns in outcomes
        )
        + ")",
    )
    for table, outcomes in _RESTRICTED
    if outcomes
    if table != "ai_frontdeskthread"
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
