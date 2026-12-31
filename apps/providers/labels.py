"""Words for the capability keys, wherever a person reads them."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

if TYPE_CHECKING:
    from django_stubs_ext import StrOrPromise

CAPABILITY_LABELS: Final[dict[str, StrOrPromise]] = {
    "asr": _("Speech transcription"),
    "attachment_scanning": _("File safety scanning"),
    "attachment_storage": _("Document storage"),
    "data_at_rest": _("Storage encryption"),
    "email": _("Email delivery"),
    "hosted_pitr": _("Database backups"),
    "llm_inference": _("AI drafting assistance"),
    "managed_secrets": _("Key and secret storage"),
    "nfse": _("Service invoices (NFS-e)"),
    "object_storage_media": _("Audio and media storage"),
    "pdf_rendering": _("Document generation"),
    "physician_registration": _("Professional registry checks"),
    "pix": _("PIX payments"),
    "psp_card": _("Card payments"),
    "qualified_signing": _("Digital signatures"),
    "rnds": _("National health data network (RNDS)"),
    "signature_verification": _("Signature verification"),
    "sms": _("Text messages (SMS)"),
    "sncr": _("Controlled prescription registry (SNCR)"),
    "tenant_key_management": _("Encryption keys"),
    "tiss": _("Health insurance billing (TISS)"),
    "tls_transport": _("Secure connections"),
    "video": _("Video consultations"),
    "whatsapp": _("WhatsApp messages"),
}


def capability_label(key: str) -> str:
    """Name one capability; an unknown key is never printed."""
    return str(CAPABILITY_LABELS.get(key, gettext("Other")))
