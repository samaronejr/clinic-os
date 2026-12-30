"""A browser keeps no words of a visit, so it cannot put them into another one.

Every visit of a clinic has the same address, and a browser that refills a form
finds the fields by address, order and id. Firefox asks the field itself whether
it may keep the text; WebKit asks only the form. So both say no.
"""

from __future__ import annotations

from html.parser import HTMLParser
from typing import TYPE_CHECKING

import pytest
from apps.ehr.models import SpecialtyTemplate
from apps.ehr.services import SOAP_FIELDS, create_draft

from ai.brief_support import without_patient_choice
from ehr.test_autosave import SECTIONS, as_actor
from identity.permission_support import owner_context
from renewal.test_encounters import physician_client
from renewal.test_teleconsult_sessions import _create, _run_room, synthetic_provider
from renewal.test_teleconsult_sessions import seed as seed_video

if TYPE_CHECKING:
    from django.test.client import _MonkeyPatchedWSGIResponse

    from rbac_fixtures import RbacGraph

__all__ = ("synthetic_provider",)
pytestmark = pytest.mark.django_db(transaction=True)
NOTE_FORMS = frozenset({"soap-form", "finalize-form", "amend-form"})
CHOSEN = frozenset({"hidden", "radio", "checkbox", "submit"})
OFF = ("off", "off")
NOTE = dict.fromkeys(SOAP_FIELDS, OFF)


class _Keeping(HTMLParser):
    """What each field for text, and its form, tell the browser about keeping it."""

    def __init__(self, response: _MonkeyPatchedWSGIResponse) -> None:
        super().__init__()
        self.in_main = False
        self.form: str | None = None
        self.forms: dict[str, str | None] = {}
        self.fields: dict[str, tuple[str | None, str | None]] = {}
        # A page that is not stored cannot come back with its old fields either.
        assert "no-store" in response.headers["Cache-Control"]
        self.feed(response.content.decode())

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        named = dict(attrs)
        if tag == "main":
            self.in_main = True
        if tag == "form":
            self.form = named.get("autocomplete", "on")
            if (name := named.get("id")) in NOTE_FORMS:
                self.forms[str(name)] = self.form
        text = tag == "input" and named.get("type", "text") not in CHOSEN
        if self.in_main and (tag == "textarea" or text):
            name = named.get("name") or f"saved {named.get('data-theirs')}"
            assert name not in self.fields
            self.fields[name] = (named.get("autocomplete"), self.form)

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self.form = None
        if tag == "main":
            self.in_main = False


@pytest.mark.parametrize("page", ["consultation", "video"])
def test_no_note_form_lets_a_browser_keep_its_text(
    rbac_graph: RbacGraph, page: str, synthetic_provider: object
) -> None:
    graph = rbac_graph
    _, encounter, _, _, _ = seed_video(graph)
    session = _create(graph, encounter)
    assert _run_room(graph, session) == "succeeded"
    with owner_context(graph.organization_a):
        template = SpecialtyTemplate.objects.get(clinic_id=graph.clinic_a)
    with as_actor(graph, graph.physician):
        version = create_draft(
            clinic_id=graph.clinic_a, encounter_id=encounter.pk, template_id=template.pk
        )
    note = f"/ehr/clinics/{graph.clinic_a}/encounter/"
    url, body = {
        "consultation": (note, {"action": "show", "encounter_id": str(encounter.pk)}),
        "video": (
            f"/teleconsult/clinics/{graph.clinic_a}/",
            {"action": "join", "session_id": str(session.pk)},
        ),
    }[page]
    with physician_client(graph) as client:
        response = client.post(url, body)
        assert response.status_code == 200
        draft = _Keeping(response)
        assert draft.forms == {"soap-form": "off", "finalize-form": "off"}
        assert draft.fields == NOTE
        steps: tuple[tuple[str, int, dict[str, str]], ...] = (
            ("save", 1, SECTIONS),
            ("finalize", 2, {}),
        )
        for action, revision, words in steps:
            sent = {"action": action, "version_id": version.pk, "revision": revision}
            assert client.post(note, {**sent, **words}).status_code == 302
        response = client.post(url, body)
        assert response.status_code == 200
        final = _Keeping(response)
        assert final.forms == {"amend-form": "off"}
        assert final.fields == {"reason": OFF}


def test_no_other_text_on_the_page_is_kept(
    rbac_graph: RbacGraph, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The title of an episode, a question about the chart, and a comparison."""
    graph = rbac_graph
    version = without_patient_choice(graph, monkeypatch).chart.version
    with as_actor(graph, graph.physician):
        encounter = str(version.document.encounter_id)
    note = f"/ehr/clinics/{graph.clinic_a}/encounter/"
    typed = {**NOTE, "title": OFF, "question": OFF}
    with physician_client(graph) as client:
        shown = client.post(note, {"action": "show", "encounter_id": encounter})
        assert shown.status_code == 200
        assert _Keeping(shown).fields == typed
        sent = {"action": "save", "version_id": version.pk, **SECTIONS}
        sent["revision"] = version.revision
        assert client.post(note, sent).status_code == 302
        compared = client.post(note, {**sent, "plan": "Plano da aba antiga"})
        assert compared.status_code == 409
        # The saved text stands outside the forms, so only the field can say no.
        assert _Keeping(compared).fields == {**typed, "saved plan": ("off", None)}
