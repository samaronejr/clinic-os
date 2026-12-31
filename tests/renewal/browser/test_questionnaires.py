"""Real patient draft/resume/submit and clinical inspection through clinic_app."""

from __future__ import annotations

import hashlib
import json
import secrets
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING
from uuid import uuid4

import psycopg
import pytest
from playwright.sync_api import expect
from psycopg.types.json import Jsonb

from renewal.browser._disclosure import open_form
from renewal.browser._fixture_secrets import new_access_code
from renewal.browser._navigation import (
    click_to_navigate,
    expect_document,
    goto_settled,
    reload_settled,
)
from renewal.browser._page_wait import await_autofocus, click_when_hittable, evaluate_js
from renewal.browser._protected import decrypt, encrypt
from renewal.browser.a11y_support import check_page
from renewal.browser.engines import (
    full_page_screenshot,
    new_context,
    selected_engine,
)
from renewal.browser.test_availability import (
    _sign_in_physician,
    _sign_in_receptionist,
    availability_staff,
)
from renewal.browser.test_patient_access import _redeem, _width

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from playwright.sync_api import Dialog, Page, Route

QUESTIONS = [
    {
        "id": "q_text",
        "label": "Informações para a consulta",
        "type": "text",
        "required": True,
        "max_length": 40,
        "options": [],
    },
    {
        "id": "q_choice",
        "label": "Preferência de contato",
        "type": "selection",
        "required": True,
        "max_length": 20,
        "options": ["Telefone", "Mensagem"],
    },
    {
        "id": "q_bool",
        "label": "Deseja conversar?",
        "type": "boolean",
        "required": True,
        "max_length": 5,
        "options": [],
    },
]
PRIVATE = "Informação sintética privada"
LONG_ANSWER = "A" * 4000
LONG_QUESTIONS: list[dict[str, object]] = [
    {
        "id": f"q_long_{index}",
        "label": "L" * 200 if index == 0 else f"Pergunta sintética {index + 1}",
        "type": "text",
        "required": True,
        "max_length": 4000,
        "options": [],
    }
    for index in range(40)
]
# Revision one, one confirmed save per question (the last is explicit).
LONG_DRAFT = 1 + len(LONG_QUESTIONS)
__all__ = ("availability_staff",)


def _seed(
    staff: dict[str, str],
    *,
    questions: list[dict[str, object]] | dict[str, object] | None = None,
    title: str = "Pré-consulta sintética",
) -> dict[str, str]:
    values = {
        key: str(uuid4())
        for key in ("patient", "enrollment", "template", "response", "grant")
    }
    values["code"] = new_access_code()
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant', %s, true)", [staff["organization"]]
        )
        conn.execute(
            "INSERT INTO clinic_app.intake_patient "
            "(id,organization_id,full_name,birth_date,created_at) "
            "VALUES (%s,%s,%s,%s,now())",
            [
                values["patient"],
                staff["organization"],
                encrypt(
                    conn,
                    "intake.patient.full_name",
                    "Paciente Sintético Questionário".encode(),
                ),
                encrypt(conn, "intake.patient.birth_date", b"1990-01-01"),
            ],
        )
        conn.execute(
            "INSERT INTO clinic_app.intake_patientclinicenrollment "
            "(id,organization_id,clinic_id,patient_id,idempotency_key,"
            "create_fingerprint,created_at) VALUES (%s,%s,%s,%s,%s,%s,now())",
            [
                values["enrollment"],
                staff["organization"],
                staff["clinic_a"],
                values["patient"],
                str(uuid4()),
                secrets.token_bytes(32),
            ],
        )
        conn.execute(
            "INSERT INTO clinic_app.intake_questionnairetemplate "
            "(id,organization_id,clinic_id,key,version,title,questions,created_at) "
            "VALUES (%s,%s,%s,%s,1,%s,%s,now())",
            [
                values["template"],
                staff["organization"],
                staff["clinic_a"],
                values["template"],
                title,
                Jsonb(QUESTIONS if questions is None else questions),
            ],
        )
        # The response guard admits only an empty initial draft: answers and
        # reopen_reason stay NULL until the patient session writes envelopes.
        conn.execute(
            "INSERT INTO clinic_app.intake_questionnaireresponse "
            "(id,organization_id,clinic_id,patient_id,enrollment_id,template_id,"
            "state,revision,restricted_from_delegates,created_at,updated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,'draft',1,true,now(),now())",
            [
                values["response"],
                staff["organization"],
                staff["clinic_a"],
                values["patient"],
                values["enrollment"],
                values["template"],
            ],
        )
        conn.execute(
            "INSERT INTO clinic_app.intake_patientaccessgrant "
            "(id,organization_id,clinic_id,patient_id,enrollment_id,issued_by_id,"
            "issued_by_label,secret_hash,operations,expires_at,created_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,'Synthetic',%s,"
            "ARRAY['enrollment_view','questionnaires'],"
            "now()+interval '24 hours',now())",
            [
                values["grant"],
                staff["organization"],
                staff["clinic_a"],
                values["patient"],
                values["enrollment"],
                staff["receptionist_id"],
                hashlib.sha256(values["code"].encode()).digest(),
            ],
        )
    return values


@pytest.fixture
def draft_page(renewal_page: Page) -> Iterator[Page]:
    browser = renewal_page.context.browser
    assert browser is not None
    with browser.new_context(service_workers="block", locale="pt-BR") as context:
        yield context.new_page()


def _stored_answer(staff: dict[str, str], data: dict[str, str]) -> tuple[int, str, str]:
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant',%s,true)", [staff["organization"]]
        )
        row = conn.execute(
            "SELECT revision,state,answers "
            "FROM clinic_app.intake_questionnaireresponse "
            "WHERE id=%s",
            [data["response"]],
        ).fetchone()
        assert row is not None
        raw = decrypt(conn, "intake.questionnaireresponse.answers", row[2])
        return row[0], row[1], json.loads(raw)["q_text"] if raw else ""


