"""Payment screens over real HTTP, real RLS and the real patient session.

Every assertion here runs against PostgreSQL with the runtime role: staff
authority, patient-session scope and the database's own charge history decide
what each screen may render. The screens are exercised through their real
routes, so an idempotent retry, an expired code, an unverified payment event
and another patient's link are proven, not described.
"""

from __future__ import annotations

import base64
import re
from contextlib import contextmanager
from datetime import date, timedelta
from typing import TYPE_CHECKING, Final
from uuid import UUID, uuid4

import pytest
from apps.billing.forms import ChargeForm, SettlementForm
from apps.billing.models import (
    Invoice,
    PaymentEvent,
    PixCharge,
    PixOperation,
    Receipt,
    Settlement,
)
from apps.billing.services import (
    create_invoice,
    issue_invoice,
    release_invoice,
)
from apps.identity.models import User, UserClinicRole
from apps.intake.patient_access import (
    PATIENT_SESSION_KEY,
    issue_invitation,
    redeem_invitation,
)
from apps.intake.services import create_patient
from apps.tenancy.db import tenant_context
from django.test import Client
from django.utils import timezone

from auth.stepup_test_support import create_role_actor
from otp_test_support import create_totp_device, fixed_otp_time, token_for
from otp_test_support import runtime_role as http_runtime_role
from rbac_fixtures import RBAC_RAW_CREDENTIAL
from renewal.test_clinic_settings import configuration

if TYPE_CHECKING:
    from collections.abc import Iterator

    from pytest_django import DjangoAssertNumQueries

    from conftest import RbacGraph

pytestmark = pytest.mark.django_db(transaction=True)

OK: Final = 200
FOUND: Final = 302
FORBIDDEN: Final = 403
CONFLICT: Final = 409
INVALID: Final = 400
AMOUNT_MINOR: Final = 18000
AMOUNT_TEXT: Final = "180,00"
POLL_LIMIT: Final = 15
# What each page cost before it was rearranged; it asks nothing more.
LEDGER_QUERIES: Final = 46
CHARGE_QUERIES: Final = 42
STATUS_QUERIES: Final = 33
# What stands around the payment state and is old once the charge has ended.
OLD_PARTS: Final = ('id="charge-refusal"', 'id="settlement"', 'id="charge-cancel"')
QR_PATTERN: Final = re.compile(r'src="data:image/png;base64,([^"]+)"')
REPEAT_PATTERN: Final = re.compile(r'name="repeat_of"[^>]*value="([^"]+)"')
AMOUNT_PATTERN: Final = re.compile(r'name="amount"[^>]*value="([^"]+)"')
PNG_SIGNATURE: Final = b"\x89PNG\r\n\x1a\n"


@pytest.fixture(autouse=True)
def _synthetic_pix(settings: pytest.FixtureRequest) -> None:
    """Open only the explicitly synthetic, non-payable rehearsal gate."""
    settings.BILLING_SYNTHETIC_PIX = True  # type: ignore[attr-defined]


@contextmanager
def staff_client(user_id: UUID) -> Iterator[Client]:
    """Sign in one staff user through the real login and TOTP verify flow."""
    user = User.objects.get(pk=user_id)
    device = create_totp_device(user_id, confirmed=True)
    client = Client()
    with http_runtime_role(), fixed_otp_time():
        assert (
            client.post(
                "/auth/login/",
                {"username": user.username, "password": RBAC_RAW_CREDENTIAL},
            ).status_code
            == FOUND
        )
        assert (
            client.post(
                "/auth/verify/",
                {"otp_device": device.persistent_id, "otp_token": token_for(device)},
            ).status_code
            == FOUND
        )
        yield client


def patient_client(session_id: UUID) -> Client:
    """Bind one signed cookie to a real patient session, as the portal does."""
    client = Client()
    session = client.session
    session[PATIENT_SESSION_KEY] = str(session_id)
    session.save()
    return client


