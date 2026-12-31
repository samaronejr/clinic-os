"""J2: a consultation that produces completed work (todo 75 ``journey-consultation``).

booking -> confirmation and pre-visit forms -> arrival -> clinician brief ->
capture or manual documentation -> draft review -> finalization ->
prescription/document release -> payment/claim -> follow-up.

The spine is the continuous synthetic clinic day of ``test_end_to_end``: one
patient, one clinic, one encounter, one author and one document version
carried by reception, the physician, the patient and a public verifier
through booking, verified contact, questionnaire, arrival, notes, video,
finalization, a signed and released document, PIX instructions and receipt,
and the record export. The filmed desktop day adds the encounter brief,
service-backed synthetic audio capture, source-linked AI review and the care
bundle derived from that same finalized note. Mobile and recovery runs retain
the manual-care spine. Separate feature proofs supplement the connected day
with Today, capture controls, prescribing, PSP and follow-up failure paths.
Insurance claims have no browser surface; live TISS submission stays
BLOCKED-ON-EG (EG-8).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

import renewal.browser._j2_chain as j2
import renewal.browser.test_billing_psp as psp
import renewal.browser.test_care_coordination as care
import renewal.browser.test_clinical_inbox as inbox
import renewal.browser.test_end_to_end as day
import renewal.browser.test_prescribing as prescribing
import renewal.browser.test_scribe_capture as scribe
from renewal.browser._navigation import (
    expect_document,
    goto_settled,
    settle_service_worker,
)
from renewal.browser.test_acceptance_clinical import rerun
from renewal.browser.test_agenda import _sign_in_receptionist
from renewal.browser.test_care_coordination import care_staff
from renewal.browser.test_scribe_capture import capture_page

if TYPE_CHECKING:
    from pathlib import Path

    from playwright.sync_api import Page

    from renewal.browser.flagship_support import FlagshipReport, ReferenceClinic

__all__ = ("capture_page", "care_staff")
SPINE = {run[0]: run for run in day.RUNS}


def _day(  # noqa: PLR0913 - the spine run needs its full context
    flagship: FlagshipReport,
    branch: str,
    run: str,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    video: Path | None = None,
    *,
    chain: bool = False,
) -> None:
    name, width, civil_day, recovery = SPINE[run]
    rerun(
        flagship,
        f"J2.spine-{run}",
        branch,
        day.clinic_day,
        renewal_base_url=renewal_base_url,
        renewal_artifact_root=renewal_artifact_root,
        availability_staff=availability_staff,
        name=name,
        width=width,
        day=civil_day,
        recovery=recovery,
        video=video,
        clinical=j2.clinical if chain else None,
        follow_up=j2.follow_up if chain else None,
    )


def test_j2_adapters_and_provider_legs(
    reference_clinic: ReferenceClinic, flagship: FlagshipReport
) -> None:
    for name, adapter in day.ADAPTERS.items():
        flagship.adapter(
            name,
            "real" if adapter["label"] == "real" else "synthetic",
            str(adapter["detail"]),
        )
    flagship.adapter("asr_llm", "synthetic", "recorded ASR + deterministic draft model")
    flagship.adapter("psp", "synthetic", "recorded-psp-v1 fixture provider")
    for capability in (
        "video",
        "qualified_signing",
        "physician_registration",
        "email",
        "pix",
        "psp_card",
        "asr",
        "llm_inference",
        "tiss",
    ):
        flagship.blocked(reference_clinic, capability, "unit_a")
    flagship.cover("J2.claim", "blocked", tiss="BLOCKED-ON-EG-8")


def test_j2_desktop_day_from_booking_to_receipt(
    renewal_base_url: str,
    renewal_artifact_root: Path,
    care_staff: dict[str, str],
    flagship: FlagshipReport,
) -> None:
    # One connected chain on the spine day's own patient, encounter, author
    # and version: booking -> forms -> arrival -> brief -> capture -> review
    # -> finalize -> document -> payment -> follow-up. The QA film of that
    # whole day: E/j2/<actor>.webm (reception, physician, patient).
    availability_staff = care_staff
    films = renewal_artifact_root / "E" / "j2"
    films.mkdir(mode=0o700, parents=True, exist_ok=True)
    _day(
        flagship,
        "happy",
        "desktop",
        renewal_base_url,
        renewal_artifact_root,
        availability_staff,
        video=films,
        chain=True,
    )
    recorded = sorted(path.name for path in films.glob("*.webm"))
    assert recorded == ["patient.webm", "physician.webm", "reception.webm"], recorded
    flagship.cover("J2.film", "happy", width=1280, films=len(recorded))
    for step in (
        "booking",
        "confirmation",
        "forms",
        "arrival",
        "brief",
        "capture",
        "ai-review",
        "documentation",
        "finalize",
        "document-release",
        "payment",
        "follow-up",
        "export",
    ):
        flagship.cover(f"J2.{step}", "happy", width=1280, spine=True, chain=True)


def test_j2_mobile_day_from_booking_to_receipt(
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    flagship: FlagshipReport,
) -> None:
    _day(
        flagship,
        "happy",
        "mobile",
        renewal_base_url,
        renewal_artifact_root,
        availability_staff,
    )


def test_j2_recovery_day_never_claims_false_success(
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    flagship: FlagshipReport,
) -> None:
    _day(
        flagship,
        "failure",
        "recovery",
        renewal_base_url,
        renewal_artifact_root,
        availability_staff,
    )


def test_j2_clinician_brief_on_today(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    flagship: FlagshipReport,
) -> None:
    rerun(
        flagship,
        "J2.brief",
        "happy",
        inbox.test_today_shows_next_patient_brief_and_inbox_counts,
        renewal_page=renewal_page,
        renewal_base_url=renewal_base_url,
        renewal_artifact_root=renewal_artifact_root,
        availability_staff=availability_staff,
    )


def test_j2_authorized_capture(
    capture_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    flagship: FlagshipReport,
) -> None:
    rerun(
        flagship,
        "J2.capture",
        "happy",
        scribe.test_capture_upload_pause_resume_and_stop,
        capture_page=capture_page,
        renewal_base_url=renewal_base_url,
        renewal_artifact_root=renewal_artifact_root,
        availability_staff=availability_staff,
    )


def test_j2_draft_review_and_step_up_finalization(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    flagship: FlagshipReport,
) -> None:
    rerun(
        flagship,
        "J2.review",
        "happy",
        scribe.test_encounter_ai_review,
        renewal_page=renewal_page,
        renewal_base_url=renewal_base_url,
        renewal_artifact_root=renewal_artifact_root,
        availability_staff=availability_staff,
        journey="happy",
    )


def test_j2_prescription_signed_and_released(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    flagship: FlagshipReport,
) -> None:
    rerun(
        flagship,
        "J2.prescription",
        "happy",
        prescribing.test_prescribing_journey,
        renewal_page=renewal_page,
        renewal_base_url=renewal_base_url,
        renewal_artifact_root=renewal_artifact_root,
        availability_staff=availability_staff,
        width=1280,
    )


def test_j2_card_payment_pays_only_on_a_sealed_receipt(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    flagship: FlagshipReport,
) -> None:
    rerun(
        flagship,
        "J2.payment",
        "adversarial",
        psp.test_recorded_psp_instructions_never_pay_until_a_sealed_receipt,
        renewal_page=renewal_page,
        renewal_base_url=renewal_base_url,
        renewal_artifact_root=renewal_artifact_root,
        availability_staff=availability_staff,
        case=("card", 375, False),
    )


def test_j2_approved_follow_up_tasks(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    care_staff: dict[str, str],
    flagship: FlagshipReport,
) -> None:
    # Other journey steps configure other AI purposes; restore the care one.
    assert care.fixture(care_staff, "configure") == {"synthetic": True}
    rerun(
        flagship,
        "J2.follow-up",
        "happy",
        care.test_clinician_request_and_staff_bundle_approval,
        renewal_page=renewal_page,
        renewal_base_url=renewal_base_url,
        renewal_artifact_root=renewal_artifact_root,
        care_staff=care_staff,
    )


def test_j2_invalid_follow_up_item_is_refused(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    care_staff: dict[str, str],
    flagship: FlagshipReport,
) -> None:
    # Other journey steps configure other AI purposes; restore the care one.
    assert care.fixture(care_staff, "configure") == {"synthetic": True}
    rerun(
        flagship,
        "J2.follow-up",
        "failure",
        care.test_one_invalid_item_shows_an_item_level_refusal,
        renewal_page=renewal_page,
        renewal_base_url=renewal_base_url,
        renewal_artifact_root=renewal_artifact_root,
        care_staff=care_staff,
    )


# Keep renewal_page after the three spine tests: each opens its own Playwright
# session and cannot run inside the session-scoped browser's event loop.
@pytest.mark.parametrize("background", [False, True])
def test_registration_survives_collection(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    *,
    background: bool,
) -> None:
    browser = renewal_page.context.browser
    assert browser is not None
    with browser.new_context() as context:
        page = context.new_page()
        _sign_in_receptionist(page, renewal_base_url, availability_staff)
        assert settle_service_worker(page) == "activated"
        goto_settled(page, renewal_base_url + "/auth/login/")
        if background:
            sibling = context.new_page()
            sibling.bring_to_front()
            with expect_document(page) as reloaded:
                page.evaluate("() => location.reload()")
                # Consume the load before the helper's exit settles the new page.
                assert reloaded.value is not None
                active = page.evaluate(
                    "async () => (await navigator.serviceWorker.ready).active.state"
                )
                assert active == "activated"
                # A sibling finishes work while the reloaded page is unattended.
                goto_settled(sibling, renewal_base_url + "/auth/login/")
                sibling.close()
                page.request_gc()
        else:
            assert settle_service_worker(page) == "activated"
            page.request_gc()
        assert settle_service_worker(page) == "activated"