def _expire_patient(staff: dict[str, str], data: dict[str, str]) -> None:
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant',%s,true)", [staff["organization"]]
        )
        expired = conn.execute(
            "UPDATE clinic_app.intake_patientsession "
            "SET created_at=now()-interval '31 minutes', "
            "idle_expires_at=now()-interval '1 minute' WHERE patient_id=%s",
            [data["patient"]],
        )
        assert expired.rowcount == 1


@pytest.mark.parametrize("action", ["save", "submit"])
@pytest.mark.parametrize("ending", ["expired", "offline"])
def test_keep_text_explicit(
    draft_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    action: str,
    ending: str,
) -> None:
    page, base, staff = draft_page, renewal_base_url, availability_staff
    data = _seed(staff, questions=QUESTIONS[:1])
    _redeem(page, base, staff["clinic_a"], data["code"])
    path = base + "/patient/questionnaires/"
    goto_settled(page, path)
    _press(page, "open")
    answer = page.locator("#id_q_text")
    answer.fill(PRIVATE)
    if ending == "expired":
        _expire_patient(staff, data)
    else:
        page.route(path, lambda route: route.abort(), times=1)
    button = page.locator(f'button[value="{action}"]')
    with page.expect_request(lambda req: req.method == "POST") as attempt:
        button.click()
    assert _stored_answer(staff, data) == (1, "draft", "")
    sent = attempt.value.post_data_json
    assert sent is not None
    assert sent["action"] == action
    assert sent["revision"] == "1"
    if ending == "expired":
        expect(page.get_by_text("Sua sessão terminou", exact=False)).to_be_visible()
        expect(page.get_by_role("textbox")).to_have_value(PRIVATE)
        return
    expect(page.get_by_role("alert")).to_contain_text("Sem conexão")
    expect(answer).to_have_value(PRIVATE)
    expect(answer).to_be_editable()
    page.route(path, lambda route: route.fulfill(status=503), times=1)
    with page.expect_request(lambda req: req.method == "POST") as retry:
        button.click()
    assert retry.value.post_data_json == sent
    assert _stored_answer(staff, data) == (1, "draft", "")
    expect(page.get_by_role("alert")).to_contain_text("sem enviar duas vezes")
    expect(answer).to_have_value(PRIVATE)
    expect(answer).to_be_editable()
    button.click()
    state = "draft" if action == "save" else "submitted"
    expect(page.locator("[data-revision]")).to_have_text("2")
    assert _stored_answer(staff, data) == (2, state, PRIVATE)


@pytest.mark.parametrize("stale", [False, True])
def test_keep_text_refusal(
    draft_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    *,
    stale: bool,
) -> None:
    page, base, staff = draft_page, renewal_base_url, availability_staff
    second = {**QUESTIONS[0], "id": "q_more", "label": "Outra resposta"}
    data = _seed(staff, questions=[QUESTIONS[0], second])
    _redeem(page, base, staff["clinic_a"], data["code"])
    path = base + "/patient/questionnaires/"
    goto_settled(page, path)
    _press(page, "open")
    if stale:
        peer = page.context.new_page()
        goto_settled(peer, path)
        _press(peer, "open")
        peer.locator("#id_q_text").fill("Outro aparelho")
        peer.locator('button[value="save"]').click()
        expect(peer.locator("[data-revision]")).to_have_text("2")
        peer.close()
    answer = page.locator("#id_q_text")
    answer.fill(PRIVATE)
    action = "save" if stale else "submit"
    page.locator(f'button[value="{action}"]').click()
    expect(page.get_by_role("alert")).to_be_visible()
    warnings: list[str] = []

    def dismiss(dialog: Dialog) -> None:
        warnings.append(dialog.type)
        dialog.dismiss()

    page.on("dialog", dismiss)
    page.locator("[data-portal-back-link]").click()
    assert _stored_answer(staff, data) == (
        (2, "draft", "Outro aparelho") if stale else (1, "draft", "")
    )
    assert warnings == ["beforeunload"]
    expect(answer).to_have_value(PRIVATE)
    _expire_patient(staff, data)
    if not stale:
        page.locator("#id_q_more").fill("Segunda resposta")
    page.locator(f'button[value="{action}"]').click()
    expect(page.get_by_text("Sua sessão terminou", exact=False)).to_be_visible()
    assert _stored_answer(staff, data) == (
        (2, "draft", "Outro aparelho") if stale else (1, "draft", "")
    )
    copies = page.get_by_role("textbox")
    expect(copies).to_have_count(1 if stale else 2)
    expect(copies.first).to_have_value(PRIVATE)
    if not stale:
        expect(copies.last).to_have_value("Segunda resposta")


def test_hide_saves_the_focused_answer_and_resumes_the_same_draft(
    draft_page: Page, renewal_base_url: str, availability_staff: dict[str, str]
) -> None:
    page, staff = draft_page, availability_staff
    data = _seed(staff)
    _redeem(page, renewal_base_url, staff["clinic_a"], data["code"])
    goto_settled(page, renewal_base_url + "/patient/questionnaires/")
    _press(page, "open")
    answer = page.locator("#id_q_text")
    answer.fill(PRIVATE)
    expect(answer).to_be_focused()
    page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide'))")
    expect(page.locator("[data-revision]")).to_have_text("2")
    assert _stored_answer(staff, data) == (2, "draft", PRIVATE)
    answer.fill("Continuação")
    page.keyboard.press("Tab")
    expect(page.locator("[data-revision]")).to_have_text("3")
    assert _stored_answer(staff, data) == (3, "draft", "Continuação")


def _await_revision(staff: dict[str, str], data: dict[str, str], revision: int) -> None:
    """The page that sends this save is gone, so only the database can tell."""
    deadline = monotonic() + 10
    while _stored_answer(staff, data)[0] < revision:
        assert monotonic() < deadline, "the leaving page never saved"