class Scenario:
    """One clinic admin, one enrolled patient and their charge routes."""

    def __init__(self, graph: RbacGraph) -> None:
        """Seed the manager and the enrolled synthetic patient."""
        self.graph = graph
        self.manager = create_role_actor(graph, UserClinicRole.Role.CLINIC_ADMIN)
        with self.scope():
            registration = create_patient(
                clinic_id=graph.clinic_a,
                full_name="Paciente Sintetico Cobranca",
                birth_date=date(1990, 5, 17),
                idempotency_key=uuid4(),
            )
        self.patient_id = registration.patient.pk
        self.enrollment_id = registration.enrollment.pk

    @contextmanager
    def scope(self) -> Iterator[None]:
        """Read stored rows exactly as the runtime role and tenant see them."""
        with (
            http_runtime_role(),
            tenant_context(self.manager.pk, self.graph.organization_a),
        ):
            yield

    @property
    def charges_url(self) -> str:
        """Return the staff charge ledger of this clinic."""
        return f"/billing/clinics/{self.graph.clinic_a}/charges/"

    def invoice_url(self, invoice_id: UUID) -> str:
        """Return the staff screen of one charge."""
        return f"{self.charges_url}{invoice_id}/"

    def status_url(self, invoice_id: UUID) -> str:
        """Return the bounded staff refresh endpoint of one charge."""
        return f"{self.charges_url}{invoice_id}/status/"

    def issued_charge(
        self, *, released: bool = False, amount_minor: int = AMOUNT_MINOR
    ) -> Invoice:
        """Create one issued charge through the real services."""
        with self.scope():
            invoice = create_invoice(
                clinic_id=self.graph.clinic_a,
                patient_id=self.patient_id,
                amount_minor=amount_minor,
                idempotency_key=uuid4(),
            )
            issued = issue_invoice(
                clinic_id=self.graph.clinic_a,
                invoice_id=invoice.pk,
                expected_revision=1,
            )
            if released:
                release_invoice(clinic_id=self.graph.clinic_a, invoice_id=invoice.pk)
            return issued

    def session_for(self, enrollment_id: UUID | None = None) -> UUID:
        """Redeem one real invitation and return its live session id."""
        with self.scope():
            invitation = issue_invitation(
                clinic_id=self.graph.clinic_a,
                enrollment_id=enrollment_id or self.enrollment_id,
            )
        with http_runtime_role():
            session = redeem_invitation(self.graph.clinic_a, invitation.secret)
        assert session is not None
        return session


def _post(client: Client, url: str, fields: dict[str, str]) -> int:
    with http_runtime_role():
        return int(client.post(url, fields).status_code)


def _get(client: Client, url: str) -> tuple[int, str]:
    with http_runtime_role():
        response = client.get(url)
    return int(response.status_code), response.content.decode()


def _create_fields(
    client: Client, scenario: Scenario, amount: str = AMOUNT_TEXT
) -> dict[str, str]:
    """Return exactly what one freshly rendered create form submits."""
    status, page = _get(client, scenario.charges_url)
    assert status == OK
    # A fresh form repeats nothing and mints no per-page operation name.
    assert REPEAT_PATTERN.search(page) is None
    return {
        "action": "create",
        "patient_id": str(scenario.patient_id),
        "amount": amount,
    }


def _repeat_fields(
    client: Client, scenario: Scenario, invoice_id: UUID
) -> dict[str, str]:
    """Return what the deliberate repeat form submits, as the server filled it."""
    status, page = _get(client, f"{scenario.charges_url}?repeat_of={invoice_id}")
    assert status == OK
    repeated = REPEAT_PATTERN.search(page)
    prefilled = AMOUNT_PATTERN.search(page)
    assert repeated is not None
    assert prefilled is not None
    assert repeated.group(1) == str(invoice_id)
    assert prefilled.group(1) == AMOUNT_TEXT
    return {
        "action": "create",
        "patient_id": str(scenario.patient_id),
        "amount": prefilled.group(1),
        "repeat_of": repeated.group(1),
    }


def _expired_code(scenario: Scenario, invoice: Invoice) -> PixOperation:
    """Store one already expired request with its exact synthetic result."""
    now = timezone.now()
    with scenario.scope():
        operation = PixOperation.objects.create(
            organization_id=invoice.organization_id,
            invoice=invoice,
            invoice_reference=invoice.reference,
            amount_minor=invoice.amount_minor,
            currency=invoice.currency,
            actor_id=scenario.manager.pk,
            created_at=now - timedelta(hours=2),
            expires_at=now - timedelta(hours=1),
        )
        PixCharge.objects.create(
            organization_id=invoice.organization_id,
            operation=operation,
            invoice=invoice,
            provider_reference=f"synthetic-pix-{operation.pk}",
            copy_code=f"SYNTHETIC-NOT-PAYABLE|synthetic-pix-{operation.pk}|expirado",
            qr_base64=base64.b64encode(PNG_SIGNATURE).decode("ascii"),
        )
        return operation


