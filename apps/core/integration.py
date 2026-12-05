"""Shared job and callback transaction boundary for external integrations.

Contract:
- ``enqueue_operation`` records one tenant-scoped operation inside the
  caller's tenant transaction and dispatches the job only after commit, so
  rolled-back work never reaches a worker.
- ``execute_operation`` resolves tenant scope from the stored operation,
  holds the operation's session advisory lock on a dedicated connection
  for the whole send boundary, re-enters ``tenant_context`` (which
  rechecks actor authority), verifies the stored actor still holds a
  membership in the operation's clinic, claims the row, prepares
  provider input inside the tenant transaction and performs the
  external send with no open transaction. A duplicate delivery that
  cannot take the lock reconciles without mutating, so it can never
  exhaust or terminally fail an in-flight send.
- The send boundary also holds a session advisory lock on the
  operation's subject from the final eligibility recheck until the
  provider answers, while subject mutations hold the matching
  transaction-scoped lock through ``hold_subject_mutation_lock`` until
  they commit. A committed destination or preference change therefore
  either lands before the recheck and cancels the send, or waits for
  the send to finish: a committed revocation can never be overtaken by
  an in-flight send.
- Subject types may also register a stable mutation-boundary lock key
  through ``register_subject_recheck``. The send boundary takes that
  session lock after the recheck and re-decides under it before the
  external call, while mutations hold the matching transaction lock
  through ``hold_subject_mutation_key`` until they commit. Because the
  key names a stable parent rather than the subject row, a subject
  created after a mutation enumerated existing rows still serializes
  with that mutation and with the send.
- ``receive_provider_callback`` authenticates the raw callback first, then
  resolves the stored operation and tenant through the unique stored
  ``(provider, provider_reference)`` pair; tenant claims inside external
  payloads are never read.
- Only minimal delivery references persist; credentials, message bodies and
  provider payloads stay out of the database and out of ``last_error``.
"""

from __future__ import annotations

import hashlib
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal
from uuid import UUID

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

    from django.db.backends.base.base import BaseDatabaseWrapper
    from django.db.backends.utils import CursorWrapper

import psycopg
import rfc8785
from django.db import (
    DatabaseError,
    InterfaceError,
    connection,
    connections,
    transaction,
)
from django.db.models import Q
from django.utils import timezone

from apps.ai import request_scope
from apps.audit.events import build_integration_audit_event
from apps.audit.services import record_event
from apps.comms.adapters import (
    AmbiguousSendError,
    CallbackAuthenticationError,
    CallbackAuthenticator,
    OperationScope,
    PermanentSendError,
    SendAdapter,
    SendResult,
    TransientSendError,
)
from apps.comms.models import IntegrationOperation, OperationKind
from apps.identity.models import UserClinicRole
from apps.tenancy.db import (
    TenantAccessDeniedError,
    clear_connection_tenant_gucs,
    tenant_context,
)

__all__ = (
    "ActionOperationRequest",
    "CallbackResult",
    "ExecutionResult",
    "IdempotencyConflictError",
    "IntegrationContextError",
    "IntegrationInputError",
    "OperationKind",
    "OperationRequest",
    "PersistedSendResult",
    "clear_integration_registrations",
    "enqueue_operation",
    "execute_operation",
    "hold_subject_mutation_key",
    "hold_subject_mutation_lock",
    "receive_provider_callback",
    "register_action_adapter",
    "register_action_dispatcher",
    "register_action_recovery_adapter",
    "register_callback_authenticator",
    "register_send_adapter",
    "register_subject_recheck",
)

type ExecutionResult = Literal[
    "missing",
    "skipped",
    "reconcile",
    "retry",
    "succeeded",
    "failed",
    "cancelled",
]
type CallbackResult = Literal["applied", "duplicate", "rejected"]
type ActionRecovery = Callable[
    [IntegrationOperation], Literal["reconcile", "succeeded"]
]


class PersistedSendResult(SendResult):
    """The domain committed its own guarded completion; only read it back."""


DEFAULT_MAX_ATTEMPTS: Final = 5
MAX_ATTEMPTS_BOUND: Final = 32767
MAX_PROVIDER_LENGTH: Final = 64
MAX_SUBJECT_TYPE_LENGTH: Final = 128
MAX_PROVIDER_REFERENCE_LENGTH: Final = 255
# Every lock wait on the lock session is bounded by this lock_timeout, so a
# held row or advisory lock surfaces as 55P03 instead of an unbounded wait.
# Deadlock (40P01), serialization (40001) and lock-timeout (55P03) failures
# are retried by the claimant for as long as its lock session is alive and
# still holds its subject lock: contention stalls a send at worst and never
# holds it. No sleeps: each retry waits on the lock itself.
LOCK_WAIT_TIMEOUT: Final = "500ms"
_CONTENTION_SQLSTATES: Final = frozenset({"40P01", "40001", "55P03"})
_HELD_SUBJECT_LOCK: ContextVar[str | None] = ContextVar(
    "clinic_held_subject_lock", default=None
)
_PENDING = IntegrationOperation.Status.PENDING
_IN_PROGRESS = IntegrationOperation.Status.IN_PROGRESS
_SUCCEEDED = IntegrationOperation.Status.SUCCEEDED
_DELIVERED = IntegrationOperation.Status.DELIVERED
_FAILED = IntegrationOperation.Status.FAILED
_CANCELLED = IntegrationOperation.Status.CANCELLED
_CLAIMABLE_STATUSES: Final = (_PENDING, _IN_PROGRESS)
_CLAIM_LOCK_NAMESPACE: Final = "clinic-lock-v1:comms-operation:"
_SUBJECT_LOCK_NAMESPACE: Final = "clinic-lock-v1:comms-subject:"

type _PresendDecision = Literal["send", "missing", "ineligible", "revoked"]

_SEND_ADAPTERS: dict[str, SendAdapter] = {}
_ACTION_ADAPTERS: dict[str, SendAdapter] = {}
_ACTION_DISPATCHERS: dict[str, Callable[[OperationScope], None]] = {}
_ACTION_RECOVERY_ADAPTERS: dict[str, ActionRecovery] = {}
_CALLBACK_AUTHENTICATORS: dict[str, CallbackAuthenticator] = {}
_SUBJECT_RECHECKS: dict[str, Callable[[OperationScope], bool]] = {}
_SUBJECT_PERMITS: dict[str, Callable[[OperationScope], bool]] = {}
_SUBJECT_LOCK_KEYS: dict[str, Callable[[OperationScope, UUID], str | None]] = {}


class IntegrationContextError(RuntimeError):
    """Reject boundary work without trusted tenant GUCs."""

    def __init__(self) -> None:
        """Expose one stable non-identifying message."""
        super().__init__("integration boundary requires tenant context")