def _expect_later_words_kept(
    page: Page, staff: dict[str, str], data: dict[str, str]
) -> None:
    """One save behind: the words stay to be copied, and a link leads on."""
    answer = page.locator("#id_q_text")
    expect(answer).to_have_value("Continuação")
    page.keyboard.press("Tab")
    title = page.get_by_role("heading", name="Este formulário mudou.", exact=False)
    expect(title).to_be_visible()
    expect(page.get_by_role("textbox")).to_have_value("Continuação")
    expect(page.get_by_text("novo código", exact=False)).to_have_count(0)
    expect(page.get_by_role("link")).to_have_count(1)
    assert _stored_answer(staff, data) == (2, "draft", PRIVATE)
    click_to_navigate(page.get_by_role("link", name="Continuar formulário"))
    _press(page, "open")
    expect(answer).to_have_value(PRIVATE)


def test_a_save_whose_reply_was_lost_never_traps_later_words(
    draft_page: Page, renewal_base_url: str, availability_staff: dict[str, str]
) -> None:
    page, staff = draft_page, availability_staff
    data = _seed(staff)
    _redeem(page, renewal_base_url, staff["clinic_a"], data["code"])
    path = renewal_base_url + "/patient/questionnaires/"
    goto_settled(page, path)
    _press(page, "open")
    answer = page.locator("#id_q_text")
    answer.fill(PRIVATE)

    def lose(route: Route) -> None:
        assert route.fetch().ok
        route.abort()

    page.route(path, lose, times=1)
    page.keyboard.press("Tab")
    expect(page.get_by_text("Sem conexão", exact=False)).to_be_visible()
    answer.fill("Continuação")
    _expect_later_words_kept(page, staff, data)


@pytest.mark.parametrize(
    "typed",
    # Only WebKit opens the same form again; the others show the current list.
    [False, True] if selected_engine() == "webkit" else [False],
)
def test_a_reload_reads_the_answer_that_the_old_page_was_still_saving(
    draft_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    *,
    typed: bool,
) -> None:
    page, staff = draft_page, availability_staff
    data = _seed(staff)
    _redeem(page, renewal_base_url, staff["clinic_a"], data["code"])
    path = renewal_base_url + "/patient/questionnaires/"
    goto_settled(page, path)
    _press(page, "open")
    answer = page.locator("#id_q_text")
    answer.fill(PRIVATE)
    held: list[Route] = []

    def after_the_save(route: Route) -> None:
        """Order the new page's own question behind the old page's save."""
        request = route.request
        if request.is_navigation_request() or "x-draft-save" in request.headers:
            route.continue_()
        elif typed:
            held.append(route)
        else:
            _await_revision(staff, data, 2)
            route.continue_()

    page.on("dialog", lambda dialog: dialog.accept())
    page.route(path, after_the_save)
    reload_settled(page)
    _await_revision(staff, data, 2)
    if selected_engine() != "webkit":
        _press(page, "open")
    if typed:
        answer.fill("Continuação")
        with page.expect_request_finished(lambda request: request.url == path):
            held[0].continue_()
        _expect_later_words_kept(page, staff, data)
        return
    expect(page.locator("[data-revision]")).to_have_text("2")
    expect(answer).to_have_value(PRIVATE)
    answer.fill("Continuação")
    page.keyboard.press("Tab")
    expect(page.locator("[data-revision]")).to_have_text("3")
    assert _stored_answer(staff, data) == (3, "draft", "Continuação")


def test_keep_text_on_portal_return(
    draft_page: Page, renewal_base_url: str, availability_staff: dict[str, str]
) -> None:
    page, base, staff = draft_page, renewal_base_url, availability_staff
    data = _seed(staff)
    _redeem(page, base, staff["clinic_a"], data["code"])
    path = base + "/patient/questionnaires/"
    goto_settled(page, path)
    _press(page, "open")
    answer = page.locator("#id_q_text")
    answer.fill(PRIVATE)
    click_to_navigate(page.locator("[data-portal-back-link]"))
    goto_settled(page, path)
    _press(page, "open")
    expect(answer).to_have_value(PRIVATE)
    answer.fill("Resposta atualizada")
    page.keyboard.press("Tab")
    expect(page.get_by_text("Rascunho salvo", exact=True)).to_be_visible()
    code = new_access_code()
    _expire_patient(staff, data)
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant',%s,true)", [staff["organization"]]
        )
        conn.execute(
            "INSERT INTO clinic_app.intake_patientaccessgrant "
            "(id,organization_id,clinic_id,patient_id,enrollment_id,issued_by_id,"
            "issued_by_label,secret_hash,operations,expires_at,created_at) "
            "SELECT %s,organization_id,clinic_id,patient_id,enrollment_id,issued_by_id,"
            "issued_by_label,%s,operations,expires_at,now() "
            "FROM clinic_app.intake_patientaccessgrant WHERE id=%s",
            [uuid4(), hashlib.sha256(code.encode()).digest(), data["grant"]],
        )
    answer.fill("Edição sem confirmação")
    page.keyboard.press("Tab")
    expect(page.get_by_text("Sua sessão terminou", exact=False)).to_be_visible()
    expect(page.locator("textarea")).to_have_value("Edição sem confirmação")
    other = page.context.new_page()
    _redeem(other, base, staff["clinic_a"], code)
    goto_settled(other, path)
    _press(other, "open")
    expect(other.locator("#id_q_text")).to_have_value("Resposta atualizada")


def test_keep_text_warns_only_for_an_unsaved_answer(
    draft_page: Page, renewal_base_url: str, availability_staff: dict[str, str]
) -> None:
    page, base, staff = draft_page, renewal_base_url, availability_staff
    data = _seed(staff)
    _redeem(page, base, staff["clinic_a"], data["code"])
    path = base + "/patient/questionnaires/"
    goto_settled(page, path)
    _press(page, "open")
    answer = page.locator("#id_q_text")
    answer.fill(PRIVATE)
    page.route(path, lambda route: route.abort())
    page.keyboard.press("Tab")
    expect(page.get_by_text("Sem conexão", exact=False)).to_be_visible()
    back = page.locator("[data-portal-back-link]")
    page.once("dialog", lambda dialog: dialog.dismiss())
    with page.expect_event("dialog") as warning:
        back.click()
    assert warning.value.type == "beforeunload"
    expect(answer).to_have_value(PRIVATE)
    page.unroute(path)
    answer.fill("")
    warnings: list[str] = []

    def dismiss(dialog: Dialog) -> None:
        warnings.append(dialog.type)
        dialog.dismiss()

    page.on("dialog", dismiss)
    click_to_navigate(back)
    assert not warnings