def test_staff_journey_creates_one_charge_and_one_receipt(
    rbac_graph: RbacGraph,
) -> None:
    scenario = Scenario(rbac_graph)
    confirmation = uuid4()
    with staff_client(scenario.manager.pk) as client:
        assert (
            _post(client, scenario.charges_url, _create_fields(client, scenario))
            == FOUND
        )
        with scenario.scope():
            invoice = Invoice.objects.get()
        assert invoice.amount_minor == AMOUNT_MINOR
        status, page = _get(client, scenario.invoice_url(invoice.pk))
        assert status == OK
        assert 'data-payment-state="draft"' in page
        assert "R$ 180,00" in page

        assert (
            _post(
                client,
                scenario.invoice_url(invoice.pk),
                {"action": "issue", "expected_revision": "1"},
            )
            == FOUND
        )
        status, page = _get(client, scenario.invoice_url(invoice.pk))
        assert 'data-payment-state="issued"' in page

        assert (
            _post(client, scenario.invoice_url(invoice.pk), {"action": "code"}) == FOUND
        )
        status, page = _get(client, scenario.invoice_url(invoice.pk))
        assert 'data-payment-state="pending"' in page
        assert "SYNTHETIC-NOT-PAYABLE" in page
        image = QR_PATTERN.search(page)
        assert image is not None
        assert base64.b64decode(image.group(1)).startswith(PNG_SIGNATURE)
        # Creating a charge never claims payment.
        with scenario.scope():
            assert not Receipt.objects.exists()

        # A retried submit converges on the one stored request.
        assert (
            _post(client, scenario.invoice_url(invoice.pk), {"action": "code"}) == FOUND
        )
        with scenario.scope():
            assert PixOperation.objects.count() == 1
            assert PixCharge.objects.count() == 1

        assert (
            _post(
                client,
                scenario.invoice_url(invoice.pk),
                {
                    "action": "confirm",
                    "confirmation_reference": str(confirmation),
                    "amount": AMOUNT_TEXT,
                    "attested": "on",
                },
            )
            == FOUND
        )
        status, page = _get(client, scenario.invoice_url(invoice.pk))
        with scenario.scope():
            receipt = Receipt.objects.get()
        assert 'data-payment-state="paid"' in page
        assert str(receipt.reference) in page
        assert "SYNTHETIC-NOT-PAYABLE" not in page

        # The same attested confirmation returns the same receipt.
        assert (
            _post(
                client,
                scenario.invoice_url(invoice.pk),
                {
                    "action": "confirm",
                    "confirmation_reference": str(confirmation),
                    "amount": AMOUNT_TEXT,
                    "attested": "on",
                },
            )
            == FOUND
        )
        with scenario.scope():
            assert Settlement.objects.count() == 1
            assert Receipt.objects.get().pk == receipt.pk


def test_replayed_create_form_never_opens_a_second_charge(
    rbac_graph: RbacGraph,
) -> None:
    scenario = Scenario(rbac_graph)
    with staff_client(scenario.manager.pk) as client:
        submitted = _create_fields(client, scenario)
        with http_runtime_role():
            created = client.post(scenario.charges_url, submitted)
            replayed = client.post(scenario.charges_url, submitted)
        assert (created.status_code, replayed.status_code) == (FOUND, FOUND)
        with scenario.scope():
            invoice = Invoice.objects.get()
        # Both submissions resolve to the one charge the first one opened.
        assert created.headers["Location"] == scenario.invoice_url(invoice.pk)
        assert replayed.headers["Location"] == created.headers["Location"]

        # What a browser restores on Back: the same values on a page the
        # server rendered again. It resolves to the charge already opened.
        with http_runtime_role():
            restored = client.post(
                scenario.charges_url, _create_fields(client, scenario)
            )
        assert restored.status_code == FOUND
        assert restored.headers["Location"] == created.headers["Location"]
        with scenario.scope():
            assert Invoice.objects.count() == 1
            assert Invoice.objects.get().amount_minor == AMOUNT_MINOR

        # Editing the money names a different charge, opened exactly once.
        edited = {**submitted, "amount": "90,00"}
        with http_runtime_role():
            changed = client.post(scenario.charges_url, edited)
            changed_again = client.post(scenario.charges_url, edited)
        assert changed.headers["Location"] == changed_again.headers["Location"]
        assert changed.headers["Location"] != created.headers["Location"]

        # A second identical charge is deliberate, and that repeat replays too.
        repeat = _repeat_fields(client, scenario, invoice.pk)
        with http_runtime_role():
            repeated = client.post(scenario.charges_url, repeat)
            repeated_again = client.post(scenario.charges_url, repeat)
        assert repeated.headers["Location"] not in (
            created.headers["Location"],
            changed.headers["Location"],
        )
        assert repeated_again.headers["Location"] == repeated.headers["Location"]
        with scenario.scope():
            amounts = sorted(Invoice.objects.values_list("amount_minor", flat=True))
            assert amounts == [9000, AMOUNT_MINOR, AMOUNT_MINOR]

    # Another signed-in session names its own operation, never a replay.
    with staff_client(scenario.manager.pk) as other:
        assert (
            _post(other, scenario.charges_url, _create_fields(other, scenario)) == FOUND
        )
    with scenario.scope():
        assert Invoice.objects.count() == 4
        assert len(set(Invoice.objects.values_list("idempotency_key", flat=True))) == 4


