from __future__ import annotations

import re
from typing import TYPE_CHECKING

import pytest
from apps.identity.models import Organization, User
from apps.identity.stepup import STEP_UP_INTENT_SESSION_KEY
from django.contrib.staticfiles import finders
from django.test import Client, override_settings
from django.test.html import Element, parse_html
from django.urls import Resolver404, resolve
from django.utils.translation import gettext

from auth.passkey_test_support import SoftwareAuthenticator, registered_passkey
from auth.stepup_test_support import logged_in_client
from identity.lifecycle_test_support import verified_client
from identity.permission_support import owner_context
from otp_test_support import (
    create_receptionist,
    create_totp_device,
    get_totp_device,
    login,
    runtime_role,
)
from rbac_fixtures import RBAC_RAW_CREDENTIAL

if TYPE_CHECKING:
    from collections.abc import Iterator

    from django import forms
    from pytest_django.fixtures import SettingsWrapper

    from rbac_fixtures import RbacGraph

pytestmark = pytest.mark.django_db(transaction=True)


def _logged_in_client(graph: RbacGraph) -> Client:
    client = Client()
    username = User.objects.get(pk=graph.physician).username
    with runtime_role():
        assert client.login(username=username, password=RBAC_RAW_CREDENTIAL)
    return client


def _actions(html: str) -> list[tuple[str, str]]:
    """Name every button and link of the page itself, with the tone it is drawn in."""
    main = html.split("<main", 1)[1].split("</main>", 1)[0]
    found = []
    for tag, attributes, words in re.findall(
        r"<(a|button)\b([^>]*)>(.*?)</\1>", main, re.DOTALL
    ):
        tone = re.search(r"button--(\w+)", attributes)
        plain = tag == "a" and 'class="button' not in attributes
        found.append(
            (tone.group(1) if tone else "link" if plain else "filled", words.strip())
        )
    return found


def _elements(node: Element) -> Iterator[Element]:
    """Every element below ``node``, in the order of the page."""
    for child in node.children:
        if isinstance(child, Element):
            yield child
            yield from _elements(child)


def _words(node: Element) -> str:
    return " ".join(
        _words(child) if isinstance(child, Element) else str(child).strip()
        for child in node.children
    ).strip()


def _first_work(html: str) -> object:
    """Name what the one work marker of a page is on, by the first id in it."""
    (marked,) = (
        item
        for item in _elements(parse_html(html))
        if "data-work-start" in dict(item.attributes)
    )
    held = [dict(item.attributes) for item in (marked, *_elements(marked))]
    return next(found["id"] for found in held if "id" in found)


def _assert_errors_lead_to_their_fields(
    html: str, *linked: tuple[str, str, str], plain: tuple[str, ...] = ()
) -> None:
    """One summary takes the focus and links to each field a person can go to.

    ``linked`` holds each such error as (control id, label, message), in order.
    Messages in ``plain`` belong to no visible field and are only read.
    """
    elements = [(item, dict(item.attributes)) for item in _elements(parse_html(html))]
    ids = [str(found["id"]) for _, found in elements if "id" in found]
    assert sorted(ids) == sorted(set(ids))
    by_id = {
        str(found["id"]): (item, found) for item, found in elements if "id" in found
    }

    # Without scripts the browser focuses the first element that asks for it.
    summary, asked = next(pair for pair in elements if "autofocus" in pair[1])
    assert (asked["role"], asked["tabindex"]) == ("alert", "-1")
    assert "data-focus-error" in asked
    links = [
        (dict(item.attributes)["href"], _words(item))
        for item in _elements(summary)
        if item.name == "a"
    ]
    assert links == [
        (f"#{control}", f"{label}: {message}") for control, label, message in linked
    ]
    for control, _, message in linked:
        field = by_id[control][1]
        assert field["aria-invalid"] == "true"
        assert f"{control}_error" in str(field["aria-describedby"]).split()
        assert message in _words(by_id[f"{control}_error"][0])
    for message in plain:
        assert message in _words(summary)