class IntegrationInputError(ValueError):
    """Reject operation input outside the fixed boundary contract."""

    def __init__(self) -> None:
        """Expose one stable non-identifying message."""
        super().__init__("integration operation input is invalid")


@dataclass(frozen=True, slots=True)
class OperationRequest:
    """Caller-supplied fields for one enqueued integration operation."""

    channel: str
    provider: str
    clinic_id: UUID
    subject_type: str
    subject_id: UUID
    idempotency_key: UUID
    max_attempts: int = DEFAULT_MAX_ATTEMPTS


@dataclass(frozen=True, slots=True)
class ActionOperationRequest:
    """Bounded non-communication work; persist a digest, never an action body.

    The subject identifies immutable domain input. Its registered recheck and
    action adapter must reload that input, verify this digest and enforce the
    domain's permission/approval policy. This transport does not grant authority.
    """

    provider: str
    clinic_id: UUID
    subject_type: str
    subject_id: UUID
    idempotency_key: UUID
    payload_digest: str
    max_attempts: int = DEFAULT_MAX_ATTEMPTS


class IdempotencyConflictError(ValueError):
    """Reject reuse of a committed operation key for different immutable terms."""

    def __init__(self) -> None:
        """Expose no tenant, subject, payload or credential in the refusal."""
        super().__init__("idempotency key conflicts with stored operation")


class _ClinicAuthorityRevokedError(RuntimeError):
    """Signal that the stored actor lost clinic authority mid-execution."""


class _SubjectIneligibleError(RuntimeError):
    """Signal that the subject lost send eligibility mid-execution."""


@dataclass(frozen=True, slots=True)
class _ClaimDecision:
    outcome: Literal["send", "reconcile", "exhausted", "revoked", "skipped"]
    provider: str


def register_send_adapter(adapter: SendAdapter) -> None:
    """Register the provider send adapter used at execution time."""
    _SEND_ADAPTERS[adapter.provider] = adapter


def register_action_adapter(adapter: SendAdapter) -> None:
    """Register a reviewed action implementation, separate from communication."""
    _ACTION_ADAPTERS[adapter.provider] = adapter


def register_action_dispatcher(
    provider: str, dispatcher: Callable[[OperationScope], None]
) -> None:
    """Route committed action references to a domain's dedicated fair queue."""
    _ACTION_DISPATCHERS[provider] = dispatcher


def register_action_recovery_adapter(provider: str, recover: ActionRecovery) -> None:
    """Register a lookup-only boundary that supplies its own non-staff authority."""
    _ACTION_RECOVERY_ADAPTERS[provider] = recover


def register_callback_authenticator(authenticator: CallbackAuthenticator) -> None:
    """Register the authenticator for one provider's callbacks."""
    _CALLBACK_AUTHENTICATORS[authenticator.provider] = authenticator


def hold_subject_mutation_lock(subject_type: str, subject_id: UUID) -> None:
    """Hold the subject's send-boundary lock until the caller commits.

    Subject mutations call this inside their own transaction before
    committing so the change serializes with any send boundary that is
    rechecking or delivering for the same subject.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_catalog.pg_advisory_xact_lock("
            "pg_catalog.hashtextextended(%s, 0))",
            [f"{_SUBJECT_LOCK_NAMESPACE}{subject_type}:{subject_id}"],
        )


def hold_subject_mutation_key(lock_key: str) -> None:
    """Hold a stable mutation-boundary lock until the caller commits.

    ``lock_key`` is the same value the subject type's registered
    resolver returns for the send boundary. Unlike the per-subject
    lock, the key names a stable parent (for example a patient channel),
    so a subject row created while a mutation is in flight still
    serializes with that mutation and with the send boundary.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_catalog.pg_advisory_xact_lock("
            "pg_catalog.hashtextextended(%s, 0))",
            [f"{_SUBJECT_LOCK_NAMESPACE}{lock_key}"],
        )


def register_subject_recheck(
    subject_type: str,
    recheck: Callable[[OperationScope], bool],
    *,
    lock_key: Callable[[OperationScope, UUID], str | None] | None = None,
    permit: Callable[[OperationScope], bool] | None = None,
) -> None:
    """Register the send-time eligibility recheck for one subject type.

    The recheck runs inside the tenant transaction immediately before the
    provider input is prepared; returning ``False`` cancels the operation
    without any external side effect. ``lock_key`` optionally resolves
    the subject's stable mutation-boundary lock key; when registered,
    the send boundary holds that session lock from its second recheck
    until the provider answers, and mutations hold the matching
    transaction lock through ``hold_subject_mutation_key``. ``permit``
    optionally takes the subject's send permit, which may wait on locks: it
    always runs outside any default-connection transaction, after the recheck
    admitted the send, and a refusal is treated as ineligible.
    """
    _SUBJECT_RECHECKS[subject_type] = recheck
    if lock_key is not None:
        _SUBJECT_LOCK_KEYS[subject_type] = lock_key
    if permit is not None:
        _SUBJECT_PERMITS[subject_type] = permit


def clear_integration_registrations() -> None:
    """Remove every registered adapter and authenticator."""
    _SEND_ADAPTERS.clear()
    _ACTION_ADAPTERS.clear()
    _ACTION_DISPATCHERS.clear()
    _ACTION_RECOVERY_ADAPTERS.clear()
    _CALLBACK_AUTHENTICATORS.clear()


def _trusted_gucs() -> tuple[UUID, UUID]:
    """Read organization and actor only inside a human transaction boundary."""
    if not connection.in_atomic_block or (
        "agent" in connections and connections["agent"].in_atomic_block
    ):
        raise IntegrationContextError
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT NULLIF(current_setting('app.current_tenant', true), ''), "
            "NULLIF(current_setting('app.current_user_id', true), '') "
            "WHERE current_user IN ('clinic_app', 'clinic_owner') "
            "AND NULLIF(current_setting('app.current_principal', true), '') IS NULL"
        )
        row = cursor.fetchone()
    if row is None or row[0] is None or row[1] is None:
        raise IntegrationContextError
    try:
        organization_id = UUID(row[0])
        actor_id = UUID(row[1])
    except ValueError as error:
        raise IntegrationContextError from error
    return organization_id, actor_id


@contextmanager
def _stored_scope_context(scope: OperationScope) -> Iterator[None]:
    """Attribute bookkeeping to stored scope in one outermost transaction.

    Used only after an external authorization decision (provider callback
    authentication or a failed membership recheck). It never reads tenant
    claims from external input and never performs domain reads.
    """
    if connection.in_atomic_block:
        raise IntegrationContextError
    try:
        with transaction.atomic(durable=True), connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_catalog.set_config('app.current_user_id', %s, true), "
                "pg_catalog.set_config('app.current_tenant', %s, true)",
                [str(scope.actor_id), str(scope.organization_id)],
            )
            yield
    finally:
        clear_connection_tenant_gucs()