def test_cancelled_charge_stops_offering_payment_instructions(
    rbac_graph: RbacGraph,
) -> None:
    scenario = Scenario(rbac_graph)
    invoice = scenario.issued_charge(released=True)
    patient = patient_client(scenario.session_for())
    with staff_client(scenario.manager.pk) as client:
        assert (
            _post(client, scenario.invoice_url(invoice.pk), {"action": "code"}) == FOUND
        )
        _status, payable = _get(patient, f"/patient/charges/{invoice.pk}/")
        assert "SYNTHETIC-NOT-PAYABLE" in payable

        assert (
            _post(client, scenario.invoice_url(invoice.pk), {"action": "cancel"})
            == FOUND
        )
        status, staff_page = _get(client, scenario.invoice_url(invoice.pk))
    assert status == OK
    assert 'data-payment-state="cancelled"' in staff_page
    assert "data-code" not in staff_page
    assert "data-qr" not in staff_page

    status, patient_page = _get(patient, f"/patient/charges/{invoice.pk}/")
    assert status == OK
    assert 'data-payment-state="cancelled"' in patient_page
    assert "data-code" not in patient_page
    assert "data-qr" not in patient_page
    assert "SYNTHETIC-NOT-PAYABLE" not in patient_page

    status, ledger = _get(patient, "/patient/charges/")
    assert status == OK
    assert 'data-state="cancelled"' in ledger
    with scenario.scope():
        # The issued code stays in history; only the screens stop offering it.
        assert PixCharge.objects.count() == 1


def test_refused_actions_keep_the_charge_and_never_claim_payment(
    rbac_graph: RbacGraph,
) -> None:
    scenario = Scenario(rbac_graph)
    invoice = scenario.issued_charge()
    with staff_client(scenario.manager.pk) as client:
        # A different amount cannot settle the frozen terms.
        assert (
            _post(
                client,
                scenario.invoice_url(invoice.pk),
                {
                    "action": "confirm",
                    "confirmation_reference": str(uuid4()),
                    "amount": "10,00",
                    "attested": "on",
                },
            )
            == CONFLICT
        )
        # An unattested confirmation is refused before any service call.
        response_status = _post(
            client,
            scenario.invoice_url(invoice.pk),
            {
                "action": "confirm",
                "confirmation_reference": str(uuid4()),
                "amount": AMOUNT_TEXT,
            },
        )
        assert response_status == INVALID
        # An unknown action is refused outright.
        assert (
            _post(client, scenario.invoice_url(invoice.pk), {"action": "settle"})
            == FORBIDDEN
        )
    with scenario.scope():
        assert not Settlement.objects.exists()
        assert not Receipt.objects.exists()
        assert Invoice.objects.get(pk=invoice.pk).state == Invoice.State.OPEN


def test_expired_code_is_refused_and_regenerates_one_successor(
    rbac_graph: RbacGraph,
) -> None:
    scenario = Scenario(rbac_graph)
    invoice = scenario.issued_charge()
    expired = _expired_code(scenario, invoice)
    with staff_client(scenario.manager.pk) as client:
        status, page = _get(client, scenario.invoice_url(invoice.pk))
        assert status == OK
        assert 'data-payment-state="expired"' in page
        assert "SYNTHETIC-NOT-PAYABLE" not in page
        assert "expirou" in page

        assert (
            _post(client, scenario.invoice_url(invoice.pk), {"action": "regenerate"})
            == FOUND
        )
        status, page = _get(client, scenario.invoice_url(invoice.pk))
        assert 'data-payment-state="pending"' in page
    with scenario.scope():
        successors = PixOperation.objects.exclude(pk=expired.pk)
        assert successors.count() == 1
        assert successors.get().previous_id == expired.pk


