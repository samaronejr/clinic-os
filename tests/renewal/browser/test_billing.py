"""Real payment screens in Chromium: instructions, bounded refresh, receipts.

Every wait subscribes to a navigation, a response or a DOM state; no test here
sleeps. The suite drives the real staff and patient routes against the real
``clinic_app`` runtime, so the only way a screen reaches "Pago" is a
settlement the database already stored.

Evidence grid: the journey runs once per matrix width (1280, 768, 375) and
names every capture ``<state>-<width>``, covering the empty ledger, the draft,
the live code, a refresh in flight, the patient instructions, the denied
cross-patient link, the expired code, its regeneration, a payment event
awaiting verification, a lost connection, the receipt and the populated
ledger. The preferences test adds 320px reflow, forced colors, reduced motion,
a 1280px window at 200% zoom and the keyboard path; the native test repeats
the staff and patient flow with JavaScript disabled.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from typing import TYPE_CHECKING, Final
from urllib.parse import parse_qs
from uuid import uuid4

import psycopg
import pytest
from django.utils.translation import gettext
from playwright.sync_api import ViewportSize, expect

from renewal.browser._first_viewport import (
    DESK,
    PHONE,
    assert_reflows,
    assert_seen,
    assert_work_starts,
    read_seen,
)
from renewal.browser._fiscal import seed_fiscal_history
from renewal.browser._fixture_secrets import new_access_code
from renewal.browser._live_press import hold_answer, wait_for_answer
from renewal.browser._navigation import (
    click_to_navigate,
    goto_settled,
    open_module,
    track_background_refreshes,
)
from renewal.browser._page_wait import evaluate_all_js, evaluate_js
from renewal.browser._protected import encrypt
from renewal.browser.a11y_support import check_page
from renewal.browser.engines import (
    full_page_screenshot,
    grant_clipboard,
    history_back,
    history_reload,
    pasted_clipboard,
    zoom_200,
)
from renewal.browser.test_availability import availability_staff
from renewal.browser.test_encounter import press, press_in_view
from renewal.browser.test_patient_access import (
    MIN_TARGET_PX,
    _no_overflow,
    _overflowing,
    _redeem,
    _ring,
    _tab_until,
    _watch_errors,
)
from renewal.browser.test_retention import seed_manager, sign_in_manager

if TYPE_CHECKING:
    from pathlib import Path

    from playwright.sync_api import Page, Route

__all__ = ("availability_staff",)

MATRIX_WIDTHS: Final = (1280, 768, 375)
AMOUNT: Final = "180,00"
AMOUNT_TEXT: Final = "R$ 180,00"
LONG_AMOUNT: Final = "1234567,89"
LONG_AMOUNT_TEXT: Final = "R$ 1.234.567,89"
LONG_NAME: Final = "Maria Aparecida de Albuquerque Wanderley Sintetica dos Santos"
LONGEST_NAME: Final = "Maria Aparecida de Albuquerque Wanderley dos Santos Figueiredo"
LONGEST_CLINIC: Final = "Centro Sintético de Especialidades e Exames da Região Sul II"
FORBIDDEN: Final = 403
OK: Final = 200
FOUND: Final = 302
MIN_LEDGER_ROWS: Final = 3
CODE_PREFIX: Final = "SYNTHETIC-NOT-PAYABLE"
STATUS_PATTERN: Final = re.compile(r"/status/")
# How far down the title of a page under section tabs may start, by width.
TITLE_PX: Final = ((1440, 112), (1280, 112), (1024, 112), (390, 160))
WORK_PX: Final = 320
# What the longest names leave of it, for a font this test does not have.
SPARE_PX: Final = 4
# A sheet of A4 inside the margins that Chrome leaves.
PAPER: Final[ViewportSize] = {"width": 718, "height": 1040}
TOP_JS: Final = "(element) => element.getBoundingClientRect().top + scrollY"
# The two ways to enlarge a page that keep a wide window.
ENLARGE_JS: Final = "(style) => { document.documentElement.style.cssText = style; }"
# The amounts of a table that its own scrolling region, or the window, cuts off.
OUT_OF_SIGHT_JS: Final = """(cells) => cells.filter((cell) => {
  const words = document.createRange();
  words.selectNodeContents(cell);
  const amount = words.getBoundingClientRect();
  const region = cell.closest('.table-scroll').getBoundingClientRect();
  return amount.left < region.left - 1 || amount.right > region.right + 1
    || amount.right > document.documentElement.getBoundingClientRect().right + 1;
}).map((cell) => cell.textContent)"""
RIGHT_EDGES_JS: Final = """(cells) => cells.map((cell) => {
  const words = document.createRange();
  words.selectNodeContents(cell);
  return words.getBoundingClientRect().right;
})"""
# The deliberate transport failures this suite causes and asserts itself: the
# refused cross-patient link, the aborted refresh, and htmx's own log of that
# aborted request. Anything else is a defect.
EXPECTED_CONSOLE: Final = frozenset(
    {
        "Failed to load resource: the server responded with a status of 403 "
        "(Forbidden)",
        "Failed to load resource: net::ERR_FAILED",
        "htmx:sendError, [object HTMLElement]",
        "htmx:afterRequest, [object HTMLElement]",
    }
)


def capture(page: Page, root: Path, state: str, width: int) -> None:
    """Store one privacy-safe capture and prove the width holds no overflow."""
    folder = root / "billing"
    folder.mkdir(exist_ok=True, mode=0o700)
    full_page_screenshot(page, folder / f"{state}-{width}.png")
    assert _no_overflow(page), _overflowing(page)


def seed_patient(staff: dict[str, str], name: str) -> dict[str, str]:
    """Create one synthetic enrolled patient with a billing invitation code."""
    data = {key: str(uuid4()) for key in ("patient", "enrollment", "grant")}
    data["code"] = new_access_code()
    data["name"] = name
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant', %s, true)",
            [staff["organization"]],
        )
        conn.execute(
            "INSERT INTO clinic_app.intake_patient "
            "(id,organization_id,full_name,birth_date,created_at) "
            "VALUES (%s,%s,%s,%s,now())",
            [
                data["patient"],
                staff["organization"],
                encrypt(conn, "intake.patient.full_name", name.encode()),
                encrypt(conn, "intake.patient.birth_date", b"1990-01-01"),
            ],
        )
        conn.execute(
            "INSERT INTO clinic_app.intake_patientclinicenrollment "
            "(id,organization_id,clinic_id,patient_id,idempotency_key,"
            "create_fingerprint,created_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,now())",
            [
                data["enrollment"],
                staff["organization"],
                staff["clinic_a"],
                data["patient"],
                str(uuid4()),
                secrets.token_bytes(32),
            ],
        )
        conn.execute(
            "INSERT INTO clinic_app.intake_patientaccessgrant "
            "(id,organization_id,clinic_id,patient_id,enrollment_id,issued_by_id,"
            "issued_by_label,secret_hash,operations,expires_at,created_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,'Synthetic',%s,"
            "ARRAY['enrollment_view','billing'],now()+interval '24 hours',now())",
            [
                data["grant"],
                staff["organization"],
                staff["clinic_a"],
                data["patient"],
                data["enrollment"],
                staff["receptionist_id"],
                hashlib.sha256(data["code"].encode()).digest(),
            ],
        )
    return data


def _runtime(conn: object, staff: dict[str, str], actor: str) -> None:
    """Act exactly as the runtime role and one staff actor, never as owner."""
    execute = conn.execute  # type: ignore[attr-defined]
    execute("SET ROLE clinic_app")
    execute(
        "SELECT set_config('app.current_tenant', %s, true), "
        "set_config('app.current_user_id', %s, true)",
        [staff["organization"], actor],
    )


def seed_expired_code(staff: dict[str, str], actor: str, invoice_id: str) -> str:
    """Store one already expired request with its exact synthetic result."""
    operation = str(uuid4())
    with psycopg.connect(staff["dsn"]) as conn:
        _runtime(conn, staff, actor)
        conn.execute(
            "INSERT INTO clinic_app.billing_pixoperation "
            "(id,organization_id,invoice_id,previous_id,invoice_reference,"
            "amount_minor,currency,provider,actor_id,created_at,expires_at) "
            "SELECT %s,i.organization_id,i.id,NULL,i.reference,i.amount_minor,"
            "i.currency,'synthetic-pix-v1',%s,now()-interval '2 hours',"
            "now()-interval '1 hour' FROM clinic_app.billing_invoice i "
            "WHERE i.id = %s",
            [operation, actor, invoice_id],
        )
        conn.execute(
            "INSERT INTO clinic_app.billing_pixcharge "
            "(operation_id,organization_id,invoice_id,provider_reference,copy_code,"
            "qr_base64,synthetic,created_at) "
            "SELECT %s,o.organization_id,o.invoice_id,'synthetic-pix-' || o.id::text,"
            "%s,%s,true,now() "
            "FROM clinic_app.billing_pixoperation o WHERE o.id = %s",
            [
                operation,
                encrypt(
                    conn,
                    "billing.pixcharge.copy_code",
                    f"{CODE_PREFIX}|expirado".encode(),
                ),
                encrypt(conn, "billing.pixcharge.qr_base64", b"iVBORw0KGgo="),
                operation,
            ],
        )
    return operation


def seed_unverified_event(staff: dict[str, str], actor: str, invoice_id: str) -> None:
    """Record one authentic event the authoritative check could not confirm."""
    with psycopg.connect(staff["dsn"]) as conn:
        _runtime(conn, staff, actor)
        conn.execute(
            "INSERT INTO clinic_app.billing_paymentevent "
            "(id,organization_id,operation_id,invoice_id,settlement_id,provider,"
            "event_id,provider_reference,actor_id,reported_status,"
            "reported_amount_minor,reported_currency,authoritative_status,"
            "authoritative_amount_minor,authoritative_currency,resolution,"
            "reason_code,received_at) "
            "SELECT %s,o.organization_id,o.id,o.invoice_id,NULL,o.provider,%s,"
            "'synthetic-pix-' || o.id::text,o.actor_id,'settled',o.amount_minor,"
            "o.currency,'pending',o.amount_minor,o.currency,'operator_required',"
            "'unverified_settlement',now() "
            "FROM clinic_app.billing_pixoperation o "
            "WHERE o.invoice_id = %s AND NOT EXISTS ("
            "SELECT 1 FROM clinic_app.billing_pixoperation n "
            "WHERE n.previous_id = o.id) "
            "ORDER BY o.created_at DESC LIMIT 1",
            [str(uuid4()), f"synthetic-{uuid4().hex}", invoice_id],
        )


def ledger_url(base: str, staff: dict[str, str]) -> str:
    """Return the staff charge ledger of the seeded clinic."""
    return f"{base}/billing/clinics/{staff['clinic_a']}/charges/"


def create_charge(page: Page, url: str, patient_id: str, amount: str) -> str:
    """Create one draft through the real form and return its charge URL."""
    goto_settled(page, url)
    page.select_option("#id_patient_id", value=patient_id)
    page.locator("#id_amount").fill(amount)
    press(page, "create")
    expect(page.locator("[data-payment-state]")).to_have_attribute(
        "data-payment-state", "draft"
    )
    return page.url


def test_live_press_payment_copy(
    renewal_page: Page, renewal_base_url: str, availability_staff: dict[str, str]
) -> None:
    browser = renewal_page.context.browser
    assert browser is not None
    base, staff = renewal_base_url, availability_staff
    payer = seed_patient(staff, "Sintetico Toque")
    viewport: ViewportSize = {"width": 1440, "height": 900}
    with (
        browser.new_context(has_touch=True, viewport=viewport) as desk,
        browser.new_context(has_touch=True, viewport=viewport) as portal,
    ):
        admin = desk.new_page()
        sign_in_manager(admin, base, staff, seed_manager(staff))
        create_charge(admin, ledger_url(base, staff), payer["patient"], AMOUNT)
        issue_and_code(admin)
        _tap_copy_during_poll(admin)
        press(admin, "release")
        patient = portal.new_page()
        _redeem(patient, base, staff["clinic_a"], payer["code"])
        click_to_navigate(patient.locator("#charges-link"))
        click_to_navigate(patient.locator("[data-charge] a"))
        _tap_copy_during_poll(patient)


def _tap_copy_during_poll(page: Page) -> None:
    page.bring_to_front()
    hold_answer(page, "touch")
    button = page.locator("[data-copy]")
    button.evaluate(
        """button => {
          window.copyClicks = 0;
          button.addEventListener("click", () => {
            window.copyClicks++;
            const progress = document.querySelector("#payment-progress");
            window.progressAtClick = getComputedStyle(progress).visibility;
          });
        }"""
    )
    wait_for_answer(page)
    expect(page.locator("#payment-progress")).to_be_visible()
    button.tap()
    expect(page.locator("[data-poll]")).to_have_attribute("data-poll", "2")
    assert page.evaluate("window.copyClicks") == 1
    assert page.evaluate("window.progressAtClick") == "visible"
    expect(page.locator("#payment-progress")).to_be_hidden()


def repeat_charge(page: Page, charge_url: str, amount: str) -> str:
    """Open the deliberate second charge offered by one charge's own screen."""
    goto_settled(page, charge_url)
    click_to_navigate(page.locator("[data-repeat-charge]"), hittable=True)
    expect(page.locator("#id_amount")).to_have_value(amount)
    press_in_view(page, "create")
    expect(page.locator("[data-payment-state]")).to_have_attribute(
        "data-payment-state", "draft"
    )
    return page.url