def _resolve_scope(operation_id: UUID) -> OperationScope | None:
    """Resolve stored tenant scope for one operation through the resolver."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT operation_scope.organization_id, "
            "operation_scope.clinic_id, operation_scope.actor_id "
            "FROM clinic_app.comms_operation_scope(%s) AS operation_scope",
            [str(operation_id)],
        )
        row = cursor.fetchone()
    if row is None:
        return None
    return OperationScope(
        operation_id=operation_id,
        organization_id=row[0],
        clinic_id=row[1],
        actor_id=row[2],
    )


def _resolve_callback_scope(
    provider: str,
    provider_reference: str,
) -> OperationScope | None:
    """Resolve stored scope for one authenticated callback reference.

    Correlation is the stored ``(provider, provider_reference)`` pair only;
    a reference that resolves to anything but exactly one operation is
    rejected rather than silently attributed to a tenant.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT callback_scope.operation_id, "
            "callback_scope.organization_id, callback_scope.clinic_id, "
            "callback_scope.actor_id "
            "FROM clinic_app.comms_operation_callback_scope(%s, %s) "
            "AS callback_scope",
            [provider, provider_reference],
        )
        rows = cursor.fetchall()
    if len(rows) != 1:
        return None
    row = rows[0]
    return OperationScope(
        operation_id=row[0],
        organization_id=row[1],
        clinic_id=row[2],
        actor_id=row[3],
    )


def _record_integration_event(
    event_type: str,
    scope: OperationScope,
    *,
    reason_code: str | None = None,
    using: str = "default",
) -> int:
    """Append one fixed-vocabulary integration event in the current context."""
    append = build_integration_audit_event(
        event_type,
        clinic_id=scope.clinic_id,
        affected_record_id=scope.operation_id,
        operation_id=scope.operation_id,
        reason_code=reason_code,
    )
    return record_event(append.event, payload=append.payload, using=using)


def _request_operation(
    request: OperationRequest | ActionOperationRequest,
) -> IntegrationOperation:
    """Validate the typed request and construct its immutable outbox terms."""
    if isinstance(request, ActionOperationRequest):
        kind, channel, digest = OperationKind.ACTION, "", request.payload_digest
        if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise IntegrationInputError
    else:
        kind, channel, digest = OperationKind.COMMUNICATION, request.channel, ""
        if channel not in IntegrationOperation.Channel.values:
            raise IntegrationInputError
    if (
        type(request.provider) is not str
        or not 1 <= len(request.provider) <= MAX_PROVIDER_LENGTH
        or type(request.subject_type) is not str
        or not 1 <= len(request.subject_type) <= MAX_SUBJECT_TYPE_LENGTH
        or type(request.clinic_id) is not UUID
        or type(request.subject_id) is not UUID
        or type(request.idempotency_key) is not UUID
        or type(request.max_attempts) is not int
        or not 1 <= request.max_attempts <= MAX_ATTEMPTS_BOUND
    ):
        raise IntegrationInputError
    organization_id, actor_id = _trusted_gucs()
    return IntegrationOperation(
        organization_id=organization_id,
        actor_id=actor_id,
        clinic_id=request.clinic_id,
        kind=kind,
        channel=channel,
        payload_digest=digest,
        provider=request.provider,
        subject_type=request.subject_type,
        subject_id=request.subject_id,
        max_attempts=request.max_attempts,
        idempotency_key=request.idempotency_key,
    )


def _operation_fingerprint(operation: IntegrationOperation) -> bytes:
    """Hash immutable terms, including the authority and action payload binding.

    Reconstructing from stored fields also covers legacy, trigger-created rows
    without inventing a fingerprint or rewriting historical outbox data.
    """
    return hashlib.sha256(
        rfc8785.dumps(
            {
                "domain": "clinic-operation-v1",
                "organization_id": str(operation.organization_id),
                "clinic_id": str(operation.clinic_id),
                "actor_id": str(operation.actor_id),
                "kind": operation.kind,
                "channel": operation.channel,
                "provider": operation.provider,
                "subject_type": operation.subject_type,
                "subject_id": str(operation.subject_id),
                "max_attempts": operation.max_attempts,
                "payload_digest": operation.payload_digest,
                "idempotency_key": str(operation.idempotency_key),
            }
        )
    ).digest()


def enqueue_operation(request: OperationRequest | ActionOperationRequest) -> UUID:
    """Persist intent in a human tenant transaction and dispatch only on commit.

    Replays compare canonical immutable terms, not just the key. Machine
    execution and approval receipts belong to their domain's action gateway;
    this boundary never invents a staff actor for a service principal.
    """
    proposed = _request_operation(request)
    operation, created = IntegrationOperation.objects.get_or_create(
        organization_id=proposed.organization_id,
        idempotency_key=proposed.idempotency_key,
        defaults={
            "clinic_id": proposed.clinic_id,
            "actor_id": proposed.actor_id,
            "kind": proposed.kind,
            "channel": proposed.channel,
            "payload_digest": proposed.payload_digest,
            "provider": proposed.provider,
            "subject_type": proposed.subject_type,
            "subject_id": proposed.subject_id,
            "max_attempts": proposed.max_attempts,
        },
    )
    if not created:
        if _operation_fingerprint(operation) != _operation_fingerprint(proposed):
            raise IdempotencyConflictError
        return operation.pk
    _record_integration_event(
        "comms.operation.enqueued",
        OperationScope(
            operation_id=operation.pk,
            organization_id=proposed.organization_id,
            clinic_id=proposed.clinic_id,
            actor_id=proposed.actor_id,
        ),
    )
    operation_id = operation.pk
    transaction.on_commit(lambda: _dispatch(operation_id))
    return operation_id


def _dispatch(operation_id: UUID) -> None:
    """Hand one committed operation to the real task transport.

    A halted live activation refuses the dispatch: the committed
    operation row stays pending and recoverable, but no new job is
    handed to the broker after rollback.
    """
    from ops.release.activation import require_live_runtime  # noqa: PLC0415

    from apps.comms.tasks import (  # noqa: PLC0415 - deferred to avoid a
        execute_operation as execute_operation_task,  # core/comms import cycle
    )

    require_live_runtime(os.environ)
    if _ACTION_DISPATCHERS:
        scope = _resolve_scope(operation_id)
        if scope is not None:
            with _stored_scope_context(scope):
                provider = (
                    IntegrationOperation.objects.filter(
                        pk=operation_id, kind=OperationKind.ACTION
                    )
                    .values_list("provider", flat=True)
                    .first()
                )
            dispatcher = _ACTION_DISPATCHERS.get(provider or "")
            if dispatcher is not None:
                dispatcher(scope)
                return
    execute_operation_task.apply_async(kwargs={"operation_id": str(operation_id)})