def test_unverified_payment_event_shows_verification_never_paid(
    rbac_graph: RbacGraph,
) -> None:
    scenario = Scenario(rbac_graph)
    invoice = scenario.issued_charge(released=True)
    operation = _expired_code(scenario, invoice)
    with scenario.scope():
        PaymentEvent.objects.create(
            organization_id=invoice.organization_id,
            operation=operation,
            invoice=invoice,
            provider="synthetic-pix-v1",
            event_id=f"synthetic-{uuid4().hex}",
            provider_reference=f"synthetic-pix-{operation.pk}",
            actor_id=scenario.manager.pk,
            reported_status=PaymentEvent.ReportedStatus.SETTLED,
            reported_amount_minor=invoice.amount_minor,
            reported_currency=invoice.currency,
            authoritative_status=PaymentEvent.ReportedStatus.PENDING,
            authoritative_amount_minor=invoice.amount_minor,
            authoritative_currency=invoice.currency,
            resolution=PaymentEvent.Resolution.OPERATOR_REQUIRED,
            reason_code="unverified_settlement",
        )
    with staff_client(scenario.manager.pk) as client:
        _status, page = _get(client, scenario.invoice_url(invoice.pk))
    assert 'data-payment-state="flagged"' in page
    assert "confer" in page
    patient = patient_client(scenario.session_for())
    _status, patient_page = _get(patient, f"/patient/charges/{invoice.pk}/")
    assert 'data-payment-state="flagged"' in patient_page
    assert "Pago" not in patient_page
    with scenario.scope():
        assert not Receipt.objects.exists()


def test_an_expired_code_tells_the_patient_whom_to_call(
    rbac_graph: RbacGraph,
) -> None:
    scenario = Scenario(rbac_graph)
    invoice = scenario.issued_charge(released=True)
    _expired_code(scenario, invoice)
    patient = patient_client(scenario.session_for())
    address = f"/patient/charges/{invoice.pk}/status/?attempt=0"
    status, page = _get(patient, address)
    assert status == OK
    assert "Peça um novo código à clínica" in page
    assert "pix-contact" not in page

    actor = create_role_actor(rbac_graph, UserClinicRole.Role.CLINIC_ADMIN)
    with http_runtime_role(), tenant_context(actor.pk, rbac_graph.organization_a):
        configuration(rbac_graph.clinic_a)
    status, page = _get(patient, address)
    assert status == OK
    assert 'href="tel:+5511999990000" id="pix-contact-phone"' in page
    assert 'href="mailto:contato@example.invalid" id="pix-contact-email"' in page
    with staff_client(scenario.manager.pk) as client:
        _status, staff_page = _get(client, scenario.status_url(invoice.pk))
    assert "pix-contact" not in staff_page


def test_patient_sees_own_instructions_and_receipt_only(
    rbac_graph: RbacGraph,
) -> None:
    scenario = Scenario(rbac_graph)
    invoice = scenario.issued_charge(released=True)
    patient = patient_client(scenario.session_for())
    status, page = _get(patient, f"/patient/charges/{invoice.pk}/")
    assert status == OK
    assert "Peça o código à clínica." in page
    assert "Pix Copia e Cola" not in page
    with staff_client(scenario.manager.pk) as client:
        assert (
            _post(client, scenario.invoice_url(invoice.pk), {"action": "code"}) == FOUND
        )
    status, ledger = _get(patient, "/patient/charges/")
    assert status == OK
    assert str(invoice.pk) in ledger
    assert "R$ 180,00" in ledger

    status, page = _get(patient, f"/patient/charges/{invoice.pk}/")
    assert status == OK
    assert 'data-payment-state="pending"' in page
    assert "Pix Copia e Cola" in page
    assert "SYNTHETIC-NOT-PAYABLE" in page
    # Re-reading the payment instructions never creates a second request.
    with scenario.scope():
        assert PixOperation.objects.count() == 1

    with staff_client(scenario.manager.pk) as client:
        assert (
            _post(
                client,
                scenario.invoice_url(invoice.pk),
                {
                    "action": "confirm",
                    "confirmation_reference": str(uuid4()),
                    "amount": AMOUNT_TEXT,
                    "attested": "on",
                },
            )
            == FOUND
        )
    status, page = _get(patient, f"/patient/charges/{invoice.pk}/")
    assert status == OK
    assert 'data-payment-state="paid"' in page
    with scenario.scope():
        receipt_reference = Receipt.objects.get().reference
    assert str(receipt_reference) in page
    assert "SYNTHETIC-NOT-PAYABLE" not in page