def expect_state(page: Page, state: str) -> None:
    """Assert the rendered payment state without waiting on a timer."""
    expect(page.locator("[data-payment-state]")).to_have_attribute(
        "data-payment-state", state
    )


def issue_and_code(page: Page) -> None:
    """Freeze the reviewed draft and generate its payment code."""
    press(page, "issue")
    expect_state(page, "issued")
    press(page, "code")
    expect_state(page, "pending")


def confirm_settlement(page: Page, amount: str) -> None:
    """Attest one externally verified settlement through the real form."""
    page.locator("#id_confirmation_reference").fill(str(uuid4()))
    page.locator("#settlement-form #id_amount").fill(amount)
    page.locator("#id_attested").check()
    press(page, "confirm")


def cancel_charge(page: Page) -> None:
    """Cancel in two steps: no single press on the open page ends a charge."""
    expect(page.locator('button[value="cancel"]')).to_be_hidden()
    page.locator(".billing-cancel > summary").click()
    press_in_view(page, "cancel")


def invoice_id_of(url: str) -> str:
    """Read the charge identifier out of its staff URL."""
    return url.rstrip("/").rsplit("/", maxsplit=1)[-1]


def qr_renders(page: Page) -> bool:
    """Report whether the stored QR bytes actually decoded into an image."""
    return bool(
        page.locator("[data-qr]").evaluate(
            "(image) => image.complete && image.naturalWidth > 0"
            " && image.naturalHeight > 0"
        )
    )