def test_sign_in_errors_lead_to_their_fields(
    rbac_graph: RbacGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    username = User.objects.get(pk=rbac_graph.physician).username
    required = gettext("This field is required.")
    name = ("id_username", gettext("Username"), required)
    secret = ("id_password", gettext("Password"), required)
    refused = gettext("Check your username and password, then try again.")

    def answer(username: str, password: str) -> str:
        data = {"username": username, "password": password}
        with runtime_role():
            response = Client().post("/auth/login/", data)
        assert response.status_code == 200
        return response.content.decode()

    _assert_errors_lead_to_their_fields(answer(username, ""), secret)
    _assert_errors_lead_to_their_fields(answer("", ""), name, secret)
    _assert_errors_lead_to_their_fields(answer(username, "wrong"), plain=(refused,))

    # No rule of the form refuses both at once today; the page is ready for one.
    def refuse(form: forms.Form) -> None:
        form.add_error(None, refused)

    monkeypatch.setattr("apps.identity.views.ClinicAuthenticationForm.clean", refuse)
    _assert_errors_lead_to_their_fields(answer(username, ""), secret, plain=(refused,))


def test_recovery_errors_lead_to_their_field(
    rbac_graph: RbacGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = logged_in_client(rbac_graph.physician)
    code = ("id_code", gettext("Recovery code"))
    unavailable = gettext(
        "That recovery code is unavailable. "
        "Use another code or ask your clinic administrator."
    )

    def answer(value: str) -> str:
        with runtime_role():
            response = client.post(
                f"/clinics/{rbac_graph.clinic_a}/account/recovery/", {"code": value}
            )
        assert response.status_code == 400
        html = response.content.decode()
        assert not value or value not in html
        return html

    malformed = (*code, gettext("Enter a valid value."))
    _assert_errors_lead_to_their_fields(answer("not-a-code"), malformed)
    _assert_errors_lead_to_their_fields(
        answer(""), (*code, gettext("This field is required."))
    )
    _assert_errors_lead_to_their_fields(answer("0" * 32), plain=(unavailable,))

    def refuse(form: forms.Form) -> None:
        form.add_error(None, unavailable)

    monkeypatch.setattr("apps.identity.security_forms.RecoveryCodeForm.clean", refuse)
    _assert_errors_lead_to_their_fields(
        answer("not-a-code"), malformed, plain=(unavailable,)
    )


@pytest.mark.parametrize("path", ["/auth/verify/", "/auth/step-up/"])
def test_code_errors_lead_to_their_fields(rbac_graph: RbacGraph, path: str) -> None:
    client = logged_in_client(rbac_graph.physician)
    invalid = gettext("That code is not valid. Try a current code.")
    chosen = ("id_otp_device", gettext("Authenticator"), invalid)
    typed = ("id_otp_token", gettext("Authentication code"))
    missing = (*typed, gettext("This field is required."))

    def answer(device: str, token: str) -> str:
        with runtime_role():
            response = client.post(path, {"otp_device": device, "otp_token": token})
        assert response.status_code == 200
        return response.content.decode()

    only = create_totp_device(rbac_graph.physician, confirmed=True)
    _assert_errors_lead_to_their_fields(answer(only.persistent_id, ""), missing)
    _assert_errors_lead_to_their_fields(
        answer(only.persistent_id, "not-a-code"), (*typed, invalid)
    )
    # One authenticator is a hidden field: nobody can go there, so its error stays
    # beside the code, and the summary links only to the code.
    mixed = answer("", "")
    _assert_errors_lead_to_their_fields(mixed, missing)
    assert 'id="id_otp_device_error"' in mixed
    assert _first_work(mixed) == "id_otp_token"

    create_totp_device(rbac_graph.physician, confirmed=True)
    several = answer("unknown", "")
    _assert_errors_lead_to_their_fields(several, chosen, missing)
    _assert_errors_lead_to_their_fields(answer("unknown", "123456"), chosen)
    assert _first_work(several) == "id_otp_device"


def test_a_named_action_comes_before_its_code(rbac_graph: RbacGraph) -> None:
    create_totp_device(rbac_graph.physician, confirmed=True)
    client = logged_in_client(rbac_graph.physician)
    session = client.session
    session[STEP_UP_INTENT_SESSION_KEY] = {
        "target": "/account/sessions/",
        "action": "Assinar a prescrição",
        "facts": [["Itens", "3 medicamentos"]],
    }
    session.save()

    with runtime_role():
        named = client.get("/auth/step-up/", {"next": "/account/sessions/"})
        other = client.get("/auth/step-up/", {"next": "/workspace/"})

    # A person first reads what the code is for.
    assert _first_work(named.content.decode()) == "step-up-intent"
    assert _first_work(other.content.decode()) == "id_otp_token"


def test_enrollment_errors_lead_to_the_code(rbac_graph: RbacGraph) -> None:
    client = _logged_in_client(rbac_graph)
    code = ("id_otp_token", gettext("Authentication code"))
    missing = (*code, gettext("This field is required."))
    with runtime_role():
        client.post("/auth/enroll/", {"action": "start"})
        pending = get_totp_device(rbac_graph.physician, confirmed=False).persistent_id

        def answer(device: str, token: str) -> str:
            data = {"action": "confirm", "otp_device": device, "otp_token": token}
            response = client.post("/auth/enroll/", data)
            assert response.status_code == 200
            return response.content.decode()

        _assert_errors_lead_to_their_fields(answer(pending, ""), missing)
        _assert_errors_lead_to_their_fields(answer("", ""), missing)
        _assert_errors_lead_to_their_fields(
            answer(pending, "not-a-code"),
            (*code, gettext("That code is not valid. Try a current code.")),
        )


def test_sign_in_fills_one_action_and_keeps_every_other_way_in() -> None:
    html = Client().get("/auth/login/").content.decode()

    assert _actions(html) == [
        ("filled", gettext("Sign in")),
        ("secondary", gettext("Sign in with a passkey")),
        ("quiet", gettext("Cancel verification")),
        ("quiet", gettext("Register an organization")),
    ]
    assert 'href="/auth/signup/"' in html
    # Without JavaScript the passkey button stays away, and a line says why.
    assert re.search(r"<button[^>]* data-passkey-start hidden>", html)
    assert re.search(r'<p class="hint" data-passkey-unavailable>[^<]+</p>', html)


def test_sign_in_help_is_read_out_with_both_fields_but_not_shown() -> None:
    html = Client().get("/auth/login/").content.decode()
    help_text = gettext(
        "Use your clinic credentials. Privileged roles will verify an "
        "authenticator code next."
    )

    assert f'<p class="visually-hidden" id="login-help">{help_text}</p>' in html
    assert html.count('aria-describedby="login-help"') == 2


def test_step_up_fills_the_code_and_a_lone_passkey_fills_itself(
    rbac_graph: RbacGraph, settings: SettingsWrapper
) -> None:
    settings.WEBAUTHN_RP_ID = "testserver"
    settings.WEBAUTHN_ORIGIN = "http://testserver"
    registered_passkey(rbac_graph)
    with owner_context(rbac_graph.organization_a):
        Organization.objects.filter(pk=rbac_graph.organization_a).update(
            passkey_step_up_enabled=True
        )
    manager = logged_in_client(rbac_graph.clinic_admin)
    # A receptionist needs no authenticator, so a passkey can be all she has.
    reception = Client()
    username = create_receptionist(rbac_graph).username
    device = SoftwareAuthenticator.create()

    with runtime_role():
        both = manager.get("/auth/step-up/").content.decode()
        assert login(reception, username).status_code == 302
        challenge = reception.post(
            "/auth/passkey/register/begin/", {"clinic_id": str(rbac_graph.clinic_a)}
        ).json()["challenge"]
        credential = device.registration(challenge=challenge, rp_id="testserver")
        registered = reception.post(
            "/auth/passkey/register/finish/", {"credential": credential}
        )
        alone = reception.get("/auth/step-up/").content.decode()

    assert registered.status_code == 201
    passkey = gettext("Confirm with a passkey")
    cancel = ("quiet", gettext("Cancel verification"))
    assert _actions(both) == [
        ("filled", gettext("Confirm and continue")),
        ("secondary", passkey),
        cancel,
    ]
    # Without an authenticator there is no code to type, so the passkey leads.
    assert 'id="step-up-form"' not in alone
    assert _actions(alone) == [("filled", passkey), cancel]
    assert _first_work(alone) == "auth-panel"


def test_protected_page_leads_to_the_day(rbac_graph: RbacGraph) -> None:
    client = verified_client(rbac_graph)
    with runtime_role():
        html = client.get("/auth/protected/").content.decode()

    assert _actions(html) == [
        ("filled", gettext("Open the day")),
        ("quiet", gettext("Sign out safely")),
    ]
    assert f'href="/workspace/" data-work-start>{gettext("Open the day")}</a>' in html
    assert f'href="/auth/logout/">{gettext("Sign out safely")}</a>' in html
    assert "feedback--success" not in html


def test_staying_signed_in_leads_back_to_the_day(rbac_graph: RbacGraph) -> None:
    client = _logged_in_client(rbac_graph)
    with runtime_role():
        html = client.get("/auth/logout/").content.decode()

    assert _actions(html) == [
        ("filled", gettext("Sign out")),
        ("secondary", gettext("Stay signed in")),
    ]
    assert f'href="/workspace/">{gettext("Stay signed in")}</a>' in html


def test_login_screen_uses_external_design_system_styles_and_accessible_form() -> None:
    response = Client().get("/auth/login/")

    assert response.status_code == 200
    assert b'href="/static/css/clinic-os.css"' in response.content
    assert b'href="/static/css/clinic-os-auth.css"' in response.content
    assert b'src="/static/js/auth-ui.js"' in response.content
    assert b'href="/static/icons/clinic-os.svg"' in response.content
    assert b'<meta name="description"' in response.content
    assert b"<style" not in response.content
    assert b'<label for="id_username">' in response.content
    assert b'<label for="id_password">' in response.content
    assert b'aria-describedby="login-help"' in response.content
    assert gettext("Sign in to Clinic OS").encode() in response.content


@pytest.mark.parametrize(
    "asset",
    [
        "css/clinic-os.css",
        "css/clinic-os-auth.css",
        "js/auth-ui.js",
        "icons/clinic-os.svg",
    ],
)
def test_auth_assets_are_discoverable_by_django_staticfiles(asset: str) -> None:
    assert finders.find(asset) is not None


def test_auth_responses_are_uncacheable_and_vary_for_htmx() -> None:
    response = Client().get("/auth/login/", HTTP_HX_REQUEST="true")

    assert "no-store" in response.headers["Cache-Control"]
    assert "HX-Request" in response.headers["Vary"]


@override_settings(DEBUG=True, ROOT_URLCONF="config.urls_dev")
def test_auth_showcase_is_debug_only_and_contains_inert_required_states(
    rbac_graph: RbacGraph,
) -> None:
    client = _logged_in_client(rbac_graph)

    with runtime_role():
        response = client.get("/__ui__/auth/")

    assert response.status_code == 200
    for state in ("default", "focus", "error", "disabled", "loading", "success"):
        assert f'data-state="{state}"'.encode() in response.content
    assert gettext("QR placeholder").encode() in response.content
    assert b"otpauth://" not in response.content
    assert b"data:image/png" not in response.content


@override_settings(DEBUG=False, ROOT_URLCONF="config.urls")
def test_auth_showcase_is_absent_from_the_production_resolver(
    rbac_graph: RbacGraph,
) -> None:
    client = _logged_in_client(rbac_graph)

    with pytest.raises(Resolver404):
        resolve("/__ui__/auth/")

    with runtime_role():
        assert client.get("/__ui__/auth/").status_code == 404


def test_route_meta_descriptions_are_specific(rbac_graph: RbacGraph) -> None:
    login = Client().get("/auth/login/")
    client = _logged_in_client(rbac_graph)
    with runtime_role():
        logout = client.get("/auth/logout/")

    assert (
        gettext("Sign in securely to the Clinic OS clinical workspace.").encode()
        in login.content
    )
    assert (
        gettext("Sign out of the Clinic OS clinical workspace securely.").encode()
        in logout.content
    )


@override_settings(LANGUAGE_CODE="ko")
def test_document_language_follows_the_active_locale() -> None:
    response = Client().get("/auth/login/")

    assert b'<html lang="ko">' in response.content


def test_htmx_login_uses_safe_client_redirect_header(
    rbac_graph: RbacGraph,
) -> None:
    username = User.objects.get(pk=rbac_graph.physician).username
    client = Client()

    with runtime_role():
        response = client.post(
            "/auth/login/",
            {
                "username": username,
                "password": RBAC_RAW_CREDENTIAL,
                "next": "/auth/protected/",
            },
            HTTP_HX_REQUEST="true",
        )

    assert response.status_code == 204
    assert response.headers["HX-Redirect"] == "/auth/protected/"


def test_logout_requires_confirmation_post_and_clears_session(
    rbac_graph: RbacGraph,
) -> None:
    client = _logged_in_client(rbac_graph)

    with runtime_role():
        confirmation = client.get("/auth/logout/")
        response = client.post("/auth/logout/")

    assert confirmation.status_code == 200
    assert gettext("Sign out").encode() in confirmation.content
    assert response.status_code == 302
    assert response.headers["Location"] == "/auth/login/"
    assert "active_org_id" not in client.session


def test_logout_post_requires_csrf_and_preserves_the_session(
    rbac_graph: RbacGraph,
) -> None:
    client = Client(enforce_csrf_checks=True)
    username = User.objects.get(pk=rbac_graph.physician).username
    with runtime_role():
        assert client.login(username=username, password=RBAC_RAW_CREDENTIAL)
        response = client.post("/auth/logout/")

    assert response.status_code == 403
    assert "active_org_id" in client.session


def test_invalid_login_returns_plain_recovery_copy_without_authentication(
    rbac_graph: RbacGraph,
) -> None:
    username = User.objects.get(pk=rbac_graph.physician).username
    client = Client()

    with runtime_role():
        response = client.post(
            "/auth/login/",
            {"username": username, "password": "wrong-password"},
        )

    assert response.status_code == 200
    assert (
        gettext("Check your username and password, then try again.").encode()
        in response.content
    )
    assert "active_org_id" not in client.session