def test_another_patients_charge_and_unreleased_charge_stay_hidden(
    rbac_graph: RbacGraph,
) -> None:
    scenario = Scenario(rbac_graph)
    released = scenario.issued_charge(released=True)
    unreleased = scenario.issued_charge()
    with scenario.scope():
        other = create_patient(
            clinic_id=rbac_graph.clinic_a,
            full_name="Outra Paciente Sintetica",
            birth_date=date(1988, 2, 2),
            idempotency_key=uuid4(),
        )
    other_session = scenario.session_for(other.enrollment.pk)
    stranger = patient_client(other_session)

    status, ledger = _get(stranger, "/patient/charges/")
    assert status == OK
    assert str(released.pk) not in ledger

    for invoice_id in (released.pk, unreleased.pk):
        status, page = _get(stranger, f"/patient/charges/{invoice_id}/")
        assert status == FORBIDDEN
        assert "R$" not in page
        assert str(invoice_id) not in page

    owner = patient_client(scenario.session_for())
    status, _page = _get(owner, f"/patient/charges/{unreleased.pk}/")
    assert status == FORBIDDEN


def test_status_refresh_is_bounded_and_reads_stored_state(
    rbac_graph: RbacGraph,
) -> None:
    scenario = Scenario(rbac_graph)
    invoice = scenario.issued_charge(released=True)
    with staff_client(scenario.manager.pk) as client:
        assert (
            _post(client, scenario.invoice_url(invoice.pk), {"action": "code"}) == FOUND
        )
        status, first = _get(client, f"{scenario.status_url(invoice.pk)}?attempt=0")
        assert status == OK
        assert 'hx-get="' in first
        assert "attempt=1" in first

        status, last = _get(
            client, f"{scenario.status_url(invoice.pk)}?attempt={POLL_LIMIT}"
        )
        assert status == OK
        assert "hx-get" not in last
        assert "interrompida" in last
        # The manual refresh survives the bound and never posts.
        assert scenario.invoice_url(invoice.pk) in last

    patient = patient_client(scenario.session_for())
    status, patient_status = _get(
        patient, f"/patient/charges/{invoice.pk}/status/?attempt=0"
    )
    assert status == OK
    assert "attempt=1" in patient_status
    assert 'data-payment-state="pending"' in patient_status
    with scenario.scope():
        assert PixOperation.objects.count() == 1


def _region(page: str, start: str, end: str) -> str:
    """Return the page from one marker up to the next, both required."""
    assert start in page
    assert end in page.split(start, 1)[1]
    return page.split(start, 1)[1].split(end, 1)[0]


def _paid_charge(scenario: Scenario, client: Client) -> Invoice:
    """Issue one charge and attest its settlement through the real screen."""
    invoice = scenario.issued_charge()
    assert (
        _post(
            client,
            scenario.invoice_url(invoice.pk),
            {
                "action": "confirm",
                "confirmation_reference": str(uuid4()),
                "amount": AMOUNT_TEXT,
                "attested": "on",
            },
        )
        == FOUND
    )
    return invoice


def test_the_ledger_names_the_patient_and_puts_the_state_beside_the_amount(
    rbac_graph: RbacGraph,
) -> None:
    scenario = Scenario(rbac_graph)
    with staff_client(scenario.manager.pk) as client:
        _status, empty = _get(client, scenario.charges_url)
        assert empty.count("data-work-start") == 1
        assert 'id="charges-empty" data-work-start' in empty

        amounts = {
            scenario.issued_charge(): "R$ 180,00",
            scenario.issued_charge(amount_minor=123405): "R$ 1.234,05",
        }
        status, page = _get(client, scenario.charges_url)
    assert status == OK
    # One marker, on the first charge; the page says once that nothing is real.
    assert page.count("data-work-start") == 1
    assert page.count('class="chip-disclosure"') == 1
    assert 'href="#new-charge"' in page
    for invoice, amount in amounts.items():
        row = _region(page, f'data-charge="{invoice.pk}"', "</tr>")
        name = f'<a href="{scenario.invoice_url(invoice.pk)}">'
        assert f"{name}Paciente Sintetico Cobranca</a>" in row
        assert row.count("<a ") == 1
        assert re.findall(r"R\$ [\d.,]+", row) == [amount]
        assert row.index("Aguardando código") < row.index(amount)


