"""The clinic's phone and e-mail as patients see them.

``clinic_app.clinic_public_contact`` decides what may be shown: without a
clinic, only the live patient session's own; with one, only a clinic whose
public booking page is active. Every refusal is the same missing contact.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from django.db import connection
from psycopg.pq import TransactionStatus

from apps.identity.clinic_configuration import latest_configuration

if TYPE_CHECKING:
    from uuid import UUID

_BRAZILIAN: Final = re.compile(r"\+55([1-9]{2})([0-9]{4,5})([0-9]{4})")


@dataclass(frozen=True, slots=True)
class ClinicContact:
    """One clinic's public contact; either field may be empty, never both."""

    phone: str
    email: str

    @property
    def phone_label(self) -> str:
        """Write a Brazilian number as people do; keep any other as entered."""
        match = _BRAZILIAN.fullmatch(self.phone)
        return "({}) {}-{}".format(*match.groups()) if match else self.phone


def clinic_contact(*, clinic_id: UUID | None = None) -> ClinicContact | None:
    """Read one clinic's contact, or that of the current patient session.

    A page rendered after a refused statement cannot query again in the same
    transaction, so it simply shows no contact.
    """
    connection.ensure_connection()
    if connection.connection.info.transaction_status is TransactionStatus.INERROR:
        return None
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT * FROM clinic_app.clinic_public_contact(%s)", [clinic_id]
        )
        row = cursor.fetchone()
    return None if row is None else ClinicContact(*row)


def staff_clinic_contact(*, clinic_id: UUID) -> ClinicContact | None:
    """Read the same two fields under the current staff member's own policy."""
    current = latest_configuration(clinic_id)
    if current is None or not (current.contact_phone or current.contact_email):
        return None
    return ClinicContact(phone=current.contact_phone, email=current.contact_email)