def await_refresh(page: Page) -> int:
    """Wait for the next bounded refresh by subscribing to its response."""
    with page.expect_response(
        lambda response: STATUS_PATTERN.search(response.url) is not None
    ) as refreshed:
        expect(page.locator("[data-poll]")).to_have_count(1)
    return int(refreshed.value.status)


def console_report(
    root: Path,
    width: int,
    streams: dict[str, list[str]],
    facts: dict[str, object],
) -> None:
    """Fail on any console error this suite did not deliberately cause."""
    unexpected = {
        name: [message for message in messages if message not in EXPECTED_CONSOLE]
        for name, messages in streams.items()
    }
    expected = {
        name: [message for message in messages if message in EXPECTED_CONSOLE]
        for name, messages in streams.items()
    }
    folder = root / "billing"
    folder.mkdir(exist_ok=True, mode=0o700)
    (folder / f"accessibility-console-{width}.json").write_text(
        json.dumps(
            {
                "console_errors": unexpected,
                "expected_transport_failures": expected,
                **facts,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )
    assert not any(unexpected.values()), unexpected


@pytest.mark.parametrize("width", MATRIX_WIDTHS)
def test_charge_instructions_refresh_and_receipt_stay_exact(  # noqa: PLR0915 - one real journey
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    width: int,
) -> None:
    browser = renewal_page.context.browser
    assert browser is not None
    staff = availability_staff
    base = renewal_base_url
    root = renewal_artifact_root
    manager = seed_manager(staff)
    payer = seed_patient(staff, f"Paciente Sintetico Cobranca {width}")
    stranger = seed_patient(staff, LONG_NAME)
    viewport: ViewportSize = {"width": width, "height": 900}
    with (
        browser.new_context(viewport=viewport, locale="pt-BR") as staff_context,
        browser.new_context(viewport=viewport, locale="pt-BR") as payer_context,
        browser.new_context(viewport=viewport, locale="pt-BR") as stranger_context,
    ):
        grant_clipboard(staff_context)
        admin = track_background_refreshes(staff_context.new_page())
        patient = track_background_refreshes(payer_context.new_page())
        other = stranger_context.new_page()
        errors = _watch_errors(admin)
        patient_errors = _watch_errors(patient)
        other_errors = _watch_errors(other)

        sign_in_manager(admin, base, staff, manager)
        # The ledger is reachable from the shell, not only by typed URL.
        open_module(admin, "finance")
        ledger = ledger_url(base, staff)
        assert admin.url == f"{base}/billing/clinics/{staff['clinic_a']}/finance/"
        expect(
            admin.get_by_role("heading", name=gettext("Finance"), exact=True)
        ).to_be_visible()
        expect(admin.locator("a[data-module=finance]")).to_have_attribute(
            "aria-current", "page"
        )
        expect(admin.locator("[data-finance-workspace]")).to_be_visible()
        expect(admin.locator("[data-fiscal-documents]")).to_be_visible()
        expect(admin.locator('[data-fiscal-permission="denied"]')).to_be_visible()
        capture(admin, root, "finance-workspace", width)
        click_to_navigate(
            admin.locator("[data-finance-workspace]").get_by_role(
                "link", name=gettext("Charges"), exact=True
            )
        )
        assert admin.url == ledger
        expect(admin.locator("a[data-module=finance]")).to_have_attribute(
            "aria-current", "page"
        )
        # A long synthetic name and a grouped BRL value stress the ledger.
        long_charge = create_charge(admin, ledger, stranger["patient"], LONG_AMOUNT)
        expect(admin.locator("[data-amount]")).to_contain_text(LONG_AMOUNT_TEXT)
        capture(admin, root, "charge-draft", width)

        charge_url = create_charge(admin, ledger, payer["patient"], AMOUNT)
        invoice_id = invoice_id_of(charge_url)
        issue_and_code(admin)
        assert qr_renders(admin)
        code = str(admin.locator("[data-code]").text_content())
        assert code.startswith(CODE_PREFIX)
        capture(admin, root, "charge-pending", width)

        # The copy control appears only with a clipboard, and copies exactly.
        copy_button = admin.locator("[data-copy]")
        expect(copy_button).to_be_visible()
        admin.bring_to_front()
        copy_button.click()
        expect(admin.locator("[data-copy-status]")).to_have_text("Código copiado.")
        assert pasted_clipboard(admin) == code

        # A bounded refresh re-reads stored state and never invents success.
        assert await_refresh(admin) == OK
        expect_state(admin, "pending")
        expect(admin.locator("[data-poll]")).to_have_attribute("data-poll", "2")
        capture(admin, root, "charge-refreshed", width)

        press(admin, "release")
        expect(admin.locator("[data-released]")).to_have_attribute(
            "data-released", "true"
        )

        # The patient obtains the instructions, and only their own.
        _redeem(patient, base, staff["clinic_a"], payer["code"])
        click_to_navigate(patient.locator("#charges-link"))
        expect(patient.locator("[data-charge]")).to_have_count(1)
        expect(patient.locator("[data-amount]")).to_have_text(AMOUNT_TEXT)
        capture(patient, root, "patient-ledger", width)
        patient.locator("[data-charge] a").click()
        expect_state(patient, "pending")
        assert str(patient.locator("[data-code]").text_content()) == code
        assert qr_renders(patient)
        capture(patient, root, "patient-instructions", width)
        # The patient's own refresh leaves the page where the patient reads it.
        patient.locator("[data-refresh]").focus()
        place = evaluate_js(patient, "scrollY")
        assert await_refresh(patient) == OK
        expect(patient.locator("[data-poll]")).not_to_have_attribute("data-poll", "1")
        assert evaluate_js(patient, "scrollY") == place

        _redeem(other, base, staff["clinic_a"], stranger["code"])
        click_to_navigate(other.locator("#charges-link"))
        expect(other.locator("#charges-empty")).to_be_visible()
        capture(other, root, "patient-empty", width)
        denied = goto_settled(other, f"{base}/patient/charges/{invoice_id}/")
        assert denied is not None
        assert denied.status == FORBIDDEN
        denied_body = str(other.content())
        assert "R$" not in denied_body
        assert CODE_PREFIX not in denied_body
        capture(other, root, "patient-denied", width)

        # A lost connection stops the chain and says the screen may be stale.
        patient.route(STATUS_PATTERN, lambda route: route.abort())
        history_reload(patient)
        expect(patient.locator("[data-offline]")).to_be_visible()
        expect_state(patient, "pending")
        capture(patient, root, "patient-offline", width)
        patient.unroute(STATUS_PATTERN)

        # Only a stored settlement turns the screens to paid.
        goto_settled(admin, charge_url)
        confirm_settlement(admin, AMOUNT)
        expect_state(admin, "paid")
        expect(admin.locator('[data-document-kind="receipt"]')).to_contain_text(
            gettext("Receipt (not a tax invoice)")
        )
        receipt = str(admin.locator("[data-receipt]").get_attribute("data-receipt"))
        capture(admin, root, "charge-paid", width)
        goto_settled(patient, f"{base}/patient/charges/{invoice_id}/")
        expect_state(patient, "paid")
        expect(patient.locator("[data-receipt]")).to_have_attribute(
            "data-receipt", receipt
        )
        expect(patient.locator('[data-document-kind="receipt"]')).to_contain_text(
            gettext("Receipt (not a tax invoice)")
        )
        assert CODE_PREFIX not in str(patient.content())
        capture(patient, root, "patient-receipt", width)
        seed_fiscal_history(staff, manager, invoice_id)
        # Granting the fiscal roles ends the manager's live session (an authority
        # change always re-authenticates): prove it, then sign in again.
        fiscal_workspace = f"{base}/billing/clinics/{staff['clinic_a']}/finance/"
        goto_settled(admin, fiscal_workspace)
        # The revoked session never reaches the workspace. The navigation ends on
        # sign-in, or on the in-place refusal when a request the engine sent first
        # already cleared the cookie (hosted Firefox, PR #32 run 42728791394).
        expect(admin.locator("[data-finance-workspace]")).to_have_count(0)
        if admin.url == fiscal_workspace:
            expect(
                admin.get_by_role("heading", name=gettext("Access unavailable"))
            ).to_be_visible()
        else:
            assert admin.url == f"{base}/auth/login/"
        sign_in_manager(admin, base, staff, manager)
        goto_settled(admin, fiscal_workspace)
        fiscal = admin.locator("[data-fiscal-documents]")
        expect(
            fiscal.locator('[data-fiscal-state="authorized"]').first
        ).to_contain_text(gettext("NFS-e rehearsal (not a tax invoice)"))
        rejected = fiscal.locator('[data-fiscal-state="rejected"]').first
        expect(rejected).to_contain_text("E0004")
        expect(rejected).to_contain_text(
            gettext(
                "The fiscal provider rejected the document. Ask the fiscal reviewer "
                "to check the configuration."
            )
        )
        assert "SYNTHETIC-SERVICE" not in admin.content()
        assert "Synthetic clinic" not in admin.content()
        capture(admin, root, "fiscal-history", width)
        check_page(admin, base, root, f"fiscal-history-{width}")

        # An expired code is refused, regenerated once, and never paid. This
        # second charge repeats the paid one deliberately, through the screen.
        expired_url = repeat_charge(admin, charge_url, AMOUNT)
        expired_id = invoice_id_of(expired_url)
        assert expired_id != invoice_id
        press(admin, "issue")
        press(admin, "release")
        seed_expired_code(staff, manager["id"], expired_id)
        goto_settled(admin, expired_url)
        expect_state(admin, "expired")
        assert CODE_PREFIX not in str(admin.content())
        capture(admin, root, "charge-expired", width)
        goto_settled(patient, f"{base}/patient/charges/{expired_id}/")
        expect_state(patient, "expired")
        assert CODE_PREFIX not in str(patient.content())
        capture(patient, root, "patient-expired", width)

        goto_settled(admin, expired_url)
        press(admin, "regenerate")
        expect_state(admin, "pending")
        renewed = str(admin.locator("[data-code]").text_content())
        assert renewed != code
        capture(admin, root, "charge-regenerated", width)

        # An authentic event the provider check could not confirm never pays.
        seed_unverified_event(staff, manager["id"], expired_id)
        goto_settled(admin, expired_url)
        expect_state(admin, "flagged")
        expect(admin.locator("[data-payment-reason]")).to_be_visible()
        capture(admin, root, "charge-flagged", width)
        goto_settled(patient, f"{base}/patient/charges/{expired_id}/")
        expect_state(patient, "flagged")
        assert "Pago" not in str(patient.content())
        capture(patient, root, "patient-flagged", width)

        # A cancelled charge stops offering the code nobody should pay.
        goto_settled(admin, expired_url)
        cancel_charge(admin)
        expect_state(admin, "cancelled")
        expect(admin.locator("[data-code]")).to_have_count(0)
        expect(admin.locator("[data-qr]")).to_have_count(0)
        capture(admin, root, "charge-cancelled", width)
        goto_settled(patient, f"{base}/patient/charges/{expired_id}/")
        expect_state(patient, "cancelled")
        expect(patient.locator("[data-code]")).to_have_count(0)
        expect(patient.locator("[data-qr]")).to_have_count(0)
        assert CODE_PREFIX not in str(patient.content())
        capture(patient, root, "patient-cancelled", width)

        # The populated ledger keeps every state and the long name readable.
        goto_settled(admin, ledger)
        assert admin.locator("[data-charge]").count() >= MIN_LEDGER_ROWS
        expect(admin.locator(f'[data-charge="{invoice_id}"]')).to_have_attribute(
            "data-state", "paid"
        )
        expect(
            admin.locator(f'[data-charge="{invoice_id_of(long_charge)}"]')
        ).to_have_attribute("data-state", "draft")
        capture(admin, root, "ledger", width)
        console_report(
            root,
            width,
            {
                "staff": errors,
                "patient": patient_errors,
                "other_patient": other_errors,
            },
            {
                "cancelled_code_hidden": True,
                "clipboard_copy_exact": True,
                "cross_patient_status": FORBIDDEN,
                "expired_code_hidden": True,
                "offline_refresh_warns": True,
                "qr_rendered": True,
                "receipt_reference_matches": True,
                "unverified_event_never_paid": True,
            },
        )


def _resubmit_same_terms(
    page: Page, root: Path, patient_id: str, charge_url: str
) -> None:
    """Enter the same terms again after Back; the server must deduplicate."""
    expect(page.locator("#id_patient_id")).not_to_have_value(patient_id)
    expect(page.locator("#id_amount")).to_have_value("")
    capture(page, root, "back-fresh-form", 1280)
    page.select_option("#id_patient_id", value=patient_id)
    page.locator("#id_amount").fill(AMOUNT)
    expect(page.locator("#id_patient_id")).to_have_value(patient_id)
    expect(page.locator("#id_amount")).to_have_value(AMOUNT)
    capture(page, root, "back-reentered", 1280)
    press(page, "create")
    assert page.url == charge_url
    expect_state(page, "draft")
    expect(page.locator("p.feedback[role=status]")).to_have_count(1)
    capture(page, root, "back-resubmitted", 1280)


def test_browser_back_and_resubmit_never_opens_a_second_charge(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    """Back clears the form; re-entering identical terms opens no charge.

    An intentional repeat is different: the server supplies those terms.
    """
    browser = renewal_page.context.browser
    assert browser is not None
    staff = availability_staff
    base = renewal_base_url
    root = renewal_artifact_root
    manager = seed_manager(staff)
    # Ensure the selected patient is not the server's first option.
    seed_patient(staff, "Amostra Sintetica")
    name = f"Paciente Sintetico Historico {uuid4().hex[:8]}"
    payer = seed_patient(staff, name)
    with browser.new_context(
        viewport={"width": 1280, "height": 900}, locale="pt-BR"
    ) as context:
        # Keep the landing page open: navigating away while its agenda stream
        # connects interrupts that unrelated request in Firefox.
        landing = context.new_page()
        landing_errors = _watch_errors(landing)
        sign_in_manager(landing, base, staff, manager)
        page = context.new_page()
        errors = _watch_errors(page)
        ledger = ledger_url(base, staff)
        rows = page.locator("[data-charge]").filter(has_text=name)
        charge_url = create_charge(page, ledger, payer["patient"], AMOUNT)

        # Refresh the charge that was created, then press Back (engines.py,
        # Session history: the document's own Reload/Back on every engine).
        history_reload(page)
        assert page.url == charge_url
        history_back(page, ledger)
        _resubmit_same_terms(page, root, payer["patient"], charge_url)
        goto_settled(page, ledger)
        expect(rows).to_have_count(1)

        # Charging the same value again is explicit, distinct and retry-safe.
        goto_settled(page, charge_url)
        capture(page, root, "charge-repeat-offer", 1280)
        click_to_navigate(page.locator("[data-repeat-charge]"))
        repeat_form = page.url
        expect(page.locator("#id_patient_id")).to_have_value(payer["patient"])
        expect(page.locator("#id_amount")).to_have_value(AMOUNT)
        capture(page, root, "repeat-form", 1280)

        press(page, "create")
        second_url = page.url
        assert second_url != charge_url
        expect_state(page, "draft")
        history_back(page, repeat_form)
        press(page, "create")
        assert page.url == second_url
        goto_settled(page, ledger)
        expect(rows).to_have_count(2)
        capture(page, root, "repeat-created", 1280)
    assert not landing_errors
    assert not errors


def test_preferences_keyboard_and_reflow_hold_on_the_payment_screen(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    browser = renewal_page.context.browser
    assert browser is not None
    staff = availability_staff
    base = renewal_base_url
    root = renewal_artifact_root
    manager = seed_manager(staff)
    payer = seed_patient(staff, "Paciente Sintetico Preferencias")
    with browser.new_context(
        viewport={"width": 375, "height": 900}, locale="pt-BR"
    ) as context:
        grant_clipboard(context)
        page = context.new_page()
        errors = _watch_errors(page)
        sign_in_manager(page, base, staff, manager)
        charge_url = create_charge(
            page, ledger_url(base, staff), payer["patient"], AMOUNT
        )
        issue_and_code(page)

        # Keyboard: every stop keeps a visible ring and a 44px target.
        focused: list[str] = []
        copy_button = page.locator("[data-copy]")
        page.locator("#main-content").focus()
        _tab_until(page, copy_button, focused)
        assert copy_button.evaluate("(e) => e.getBoundingClientRect().height") >= (
            MIN_TARGET_PX
        )
        ring = _ring(page)
        assert ring["style"] == "solid"
        page.bring_to_front()
        page.keyboard.press("Enter")
        expect(page.locator("[data-copy-status]")).to_have_text("Código copiado.")
        capture(page, root, "keyboard-copy", 375)

        page.set_viewport_size({"width": 320, "height": 900})
        capture(page, root, "reflow", 320)
        page.emulate_media(forced_colors="active", reduced_motion="reduce")
        capture(page, root, "forced-colors-reduced-motion", 320)
        page.emulate_media(forced_colors="none", reduced_motion="no-preference")

        zoom_context, zoomed = zoom_200(page)
        try:
            zoom_errors = _watch_errors(zoomed)
            goto_settled(zoomed, charge_url)
            assert zoomed.evaluate("[devicePixelRatio, innerWidth]") == [2, 640]
            capture(zoomed, root, "zoom-200-layout", 640)
            assert not zoom_errors
        finally:
            zoom_context.close()
    assert not errors


def test_native_flow_completes_without_javascript(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    browser = renewal_page.context.browser
    assert browser is not None
    staff = availability_staff
    base = renewal_base_url
    root = renewal_artifact_root
    manager = seed_manager(staff)
    payer = seed_patient(staff, "Paciente Sintetico Sem Script")
    viewport: ViewportSize = {"width": 768, "height": 900}
    with (
        browser.new_context(
            viewport=viewport, locale="pt-BR", java_script_enabled=False
        ) as staff_context,
        browser.new_context(
            viewport=viewport, locale="pt-BR", java_script_enabled=False
        ) as patient_context,
    ):
        admin = staff_context.new_page()
        patient = patient_context.new_page()
        errors = _watch_errors(admin)
        patient_errors = _watch_errors(patient)
        sign_in_manager(admin, base, staff, manager)
        charge_url = create_charge(
            admin, ledger_url(base, staff), payer["patient"], AMOUNT
        )
        issue_and_code(admin)
        # Without JavaScript the copy button stays hidden and the code stays
        # selectable; the manual refresh link replaces the polling chain.
        expect(admin.locator("[data-code]")).to_be_visible()
        expect(admin.locator("[data-copy]")).to_be_hidden()
        click_to_navigate(admin.locator("[data-refresh]"))
        expect_state(admin, "pending")
        capture(admin, root, "native-pending", 768)

        press(admin, "release")
        _redeem(patient, base, staff["clinic_a"], payer["code"])
        goto_settled(patient, f"{base}/patient/charges/{invoice_id_of(charge_url)}/")
        expect_state(patient, "pending")
        expect(patient.locator("[data-copy]")).to_be_hidden()
        capture(patient, root, "native-patient-instructions", 768)

        goto_settled(admin, charge_url)
        confirm_settlement(admin, AMOUNT)
        expect_state(admin, "paid")
        click_to_navigate(patient.locator("[data-refresh]"))
        expect_state(patient, "paid")
        expect(patient.locator("[data-receipt]")).to_have_count(1)
        capture(patient, root, "native-patient-receipt", 768)
    assert not errors
    assert not patient_errors


def _title_starts_high(page: Page) -> None:
    for width, budget in TITLE_PX:
        page.set_viewport_size({"width": width, "height": 900})
        top = evaluate_js(page.locator("h1"), TOP_JS)
        assert top <= budget, (page.url, width, top)


def test_billing_screens_open_on_the_amount(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    """Titles, first work, amounts and reflow, with a long name and amount."""
    browser = renewal_page.context.browser
    assert browser is not None
    staff, base, root = availability_staff, renewal_base_url, renewal_artifact_root
    manager = seed_manager(staff)
    payer = seed_patient(staff, "Paciente Sintetico Valores")
    stranger = seed_patient(staff, LONG_NAME)
    ledger = ledger_url(base, staff)
    with browser.new_context(viewport=DESK, locale="pt-BR") as context:
        page = track_background_refreshes(context.new_page())
        errors = _watch_errors(page)
        sign_in_manager(page, base, staff, manager)
        create_charge(page, ledger, payer["patient"], AMOUNT)
        long_charge = create_charge(page, ledger, stranger["patient"], LONG_AMOUNT)
        press(page, "issue")
        expect_state(page, "issued")
        for url in (
            long_charge,
            f"{base}/billing/clinics/{staff['clinic_a']}/finance/",
            ledger,
        ):
            goto_settled(page, url)
            _title_starts_high(page)
            assert_work_starts(page, WORK_PX)
            assert_reflows(page)

        # The page is the ledger now: every amount ends on one line.
        amounts = page.locator("[data-charge] .billing-amount")
        assert amounts.count() > 1
        for size in (DESK, PHONE):
            page.set_viewport_size(size)
            edges = evaluate_all_js(amounts, RIGHT_EDGES_JS)
            assert max(edges) - min(edges) <= 1, (size, edges)
        capture(page, root, "ledger-phone", PHONE["width"])
        # However much a person enlarges the page, the amounts stay in sight.
        page.set_viewport_size(DESK)
        for style in ("zoom: 2", "font-size: 200%", ""):
            evaluate_js(page, ENLARGE_JS, style)
            hidden = evaluate_all_js(amounts, OUT_OF_SIGHT_JS)
            assert not hidden, (style, hidden)
        page.set_viewport_size(PHONE)
        # "Nova cobrança" leads to the form, and the next stop is its first field.
        click_to_form = page.get_by_role("link", name="Nova cobrança", exact=True)
        click_to_form.click()
        expect(page.locator("#new-charge")).to_be_focused()
        page.keyboard.press("Tab")
        expect(page.locator("#id_patient_id")).to_be_focused()

        goto_settled(page, f"{base}/reports/clinics/{staff['clinic_a']}/")
        for size in (DESK, PHONE):
            page.set_viewport_size(size)
            top = evaluate_js(page.locator("#id_metric"), TOP_JS)
            assert top <= WORK_PX, (size, top)
    assert not errors


@pytest.mark.parametrize("clinics", [1, 2])
@pytest.mark.parametrize("webfont", [True, False])
def test_the_longest_names_leave_the_amount_near_the_top(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    webfont: bool,
    clinics: int,
) -> None:
    """A clinic of 60 letters and a patient of 62, also before the font arrives.

    A person with two clinics has a taller bar on top, with the link to change.
    """
    browser = renewal_page.context.browser
    assert browser is not None
    staff, base = availability_staff, renewal_base_url
    manager = seed_manager(staff)
    payer = seed_patient(staff, LONGEST_NAME)
    with psycopg.connect(staff["dsn"]) as conn:
        # The next use of the staff fixture gives the clinic its own name again.
        conn.execute(
            "SELECT set_config('app.current_tenant', %s, true)",
            [staff["organization"]],
        )
        conn.execute(
            "UPDATE clinic_app.identity_clinic SET name = %s WHERE id = %s",
            [LONGEST_CLINIC, staff["clinic_a"]],
        )
        if clinics == 2:
            conn.execute(
                "INSERT INTO clinic_app.identity_userclinicrole "
                "(id, user_id, organization_id, clinic_id, role, "
                "workflow_bundle_version) VALUES (%s, %s, %s, %s, 'clinic_admin', 1)",
                [str(uuid4()), manager["id"], staff["organization"], staff["clinic_b"]],
            )
    with browser.new_context(viewport=PHONE, locale="pt-BR") as context:
        if not webfont:
            context.route("**/*.woff2", lambda route: route.abort())
        page = track_background_refreshes(context.new_page())
        sign_in_manager(page, base, staff, manager)
        create_charge(page, ledger_url(base, staff), payer["patient"], LONG_AMOUNT)
        press(page, "issue")
        expect_state(page, "issued")
        goto_settled(page, page.url)
        expect(page.locator(".nav-switch")).to_have_count(clinics - 1)
        assert_work_starts(page, WORK_PX - SPARE_PX)
        page.set_viewport_size({"width": 390, "height": 844})
        amount = evaluate_js(page.locator("[data-work-start]"), TOP_JS)
        assert amount <= WORK_PX - SPARE_PX


def test_a_change_on_one_screen_reaches_the_other(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    """A refresh brings the state, its actions and facts, and takes nothing typed."""
    browser = renewal_page.context.browser
    assert browser is not None
    staff, base = availability_staff, renewal_base_url
    manager = seed_manager(staff)
    payer = seed_patient(staff, "Paciente Sintetico Duas Telas")
    with browser.new_context(viewport=DESK, locale="pt-BR") as first:
        grant_clipboard(first)
        desk = track_background_refreshes(first.new_page())
        errors = _watch_errors(desk)
        sign_in_manager(desk, base, staff, manager)
        charge_url = create_charge(
            desk, ledger_url(base, staff), payer["patient"], AMOUNT
        )
        press(desk, "issue")
        press(desk, "code")
        expect_state(desk, "pending")
        with browser.new_context(
            viewport=DESK, locale="pt-BR", storage_state=first.storage_state()
        ) as second:
            other = track_background_refreshes(second.new_page())
            goto_settled(other, charge_url)

            # Copying survives a refresh: the button keeps the focus and its word.
            # By keyboard, because a click does not focus a button in WebKit.
            desk.bring_to_front()
            desk.locator("[data-copy]").focus()
            desk.keyboard.press("Space")
            expect(desk.locator("[data-copy-status]")).to_have_text("Código copiado.")
            assert await_refresh(desk) == OK
            expect(desk.locator("[data-poll]")).to_have_attribute("data-poll", "2")
            expect(desk.locator("[data-copy]")).to_be_focused()
            expect(desk.locator("[data-copy-status]")).to_have_text("Código copiado.")

            # So do a half-typed confirmation and an open disclosure.
            desk.locator(".billing-details > summary").click()
            reference = desk.locator("#id_confirmation_reference")
            reference.fill("meia digitação")
            press(other, "release")
            expect(desk.locator("[data-released]")).to_have_attribute(
                "data-released", "true", timeout=20_000
            )
            expect(desk.locator('button[value="release"]')).to_have_count(0)
            expect(reference).to_have_value("meia digitação")
            expect(reference).to_be_focused()
            expect(desk.locator(".billing-details")).to_have_attribute("open", "")
    assert not errors


ENDINGS: Final = {
    "paid": "O pagamento simulado desta cobrança foi registrado em outra tela.",
    "cancelled": "Esta cobrança foi cancelada em outra tela.",
}
# Each control of a charge that is still there when it ends, by what selects it.
FIELD: Final = "#id_confirmation_reference"
KEPT: Final = (
    ".chip-disclosure > summary",
    ".page-head-tools > a",
    ".billing-details > summary",
    "[data-repeat-charge]",
)


@pytest.mark.parametrize("ending", list(ENDINGS))
def test_a_charge_that_ends_elsewhere_leaves_people_where_they_are(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    ending: str,
) -> None:
    """The focus, an open part and the place stay; what is lost is said."""
    browser = renewal_page.context.browser
    assert browser is not None
    staff, base, root = availability_staff, renewal_base_url, renewal_artifact_root
    manager = seed_manager(staff)
    payer = seed_patient(staff, "Paciente Sintetico Fim")
    with browser.new_context(
        viewport={"width": 390, "height": 640}, locale="pt-BR"
    ) as context:
        other = track_background_refreshes(context.new_page())
        errors = _watch_errors(other)
        sign_in_manager(other, base, staff, manager)
        charge_url = create_charge(
            other, ledger_url(base, staff), payer["patient"], AMOUNT
        )
        issue_and_code(other)

        # One screen for each control that has the focus, and one half typed.
        screens = {selector: context.new_page() for selector in (*KEPT, FIELD)}
        watched = [errors, *map(_watch_errors, screens.values())]
        for selector, page in screens.items():
            goto_settled(page, charge_url)
            page.locator(".billing-details > summary").click()
            page.locator(selector).focus()
        typed = screens[FIELD]
        typed.keyboard.type("meia digitação")

        if ending == "paid":
            confirm_settlement(other, AMOUNT)
        else:
            cancel_charge(other)
        expect_state(other, ending)

        for selector, page in screens.items():
            expect(page.locator("[data-payment-state]")).to_have_attribute(
                "data-payment-state", ending, timeout=20_000
            )
            expect(page.locator("[data-ended]")).to_contain_text(ENDINGS[ending])
            expect(page.locator("#settlement-form, .billing-cancel")).to_have_count(0)
            expect(page.locator(".billing-details")).to_have_attribute("open", "")
            kept = page.locator(selector if selector in KEPT else "[data-ended]")
            expect(kept).to_be_focused()
            expect(kept).to_be_in_viewport(ratio=1)
        if ending == "paid":
            number = str(typed.locator("[data-receipt]").get_attribute("data-receipt"))
            expect(typed.locator(".billing-details")).to_contain_text(number)
        capture(typed, root, f"{ending}-elsewhere", 390)
        assert not any(watched), watched


# The page says what became of each refresh and how it then looks. Nobody can ask it
# while its next page is on the way: Playwright in Chromium waits for that one.
REPORT_REFRESHES_JS: Final = """(() => {
  const report = (word) => console.debug('refresh ' + word + ' ' + JSON.stringify({
    state: document.querySelector('[data-payment-state]').dataset.paymentState,
    claims: document.querySelectorAll('[data-ended]').length,
    forms: document.querySelectorAll('#settlement-form, .billing-cancel').length,
    offline: document.querySelector('[data-offline]').checkVisibility(),
  }));
  window.addEventListener('htmx:confirm', (event) => {
    if (event.defaultPrevented) report('refused');
  });
  document.addEventListener('htmx:beforeSend', (event) => {
    event.detail.xhr.addEventListener('loadend', () => report('answered'));
  }, true);
})();"""
# Playwright's own click would wait for the page that the send brings.
SEND_JS: Final = """(action) => {
  document.querySelector(`button[value="${action}"]`).click();
}"""


def test_live_press_payment_send_precedes_held_poll(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    """The payment's own sending guard outlives the native navigation hold."""
    page, base, staff = renewal_page, renewal_base_url, availability_staff
    payer = seed_patient(staff, "Sintetico Envio")
    sign_in_manager(page, base, staff, seed_manager(staff))
    charge_url = create_charge(page, ledger_url(base, staff), payer["patient"], AMOUNT)
    issue_and_code(page)
    hold_answer(page, "mouse")
    wait_for_answer(page)
    page.clock.install()
    page.route(charge_url, lambda route: route.fulfill(status=204))
    button = page.locator('#settlement-form button[value="confirm"]')
    button.hover()
    page.mouse.down()
    expect(page.locator("[data-poll]")).to_have_attribute("data-poll", "1")
    with page.expect_request(charge_url) as command:
        page.mouse.up()
    assert command.value.method == "POST"
    page.clock.fast_forward(1500)
    expect(page.locator("[data-poll]")).to_have_attribute("data-poll", "1")


@pytest.mark.parametrize("under_way", [True, False])
@pytest.mark.parametrize("action", ["confirm", "cancel"])
def test_a_refresh_leaves_a_page_that_has_sent_its_form(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    action: str,
    under_way: bool,
) -> None:
    """A person's own payment never reads as one from another screen."""
    browser = renewal_page.context.browser
    assert browser is not None
    staff, base = availability_staff, renewal_base_url
    manager = seed_manager(staff)
    payer = seed_patient(staff, "Paciente Sintetico Proprio")
    # Without the app's worker, which would answer in the place of the routes.
    with browser.new_context(
        viewport=PHONE, locale="pt-BR", service_workers="block"
    ) as context:
        page = context.new_page()
        page.add_init_script(REPORT_REFRESHES_JS)
        page.clock.install()
        sign_in_manager(page, base, staff, manager)
        charge_url = create_charge(
            page, ledger_url(base, staff), payer["patient"], AMOUNT
        )
        issue_and_code(page)
        refreshes: list[Route] = []
        sends: list[Route] = []

        def refresh(route: Route) -> None:
            refreshes.append(route)

        def send(route: Route) -> None:
            if route.request.method != "POST":
                route.continue_()
                return
            sends.append(route)

        page.route(charge_url, send)
        page.locator("#id_confirmation_reference").fill(str(uuid4()))
        page.locator("#id_attested").check()
        page.locator(".billing-cancel > summary").click()
        if under_way:
            page.route(STATUS_PATTERN, refresh)
            with page.expect_request(STATUS_PATTERN):
                expect(page.locator("[data-poll]")).to_have_count(1)
                page.clock.fast_forward(4000)
        word = "answered" if under_way else "refused"
        try:
            with page.expect_console_message(
                lambda message: message.text.startswith(f"refresh {word}")
            ) as report:
                with page.expect_request(charge_url) as sent:
                    page.evaluate(SEND_JS, action)
                assert sent.value.method == "POST"
                assert parse_qs(sent.value.post_data or "")["action"] == [action]
                # Firefox can finish an interrupted poll before the POST commits.
                # Send the held request once and wait for the actual redirect.
                answer = context.request.fetch(sent.value, max_redirects=0)
                assert answer.status == FOUND
                for held in refreshes:
                    held.continue_()
            # The page is as the person left it, until the answer replaces it.
            assert json.loads(report.value.text.split(" ", 2)[2]) == {
                "state": "pending",
                "claims": 0,
                "forms": 2,
                "offline": False,
            }
            assert len(sends) == 1
            # The navigation is held, but a fresh read must see the committed action.
            stored = context.request.get(charge_url)
            assert stored.ok
            expected = "paid" if action == "confirm" else "cancelled"
            assert f'data-payment-state="{expected}"' in stored.text()
        finally:
            for held in sends:
                held.abort()


@pytest.mark.parametrize("again", ["shown", "waited"])
def test_a_send_that_brings_no_page_does_not_freeze_the_charge(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    again: str,
) -> None:
    """Refreshing goes on, and what it then finds is not put down to anyone."""
    browser = renewal_page.context.browser
    assert browser is not None
    staff, base = availability_staff, renewal_base_url
    manager = seed_manager(staff)
    payer = seed_patient(staff, "Paciente Sintetico Falha")
    with browser.new_context(
        viewport=PHONE, locale="pt-BR", service_workers="block"
    ) as context:
        grant_clipboard(context)
        other = track_background_refreshes(context.new_page())
        sign_in_manager(other, base, staff, manager)
        charge_url = create_charge(
            other, ledger_url(base, staff), payer["patient"], AMOUNT
        )
        issue_and_code(other)

        page = context.new_page()
        broken: list[str] = []
        page.on("pageerror", lambda error: broken.append(str(error)))
        page.add_init_script(REPORT_REFRESHES_JS)
        page.clock.install()
        goto_settled(page, charge_url)
        # A script that runs twice in one document still does its work once.
        script = page.locator('script[src*="billing-payment"]').get_attribute("src")
        page.add_script_tag(url=script)
        page.evaluate("""() => {
            window.copies = 0;
            const write = navigator.clipboard.writeText.bind(navigator.clipboard);
            navigator.clipboard.writeText = text => {
                window.copies++;
                return write(text);
            };
        }""")
        page.locator("[data-copy]").click()
        expect(page.locator("[data-copy-status]")).to_have_text("Código copiado.")
        assert page.evaluate("window.copies") == 1
        # The send never reaches the server, and no page comes back.
        page.route(
            charge_url,
            lambda route: (
                route.fulfill(status=204)
                if route.request.method == "POST"
                else route.continue_()
            ),
        )
        with page.expect_console_message(
            lambda message: message.text.startswith("refresh refused")
        ):
            with page.expect_request(charge_url) as lost:
                page.evaluate(SEND_JS, "cancel")
            assert lost.value.method == "POST"
            page.clock.fast_forward(4000)
        press(other, "release")
        expect(page.locator("[data-released]")).to_have_attribute(
            "data-released", "false"
        )

        reads: list[str] = []
        page.on(
            "request",
            lambda request: (
                reads.append(request.method)
                if STATUS_PATTERN.search(request.url)
                else None
            ),
        )
        if again == "shown":
            page.evaluate(
                "dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))"
            )
        else:
            page.clock.fast_forward("01:00")
        expect(page.locator("[data-released]")).to_have_attribute(
            "data-released", "true"
        )
        assert reads == ["GET"]
        # Its own lost answer and another screen look the same from here.
        cancel_charge(other)
        page.clock.fast_forward(4000)
        expect(page.locator("[data-payment-state]")).to_have_attribute(
            "data-payment-state", "cancelled", timeout=20_000
        )
        expect(page.locator("#settlement-form, .billing-cancel")).to_have_count(0)
        expect(page.locator("[data-ended]")).to_have_count(0)
        assert not broken


@pytest.mark.parametrize("javascript", [True, False])
def test_a_refused_form_takes_the_focus_every_time(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    javascript: bool,
) -> None:
    browser = renewal_page.context.browser
    assert browser is not None
    staff, base, root = availability_staff, renewal_base_url, renewal_artifact_root
    manager = seed_manager(staff)
    payer = seed_patient(staff, "Paciente Sintetico Recusa")
    with browser.new_context(
        viewport=PHONE, locale="pt-BR", java_script_enabled=javascript
    ) as context:
        page = context.new_page()
        sign_in_manager(page, base, staff, manager)
        goto_settled(page, ledger_url(base, staff))
        summary = page.locator("[data-focus-error]")
        for _ in range(2):
            press_in_view(page, "create")
            expect(summary).to_be_focused()
            summary.locator('a[href="#id_amount"]').click()
            expect(page.locator("#id_amount")).to_be_focused()
        capture(page, root, f"create-refused-js-{javascript}", PHONE["width"])

        create_charge(page, ledger_url(base, staff), payer["patient"], AMOUNT)
        press(page, "issue")
        expect_state(page, "issued")
        for _ in range(2):
            press_in_view(page, "confirm")
            expect(summary).to_be_focused()
            summary.locator('a[href="#id_confirmation_reference"]').click()
            expect(page.locator("#id_confirmation_reference")).to_be_focused()
        capture(page, root, f"confirm-refused-js-{javascript}", PHONE["width"])
        expect_state(page, "issued")


def test_a_paid_charge_prints_as_one_sheet_without_controls(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    browser = renewal_page.context.browser
    assert browser is not None
    staff, base, root = availability_staff, renewal_base_url, renewal_artifact_root
    manager = seed_manager(staff)
    payer = seed_patient(staff, LONG_NAME)
    with browser.new_context(viewport=PAPER, locale="pt-BR") as context:
        page = track_background_refreshes(context.new_page())
        sign_in_manager(page, base, staff, manager)
        create_charge(page, ledger_url(base, staff), payer["patient"], LONG_AMOUNT)
        issue_and_code(page)
        controls = page.locator(
            "main :is(a, button, input, select, textarea, [data-refresh])"
        )
        page.emulate_media(media="print")
        assert not [item for item in controls.all() if item.is_visible()]
        expect(page.locator("[data-code]")).to_be_visible()
        assert (
            evaluate_js(page, "document.documentElement.scrollHeight")
            <= (PAPER["height"])
        )

        page.emulate_media(media="screen")
        confirm_settlement(page, LONG_AMOUNT)
        expect_state(page, "paid")
        number = str(page.locator("[data-receipt]").get_attribute("data-receipt"))
        page.emulate_media(media="print")
        assert not [item for item in controls.all() if item.is_visible()]
        expect(page.locator(".clinic-brand")).to_be_visible()
        assert assert_seen(page.locator("[data-amount]")) == [LONG_AMOUNT_TEXT]
        assert assert_seen(page.locator("[data-synthetic-receipt] strong")) == [
            "Recibo sintético, sem valor fiscal nem de comprovante."
        ]
        # The full numbers stand behind "Detalhes" on screen, and open on paper.
        # Firefox paints them there without letting a pointer reach them.
        [full] = read_seen(page.locator(".billing-details code").last)
        assert (full["text"], full["painted"], full["outside"]) == (number, True, [])
        assert (
            evaluate_js(page, "document.documentElement.scrollHeight")
            <= (PAPER["height"])
        )
        capture(page, root, "paper-paid", PAPER["width"])