def test_the_ledger_and_the_charge_keep_their_query_counts(
    rbac_graph: RbacGraph, django_assert_num_queries: DjangoAssertNumQueries
) -> None:
    scenario = Scenario(rbac_graph)
    invoice = scenario.issued_charge()
    urls = {
        scenario.charges_url: LEDGER_QUERIES,
        scenario.invoice_url(invoice.pk): CHARGE_QUERIES,
        f"{scenario.status_url(invoice.pk)}?attempt=1": STATUS_QUERIES,
    }
    with staff_client(scenario.manager.pk) as client, http_runtime_role():
        for url, count in urls.items():
            with django_assert_num_queries(count):
                assert client.get(url).status_code == OK
        # A second charge costs the ledger nothing more.
    scenario.issued_charge()
    with (
        staff_client(scenario.manager.pk) as client,
        http_runtime_role(),
        django_assert_num_queries(LEDGER_QUERIES),
    ):
        assert client.get(scenario.charges_url).status_code == OK


def test_new_charge_requires_an_explicit_dated_patient(rbac_graph: RbacGraph) -> None:
    scenario = Scenario(rbac_graph)
    with staff_client(scenario.manager.pk) as client, http_runtime_role():
        shown = client.get(scenario.charges_url).content.decode()
        response = client.post(
            scenario.charges_url,
            {"action": "create", "patient_id": "", "amount": "350"},
        )
    assert '<option value="" selected>Escolha um paciente</option>' in shown
    assert "Paciente Sintetico Cobranca · 17/05/1990" in shown
    assert response.status_code == INVALID
    with scenario.scope():
        assert not Invoice.objects.exists()


def test_only_well_grouped_reais_are_accepted_in_both_amount_fields() -> None:
    for form in (ChargeForm, SettlementForm):
        for raw in ("1.234,56", "1234,56"):
            bound = form(data={"amount": raw})
            bound.full_clean()
            assert bound.cleaned_data["amount"] == 123456
        for invalid in ("1.23,45", "1.234,567", "1,234.56", "0"):
            assert "amount" in form(data={"amount": invalid}).errors


def test_a_refused_create_form_leads_back_to_its_fields(
    rbac_graph: RbacGraph,
) -> None:
    scenario = Scenario(rbac_graph)
    repeated = scenario.issued_charge()
    url = f"{scenario.charges_url}?repeat_of={repeated.pk}"
    with staff_client(scenario.manager.pk) as client, http_runtime_role():
        shown = client.get(url).content.decode()
        response = client.post(url, {"action": "create", "amount": "0,00"})
    page = response.content.decode()
    assert response.status_code == INVALID
    summary = _region(page, "data-focus-error autofocus>", "</div>")
    assert 'href="#id_patient_id"' in summary
    assert 'href="#id_amount"' in summary
    assert "R$ 0,01" in summary
    # The address is the one the form had, spelled out and without a fragment.
    for body in (shown, page):
        assert f'id="charge-form" action="{url}"' in body
    with scenario.scope():
        assert Invoice.objects.count() == 1


def test_a_refused_confirmation_leads_back_to_its_fields(
    rbac_graph: RbacGraph,
) -> None:
    scenario = Scenario(rbac_graph)
    invoice = scenario.issued_charge()
    url = scenario.invoice_url(invoice.pk)
    with staff_client(scenario.manager.pk) as client, http_runtime_role():
        response = client.post(url, {"action": "confirm", "amount": "10,00"})
    page = response.content.decode()
    assert response.status_code == INVALID
    summary = _region(page, "data-focus-error autofocus>", "</div>")
    assert 'href="#id_confirmation_reference"' in summary
    assert 'href="#id_attested"' in summary
    assert f'id="settlement-form" action="{url}"' in page


def test_a_charge_opens_on_its_amount_and_keeps_final_actions_apart(
    rbac_graph: RbacGraph,
) -> None:
    scenario = Scenario(rbac_graph)
    invoice = scenario.issued_charge()
    with staff_client(scenario.manager.pk) as client:
        _status, page = _get(client, scenario.invoice_url(invoice.pk))
    assert page.count("data-amount") == 1
    assert page.count("data-work-start") == 1
    assert page.count('class="chip-disclosure"') == 1
    # The amount, its state, what to do, then the facts.
    order = [
        page.index(marker)
        for marker in (
            "data-amount",
            'data-payment-state="issued"',
            'value="code"',
            "charge-facts-title",
            'value="confirm"',
            'value="cancel"',
        )
    ]
    assert order == sorted(order)
    # The everyday action is the one filled button; what cannot be undone is not.
    filled = re.findall(r'<button class="button" [^>]*value="([^"]+)"', page)
    assert filled == ["code"]
    # Cancelling takes a second, deliberate step that says what it means.
    cancelling = _region(page, '<details class="disclosure billing-controls', "</det")
    assert "não pode ser desfeito" in cancelling
    assert 'value="cancel"' in cancelling