def _actor_has_clinic_authority(scope: OperationScope) -> bool:
    """Recheck the stored actor's active account and exact-clinic membership.

    An inactive account or membership in another clinic cannot authorize a send.
    The caller binds the stored actor; runtime has no direct User-table SELECT.
    """
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT is_active FROM clinic_app.load_current_user() WHERE id = %s",
            [scope.actor_id],
        )
        if cursor.fetchone() != (True,):
            return False
    return UserClinicRole.objects.filter(
        user_id=scope.actor_id,
        organization_id=scope.organization_id,
        clinic_id=scope.clinic_id,
    ).exists()


@contextmanager
def _operation_lock(operation_id: UUID) -> Iterator[bool]:
    """Hold the operation's session advisory lock on a dedicated connection.

    The lock lives on its own connection so it survives the claim
    transaction's commit and is held for the whole send boundary. A
    duplicate delivery that cannot take the lock knows a live execution
    owns the operation; one that can take it knows the previous claimant
    is gone and the in-progress row is abandoned.
    """
    lock_connection = connections.create_connection("locks")
    try:
        with lock_connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_catalog.pg_try_advisory_lock("
                "pg_catalog.hashtextextended(%s, 0))",
                [f"{_CLAIM_LOCK_NAMESPACE}{operation_id}"],
            )
            row = cursor.fetchone()
        yield row is not None and bool(row[0])
    finally:
        lock_connection.close()


def _return_orphan_to_pending(scope: OperationScope) -> None:
    """Return an abandoned, provably unsent attempt to pending before the claim.

    Under the operation lock an in-progress row was left by a claimant that
    died after committing the row claim (a kill before the GUC reset, a crash,
    a lost commit ack). If the database proves it never sent (no permit claim,
    no provider reference, columns clinic_app cannot write), the subject's
    recorder closes it to pending (``comms_close_unsent_attempt``) and the
    redelivery claims it normally; otherwise it stays for the existing hold.
    """

    def lookup() -> str | None:
        with _stored_scope_context(scope):
            return (
                IntegrationOperation.objects.filter(pk=scope.operation_id)
                .values_list("status", flat=True)
                .first()
            )

    if _default_step(lookup) == _IN_PROGRESS:
        _claimed_outcome(scope, "retry", event_type=None, reason_code="transient_send")


def _claim_row(scope: OperationScope) -> _ClaimDecision:
    """Claim one pending row or bound one in-progress row under lock.

    Reachable only while the caller holds the operation advisory lock, so
    an in-progress row seen here is abandoned by its previous claimant,
    never a live send.
    """
    operation = (
        IntegrationOperation.objects.select_for_update()
        .filter(pk=scope.operation_id)
        .first()
    )
    if operation is None:
        return _ClaimDecision("skipped", "")
    if operation.status not in _CLAIMABLE_STATUSES or (
        operation.not_before is not None and operation.not_before > timezone.now()
    ):
        return _ClaimDecision("skipped", operation.provider)
    if (
        operation.kind == OperationKind.COMMUNICATION
        and operation.status == _IN_PROGRESS
    ):
        _mark_uncertain(operation, reclaimed=True)
        return _ClaimDecision("reconcile", "")
    if not _actor_has_clinic_authority(scope):
        return _ClaimDecision("revoked", operation.provider)
    return _claim_sendable(operation)


def _claim_sendable(operation: IntegrationOperation) -> _ClaimDecision:
    if operation.attempt_count >= operation.max_attempts:
        return _ClaimDecision("exhausted", operation.provider)
    operation.attempt_count += 1
    if operation.status == _PENDING:
        operation.status = _IN_PROGRESS
        operation.save(update_fields=("status", "attempt_count", "updated_at"))
        return _ClaimDecision("send", operation.provider)
    operation.save(update_fields=("attempt_count", "updated_at"))
    return _ClaimDecision("reconcile", operation.provider)


def _action_recovery(
    scope: OperationScope,
) -> tuple[ActionRecovery, IntegrationOperation] | None:
    """Elect recovery under the operation lock, before checking the send actor.

    The election is a read from durable state, so a lost default connection
    re-runs it like every other default-connection step of a dispatch.
    """
    if not _ACTION_RECOVERY_ADAPTERS:
        return None

    def lookup() -> IntegrationOperation | None:
        with transaction.atomic(durable=True), connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_catalog.set_config('app.current_tenant', %s, true)",
                [str(scope.organization_id)],
            )
            return (
                IntegrationOperation.objects.filter(
                    pk=scope.operation_id,
                    clinic_id=scope.clinic_id,
                    kind=OperationKind.ACTION,
                    status=_IN_PROGRESS,
                    attempt_count__gt=0,
                    provider__in=_ACTION_RECOVERY_ADAPTERS,
                )
                .filter(Q(not_before__isnull=True) | Q(not_before__lte=timezone.now()))
                .first()
            )

    operation = _default_step(lookup)
    if operation is None:
        return None
    recover = _ACTION_RECOVERY_ADAPTERS.get(operation.provider)
    return (recover, operation) if recover is not None else None


def _mark_uncertain(operation: IntegrationOperation, *, reclaimed: bool) -> None:
    if operation.last_error != "outcome_unknown":
        operation.last_error = "outcome_unknown"
        if reclaimed and operation.attempt_count < operation.max_attempts:
            operation.attempt_count += 1
        operation.save(update_fields=("last_error", "attempt_count", "updated_at"))


def _hold_uncertain_communication(scope: OperationScope, *, reclaimed: bool) -> bool:
    """Retain unknown delivery under custody, even after the sender is offboarded.

    No subject, content or authority to send is loaded. A known transient refusal
    goes back to pending instead, where its original bounded retry budget applies.
    """
    with _stored_scope_context(scope):
        operation = (
            IntegrationOperation.objects.select_for_update()
            .filter(
                pk=scope.operation_id,
                kind=OperationKind.COMMUNICATION,
                status=_IN_PROGRESS,
            )
            .first()
        )
        if operation is None:
            return False
        _mark_uncertain(operation, reclaimed=reclaimed)
        return True


