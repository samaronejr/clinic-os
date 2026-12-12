"""Todo 35: independently verified recorded signing; never live issuance."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from threading import Barrier, Event, Thread
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from apps.audit.models import AuditEvent
from apps.ehr.services import ClinicalAccessDeniedError, ClinicalConflictError
from apps.prescription import signature_provider as provider_module
from apps.prescription import signing
from apps.prescription.models import SignatureCallback, SignatureOperation
from apps.prescription.services import render_document, save_draft
from apps.prescription.signature_adapter import (
    RECORDED_PROVIDER,
    RecordedSignatureProvider,
)
from apps.prescription.signature_certificate import CertificateSigningMaterial
from apps.prescription.signature_envelope import (
    END as SYNTHETIC_END,
)
from apps.prescription.signature_envelope import (
    MARKER as SYNTHETIC_MARKER,
)
from apps.prescription.signature_envelope import (
    parse_envelope,
)
from apps.prescription.signature_provider import (
    SIGNATURE_HEADER,
    SignatureCallbackError,
    SignatureProviderRejectedError,
    SignatureProviderTransientError,
    SignatureProviderUnavailableError,
    SignatureRequest,
    SignatureVerificationError,
    SyntheticSignatureProvider,
    require_live_signing_capabilities,
    signature_approval_digest,
)
from apps.prescription.signature_verification import (
    RecordedVerificationAPI,
    SignatureVerificationAPIAdapter,
    VerificationAPI,
    VerificationRequest,
)
from apps.prescription.verification import release_document
from apps.providers import lifecycle
from apps.providers import services as provider_services
from apps.tenancy.db import tenant_context
from django.db import (
    DatabaseError,
    IntegrityError,
    connection,
    connections,
    transaction,
)
from django.test import override_settings
from django.urls import reverse

from identity.permission_support import permission_context
from patient_service_support import runtime_role
from provider_gate_support import APPROVER, activate_capability, seed_capabilities
from renewal.test_document_artifacts import ITEM
from renewal.test_encounters import physician_client
from renewal.test_signatures import NOW, SigningSetup, owner_scope
from renewal.test_signatures import setup as signing_setup

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from pytest_django.fixtures import SettingsWrapper

    from rbac_fixtures import RbacGraph

__all__ = ("signing_setup",)
pytestmark = pytest.mark.django_db(transaction=True)

FIXTURE = Path(__file__).parent / "fixtures" / "signature-pki.json"
PKI = json.loads(FIXTURE.read_text())
ANCHOR = base64.b64decode(PKI["certificates"]["root"])
SIGNED = base64.b64decode(PKI["artifacts"]["valid"])
EXPECTATION = VerificationRequest(
    signed_bytes=SIGNED,
    content_digest=PKI["binding"]["content_digest"],
    signer_subject=PKI["signer_subject"],
    operation_ref="synthetic-recorded-operation",
    category="synthetic_non_controlled",
    approval_digest="a" * 64,
    not_before=NOW,
)


def test_signing_never_uses_the_default_over_a_revoked_or_hidden_clinic_override(
    rbac_graph: RbacGraph, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_capabilities()
    graph = rbac_graph
    key = "qualified_signing"
    activate_capability(key)
    activate_capability("signature_verification")
    lifecycle.propose_version(
        key,
        clinic_id=graph.clinic_a,
        version_input=lifecycle.VersionInput(provider="synthetic-clinic"),
    )
    lifecycle.revoke_version(
        key, clinic_id=graph.clinic_a, decision=APPROVER, reason="Synthetic test"
    )
    calls: list[object] = []
    monkeypatch.setattr(provider_services, "require_live_runtime", calls.append)
    monkeypatch.setenv("CLINIC_DATA_MODE", "live")
    monkeypatch.setenv("CLINIC_RELEASE_PROFILE", "regulated-rx-live")
    settings.CLINIC_DATA_MODE = "live"
    with permission_context(graph, graph.clinic_admin):
        require_live_signing_capabilities(clinic_id=graph.clinic_b)
        with pytest.raises(SignatureProviderUnavailableError):
            require_live_signing_capabilities(clinic_id=graph.clinic_a)
    with (
        permission_context(graph, graph.physician),
        pytest.raises(SignatureProviderUnavailableError),
    ):
        require_live_signing_capabilities(clinic_id=graph.clinic_a)
    assert len(calls) == 2


@pytest.fixture(autouse=True)
def synthetic_verification(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr("apps.prescription.signature_verification.utc_now", lambda: NOW)
    monkeypatch.setattr("apps.prescription.signature_adapter.utc_now", lambda: NOW)
    with override_settings(PRESCRIPTION_SYNTHETIC_SIGNING=True):
        yield


def recorded_api(case: str, request: VerificationRequest) -> RecordedVerificationAPI:
    """Supply actual issuer-signed CRLs, never an invented trust verdict."""
    return RecordedVerificationAPI(
        response=None if case == "timeout" else json.dumps(PKI["revocation"]).encode(),
        signed_digest=sha256(request.signed_bytes).hexdigest(),
    )


def verification_adapter(api: VerificationAPI) -> SignatureVerificationAPIAdapter:
    return SignatureVerificationAPIAdapter(api, trust_anchor=ANCHOR)


def material(case: str = "valid") -> CertificateSigningMaterial:
    leaf = {"revoked_cert": "revoked", "expired_cert": "expired"}.get(case, "leaf")
    return CertificateSigningMaterial(
        private_key=PKI["public_test_private_keys"][leaf].encode(),
        certificate=base64.b64decode(PKI["certificates"][leaf]),
        intermediate=base64.b64decode(
            PKI["certificates"][
                "broken_intermediate" if case == "invalid_chain" else "intermediate"
            ]
        ),
        timestamp_key=PKI["public_test_private_keys"][
            "leaf" if case == "invalid_timestamp" else "timestamp"
        ].encode(),
        timestamp_certificate=base64.b64decode(PKI["certificates"]["timestamp"]),
    )


@pytest.mark.parametrize(
    ("case", "error"),
    [
        ("valid", None),
        ("invalid_chain", SignatureVerificationError),
        ("revoked_cert", SignatureVerificationError),
        ("expired_cert", SignatureVerificationError),
        ("invalid_timestamp", SignatureVerificationError),
        ("timeout", SignatureProviderTransientError),
    ],
)
def test_recorded_independent_verification(
    case: str,
    error: type[Exception] | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("apps.prescription.signature_verification.utc_now", lambda: NOW)
    request = replace(
        EXPECTATION,
        signed_bytes=base64.b64decode(
            PKI["artifacts"]["valid" if case == "timeout" else case]
        ),
    )
    api = recorded_api(case, request)
    verifier = verification_adapter(api)
    assert not connection.in_atomic_block
    if error is not None:
        with pytest.raises(error):
            verifier.verify(request)
    else:
        assert verifier.verify(request).signed_at == NOW


@dataclass
class RecordedSetup:
    base: SigningSetup
    provider: RecordedSignatureProvider

    def candidate(
        self, case: str
    ) -> tuple[SignatureOperation, dict[str, str], bytes, VerificationRequest]:
        self.provider.material = material(case)
        operation = self.base.request_signature()
        graph = self.base.graph
        with runtime_role(), tenant_context(graph.physician, graph.organization_a):
            request = signing._operation_request(operation)
        headers, body = self.provider.sign(request, operation.operation_id)
        facts = self.provider.authenticate_callback(headers=headers, body=body)
        assert request.category is not None
        expected = VerificationRequest(
            signed_bytes=facts.signed_bytes,
            content_digest=request.content_digest,
            signer_subject=request.signer_subject,
            operation_ref=operation.operation_id,
            category=request.category,
            approval_digest=request.approval_digest,
            not_before=operation.created_at,
        )
        self.provider.verifier = verification_adapter(recorded_api(case, expected))
        return operation, headers, body, expected

    def receive(self, headers: dict[str, str], body: bytes) -> str:
        return self.base.receive(headers, body, provider=RECORDED_PROVIDER)

    def reconcile(self, operation: SignatureOperation) -> str:
        with runtime_role():
            return signing.reconcile_signature(operation.pk)


@pytest.fixture
def recorded(
    signing_setup: SigningSetup, monkeypatch: pytest.MonkeyPatch
) -> RecordedSetup:
    adapter = RecordedSignatureProvider(
        verification_adapter(recorded_api("timeout", EXPECTATION)), material=material()
    )
    with owner_scope(signing_setup.graph.organization_a):
        signing_setup.profile.signing_subject = PKI["signer_subject"]
        signing_setup.profile.save(update_fields=("signing_subject",))
    monkeypatch.setattr(signing, "get_signature_provider", lambda: adapter)
    monkeypatch.setattr(signing, "signature_provider_for", lambda name: adapter)
    return RecordedSetup(signing_setup, adapter)


@pytest.mark.django_db(transaction=True)
def test_candidate_is_committed_before_independent_verification_and_never_issued(
    recorded: RecordedSetup, monkeypatch: pytest.MonkeyPatch
) -> None:
    operation, headers, body, expected = recorded.candidate("valid")
    seen: list[str] = []
    api = recorded_api("valid", expected)

    class ObservedAPI:
        def verify(self, signed_bytes: bytes) -> bytes:
            assert not connection.in_atomic_block
            with tenant_context(
                recorded.base.graph.physician, recorded.base.graph.organization_a
            ):
                candidate = SignatureOperation.objects.get(pk=operation.pk)
                seen.append(candidate.state)
                assert candidate.completed_at is None
                assert bytes(candidate.signed_bytes) == signed_bytes
            return api.verify(signed_bytes)

    def signer_verification_is_not_independent(
        self: SyntheticSignatureProvider, **kwargs: object
    ) -> None:
        pytest.fail("The signing provider must not verify its own completion")

    monkeypatch.setattr(
        SyntheticSignatureProvider,
        "verify_signature",
        signer_verification_is_not_independent,
    )
    recorded.provider.verifier = verification_adapter(ObservedAPI())
    assert recorded.receive(headers, body) == "applied"
    final = recorded.base.refresh(operation)
    assert seen == ["signed_unverified"]
    assert final.state == "rehearsal_complete"
    assert final.completed_at == NOW
    assert bytes(final.signed_bytes) == expected.signed_bytes
    assert final.content_digest == recorded.base.document.pdf_digest
    assert final.evidence_snapshot is not None
    assert final.evidence_snapshot["approval_digest"] == expected.approval_digest
    assert recorded.provider.status(operation.operation_id) is not None
    with owner_scope(recorded.base.graph.organization_a):
        assert not SignatureOperation.objects.filter(state="issued").exists()
        assert SignatureCallback.objects.filter(operation=operation).count() == 1
        with pytest.raises(DatabaseError), transaction.atomic():
            SignatureOperation.objects.filter(pk=operation.pk).update(state="issued")
    assert recorded.receive(headers, body) == "duplicate"
    assert recorded.reconcile(operation) == "skipped"


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "case", ["invalid_chain", "revoked_cert", "expired_cert", "invalid_timestamp"]
)
def test_negative_verification_quarantines_candidate_without_release(
    recorded: RecordedSetup, case: str
) -> None:
    operation, headers, body, expected = recorded.candidate(case)
    assert recorded.receive(headers, body) == "applied"
    final = recorded.base.refresh(operation)
    assert final.state == "failed"
    assert final.failure_reason == "signature_invalid"
    assert bytes(final.signed_bytes) == expected.signed_bytes
    graph = recorded.base.graph
    with runtime_role(), tenant_context(graph.physician, graph.organization_a):
        with pytest.raises(ClinicalAccessDeniedError):
            signing.download_signed_document(
                clinic_id=graph.clinic_a, operation_id=operation.pk
            )
        with pytest.raises(ClinicalConflictError, match="not_issued"):
            release_document(clinic_id=graph.clinic_a, document_id=final.document_id)


@pytest.mark.django_db(transaction=True)
def test_timeout_reconciles_the_same_bytes_after_worker_restart_without_resigning(
    recorded: RecordedSetup, monkeypatch: pytest.MonkeyPatch
) -> None:
    operation, headers, body, expected = recorded.candidate("timeout")
    assert recorded.receive(headers, body) == "reconcile"
    pending = recorded.base.refresh(operation)
    assert pending.state == "signed_unverified"
    assert pending.completed_at is None
    assert pending.failure_reason == ""
    assert bytes(pending.signed_bytes) == expected.signed_bytes
    assert recorded.receive(headers, body) == "duplicate"
    assert recorded.base.dispatch(operation.pk) == "reconcile"
    restarted = RecordedSignatureProvider(
        verification_adapter(recorded_api("valid", expected))
    )
    monkeypatch.setattr(signing, "signature_provider_for", lambda name: restarted)
    assert recorded.reconcile(operation) == "completed"
    final = recorded.base.refresh(operation)
    assert final.state == "rehearsal_complete"
    assert final.operation_id == expected.operation_ref
    assert bytes(final.signed_bytes) == expected.signed_bytes
    with owner_scope(recorded.base.graph.organization_a):
        assert SignatureOperation.objects.count() == 1
        assert SignatureCallback.objects.count() == 1


def authenticated_body(payload: dict[str, object]) -> tuple[dict[str, str], bytes]:
    body = json.dumps(payload).encode()
    return {
        SIGNATURE_HEADER: hmac.new(
            provider_module.SYNTHETIC_SECRET, body, hashlib.sha256
        ).hexdigest()
    }, body


def test_sign_request_cannot_replace_a_candidate_awaiting_verification(
    recorded: RecordedSetup,
) -> None:
    operation, headers, body, expected = recorded.candidate("timeout")
    assert recorded.receive(headers, body) == "reconcile"
    repeated = recorded.base.request_signature()
    assert repeated.pk == operation.pk
    assert repeated.state == "signed_unverified"
    assert bytes(repeated.signed_bytes) == expected.signed_bytes
    graph = recorded.base.graph
    with physician_client(graph) as client:
        review = reverse(
            "prescription:review", args=(graph.clinic_a, operation.document_id)
        )
        page = reverse("prescription:signing", args=(graph.clinic_a, operation.pk))
        resumed = client.post(
            review, {"action": "sign_document", "document_id": operation.document_id}
        )
        assert (resumed.status_code, resumed.headers["Location"]) == (302, page)
        shown = client.get(page)
        assert shown.status_code == 200
        assert b'value="abandon"' not in shown.content
        assert b'value="retry_dispatch"' in shown.content
    with runtime_role(), tenant_context(graph.physician, graph.organization_a):
        with pytest.raises(ClinicalConflictError):
            signing.abandon_signature(
                clinic_id=graph.clinic_a, operation_id=operation.pk
            )
        with pytest.raises(ClinicalAccessDeniedError):
            signing.download_signed_document(
                clinic_id=graph.clinic_a, operation_id=operation.pk
            )
        with pytest.raises(DatabaseError), transaction.atomic():
            SignatureOperation.objects.filter(pk=operation.pk).update(
                state="failed",
                failure_reason="superseded",
                completed_at=NOW,
            )
    recorded.provider.verifier = verification_adapter(recorded_api("valid", expected))
    assert recorded.reconcile(operation) == "completed"
    assert bytes(recorded.base.refresh(operation).signed_bytes) == expected.signed_bytes
    with owner_scope(graph.organization_a):
        assert SignatureOperation.objects.count() == 1


@pytest.mark.parametrize(
    ("verdict", "reason"),
    [("valid", "authorization_expired"), ("revoked_cert", "signature_invalid")],
)
def test_expired_approval_holds_the_signing_key_until_a_verdict_is_recorded(
    recorded: RecordedSetup, monkeypatch: pytest.MonkeyPatch, verdict: str, reason: str
) -> None:
    operation, headers, body, expected = recorded.candidate(verdict)
    recorded.provider.verifier = verification_adapter(recorded_api("timeout", expected))
    assert recorded.receive(headers, body) == "reconcile"
    pending = recorded.base.refresh(operation)
    assert pending.authorized_until is not None
    monkeypatch.setattr(signing, "utc_now", lambda: pending.authorized_until)
    assert recorded.reconcile(operation) == "reconcile"
    held = recorded.base.refresh(operation)
    assert (held.state, held.completed_at, held.failure_reason) == (
        "signed_unverified",
        None,
        "",
    )
    assert recorded.base.initiate().pk == operation.pk
    with owner_scope(recorded.base.graph.organization_a):
        assert SignatureOperation.objects.count() == 1
    recorded.provider.verifier = verification_adapter(recorded_api(verdict, expected))
    assert recorded.reconcile(operation) == "failed"
    resolved = recorded.base.refresh(operation)
    assert (resolved.state, resolved.failure_reason) == ("failed", reason)
    assert bytes(resolved.signed_bytes) == expected.signed_bytes
    assert recorded.base.initiate().pk != operation.pk


def _contend(work: Callable[[], str]) -> list[str]:
    """Release two callers together; each records an outcome or raises."""
    barrier = Barrier(2)
    outcomes: list[str] = []
    failures: list[BaseException] = []

    def run() -> None:
        try:
            barrier.wait(timeout=30)
            outcomes.append(work())
        except BaseException as error:  # noqa: BLE001 - surfaced by the assertion
            failures.append(error)
        finally:
            connection.close()

    threads = [Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not failures
    return sorted(outcomes)


def test_completed_document_refuses_signing_despite_a_later_stamped_failure(
    recorded: RecordedSetup, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph = recorded.base.graph
    earlier = recorded.base.initiate()
    with runtime_role(), tenant_context(graph.physician, graph.organization_a):
        signing.abandon_signature(clinic_id=graph.clinic_a, operation_id=earlier.pk)
    created_at = SignatureOperation._meta.get_field("created_at")
    behind = earlier.created_at - timedelta(seconds=10)
    original = created_at.pre_save

    def behind_clock(instance: SignatureOperation, add: bool) -> object:
        if not add:
            return original(instance, add)
        instance.created_at = behind
        return behind

    # The successor's web worker runs ten seconds behind the failed attempt's.
    with monkeypatch.context() as clock:
        clock.setattr(created_at, "pre_save", behind_clock)
        operation, headers, body, expected = recorded.candidate("valid")
    recorded.provider.verifier = verification_adapter(recorded_api("timeout", expected))
    assert recorded.receive(headers, body) == "reconcile"
    assert recorded.base.initiate().pk == operation.pk
    recorded.provider.verifier = verification_adapter(recorded_api("valid", expected))
    assert recorded.reconcile(operation) == "completed"

    def repeat() -> str:
        try:
            recorded.base.initiate()
        except ClinicalConflictError as refusal:
            return refusal.reason_code
        return "initiated"

    assert _contend(repeat) == ["already_completed", "already_completed"]
    with owner_scope(graph.organization_a):
        rows = list(
            SignatureOperation.objects.order_by("attempt_sequence").values_list(
                "pk", "state", "attempt_sequence", "created_at"
            )
        )
    assert [(pk, state, number) for pk, state, number, _ in rows] == [
        (earlier.pk, "failed", 1),
        (operation.pk, "rehearsal_complete", 2),
    ]
    assert rows[1][3] < rows[0][3]


def test_completed_document_refuses_concurrent_unlocked_signing_inserts(
    recorded: RecordedSetup,
) -> None:
    operation, headers, body, _ = recorded.candidate("valid")
    assert recorded.receive(headers, body) == "applied"
    done = recorded.base.refresh(operation)
    assert done.state == "rehearsal_complete"
    graph = recorded.base.graph

    # A direct insert, bypassing the service's document lock and its check.
    def insert() -> str:
        try:
            with runtime_role(), tenant_context(graph.physician, graph.organization_a):
                SignatureOperation.objects.create(
                    organization_id=done.organization_id,
                    document_id=done.document_id,
                    encounter_id=done.encounter_id,
                    clinic_id=done.clinic_id,
                    patient_id=done.patient_id,
                    issuer_id=done.issuer_id,
                    provider=done.provider,
                    category=done.category,
                    content_digest=done.content_digest,
                    signer_subject=done.signer_subject,
                )
        except IntegrityError as refused:
            diag = getattr(refused.__cause__, "diag", None)
            return str(getattr(diag, "constraint_name", None))
        return "inserted"

    assert _contend(insert) == [
        "prescription_signature_settled_unique",
        "prescription_signature_settled_unique",
    ]
    with owner_scope(graph.organization_a):
        assert SignatureOperation.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_independent_verifier_rejects_tampered_signed_bytes(
    recorded: RecordedSetup,
) -> None:
    operation, _, body, expected = recorded.candidate("valid")
    content, manifest = parse_envelope(expected.signed_bytes)
    tampered = (
        content
        + b"\n% Synthetic altered document bytes\n"
        + SYNTHETIC_MARKER
        + json.dumps(manifest).encode()
        + SYNTHETIC_END
    )
    payload = json.loads(body)
    payload["signed_bytes"] = base64.b64encode(tampered).decode("ascii")
    headers, altered = authenticated_body(payload)
    facts = recorded.provider.authenticate_callback(headers=headers, body=altered)
    assert facts.signed_bytes == tampered
    assert facts.operation_ref == expected.operation_ref
    request = replace(expected, signed_bytes=facts.signed_bytes)
    verifier = verification_adapter(recorded_api("valid", request))
    with pytest.raises(SignatureVerificationError):
        verifier.verify(request)
    recorded.provider.verifier = verifier
    assert recorded.receive(headers, altered) == "applied"
    final = recorded.base.refresh(operation)
    assert final.state == "failed"
    assert final.failure_reason == "signature_invalid"
    assert bytes(final.signed_bytes) == tampered
    with owner_scope(recorded.base.graph.organization_a):
        assert SignatureCallback.objects.filter(operation=operation).count() == 1


@pytest.mark.django_db(transaction=True)
def test_forged_envelope_is_rejected_before_scope_lookup(
    recorded: RecordedSetup, monkeypatch: pytest.MonkeyPatch
) -> None:
    operation, _, body, expected = recorded.candidate("valid")
    payload = json.loads(body)
    payload["signed_bytes"] = base64.b64encode(
        b"tampered-" + expected.signed_bytes
    ).decode("ascii")
    headers, altered = authenticated_body(payload)

    def scope_must_not_be_read(provider: str, operation_ref: str) -> None:
        pytest.fail("A forged signature envelope reached scope resolution")

    monkeypatch.setattr(signing, "_resolve_callback_scope", scope_must_not_be_read)
    with pytest.raises(SignatureCallbackError):
        recorded.receive(headers, altered)
    assert recorded.base.refresh(operation).state == "signing"
    with owner_scope(recorded.base.graph.organization_a):
        assert SignatureCallback.objects.count() == 0


@pytest.mark.django_db(transaction=True)
def test_callback_replayed_for_another_document_is_rejected_before_scope_lookup(
    recorded: RecordedSetup, monkeypatch: pytest.MonkeyPatch
) -> None:
    operation, _, body, _ = recorded.candidate("valid")
    payload = json.loads(body)
    payload["operation_id"] = "synthetic-another-document-operation"
    headers, altered = authenticated_body(payload)

    def scope_must_not_be_read(provider: str, operation_ref: str) -> None:
        pytest.fail("A cross-document replay reached scope resolution")

    monkeypatch.setattr(signing, "_resolve_callback_scope", scope_must_not_be_read)
    with pytest.raises(SignatureCallbackError):
        recorded.receive(headers, altered)
    assert recorded.base.refresh(operation).state == "signing"
    with owner_scope(recorded.base.graph.organization_a):
        assert SignatureCallback.objects.count() == 0


@pytest.mark.django_db(transaction=True)
def test_pending_candidate_is_immutable_and_cannot_be_released(
    recorded: RecordedSetup,
) -> None:
    operation, headers, body, _ = recorded.candidate("timeout")
    assert recorded.receive(headers, body) == "reconcile"
    graph = recorded.base.graph
    with runtime_role(), tenant_context(graph.physician, graph.organization_a):
        changes_list: list[dict[str, object]] = [
            {"signed_bytes": b"forged"},
            {"signed_digest": "b" * 64},
            {"evidence_snapshot": {}},
            {"state": "issued", "completed_at": NOW},
        ]
        for changes in changes_list:
            with pytest.raises(DatabaseError), transaction.atomic():
                SignatureOperation.objects.filter(pk=operation.pk).update(**changes)
        with pytest.raises(ClinicalAccessDeniedError):
            signing.download_signed_document(
                clinic_id=graph.clinic_a, operation_id=operation.pk
            )
        with pytest.raises(ClinicalConflictError, match="not_issued"):
            release_document(
                clinic_id=graph.clinic_a, document_id=recorded.base.document.pk
            )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", ["edit", "expiry"])
def test_approval_is_revalidated_after_verification_timeout(
    recorded: RecordedSetup, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    operation, headers, body, expected = recorded.candidate("timeout")
    assert recorded.receive(headers, body) == "reconcile"
    graph = recorded.base.graph
    if change == "edit":
        with runtime_role(), tenant_context(graph.physician, graph.organization_a):
            save_draft(
                **recorded.base.scope,
                draft_id=recorded.base.document.draft_id,
                category="synthetic_non_controlled",
                expected_version=recorded.base.document.document_version,
                items=[{**ITEM, "dose": "Synthetic amended dose"}],
            )
    else:
        pending = recorded.base.refresh(operation)
        assert pending.authorized_until is not None
        monkeypatch.setattr(signing, "utc_now", lambda: pending.authorized_until)
    recorded.provider.verifier = verification_adapter(recorded_api("valid", expected))
    assert recorded.reconcile(operation) == "failed"
    final = recorded.base.refresh(operation)
    assert final.state == "failed"
    assert final.failure_reason == (
        "stale_document_approval" if change == "edit" else "authorization_expired"
    )


def test_stale_initiation_does_not_supersede_a_pending_candidate(
    recorded: RecordedSetup,
) -> None:
    operation, headers, body, _ = recorded.candidate("timeout")
    assert recorded.receive(headers, body) == "reconcile"
    graph = recorded.base.graph
    with runtime_role(), tenant_context(graph.physician, graph.organization_a):
        save_draft(
            **recorded.base.scope,
            draft_id=recorded.base.document.draft_id,
            category="synthetic_non_controlled",
            expected_version=recorded.base.document.document_version,
            items=[{**ITEM, "dose": "Synthetic amended dose"}],
        )
    with owner_scope(graph.organization_a):
        events = AuditEvent.objects.count()
    with runtime_role(), tenant_context(graph.physician, graph.organization_a):
        before = SignatureOperation.objects.get(pk=operation.pk)
        callbacks = SignatureCallback.objects.count()
        with pytest.raises(ClinicalConflictError, match="stale_document_approval"):
            signing.initiate_signature(
                clinic_id=graph.clinic_a, document_id=recorded.base.document.pk
            )
        after = SignatureOperation.objects.get(pk=operation.pk)
        assert after.state == before.state == "signed_unverified"
        assert after.failure_reason == before.failure_reason == ""
        assert after.completed_at is before.completed_at is None
        assert SignatureOperation.objects.count() == 1
        assert SignatureCallback.objects.count() == callbacks
    with owner_scope(graph.organization_a):
        assert AuditEvent.objects.count() == events


@pytest.mark.django_db(transaction=True)
def test_unactivated_signing_and_verification_capabilities_refuse_without_side_effects(
    recorded: RecordedSetup,
) -> None:
    seed_capabilities()
    graph = recorded.base.graph
    with owner_scope(graph.organization_a), connection.cursor() as cursor:
        cursor.execute(
            "SELECT (SELECT count(*) FROM clinic_app.audit_event), "
            "(SELECT count(*) FROM clinic_app.comms_integrationoperation), "
            "(SELECT count(*) FROM clinic_app.prescription_signatureoperation)"
        )
        before = cursor.fetchone()
    with (
        runtime_role(),
        tenant_context(graph.physician, graph.organization_a),
        pytest.raises(SignatureProviderUnavailableError),
    ):
        require_live_signing_capabilities(clinic_id=graph.clinic_a)
    with owner_scope(graph.organization_a), connection.cursor() as cursor:
        cursor.execute(
            "SELECT (SELECT count(*) FROM clinic_app.audit_event), "
            "(SELECT count(*) FROM clinic_app.comms_integrationoperation), "
            "(SELECT count(*) FROM clinic_app.prescription_signatureoperation)"
        )
        assert cursor.fetchone() == before


@pytest.mark.parametrize(
    "field", ["content", "signer_subject", "category", "document_version"]
)
def test_preparation_refuses_changed_approval(field: str) -> None:
    request = SignatureRequest(
        operation_id=uuid4(),
        issuer_id=uuid4(),
        signer_subject="synthetic:recorded-signer",
        content_digest=sha256(b"Synthetic bytes").hexdigest(),
        content=b"Synthetic bytes",
        category="synthetic_non_controlled",
        document_version=1,
    )
    request = replace(request, approval_digest=signature_approval_digest(request))
    changed = {
        "content": replace(request, content=b"Changed bytes"),
        "signer_subject": replace(request, signer_subject="synthetic:other-signer"),
        "category": replace(request, category="simple"),
        "document_version": replace(request, document_version=2),
    }[field]
    adapter = RecordedSignatureProvider(
        verification_adapter(recorded_api("valid", EXPECTATION))
    )
    with pytest.raises(SignatureProviderRejectedError):
        adapter.prepare(changed)


@pytest.mark.parametrize(
    "field",
    [
        "content_digest",
        "signer_subject",
        "operation_ref",
        "category",
        "approval_digest",
    ],
)
def test_actual_signature_binds_every_approval_field(field: str) -> None:
    content, payload = parse_envelope(EXPECTATION.signed_bytes)
    assert isinstance(payload["binding"], dict)
    payload["binding"][field] = "synthetic-mismatched-value"
    altered = content + SYNTHETIC_MARKER + json.dumps(payload).encode() + SYNTHETIC_END
    # Change BOTH the claimed expectation and envelope. String equality is not
    # enough: the original cryptographic signature must still reject the change.
    changed = replace(EXPECTATION, signed_bytes=altered)
    value = "synthetic-mismatched-value"
    request = {
        "content_digest": replace(changed, content_digest=value),
        "signer_subject": replace(changed, signer_subject=value),
        "operation_ref": replace(changed, operation_ref=value),
        "category": replace(changed, category=value),
        "approval_digest": replace(changed, approval_digest=value),
    }[field]
    verifier = verification_adapter(recorded_api("valid", request))
    with pytest.raises(SignatureVerificationError):
        verifier.verify(request)


@pytest.mark.parametrize(
    "shape", ["missing", "unknown", "duplicate", "malformed", "large"]
)
def test_independent_response_is_closed_and_bounded(shape: str) -> None:
    api = recorded_api("valid", EXPECTATION)
    assert api.response is not None
    payload = json.loads(api.response)
    if shape == "missing":
        del payload["intermediate_crl"]
    if shape == "unknown":
        payload["unexpected"] = True
    response = json.dumps(payload).encode()
    if shape == "duplicate":
        response = response[:-1] + b',"root_crl":"duplicate"}'
    if shape == "malformed":
        response = b"not-json"
    if shape == "large":
        response = b"x" * (256 * 1024 + 1)
    verifier = verification_adapter(
        RecordedVerificationAPI(response=response, signed_digest=api.signed_digest)
    )
    with pytest.raises(SignatureVerificationError):
        verifier.verify(EXPECTATION)


@pytest.mark.django_db(transaction=True)
def test_only_one_worker_can_verify_a_pending_candidate(
    recorded: RecordedSetup,
) -> None:
    operation, headers, body, expected = recorded.candidate("timeout")
    assert recorded.receive(headers, body) == "reconcile"
    entered = Event()
    finish = Event()
    api = recorded_api("valid", expected)

    class PausedAPI:
        def verify(self, signed_bytes: bytes) -> bytes:
            entered.set()
            assert finish.wait(timeout=15)
            return api.verify(signed_bytes)

    def worker() -> str:
        try:
            return recorded.reconcile(operation)
        finally:
            connections.close_all()

    recorded.provider.verifier = verification_adapter(PausedAPI())
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(worker)
        try:
            assert entered.wait(timeout=15)
            assert recorded.reconcile(operation) == "reconcile"
        finally:
            finish.set()
        assert future.result(timeout=15) == "completed"
    assert recorded.base.refresh(operation).state == "rehearsal_complete"


@pytest.mark.django_db(transaction=True)
def test_expiry_during_independent_verification_is_rechecked_before_completion(
    recorded: RecordedSetup, monkeypatch: pytest.MonkeyPatch
) -> None:
    operation, headers, body, expected = recorded.candidate("valid")
    assert operation.authorized_until is not None
    deadline = operation.authorized_until
    api = recorded_api("valid", expected)

    class ExpiringAPI:
        def verify(self, signed_bytes: bytes) -> bytes:
            monkeypatch.setattr(signing, "utc_now", lambda: deadline)
            return api.verify(signed_bytes)

    recorded.provider.verifier = verification_adapter(ExpiringAPI())
    assert recorded.receive(headers, body) == "applied"
    final = recorded.base.refresh(operation)
    assert final.state == "failed"
    assert final.failure_reason == "authorization_expired"


@pytest.mark.django_db(transaction=True)
def test_clinical_sentinel_stays_out_of_audit_outbox_and_logs(
    recorded: RecordedSetup, caplog: pytest.LogCaptureFixture
) -> None:
    graph = recorded.base.graph
    sentinel = "SINTETICO-SENTINELA-35"
    with runtime_role(), tenant_context(graph.physician, graph.organization_a):
        draft = save_draft(
            **recorded.base.scope,
            draft_id=recorded.base.document.draft_id,
            category="synthetic_non_controlled",
            expected_version=recorded.base.document.document_version,
            items=[{**ITEM, "instructions": sentinel}],
        )
        recorded.base.document = render_document(
            **recorded.base.scope, draft_id=draft.pk, expected_version=draft.version
        )
    operation, headers, body, _ = recorded.candidate("valid")
    assert recorded.receive(headers, body) == "applied"
    assert recorded.base.refresh(operation).state == "rehearsal_complete"
    with owner_scope(graph.organization_a), connection.cursor() as cursor:
        payloads = list(AuditEvent.objects.values_list("payload", flat=True))
        assert sentinel not in json.dumps(payloads)
        assert all(
            set(payload)
            <= {
                "clinic_id",
                "http_method",
                "http_status",
                "object_verb",
                "reason_code",
                "request_id",
            }
            for payload in payloads
        )
        cursor.execute("SELECT count(*) FROM clinic_app.comms_integrationoperation")
        assert cursor.fetchone() == (0,)
        cursor.execute(
            "SELECT position(%s::bytea in signed_bytes) "
            "FROM clinic_app.prescription_signatureoperation WHERE id=%s",
            [sentinel.encode(), operation.pk],
        )
        assert cursor.fetchone() == (0,)
    assert sentinel not in caplog.text


def test_recorded_adapter_keeps_the_old_verification_contract_independent(
    recorded: RecordedSetup,
) -> None:
    operation, _, _, expected = recorded.candidate("valid")
    assert (
        recorded.provider.verify_signature(
            signed_bytes=expected.signed_bytes,
            content_digest=expected.content_digest,
            signer_subject=expected.signer_subject,
            operation_ref=expected.operation_ref,
            not_before=expected.not_before,
        ).signed_at
        == NOW
    )
    with pytest.raises(SignatureVerificationError):
        recorded.provider.verify_signature(
            signed_bytes=expected.signed_bytes,
            content_digest=expected.content_digest,
            signer_subject=expected.signer_subject,
            operation_ref="synthetic-unknown-operation",
            not_before=expected.not_before,
        )
    graph = recorded.base.graph
    with runtime_role(), tenant_context(graph.physician, graph.organization_a):
        request = signing._operation_request(operation)
    with pytest.raises(SignatureProviderRejectedError):
        recorded.provider.sign(
            replace(request, category="simple"), operation.operation_id
        )


@pytest.mark.parametrize(
    "signed_bytes",
    [
        b"Synthetic malformed envelope",
        b"Synthetic content" + SYNTHETIC_MARKER + b"{not-json" + SYNTHETIC_END,
    ],
)
def test_recorded_callback_refuses_malformed_envelopes_before_lookup(
    recorded: RecordedSetup, signed_bytes: bytes
) -> None:
    _, _, body, _ = recorded.candidate("valid")
    payload = json.loads(body)
    payload["signed_bytes"] = base64.b64encode(signed_bytes).decode("ascii")
    headers, body = authenticated_body(payload)
    with pytest.raises(SignatureCallbackError):
        recorded.provider.authenticate_callback(headers=headers, body=body)


def test_independent_api_is_never_called_inside_a_transaction() -> None:
    calls: list[bytes] = []

    class ObservedAPI:
        def verify(self, signed_bytes: bytes) -> bytes:
            calls.append(signed_bytes)
            return b"unreachable"

    with transaction.atomic(), pytest.raises(SignatureProviderUnavailableError):
        verification_adapter(ObservedAPI()).verify(EXPECTATION)
    assert calls == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("time", False),
        ("time", NOW.replace(tzinfo=None).isoformat()),
        ("time", "2000-01-01T00:00:00+00:00"),
    ],
)
def test_independent_timestamp_evidence_is_aware_typed_and_ordered(
    field: str, value: object
) -> None:
    content, report = parse_envelope(EXPECTATION.signed_bytes)
    assert isinstance(report["timestamp"], dict)
    report["timestamp"][field] = value
    request = replace(
        EXPECTATION,
        signed_bytes=(
            content + SYNTHETIC_MARKER + json.dumps(report).encode() + SYNTHETIC_END
        ),
    )
    adapter = verification_adapter(recorded_api("valid", request))
    with pytest.raises(SignatureVerificationError):
        adapter.verify(request)


@pytest.mark.parametrize("provider", ["legacy", "unavailable"])
def test_missing_independent_verifier_cannot_complete_a_candidate(
    recorded: RecordedSetup, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    operation, headers, body, _ = recorded.candidate("timeout")
    assert recorded.receive(headers, body) == "reconcile"

    def unavailable(name: str) -> SyntheticSignatureProvider:
        if provider == "unavailable":
            raise SignatureProviderUnavailableError
        return SyntheticSignatureProvider()

    monkeypatch.setattr(signing, "signature_provider_for", unavailable)
    assert recorded.reconcile(operation) == "reconcile"
    held = recorded.base.refresh(operation)
    assert (held.state, held.completed_at, held.failure_reason) == (
        "signed_unverified",
        None,
        "",
    )
    assert recorded.base.enqueue_signature().pk == operation.pk


def test_abandon_cannot_interrupt_verification_of_the_bound_candidate(
    recorded: RecordedSetup,
) -> None:
    operation, headers, body, expected = recorded.candidate("valid")
    api = recorded_api("valid", expected)
    graph = recorded.base.graph

    class AbandoningAPI:
        def verify(self, signed_bytes: bytes) -> bytes:
            with (
                tenant_context(graph.physician, graph.organization_a),
                pytest.raises(ClinicalConflictError),
            ):
                signing.abandon_signature(
                    clinic_id=graph.clinic_a, operation_id=operation.pk
                )
            return api.verify(signed_bytes)

    recorded.provider.verifier = verification_adapter(AbandoningAPI())
    assert recorded.receive(headers, body) == "applied"
    final = recorded.base.refresh(operation)
    assert final.state == "rehearsal_complete"
    assert final.failure_reason == ""
    assert bytes(final.signed_bytes) == expected.signed_bytes
    assert final.operation_id == expected.operation_ref
    with runtime_role():
        assert signing.reconcile_signature(uuid4()) == "skipped"


@pytest.mark.parametrize(
    "body",
    [
        b"not-json",
        b"[]",
        (
            b'{"event_id":"event","operation_id":"operation","status":"signed",'
            b'"signed_bytes":"not-base64!"}'
        ),
        (
            b'{"event_id":"event","operation_id":"operation","status":"signed",'
            b'"signed_bytes":false}'
        ),
    ],
)
def test_raw_authenticated_callback_still_rejects_malformed_data(body: bytes) -> None:
    headers = {
        SIGNATURE_HEADER: hmac.new(
            provider_module.SYNTHETIC_SECRET, body, hashlib.sha256
        ).hexdigest()
    }
    with pytest.raises(SignatureCallbackError):
        SyntheticSignatureProvider().authenticate_callback(headers=headers, body=body)
