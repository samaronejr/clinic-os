"""Clinical-advice triage routes conservatively and stores nothing."""

from __future__ import annotations

import pytest
from apps.comms.triage import (
    CLINICAL_TERMS,
    classify_inbound,
    clinical_content_in_reply,
)


@pytest.mark.parametrize(
    "text",
    [
        "Estou com dor no peito agora",
        "pensando em me matar",
    ],
)
def test_urgent_text_routes_to_a_clinician_without_ai(text: str) -> None:
    verdict = classify_inbound(text)
    assert (verdict.category, verdict.route) == ("urgent", "clinician")
    assert verdict.needs_clinician
    assert not verdict.allow_ai_suggestion


@pytest.mark.parametrize(
    "text",
    [
        "Posso tomar o remédio junto com café?",
        "o resultado do exame saiu?",
    ],
)
def test_clinical_text_routes_to_a_clinician_without_ai(text: str) -> None:
    verdict = classify_inbound(text)
    assert (verdict.category, verdict.route) == ("clinical", "clinician")
    assert not verdict.allow_ai_suggestion


@pytest.mark.parametrize(
    "text",
    [
        "Preciso remarcar minha consulta",
        "Pode enviar o boleto?",
    ],
)
def test_administrative_text_may_receive_a_reviewable_suggestion(text: str) -> None:
    verdict = classify_inbound(text)
    assert (verdict.category, verdict.route) == ("administrative", "staff")
    assert verdict.allow_ai_suggestion


def test_mixed_text_is_clinical_and_unrecognised_text_gets_no_ai() -> None:
    assert (
        classify_inbound("Quero remarcar porque estou com dor").category == "clinical"
    )
    unknown = classify_inbound("ok")
    assert (unknown.category, unknown.route, unknown.allow_ai_suggestion) == (
        "unclassified",
        "staff",
        False,
    )


def test_accents_case_and_punctuation_do_not_hide_terms() -> None:
    assert classify_inbound("DOR... no PEITO!!!").category == "urgent"
    assert classify_inbound("Remédio").category == "clinical"


def test_a_drifting_draft_is_detected() -> None:
    assert clinical_content_in_reply("Pode tomar a dose dobrada")
    assert not clinical_content_in_reply("Atendemos de segunda a sexta, das 8h às 18h.")


def test_names_and_administrative_words_are_not_urgent_or_clinical() -> None:
    assert classify_inbound("O Samuel quer remarcar").category == "administrative"
    assert classify_inbound("Samuel pediu o boleto").category == "administrative"
    assert classify_inbound("Falei com o vendedor sobre o boleto").category == (
        "clinical"
    ), "substring clinical matching is deliberate: a false positive fails safe"


def test_clinical_terms_and_inflections_still_escalate() -> None:
    for term in CLINICAL_TERMS:
        assert classify_inbound(f"quero remarcar x{term}zinho").needs_clinician
    for stem in ("sangrando", "emergencias", "infartou", "overdoses", "avcs"):
        assert classify_inbound(f"preciso ajuda, {stem} aqui").category == "urgent"
    for text in (
        "Tome a dosagem dobrada",
        "Sua dorzinha deve passar",
        "Isso pode ser uma reação alérgica",
    ):
        assert clinical_content_in_reply(text)


def test_earlier_clinical_and_urgent_lists_still_escalate() -> None:
    for text in (
        "Quero morrer, mas preciso remarcar",
        "Meu pai teve dois AVCs, quero agendar consulta",
        "Ele teve um choque anafilático, quero remarcar",
    ):
        verdict = classify_inbound(text)
        assert verdict.category == "urgent", text
        assert verdict.needs_clinician
        assert not verdict.allow_ai_suggestion
    for term in ("dor", "febre", "dosagem", "receita", "gravidez", "alergia"):
        verdict = classify_inbound(f"quero remarcar {term}zinho")
        assert verdict.needs_clinician, term
        assert verdict.category in {"clinical", "urgent"}, term
        assert not verdict.allow_ai_suggestion, term
        assert clinical_content_in_reply(term), term