def _persisted_outcome(scope: OperationScope) -> ExecutionResult:
    """Report the stored status after a guarded completion touched no row."""

    def lookup() -> str | None:
        with _stored_scope_context(scope):
            return (
                IntegrationOperation.objects.filter(pk=scope.operation_id)
                .values_list("status", flat=True)
                .first()
            )

    status = _default_step(lookup)
    if status == _FAILED:
        return "failed"
    if status == _CANCELLED:
        return "cancelled"
    if status in (_SUCCEEDED, _DELIVERED):
        return "succeeded"
    if status is None:
        return "missing"
    return "reconcile"


def _operation_for_prepare(scope: OperationScope) -> IntegrationOperation:
    """Reload the claimed row inside the tenant transaction for prepare."""
    operation = IntegrationOperation.objects.filter(pk=scope.operation_id).first()
    if operation is None:
        raise IntegrationContextError
    return operation


_CLAIMED_OUTCOME_RECORDERS: list[
    Callable[[UUID, str, str | None, str | None], bool | None]
] = []
_CLAIMED_OUTCOME_FORGETTERS: list[Callable[[UUID], None]] = []


def is_contention(error: DatabaseError) -> bool:
    """Whether ``error`` is lock contention: deadlock, serialization, lock wait."""
    return getattr(error.__cause__, "sqlstate", None) in _CONTENTION_SQLSTATES


def bound_lock_waits(cursor: CursorWrapper) -> None:
    """Bound every lock wait of the lock session by ``LOCK_WAIT_TIMEOUT``."""
    cursor.execute(
        "SELECT pg_catalog.set_config('lock_timeout', %s, false)",
        [LOCK_WAIT_TIMEOUT],
    )


def lock_session_holds_its_lock() -> bool:
    """Whether the lock session is alive and still holds its subject lock.

    Outside a send (no subject lock taken yet) only liveness is asked. A dead
    session raises here, which fails the caller closed.
    """
    key = _HELD_SUBJECT_LOCK.get()
    with connections["locks"].cursor() as cursor:
        if key is None:
            cursor.execute("SELECT true")
        else:
            cursor.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_locks l"
                " WHERE l.locktype = 'advisory' AND l.granted AND l.objsubid = 1"
                " AND l.pid = pg_catalog.pg_backend_pid()"
                " AND l.classid::text::bigint"
                " = (pg_catalog.hashtextextended(%s, 0) >> 32) & 4294967295"
                " AND l.objid::text::bigint"
                " = pg_catalog.hashtextextended(%s, 0) & 4294967295)",
                [key, key],
            )
        row = cursor.fetchone()
    return bool(row and row[0])


def retry_contention(error: DatabaseError) -> bool:
    """Whether to retry after ``error``: contention, with the lock still held."""
    return is_contention(error) and lock_session_holds_its_lock()


def _wait_for_advisory_lock(key: str) -> None:
    """Take a session advisory lock, retrying bounded waits while it is ours."""
    while True:
        try:
            with connections["locks"].cursor() as cursor:
                bound_lock_waits(cursor)
                cursor.execute(
                    "SELECT pg_catalog.pg_advisory_lock("
                    "pg_catalog.hashtextextended(%s, 0))",
                    [key],
                )
        except DatabaseError as error:
            if retry_contention(error):
                continue
            raise
        return


def register_claimed_outcome_recorder(
    recorder: Callable[[UUID, str, str | None, str | None], bool | None],
    *,
    forget: Callable[[UUID], None],
) -> None:
    """Route the outcome of a send claimed by this worker's lock session.

    ``recorder(operation_id, outcome, reference, reason)`` returns ``None`` when
    the operation is not its subject's to record; otherwise it records
    ``accepted``/``rejected``/``retry``/``withdrawn`` through the subject's
    own resolver on the ``locks`` connection, the claimant session, inside
    the transaction this module opens there. A recorder lets a deadlock or
    serialization failure propagate and keeps its claim until that transaction
    commits; if the lock session no longer holds its lock,
    ``forget(operation_id)`` drops the claim so no later recheck can reuse it.
    """
    _CLAIMED_OUTCOME_RECORDERS.append(recorder)
    _CLAIMED_OUTCOME_FORGETTERS.append(forget)


def _claimed_outcome(
    scope: OperationScope,
    outcome: str,
    reference: str | None = None,
    *,
    event_type: str | None,
    reason_code: str | None = None,
) -> bool | None:
    """Record a claimed outcome and its audit event in one transaction.

    Both run on the claimant's lock connection under the stored scope, so a
    failure of either leaves neither the status change nor the event. Lock
    contention rolls that transaction back and the claimant retries it whole,
    under the same live claim, session and MAC, for as long as its lock
    session still holds its lock; only a lost lock session fails closed.
    """
    if not _CLAIMED_OUTCOME_RECORDERS:
        return None
    while True:
        try:
            return _claimed_outcome_once(
                scope, outcome, reference, event_type, reason_code
            )
        except DatabaseError as error:
            if not is_contention(error):
                raise
            if not lock_session_holds_its_lock():
                break
    for forget in _CLAIMED_OUTCOME_FORGETTERS:
        forget(scope.operation_id)
    return False


def _claimed_outcome_once(
    scope: OperationScope,
    outcome: str,
    reference: str | None,
    event_type: str | None,
    reason_code: str | None,
) -> bool | None:
    locks = connections["locks"]
    with transaction.atomic(using="locks"), locks.cursor() as cursor:
        bound_lock_waits(cursor)
        cursor.execute(
            "SELECT pg_catalog.set_config('app.current_user_id', %s, true), "
            "pg_catalog.set_config('app.current_tenant', %s, true)",
            [str(scope.actor_id), str(scope.organization_id)],
        )
        # The lock session logs in as clinic_lock (no SET ROLE): only that
        # role may record, and no clinic_app session may signal it.
        for recorder in _CLAIMED_OUTCOME_RECORDERS:
            recorded = recorder(scope.operation_id, outcome, reference, reason_code)
            if recorded is None:
                continue
            if recorded and event_type is not None:
                _record_integration_event(
                    event_type, scope, reason_code=reason_code, using="locks"
                )
            return recorded
    return None


def _succeed(scope: OperationScope, provider_reference: str) -> bool:
    """Record provider acceptance once, guarded by the claimed status."""
    recorded = _claimed_outcome(
        scope,
        "accepted",
        provider_reference,
        event_type="comms.operation.succeeded",
    )
    if recorded is not None:
        return recorded
    with _stored_scope_context(scope):
        updated = IntegrationOperation.objects.filter(
            pk=scope.operation_id,
            status=_IN_PROGRESS,
        ).update(
            status=_SUCCEEDED,
            provider_reference=provider_reference,
            last_error="",
            updated_at=timezone.now(),
        )
        if updated == 1:
            _record_integration_event("comms.operation.succeeded", scope)
            return True
    return False