def test_the_receipt_is_named_by_eight_characters_and_warns_once(
    rbac_graph: RbacGraph,
) -> None:
    scenario = Scenario(rbac_graph)
    with staff_client(scenario.manager.pk) as client:
        invoice = _paid_charge(scenario, client)
        _status, page = _get(client, scenario.invoice_url(invoice.pk))
    with scenario.scope():
        reference = str(Receipt.objects.get().reference)
    receipt = _region(page, 'data-document-kind="receipt">', "</div>")
    assert f"Recibo <strong>{reference[:8].upper()}</strong>" in receipt
    assert reference not in receipt
    assert re.findall(r"R\$ [\d.,]+", receipt) == ["R$ 180,00."]
    assert reference in _region(page, "billing-details", "</details>")
    # The full warning keeps its words. Beside it the page says once, in the chip,
    # that nothing here is real; the state no longer repeats it.
    assert (
        "<strong>Recibo sintético, sem valor fiscal nem de comprovante.</strong> "
        "Nenhum dinheiro foi recebido: o código PIX deste ensaio não "
        "é pagável."
    ) in receipt
    assert page.count("Nenhum dinheiro") == 2
    assert page.count('class="chip-disclosure"') == 1
    assert "data-payment-detail" not in page


def test_a_refresh_offers_what_the_stored_state_still_allows(
    rbac_graph: RbacGraph,
) -> None:
    scenario = Scenario(rbac_graph)
    invoice = scenario.issued_charge()
    url = scenario.invoice_url(invoice.pk)
    poll = f"{scenario.status_url(invoice.pk)}?attempt=1"
    with staff_client(scenario.manager.pk) as client:
        _status, page = _get(client, url)
        assert "hx-swap-oob" not in page
        _status, waiting = _get(client, poll)
        assert 'value="release"' in waiting
        assert 'id="charge-released" data-released="false" hx-swap-oob' in waiting
        for part in OLD_PARTS:
            assert page.count(part) == 1
            assert part not in waiting
        # Someone else releases the charge, and its code expires.
        assert _post(client, url, {"action": "release"}) == FOUND
        _expired_code(scenario, invoice)
        _status, expired = _get(client, poll)
        assert 'data-payment-state="expired"' in expired
        assert 'value="regenerate"' in expired
        assert 'value="release"' not in expired
        assert 'id="charge-released" data-released="true" hx-swap-oob' in expired
        assert "data-ended" not in expired
        # Once it is cancelled, only what became old leaves the page, and the
        # state says why. The page itself, opened again, needs neither.
        assert _post(client, url, {"action": "cancel"}) == FOUND
        _status, ended = _get(client, poll)
        assert "data-poll=" not in ended
        assert _region(ended, "data-ended>", "</p>").startswith(
            "Esta cobrança foi cancelada em outra tela."
        )
        for part in OLD_PARTS:
            assert f'{part} hx-swap-oob="' in ended
        _status, page = _get(client, url)
        assert "data-ended" not in page
        assert "hx-swap-oob" not in page
        assert 'id="settlement-form"' not in page


def test_a_refresh_that_finds_the_charge_paid_brings_the_whole_receipt(
    rbac_graph: RbacGraph,
) -> None:
    scenario = Scenario(rbac_graph)
    with staff_client(scenario.manager.pk) as client:
        invoice = _paid_charge(scenario, client)
        _status, ended = _get(client, f"{scenario.status_url(invoice.pk)}?attempt=1")
    with scenario.scope():
        reference = str(Receipt.objects.get().reference)
    notice = _region(ended, "data-ended>", "</p>")
    assert notice.startswith("O pagamento simulado desta cobrança foi registrado em")
    assert "não foi enviado" in notice
    number = _region(ended, 'id="charge-receipt-number"', "</div>")
    assert "hx-swap-oob" in number
    assert reference in number


def test_a_role_without_billing_reads_the_denial_and_no_figure(
    rbac_graph: RbacGraph,
) -> None:
    scenario = Scenario(rbac_graph)
    invoice = scenario.issued_charge()
    clinic = rbac_graph.clinic_a
    with staff_client(rbac_graph.physician) as client:
        for url in (
            scenario.charges_url,
            scenario.invoice_url(invoice.pk),
            scenario.status_url(invoice.pk),
            f"/billing/clinics/{clinic}/finance/",
        ):
            status, page = _get(client, url)
            assert status == FORBIDDEN
            assert "180,00" not in page
            assert "R$" not in page
            assert "Paciente Sintetico Cobranca" not in page
