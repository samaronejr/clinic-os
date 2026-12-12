"""Tenant posture declarations for the provider capability domain.

The owner CLI writes platform defaults and clinic overrides. The runtime
role holds SELECT only and sees each override and its history through the
parent capability's exact-clinic RLS fence.
"""

from typing import Final

RLS_TARGETS: Final[frozenset[tuple[str, str]]] = frozenset()
CUSTOM_RLS_TABLES: Final[frozenset[str]] = frozenset(
    {
        "providers_providercapability",
        "providers_capabilityversion",
        "providers_capabilityapproval",
        "providers_activationrecord",
        "providers_healthevent",
    }
)
NON_RLS_TABLES: Final[frozenset[str]] = frozenset()
RUNTIME_GRANTS: Final[dict[str, frozenset[str]]] = dict.fromkeys(
    CUSTOM_RLS_TABLES, frozenset({"SELECT"})
)
# Column-level privileges held by the runtime role (pg_attribute.attacl).
COLUMN_GRANTS: Final[frozenset[tuple[str, str, str]]] = frozenset()