def _release_for_retry(scope: OperationScope) -> bool:
    """Return one claimed row to pending after a transient send failure."""
    # A transient refusal is audited by no event, as on the unclaimed path.
    recorded = _claimed_outcome(
        scope, "retry", event_type=None, reason_code="transient_send"
    )
    if recorded is not None:
        return recorded
    with _stored_scope_context(scope):
        updated = IntegrationOperation.objects.filter(
            pk=scope.operation_id,
            status=_IN_PROGRESS,
        ).update(
            status=_PENDING,
            last_error="transient_send",
            updated_at=timezone.now(),
        )
    return updated == 1


def _fail_operation(scope: OperationScope, *, reason_code: str) -> bool:
    """Fail one claimable operation once and audit the terminal transition."""
    recorded = _claimed_outcome(
        scope,
        "rejected",
        event_type="comms.operation.failed",
        reason_code=reason_code,
    )
    if recorded is not None:
        return recorded
    with _stored_scope_context(scope):
        updated = IntegrationOperation.objects.filter(
            pk=scope.operation_id,
            status__in=_CLAIMABLE_STATUSES,
        ).update(
            status=_FAILED,
            last_error=reason_code,
            updated_at=timezone.now(),
        )
        if updated == 1:
            _record_integration_event(
                "comms.operation.failed",
                scope,
                reason_code=reason_code,
            )
            return True
    return False


def _subject_eligible(scope: OperationScope) -> bool:
    """Run the registered send-time recheck for the operation's subject.

    Legacy communication types keep their default eligibility. Actions require
    an explicit recheck; a missing or negative action policy always fails closed.
    """
    operation = IntegrationOperation.objects.filter(pk=scope.operation_id).first()
    if operation is None:
        return False
    recheck = _SUBJECT_RECHECKS.get(operation.subject_type)
    if recheck is None:
        return operation.kind == OperationKind.COMMUNICATION
    return bool(recheck(scope))


def _cancel_ineligible(scope: OperationScope) -> bool:
    """Cancel one claimable operation only while its subject is ineligible."""
    with _stored_scope_context(scope):
        eligible = _subject_eligible(scope)
    if eligible and _take_permit(scope):
        return False
    # The lock session's recording may wait: no default transaction is open.
    recorded = _claimed_outcome(
        scope,
        "withdrawn",
        event_type="comms.operation.cancelled",
        reason_code="subject_ineligible",
    )
    if recorded is not None:
        return recorded
    with _stored_scope_context(scope):
        if _subject_eligible(scope):
            return False
        updated = IntegrationOperation.objects.filter(
            pk=scope.operation_id,
            status__in=_CLAIMABLE_STATUSES,
        ).update(
            status=_CANCELLED,
            last_error="subject_ineligible",
            updated_at=timezone.now(),
        )
        if updated == 1:
            _record_integration_event(
                "comms.operation.cancelled",
                scope,
                reason_code="subject_ineligible",
            )
            return True
    return False


def _cancel_revoked(scope: OperationScope) -> bool:
    """Cancel one operation only while the stored actor lacks clinic authority.

    Uses the same clinic-membership predicate as the execution recheck so
    an actor who retains membership in another clinic of the organization
    is still treated as revoked for this operation.
    """
    with _stored_scope_context(scope):
        if _actor_has_clinic_authority(scope):
            return False
    # The lock session's recording may wait: no default transaction is open.
    recorded = _claimed_outcome(
        scope,
        "withdrawn",
        event_type="comms.operation.cancelled",
        reason_code="authority_revoked",
    )
    if recorded is not None:
        return recorded
    with _stored_scope_context(scope):
        if _actor_has_clinic_authority(scope):
            return False
        updated = IntegrationOperation.objects.filter(
            pk=scope.operation_id,
            status__in=_CLAIMABLE_STATUSES,
        ).update(
            status=_CANCELLED,
            last_error="authority_revoked",
            updated_at=timezone.now(),
        )
        if updated == 1:
            _record_integration_event(
                "comms.operation.cancelled",
                scope,
                reason_code="authority_revoked",
            )
            return True
    return False


def _claim_subject_lock(scope: OperationScope) -> str | None:
    """Take the session lock on the operation's subject for the send.

    The lock lives on the worker connection outside any transaction so
    it is held from the final eligibility recheck until the provider
    answers; subject mutations hold the matching transaction lock, so
    their commit either precedes the recheck or follows the send.
    """

    def lookup() -> str | None:
        with _stored_scope_context(scope):
            operation = IntegrationOperation.objects.filter(
                pk=scope.operation_id
            ).first()
            if operation is None:
                return None
            return (
                f"{_SUBJECT_LOCK_NAMESPACE}{operation.subject_type}:"
                f"{operation.subject_id}"
            )

    key = _default_step(lookup)
    if key is None:
        return None
    _wait_for_advisory_lock(key)
    return key


def _release_subject_lock(key: str) -> None:
    """Release the subject session lock after the provider answered.

    A broken connection already dropped the session lock, so a database
    error here must never mask the recorded send outcome.
    """
    try:
        with connections["locks"].cursor() as cursor:
            cursor.execute(
                "SELECT pg_catalog.pg_advisory_unlock("
                "pg_catalog.hashtextextended(%s, 0))",
                [key],
            )
    except DatabaseError:
        pass


def _presend_decision(scope: OperationScope) -> _PresendDecision:
    """Recheck under the lock, take the send permit, then re-validate.

    No default-connection transaction is open while the permit waits: the
    checks run in one short transaction, the permit outside any, and the send
    state is re-validated in a fresh transaction under the held lock. If the
    default connection is lost before the provider call, the whole decision
    is re-run under the held lock (the permit is not taken twice).
    """
    while True:
        try:
            decision = _presend_checks(scope)
            if decision != "send":
                return decision
            if not _take_permit(scope):
                return "ineligible"
            return _presend_checks(scope)
        except Exception as error:
            if not _default_lost(error):
                raise
            connection.close()
            if not lock_session_holds_its_lock():
                raise


def _lost(database: BaseDatabaseWrapper) -> bool:
    """Whether a connection was lost (closed, terminated or unusable)."""
    return database.connection is None or not database.is_usable()


def _default_lost(error: BaseException) -> bool:
    """Whether a default-connection failure means the connection was lost.

    The whole cause/context chain is walked, so a domain error (for example
    an ``EnvelopeError`` from ``protected_decrypt``) counts only when a
    connection failure caused it (``_connection_failure``). A real decrypt
    failure (wrong key, tampered envelope) has no such cause and still fails
    closed.
    """
    seen: set[int] = set()
    link: BaseException | None = error
    while link is not None and id(link) not in seen:
        seen.add(id(link))
        if _connection_failure(link):
            return True
        link = link.__cause__ or link.__context__
    return False