def test_shared_javascript_branching_vectors(
    renewal_page: Page,
    renewal_base_url: str,
) -> None:
    vectors = json.loads(
        (
            Path(__file__).resolve().parents[2]
            / "fixtures/questionnaire-branching-vectors.json"
        ).read_text()
    )
    goto_settled(renewal_page, renewal_base_url + "/")
    renewal_page.add_script_tag(
        url=renewal_base_url + "/static/js/questionnaire-branching.js"
    )
    actual = renewal_page.evaluate(
        "vectors => vectors.cases.map(test => "
        "ClinicQuestionnaires.visibleQuestions(vectors.definition, test.answers))",
        vectors,
    )
    assert actual == [case["visible"] for case in vectors["cases"]]


@pytest.mark.parametrize(
    "display", [(1280, "light"), (375, "light"), (1280, "dark"), (375, "dark")]
)
def test_branch_reveals_after_yes_and_server_discards_hidden_values(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    display: tuple[int, str],
) -> None:
    width, theme = display
    questions = [
        {**QUESTIONS[2], "required": False},
        {
            **QUESTIONS[0],
            "id": "q_follow",
            "label": "Pergunta sintética de acompanhamento",
        },
    ]
    definition: dict[str, object] = {
        "schema_version": 2,
        "state": "published",
        "questions": questions,
        "rules": [
            {
                "when": {"question": "q_bool", "op": "eq", "value": True},
                "show": ["q_follow"],
            }
        ],
    }
    data = _seed(availability_staff, questions=definition)
    browser = renewal_page.context.browser
    assert browser is not None
    with browser.new_context(locale="pt-BR") as access:
        page = access.new_page()
        _redeem(page, renewal_base_url, availability_staff["clinic_a"], data["code"])
        state = access.storage_state()
    record = width == 1280 and theme == "light"
    context = browser.new_context(
        locale="pt-BR",
        viewport={"width": width, "height": 900},
        reduced_motion="reduce",
        storage_state=state,
        record_video_dir=str(renewal_artifact_root / "branch-recording")
        if record
        else None,
    )
    page = context.new_page()
    video = page.video
    try:
        goto_settled(page, renewal_base_url + "/patient/questionnaires/")
        _press(page, "open")
        page.locator("html").evaluate(
            "(el, theme) => { el.dataset.theme = theme; }", theme
        )
        expect(page.locator("#id_q_follow")).to_be_hidden()
        _capture(page, renewal_artifact_root, f"branch-hidden-{theme}", width)
        page.locator("#id_q_bool").select_option("True")
        expect(page.locator("#id_q_follow")).to_be_visible()
        assert page.locator("#id_q_follow").input_value() == ""
        _capture(page, renewal_artifact_root, f"branch-shown-{theme}", width)
        check_page(
            page,
            renewal_base_url,
            renewal_artifact_root,
            f"branch-shown-{theme}-{width}",
        )
        _press(page, "submit")
        expect(page.get_by_role("alert")).to_be_visible()
        _capture(page, renewal_artifact_root, f"branch-required-{theme}", width)
        page.locator("#id_q_follow").fill("Resposta sintética")
        page.locator("#id_q_bool").select_option("False")
        expect(page.locator("#id_q_follow")).to_be_hidden()
        _press(page, "submit")
        expect(page.locator("[data-state]")).to_have_attribute(
            "data-state", "submitted"
        )
        _capture(page, renewal_artifact_root, f"branch-submitted-{theme}", width)
    finally:
        context.close()
    if record:
        assert video is not None
        video.save_as(renewal_artifact_root / "branch.webm")


NUMBER_AFTER_YES: dict[str, object] = {
    "schema_version": 2,
    "state": "published",
    "questions": [
        {**QUESTIONS[2], "required": False},
        {
            "id": "q_number",
            "label": "Quantidade sintética",
            "type": "number",
            "required": False,
            "max_length": 20,
            "options": [],
        },
    ],
    "rules": [
        {
            "when": {"question": "q_bool", "op": "eq", "value": True},
            "show": ["q_number"],
        }
    ],
}
TOO_LARGE = "99999999999999999"


@pytest.mark.parametrize("width", [1280, 320])
def test_summary_links_follow_the_questions_that_are_shown(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
    width: int,
) -> None:
    data = _seed(availability_staff, questions=NUMBER_AFTER_YES)
    browser = renewal_page.context.browser
    assert browser is not None
    with browser.new_context(
        locale="pt-BR", viewport={"width": width, "height": 900}
    ) as context:
        page = context.new_page()
        _redeem(page, renewal_base_url, availability_staff["clinic_a"], data["code"])
        goto_settled(page, renewal_base_url + "/patient/questionnaires/")
        _press(page, "open")
        answer, number = page.locator("#id_q_bool"), page.locator("#id_q_number")
        answer.select_option("True")
        number.fill(TOO_LARGE)
        _press(page, "save")

        summary = page.locator("[data-focus-error]")
        link = summary.get_by_role("link")
        link.click()
        expect(number).to_be_focused()

        # The answer that asked for the number changes, and changes back.
        answer.select_option("False")
        expect(number).to_be_hidden()
        expect(link).to_have_count(0)
        expect(summary.get_by_text("As alterações ainda não foram")).to_be_visible()
        answer.select_option("True")
        link.click()
        expect(number).to_be_focused()


