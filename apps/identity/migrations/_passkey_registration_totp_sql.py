"""Privileged staff register a passkey only after a fresh actual factor.

``identity_passkey_registration_allowed`` (0037) let any session younger than
five minutes register a passkey, and skipped the privileged-role exclusion
when the organization had ``passkey_step_up_enabled``. A password-only login
could therefore enroll an attacker's authenticator, which then satisfied
``privileged_totp_required`` in place of TOTP. The fresh-session branch now
always excludes privileged roles; those users need
``identity_session_authenticator_verified`` (TOTP, or an already registered
passkey under the organization policy). Derived from the text 0037 installed;
the reverse replays that text exactly.
"""

from typing import Final

from ._passkey_policy_sql import POLICY_SQL
from ._revocation_lock_sql import _definition, _insert

_ALLOWED: Final = _definition(POLICY_SQL, "identity_passkey_registration_allowed")
_SUBSTITUTION: Final = (
    "              AND (\n"
    "                  organization.passkey_step_up_enabled\n"
    "                  OR NOT EXISTS (\n"
)
_PRIMARY_ONLY: Final = "              AND (\n                  NOT EXISTS (\n"

SQL: Final = (
    "SET LOCAL ROLE clinic_resolver;\n"
    + _insert(_ALLOWED, _SUBSTITUTION, _PRIMARY_ONLY)
    + "RESET ROLE;\n"
)
REVERSE_SQL: Final = "SET LOCAL ROLE clinic_resolver;\n" + _ALLOWED + "RESET ROLE;\n"