def _connection_failure(link: BaseException) -> bool:
    """Whether one exception is itself a lost-connection failure.

    With a SQLSTATE: class 08 (connection exception), 57P01-57P05 (admin
    shutdown, crash shutdown, cannot connect now, database dropped, idle
    session timeout), 25P03 (idle in transaction) or 57014 (query canceled,
    e.g. pg_cancel_backend or statement_timeout: the step rolled back). Without one: a
    driver-level operational or interface error (the client lost the server)
    or Django's "connection already closed".
    """
    state = str(getattr(link, "sqlstate", "") or "")
    if state:
        return state.startswith(("08", "57P0")) or state in {"25P03", "57014"}
    return isinstance(
        link, InterfaceError | psycopg.OperationalError | psycopg.InterfaceError
    )


def _default_step[T](step: Callable[[], T]) -> T:
    """Run one default-connection step, re-running it after a lost connection.

    Each step starts from durable state, so it is re-run whole on a fresh
    connection (bounded by the connect timeout, no sleeps) for as long as the
    lock session is alive and still holds its lock; anyone who keeps killing
    the default connection stalls the send at worst.
    """
    while True:
        try:
            return step()
        except Exception as error:
            if not _default_lost(error):
                raise
            connection.close()
            if not lock_session_holds_its_lock():
                raise


def _presend_checks(scope: OperationScope) -> _PresendDecision:
    """Check status, actor authority and subject eligibility in one transaction."""
    with _stored_scope_context(scope):
        operation = IntegrationOperation.objects.filter(pk=scope.operation_id).first()
        if operation is None:
            return "missing"
        if operation.status != _IN_PROGRESS:
            return "ineligible"
        if not _actor_has_clinic_authority(scope):
            return "revoked"
        if not _subject_eligible(scope):
            return "ineligible"
        return "send"


def _take_permit(scope: OperationScope) -> bool:
    """Take the subject's send permit outside any default-connection transaction."""

    def lookup() -> str | None:
        with _stored_scope_context(scope):
            return (
                IntegrationOperation.objects.filter(pk=scope.operation_id)
                .values_list("subject_type", flat=True)
                .first()
            )

    subject_type = _default_step(lookup)
    permit = _SUBJECT_PERMITS.get(subject_type or "")
    return permit is None or permit(scope)


def _decision_outcome(
    scope: OperationScope,
    decision: _PresendDecision,
) -> ExecutionResult:
    """Map one non-send presend decision to its reconciled outcome."""
    if decision == "revoked":
        return "cancelled" if _cancel_revoked(scope) else _persisted_outcome(scope)
    if decision == "ineligible":
        return "cancelled" if _cancel_ineligible(scope) else _persisted_outcome(scope)
    return _persisted_outcome(scope)


def _claim_boundary_lock(scope: OperationScope) -> str | None:
    """Take the session lock on the subject's stable mutation boundary.

    The registered resolver derives the key from the subject row, so a
    subject created while a mutation was in flight still resolves to
    the same lock the mutation holds. The lock lives on the worker
    connection outside any transaction and is held from the second
    recheck until the provider answers.
    """

    def lookup() -> str | None:
        with _stored_scope_context(scope):
            operation = IntegrationOperation.objects.filter(
                pk=scope.operation_id
            ).first()
            if operation is None:
                return None
            resolver = _SUBJECT_LOCK_KEYS.get(operation.subject_type)
            if resolver is None:
                return None
            lock_key = resolver(scope, operation.subject_id)
            return None if lock_key is None else f"{_SUBJECT_LOCK_NAMESPACE}{lock_key}"

    key = _default_step(lookup)
    if key is None:
        return None
    # Bounded waits retried while the subject lock is still this session's.
    _wait_for_advisory_lock(key)
    return key


def _release_boundary_lock(key: str | None) -> None:
    """Release the mutation-boundary session lock after the provider answered."""
    if key is not None:
        _release_subject_lock(key)


def _send_and_finish(
    scope: OperationScope,
    adapter: SendAdapter,
    prepared: object,
) -> ExecutionResult:
    """Recheck under the session locks, send with no transaction, reconcile.

    The subject session lock orders the send against mutations of the
    stored subject row. The mutation-boundary session lock, claimed
    after the recheck, orders the send against mutations of the
    subject's stable parent: the boundary re-decides under it, so a
    mutation that commits while the send waits is always seen before
    the external call, and a mutation still in flight waits for the
    provider answer.
    """
    lock_key = _claim_subject_lock(scope)
    if lock_key is None:
        return _persisted_outcome(scope)
    held = _HELD_SUBJECT_LOCK.set(lock_key)
    boundary_key: str | None = None
    try:
        try:
            decision = _presend_decision(scope)
            if decision == "send":
                boundary_key = _claim_boundary_lock(scope)
                decision = _presend_decision(scope)
        except (DatabaseError, InterfaceError):
            # Before any provider call: a lost lock session is recovered;
            # anything else is raised unchanged.
            if not _lost(connections["locks"]):
                raise
            return _recover_lost_lock_session(scope)
        if decision == "send":
            return _deliver(scope, adapter, prepared)
        return _decision_outcome(scope, decision)
    finally:
        _release_boundary_lock(boundary_key)
        _HELD_SUBJECT_LOCK.reset(held)
        _release_subject_lock(lock_key)


def _recover_lost_lock_session(scope: OperationScope) -> ExecutionResult:
    """Route a send whose lock session died before any provider call.

    The attempt returns to pending only when the database proves it was never
    sent (no permit claim, no provider reference: comms_close_unsent_attempt).
    A claim the dead session took cannot be proven unsent, so it stays visibly
    in flight for the documented staff hold, with no automatic resend.
    """
    connections["locks"].close()
    released = _HELD_SUBJECT_LOCK.set(None)
    try:
        recovered = _release_for_retry(scope)
    finally:
        _HELD_SUBJECT_LOCK.reset(released)
    return "retry" if recovered else _persisted_outcome(scope)


def _deliver(
    scope: OperationScope,
    adapter: SendAdapter,
    prepared: object,
) -> ExecutionResult:
    """Perform the external call with no open transaction, then reconcile."""
    outcome: ExecutionResult
    try:
        result = adapter.send(prepared, operation_id=scope.operation_id)
    except AmbiguousSendError:
        # Do not reset to pending: a remote effect may already exist.
        _hold_uncertain_communication(scope, reclaimed=False)
        outcome = "reconcile"
    except TransientSendError:
        outcome = "retry" if _release_for_retry(scope) else _persisted_outcome(scope)
    except PermanentSendError:
        outcome = (
            "failed"
            if _fail_operation(scope, reason_code="provider_rejected")
            else _persisted_outcome(scope)
        )
    else:
        if isinstance(result, PersistedSendResult):
            return _persisted_outcome(scope)
        provider_reference = result.provider_reference
        if (
            type(provider_reference) is not str
            or not 1 <= len(provider_reference) <= MAX_PROVIDER_REFERENCE_LENGTH
        ):
            if _hold_uncertain_communication(scope, reclaimed=False):
                return "reconcile"
            outcome = (
                "failed"
                if _fail_operation(scope, reason_code="invalid_provider_reference")
                else _persisted_outcome(scope)
            )
        elif _succeed(scope, provider_reference):
            outcome = "succeeded"
        else:
            outcome = _persisted_outcome(scope)
    return outcome