def test_summary_without_javascript_names_a_hidden_answer_without_a_link(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    data = _seed(availability_staff, questions=NUMBER_AFTER_YES)
    browser = renewal_page.context.browser
    assert browser is not None
    with browser.new_context(locale="pt-BR", java_script_enabled=False) as context:
        page = context.new_page()
        _redeem(page, renewal_base_url, availability_staff["clinic_a"], data["code"])
        goto_settled(page, renewal_base_url + "/patient/questionnaires/")
        _press(page, "open")
        page.locator("#id_q_bool").select_option("True")
        _press(page, "save")
        page.locator("#id_q_number").fill(TOO_LARGE)
        page.locator("#id_q_bool").select_option("False")
        _press(page, "save")

        summary = page.locator("[data-focus-error]")
        await_autofocus(summary)
        expect(page.locator("#id_q_number")).to_be_hidden()
        expect(summary.get_by_role("link")).to_have_count(0)
        plain = summary.locator("noscript p")
        expect(plain).to_be_visible()
        expect(plain).to_contain_text("Quantidade sintética")


def test_branching_native_form_reveals_after_save(
    renewal_page: Page,
    renewal_base_url: str,
    availability_staff: dict[str, str],
) -> None:
    data = _seed(
        availability_staff,
        questions={
            "schema_version": 2,
            "state": "published",
            "questions": [QUESTIONS[2], QUESTIONS[0]],
            "rules": [
                {
                    "when": {"question": "q_bool", "op": "eq", "value": True},
                    "show": ["q_text"],
                }
            ],
        },
    )
    browser = renewal_page.context.browser
    assert browser is not None
    with browser.new_context(locale="pt-BR", java_script_enabled=False) as context:
        page = context.new_page()
        _redeem(page, renewal_base_url, availability_staff["clinic_a"], data["code"])
        goto_settled(page, renewal_base_url + "/patient/questionnaires/")
        _press(page, "open")
        expect(page.locator("#id_q_text")).to_be_hidden()
        page.locator("#id_q_bool").select_option("True")
        _press(page, "save")
        expect(page.locator("#id_q_text")).to_be_visible()
        page.locator("#id_q_text").fill("Resposta sintética")
        _press(page, "submit")
        expect(page.locator("[data-state]")).to_have_attribute(
            "data-state", "submitted"
        )


def test_malformed_branch_is_rejected_at_native_publication(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff = availability_staff
    with psycopg.connect(staff["dsn"]) as connection:
        connection.execute(
            "SELECT set_config('app.current_tenant',%s,true)", [staff["organization"]]
        )
        connection.execute(
            "INSERT INTO clinic_app.identity_userclinicrole "
            "(id,user_id,organization_id,clinic_id,role,workflow_bundle_version) "
            "VALUES (%s,%s,%s,%s,'clinic_admin',1)",
            [
                str(uuid4()),
                staff["physician_a_id"],
                staff["organization"],
                staff["clinic_a"],
            ],
        )
    _sign_in_physician(renewal_page, renewal_base_url, staff)
    goto_settled(
        renewal_page, f"{renewal_base_url}/clinics/{staff['clinic_a']}/settings/"
    )
    form = open_form(renewal_page.locator('[data-settings-form="questionnaire"]'))
    form.locator('[name="key"]').fill("branching-qa")
    form.locator('[name="title"]').fill("Ramificação sintética")
    form.locator('[name="q1_label"]').fill("Pergunta sintética")
    form.locator('[name="q1_type"]').select_option("text")
    form.locator('[name="q2_label"]').fill("Acompanhamento sintético")
    form.locator('[name="q2_type"]').select_option("text")
    form.locator('[name="q2_when_question"]').select_option("1")
    form.locator('[name="q2_when_op"]').select_option("eq")
    form.locator('[name="q2_when_value"]').fill("{{normal()}}")
    with renewal_page.expect_response(
        lambda response: response.request.method == "POST"
    ) as rejected:
        _press(renewal_page, "questionnaire")
    assert rejected.value.status == 400
    expect(form.locator(".errorlist")).to_be_visible()
    assert (
        renewal_page.locator("[data-questionnaire-version]")
        .filter(has_text="branching-qa")
        .count()
        == 0
    )
    for width in (1280, 375):
        renewal_page.set_viewport_size({"width": width, "height": 900})
        _capture(renewal_page, renewal_artifact_root, "branch-publish-rejected", width)
    form.locator('[name="q2_when_value"]').fill("sim")
    _press(renewal_page, "questionnaire")
    open_form(form)
    expect(
        renewal_page.locator("[data-questionnaire-version]").filter(
            has_text="branching-qa"
        )
    ).to_be_visible()
    for width in (1280, 375):
        renewal_page.set_viewport_size({"width": width, "height": 900})
        _capture(renewal_page, renewal_artifact_root, "branch-published", width)


def _assign_another_response(staff: dict[str, str], source: dict[str, str]) -> str:
    target = str(uuid4())
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant',%s,true)", [staff["organization"]]
        )
        conn.execute(
            "INSERT INTO clinic_app.intake_questionnaireresponse "
            "(id,organization_id,clinic_id,patient_id,enrollment_id,template_id,"
            "state,revision,restricted_from_delegates,created_at,updated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,'draft',1,true,now(),now())",
            [
                target,
                staff["organization"],
                staff["clinic_a"],
                source["patient"],
                source["enrollment"],
                source["template"],
            ],
        )
    return target


def test_carried_answers_are_flagged_for_patient_and_physician(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    staff = availability_staff
    definition = json.loads(
        (
            Path(__file__).resolve().parents[2]
            / "fixtures/questionnaire-branching-vectors.json"
        ).read_text()
    )["definition"]
    source = _seed(staff, questions=definition)
    browser = renewal_page.context.browser
    assert browser is not None
    with browser.new_context(locale="pt-BR") as patient_context:
        page = patient_context.new_page()
        _redeem(page, renewal_base_url, staff["clinic_a"], source["code"])
        goto_settled(page, renewal_base_url + "/patient/questionnaires/")
        _press(page, "open")
        page.locator("#id_q_bool").select_option("False")
        _press(page, "submit")
        target = _assign_another_response(staff, source)
        goto_settled(page, renewal_base_url + "/patient/questionnaires/")
        row = page.locator("form").filter(
            has=page.locator(f'input[name="response_id"][value="{target}"]')
        )
        click_to_navigate(row.locator('button[value="open"]'))
        stale = patient_context.new_page()
        goto_settled(stale, renewal_base_url + "/patient/questionnaires/")
        stale_row = stale.locator("form").filter(
            has=stale.locator(f'input[name="response_id"][value="{target}"]')
        )
        click_to_navigate(stale_row.locator('button[value="open"]'))
        _press(page, "carry")
        expect(page.locator('[name="confirm_q_bool"]')).to_be_visible()
        _capture(page, renewal_artifact_root, "carry-unverified-patient", 1280)
        with stale.expect_response(
            lambda response: response.request.method == "POST"
        ) as refused:
            _press(stale, "carry")
        assert refused.value.status == 200
        expect(stale.locator("[data-carry-refused]")).to_be_visible()
        expect(stale.locator('[name="revision"]')).to_have_value("2")
        expect(stale.locator("#id_q_bool")).to_have_value("False")
        _capture(stale, renewal_artifact_root, "carry-stale-refused", 1280)
        with browser.new_context(locale="pt-BR") as clinical_context:
            clinical = clinical_context.new_page()
            _sign_in_physician(clinical, renewal_base_url, staff)
            goto_settled(
                clinical,
                f"{renewal_base_url}/intake/clinics/{staff['clinic_a']}/questionnaires/",
            )
            clinical.locator("#enrollment-id").fill(source["enrollment"])
            _press(clinical, "status")
            row = clinical.locator("form").filter(
                has=clinical.locator(f'input[name="response_id"][value="{target}"]')
            )
            click_to_navigate(row.locator('button[value="inspect"]'))
            expect(clinical.locator('[data-unverified="true"]')).to_have_count(1)
            _capture(
                clinical, renewal_artifact_root, "carry-unverified-clinician", 1280
            )
        _press(page, "submit")
        expect(page.get_by_role("alert")).to_be_visible()
        page.locator('[name="confirm_q_bool"]').check()
        _press(page, "submit")
        expect(page.locator("[data-template-version]")).to_have_attribute(
            "data-state", "submitted"
        )


def _capture(page: Page, root: Path, state: str, width: int) -> None:
    folder = root / "questionnaires"
    folder.mkdir(exist_ok=True, mode=0o700)
    full_page_screenshot(page, folder / f"{state}-{width}.png")
    assert evaluate_js(page, "document.documentElement.scrollWidth <= innerWidth")


def _press(page: Page, action: str) -> None:
    button = page.locator(f'button[value="{action}"]').first
    if action in {"save", "submit"} and page.evaluate("() => Boolean(window.htmx)"):
        old = page.locator("[data-branching-form]").element_handle()
        assert old is not None
        with expect_document(page, wait_until="boosted_post") as response:
            click_when_hittable(button)
        assert response.value.status == 200
        old.wait_for_element_state("hidden")
        expect(page.locator("body.htmx-settling")).to_have_count(0)
    else:
        click_to_navigate(button, hittable=True)


def _other_patient_denial(
    page: Page,
    base_url: str,
    root: Path,
    staff: dict[str, str],
    data: dict[str, str],
) -> None:
    other = _seed(staff)
    _redeem(page, base_url, staff["clinic_a"], other["code"])
    goto_settled(page, f"{base_url}/patient/questionnaires/")
    page.locator('input[name="response_id"]').evaluate(
        "(el, value) => el.value = value", data["response"]
    )
    with page.expect_response(lambda r: r.request.method == "POST") as denied:
        _press(page, "open")
    assert denied.value.status == 403
    assert PRIVATE not in page.content()
    _capture(page, root, "other-patient-denied", _width(page))


def _staff_journey(
    page: Page,
    base_url: str,
    root: Path,
    staff: dict[str, str],
    data: dict[str, str],
) -> None:
    width = _width(page)
    _sign_in_receptionist(page, base_url, staff)
    staff_url = f"{base_url}/intake/clinics/{staff['clinic_a']}/questionnaires/"
    goto_settled(page, f"{base_url}/intake/clinics/{staff['clinic_a']}/patients/")
    page.locator("#id_q").fill("Paciente Sintético Questionário")
    with page.expect_response(lambda r: r.request.method == "POST"):
        page.locator("#patient-search-form button[type=submit]").click()
    row = page.locator("tr").filter(
        has=page.locator(f'input[value="{data["enrollment"]}"]')
    )
    row.locator("summary", has_text="Mais ações").click()
    expect(row.get_by_role("button", name="Questionários")).to_be_visible()
    _capture(page, root, "reception-patient-search", width)
    click_to_navigate(row.get_by_role("button", name="Questionários"))
    expect(page.locator('[data-state="submitted"]')).to_be_visible()
    assert PRIVATE not in page.content()
    _capture(page, root, "reception-status", width)
    with page.expect_response(lambda r: r.request.method == "POST") as denied:
        _press(page, "inspect")
    assert denied.value.status == 403
    assert PRIVATE not in page.content()
    _capture(page, root, "reception-denied", width)
    _sign_in_physician(page, base_url, staff)
    goto_settled(page, staff_url)
    page.locator("#enrollment-id").fill(data["enrollment"])
    _press(page, "status")
    _press(page, "inspect")
    expect(page.locator("main")).to_contain_text(PRIVATE)
    expect(page.locator("[data-template-version]")).to_have_attribute(
        "data-template-version", "1"
    )
    _capture(page, root, "clinical-inspection", width)
    page.locator("#reopen-reason").fill("Correção solicitada pelo paciente")
    _press(page, "reopen")
    expect(page.locator("[data-template-version]")).to_have_attribute(
        "data-state", "draft"
    )
    _capture(page, root, "clinical-reopened", width)


def _publish_version_two(staff: dict[str, str], data: dict[str, str]) -> None:
    with psycopg.connect(staff["dsn"]) as conn:
        conn.execute(
            "SELECT set_config('app.current_tenant', %s, true)",
            [staff["organization"]],
        )
        conn.execute(
            "INSERT INTO clinic_app.intake_questionnairetemplate "
            "(id,organization_id,clinic_id,key,version,title,questions,created_at) "
            "VALUES (%s,%s,%s,%s,2,'Configuração nova',%s,now())",
            [
                str(uuid4()),
                staff["organization"],
                staff["clinic_a"],
                data["template"],
                Jsonb(QUESTIONS),
            ],
        )


def _publish_and_resume(
    page: Page,
    base_url: str,
    root: Path,
    staff: dict[str, str],
    data: dict[str, str],
) -> None:
    _publish_version_two(staff, data)
    goto_settled(page, f"{base_url}/patient/questionnaires/")
    _press(page, "open")
    expect(page.locator("#id_q_text")).to_have_value(PRIVATE)
    expect(page.locator("[data-template-version]")).to_have_attribute(
        "data-template-version", "1"
    )
    assert "Configuração nova" not in page.content()
    _capture(page, root, "resumed-version-1", _width(page))


@pytest.mark.parametrize("width", [1280, 768, 375])
def test_versioned_patient_and_clinical_journey(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    width: int,
) -> None:
    staff = availability_staff
    data = _seed(staff)
    browser = renewal_page.context.browser
    assert browser is not None
    context = browser.new_context(
        locale="pt-BR",
        viewport={"width": width, "height": 900},
        reduced_motion="reduce",
    )
    page = context.new_page()
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on(
        "console",
        lambda message: (
            errors.append(message.text)
            if message.type == "error" and "403" not in message.text
            else None
        ),
    )
    try:
        _redeem(page, renewal_base_url, staff["clinic_a"], data["code"])
        page.get_by_role("link", name="Questionários antes da consulta").click()
        _capture(page, renewal_artifact_root, "assigned", width)
        _press(page, "open")
        _capture(page, renewal_artifact_root, "empty", width)
        _press(page, "submit")
        expect(page.get_by_role("alert")).to_be_visible()
        _capture(page, renewal_artifact_root, "required-error", width)
        page.locator("#id_q_text").fill(PRIVATE)
        _press(page, "save")
        expect(page.locator('[name="revision"]')).to_have_value("2")
        _capture(page, renewal_artifact_root, "draft-saved", width)
        _publish_and_resume(page, renewal_base_url, renewal_artifact_root, staff, data)
        page.locator("#id_q_text").evaluate(
            "element => element.removeAttribute('maxlength')"
        )
        page.locator("#id_q_text").fill("x" * 41)
        _press(page, "submit")
        expect(page.get_by_role("alert")).to_be_visible()
        _capture(page, renewal_artifact_root, "overlong-error", width)
        page.locator("#id_q_text").fill(PRIVATE)
        page.locator("#id_q_choice").select_option("Mensagem")
        page.locator("#id_q_bool").select_option("False")
        # The same submit button works by keyboard with enhanced transport.
        page.locator('button[value="submit"]').focus()
        with expect_document(page, wait_until="boosted_post"):
            page.keyboard.press("Enter")
        expect(page.locator("[data-template-version]")).to_have_attribute(
            "data-state", "submitted"
        )
        _capture(page, renewal_artifact_root, "submitted", width)
        assert data["response"] not in page.url
        _other_patient_denial(
            page, renewal_base_url, renewal_artifact_root, staff, data
        )
        _staff_journey(page, renewal_base_url, renewal_artifact_root, staff, data)
        page.set_viewport_size({"width": 320, "height": 900})
        page.emulate_media(forced_colors="active")
        _capture(page, renewal_artifact_root, "reflow-forced-colors", width)
        assert not errors
        report = {
            "width": width,
            "console_errors": errors,
            "version_retained": 1,
            "native_keyboard_submit": True,
            "other_patient_http": 403,
            "reception_http": 403,
            "reflow": 320,
            "reduced_motion": True,
            "forced_colors": True,
        }
        (
            renewal_artifact_root
            / "questionnaires"
            / f"accessibility-console-{width}.json"
        ).write_text(json.dumps(report, indent=2) + "\n")
    finally:
        context.close()


def _stale_editor_conflict(
    page: Page,
    other: Page,
    base_url: str,
    capture: Callable[[Page, str], None],
) -> str:
    saved_answer = "Resposta salva na outra aba"
    rejected_answer = "Edição antiga não deve substituir a resposta salva"
    goto_settled(other, f"{base_url}/patient/questionnaires/")
    _press(other, "open")
    expect(other.locator("[data-template-version]")).to_have_attribute(
        "data-template-version", "1"
    )
    other.locator("#id_q_long_39").fill(saved_answer)
    _press(other, "save")
    expect(other.locator('[name="revision"]')).to_have_value(str(LONG_DRAFT + 1))
    page.locator("#id_q_long_39").fill(rejected_answer)
    _press(page, "save")
    expect(page.get_by_role("alert")).to_be_visible()
    expect(page.locator('[name="revision"]')).to_have_value(str(LONG_DRAFT))
    expect(page.locator("#id_q_long_39")).to_have_value(rejected_answer)
    expect(page.locator("[data-template-version]")).to_have_attribute(
        "data-template-version", "1"
    )
    capture(page, "stale-editor-conflict")

    # Recover through the rendered open action, not a DB or DOM reset.
    page.once("dialog", lambda dialog: dialog.accept())
    _press(page, "open")
    expect(page.get_by_role("alert")).to_have_count(0)
    expect(page.locator('[name="revision"]')).to_have_value(str(LONG_DRAFT + 1))
    expect(page.locator("#id_q_long_39")).to_have_value(saved_answer)
    expect(page.locator("#id_q_long_0")).to_have_value(LONG_ANSWER)
    page.locator('button[value="submit"]').focus()
    expect(page.locator('button[value="submit"]')).to_be_focused()
    with expect_document(page, wait_until="boosted_post"):
        page.keyboard.press("Enter")
    expect(page.locator("[data-template-version]")).to_have_attribute(
        "data-state", "submitted"
    )
    capture(page, "stale-editor-recovered-submitted")
    return saved_answer


def _save_long_draft(page: Page) -> None:
    for index in range(40):
        page.locator(f"#id_q_long_{index}").fill(
            LONG_ANSWER if index == 0 else f"Resposta sintética {index + 1}"
        )
        if index < len(LONG_QUESTIONS) - 1:
            page.keyboard.press("Tab")
            expect(page.locator('[name="revision"]')).to_have_value(str(index + 2))
    _press(page, "save")
    expect(page.locator('[name="revision"]')).to_have_value(str(LONG_DRAFT))
    expect(page.locator("#id_q_long_0")).to_have_value(LONG_ANSWER)


@pytest.mark.parametrize(
    "scene", [(width, zoom) for zoom in (1, 2) for width in (375, 768, 1280)]
)
def test_long_content_and_stale_editor_matrix(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
    scene: tuple[int, int],
) -> None:
    """Real concurrent editors, retained schema, and boundary-valid content.

    Match the sibling suites' browser-zoom emulation: halve the CSS viewport
    and double device scale, not CSS transforms or pinch magnification. At
    375px/200%, round down to 187 CSS px (374 device px), conservatively.
    """
    width, zoom = scene
    staff = availability_staff
    data = _seed(staff, questions=LONG_QUESTIONS, title="T" * 160)
    browser = renewal_page.context.browser
    assert browser is not None
    context = new_context(
        browser,
        locale="pt-BR",
        viewport={"width": width // zoom, "height": 900 // zoom},
        device_scale_factor=zoom,
        reduced_motion="reduce",
    )
    errors: list[str] = []
    captures: list[dict[str, object]] = []
    suffix = f"zoom-{zoom * 100}"

    def capture(surface: Page, state: str) -> None:
        metrics: dict[str, int] = surface.evaluate(
            """() => ({
                css_viewport_width: innerWidth,
                device_pixel_ratio: devicePixelRatio,
                scroll_width: document.documentElement.scrollWidth,
                unlabeled_controls: [...document.querySelectorAll(
                    'main textarea, main select, main input:not([type=hidden])'
                )].filter(el => !el.labels.length).length
            })"""
        )
        assert metrics["css_viewport_width"] == width // zoom
        assert metrics["device_pixel_ratio"] == zoom
        assert metrics["unlabeled_controls"] == 0
        _capture(surface, renewal_artifact_root, f"{state}-{suffix}", width)
        captures.append({"path": f"{state}-{suffix}-{width}.png", **metrics})

    def watch(surface: Page) -> None:
        surface.set_default_timeout(20_000)
        surface.on("pageerror", lambda error: errors.append(str(error)))
        surface.on(
            "console",
            lambda message: (
                errors.append(message.text) if message.type == "error" else None
            ),
        )

    try:
        page = context.new_page()
        watch(page)
        _redeem(page, renewal_base_url, staff["clinic_a"], data["code"])
        goto_settled(page, f"{renewal_base_url}/patient/questionnaires/")
        _press(page, "open")
        _save_long_draft(page)
        capture(page, "long-content-draft")

        # Publish a genuinely different three-question schema while v1 is open.
        # Publication alone must NOT invalidate this immutable assignment.
        _publish_version_two(staff, data)
        other = context.new_page()
        watch(other)
        saved_answer = _stale_editor_conflict(page, other, renewal_base_url, capture)

        _sign_in_physician(page, renewal_base_url, staff)
        goto_settled(
            page,
            f"{renewal_base_url}/intake/clinics/{staff['clinic_a']}/questionnaires/",
        )
        page.locator("#enrollment-id").fill(data["enrollment"])
        _press(page, "status")
        _press(page, "inspect")
        expect(page.locator("[data-template-version]")).to_have_attribute(
            "data-template-version", "1"
        )
        expect(page.locator("dd")).to_have_text(
            [LONG_ANSWER]
            + [f"Resposta sintética {index + 1}" for index in range(1, 39)]
            + [saved_answer]
        )
        capture(page, "long-content-clinical")
        assert not errors, errors
        report = {
            "window_width": width,
            "zoom_percent": zoom * 100,
            "zoom_method": "CSS viewport divided by zoom; device scale equals zoom",
            "question_count": 40,
            "unbroken_title_length": 160,
            "unbroken_label_length": 200,
            "unbroken_answer_length": len(LONG_ANSWER),
            "published_version": 2,
            "retained_version": 1,
            "stale_revision": LONG_DRAFT,
            "recovered_revision": LONG_DRAFT + 1,
            "keyboard_submission": True,
            "concurrent_answer_preserved": True,
            "console_errors": errors,
            "captures": captures,
        }
        (
            renewal_artifact_root
            / "questionnaires"
            / f"matrix-accessibility-console-{suffix}-{width}.json"
        ).write_text(json.dumps(report, indent=2) + "\n")
    finally:
        context.close()


def test_native_questionnaire_without_javascript(
    renewal_page: Page,
    renewal_base_url: str,
    renewal_artifact_root: Path,
    availability_staff: dict[str, str],
) -> None:
    data = _seed(availability_staff)
    browser = renewal_page.context.browser
    assert browser is not None
    context = browser.new_context(
        java_script_enabled=False,
        locale="pt-BR",
        viewport={"width": 375, "height": 900},
    )
    try:
        page = context.new_page()
        _redeem(page, renewal_base_url, availability_staff["clinic_a"], data["code"])
        page.get_by_role("link", name="Questionários antes da consulta").click()
        _press(page, "open")
        page.locator("#id_q_text").fill(PRIVATE)
        _press(page, "save")
        expect(page.locator('[name="revision"]')).to_have_value("2")
        goto_settled(page, f"{renewal_base_url}/patient/questionnaires/")
        _press(page, "open")
        expect(page.locator("#id_q_text")).to_have_value(PRIVATE)
        page.locator("#id_q_choice").select_option("Telefone")
        page.locator("#id_q_bool").select_option("True")
        _press(page, "submit")
        expect(page.locator("[data-template-version]")).to_have_attribute(
            "data-state", "submitted"
        )
        _capture(page, renewal_artifact_root, "native-no-javascript", 375)
    finally:
        context.close()