def _prepare_with_authority(
    scope: OperationScope,
    adapter: SendAdapter,
) -> object:
    """Prepare only while actor authority and subject eligibility hold."""
    if not _actor_has_clinic_authority(scope):
        raise _ClinicAuthorityRevokedError
    if not _subject_eligible(scope):
        raise _SubjectIneligibleError
    with request_scope.preparation(
        scope.clinic_id, scope.operation_id, inference=adapter.provider == "ai_gateway"
    ):
        return adapter.prepare(_operation_for_prepare(scope))


def _send_claimed(scope: OperationScope, provider: str) -> ExecutionResult:
    """Prepare inside the tenant transaction, then send outside it."""
    try:
        return _send_claimed_once(scope, provider)
    except (DatabaseError, InterfaceError):
        # Before the subject lock or any provider call: a lost lock session
        # returns a provably unsent attempt to pending, never "unconfirmed".
        if not _lost(connections["locks"]):
            raise
        return _recover_lost_lock_session(scope)


def _send_claimed_once(scope: OperationScope, provider: str) -> ExecutionResult:
    def lookup() -> SendAdapter | None:
        with _stored_scope_context(scope):
            operation = _operation_for_prepare(scope)
            adapters = (
                _ACTION_ADAPTERS
                if operation.kind == OperationKind.ACTION
                else _SEND_ADAPTERS
            )
            return adapters.get(provider)

    adapter = _default_step(lookup)
    if adapter is None:
        return (
            "failed"
            if _fail_operation(scope, reason_code="adapter_unavailable")
            else _persisted_outcome(scope)
        )
    outcome: ExecutionResult

    def prepare() -> object:
        with tenant_context(scope.actor_id, scope.organization_id):
            return _prepare_with_authority(scope, adapter)

    try:
        prepared = _default_step(prepare)
    except (TenantAccessDeniedError, _ClinicAuthorityRevokedError):
        outcome = "cancelled" if _cancel_revoked(scope) else _persisted_outcome(scope)
    except _SubjectIneligibleError:
        outcome = (
            "cancelled" if _cancel_ineligible(scope) else _persisted_outcome(scope)
        )
    except PermanentSendError:
        outcome = (
            "failed"
            if _fail_operation(scope, reason_code="prepare_failed")
            else _persisted_outcome(scope)
        )
    except TransientSendError:
        outcome = "retry" if _release_for_retry(scope) else _persisted_outcome(scope)
    else:
        # The permit may wait on locks: taken only after the prepare
        # transaction has closed.
        if _take_permit(scope):
            outcome = _send_and_finish(scope, adapter, prepared)
        else:
            outcome = (
                "cancelled" if _cancel_ineligible(scope) else _persisted_outcome(scope)
            )
    return outcome


def execute_operation(operation_id: UUID) -> ExecutionResult:
    """Execute one stored operation through the trusted worker boundary.

    The operation advisory lock is taken on a dedicated connection before
    the claim and held until completion is recorded, so a duplicate
    delivery can never claim, exhaust or terminally fail an operation
    whose send is still in flight.

    A halted live activation raises ``LiveModeHaltedError`` before any
    stored operation is touched: rollback stops new job execution in
    already-running workers, and the operation row stays recoverable.
    """
    from ops.release.activation import require_live_runtime  # noqa: PLC0415

    require_live_runtime(os.environ)
    scope = _resolve_scope(operation_id)
    if scope is None:
        return "missing"
    with _operation_lock(operation_id) as acquired:
        if not acquired:
            return "reconcile"
        # Lookup-only action recovery is elected first; it never sends again.
        if (recovery := _action_recovery(scope)) is not None:
            recover, operation = recovery
            return recover(operation)
        _return_orphan_to_pending(scope)
        try:
            with tenant_context(scope.actor_id, scope.organization_id):
                decision = _claim_row(scope)
        except TenantAccessDeniedError:
            decision = _ClaimDecision(
                "reconcile"
                if _hold_uncertain_communication(scope, reclaimed=True)
                else "revoked",
                "",
            )
        outcome: ExecutionResult
        if decision.outcome == "revoked":
            outcome = (
                "cancelled" if _cancel_revoked(scope) else _persisted_outcome(scope)
            )
        elif decision.outcome == "exhausted":
            outcome = (
                "failed"
                if _fail_operation(scope, reason_code="attempts_exhausted")
                else _persisted_outcome(scope)
            )
        elif decision.outcome == "send":
            outcome = _send_claimed(scope, decision.provider)
        else:
            outcome = decision.outcome
        return outcome


def receive_provider_callback(
    *,
    provider: str,
    headers: Mapping[str, str],
    body: bytes,
) -> CallbackResult:
    """Apply one authenticated provider callback to its stored operation.

    Authentication runs before any stored operation or tenant is resolved;
    only the verified event id, provider reference and status are used.
    """
    authenticator = _CALLBACK_AUTHENTICATORS.get(provider)
    if authenticator is None:
        raise CallbackAuthenticationError
    callback = authenticator.authenticate(headers=headers, body=body)
    if callback.status not in ("delivered", "failed"):
        return "rejected"
    scope = _resolve_callback_scope(provider, callback.provider_reference)
    if scope is None:
        return "rejected"
    with _stored_scope_context(scope):
        operation = (
            IntegrationOperation.objects.select_for_update()
            .filter(pk=scope.operation_id)
            .first()
        )
        if (
            operation is None
            or operation.status in IntegrationOperation.TERMINAL_STATUSES
            or operation.last_callback_event_id == callback.event_id
        ):
            return "duplicate"
        if callback.status == "delivered":
            operation.status = _DELIVERED
            event_type = "comms.operation.delivered"
            reason_code = None
        else:
            operation.status = _FAILED
            event_type = "comms.operation.failed"
            reason_code = "provider_reported"
        operation.last_callback_event_id = callback.event_id
        operation.save(
            update_fields=(
                "status",
                "last_callback_event_id",
                "updated_at",
            )
        )
        _record_integration_event(event_type, scope, reason_code=reason_code)
        return "applied"
