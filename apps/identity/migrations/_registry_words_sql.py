"""Extend the lifecycle registry predicate without changing its authority."""

from typing import Final

from ._lifecycle_registry_sql import REGISTRY_SQL
from ._revocation_lock_sql import _definition, _insert

_COUNT: Final = _definition(REGISTRY_SQL, "patient_registry_count")
_PAGE: Final = _definition(REGISTRY_SQL, "patient_registry_page")
_OLD: Final = _COUNT[
    _COUNT.index("      ) AS decrypted") : _COUNT.index("       AND (requested_birth")
]

# OFFSET 0 keeps the folded names local to one enrollment, so the planner
# cannot inline decryption into each word comparison or the ranking key.
_MATCH: Final = """      ) AS decrypted
      CROSS JOIN LATERAL (
          SELECT clinic_app.unaccent(
                     pg_catalog.lower(decrypted.decrypted_name)
                 ) AS legal,
                 clinic_app.unaccent(pg_catalog.lower(
                     COALESCE(decrypted.decrypted_social_name, '')
                 )) AS social
          OFFSET 0
      ) AS names
      CROSS JOIN (
          SELECT clinic_app.unaccent(pg_catalog.lower(normalized_query)) AS term
      ) AS search
     WHERE CASE WHEN pg_catalog.strpos(search.term, ' ') = 0 THEN
               pg_catalog.strpos(names.legal, search.term) > 0
               OR pg_catalog.strpos(names.social, search.term) > 0
           ELSE EXISTS (
               SELECT 1 FROM (VALUES (names.legal), (names.social)) AS candidate(name)
                WHERE NOT EXISTS (
                    SELECT 1
                      FROM pg_catalog.unnest(
                          pg_catalog.string_to_array(search.term, ' ')
                      ) AS typed(prefix)
                     WHERE pg_catalog.strpos(
                         ' ' || candidate.name, ' ' || typed.prefix
                     ) = 0
                       AND pg_catalog.strpos(candidate.name, '-' || typed.prefix) = 0
                )
           ) END
"""
_ORDER: Final = "     ORDER BY pg_catalog.lower(decrypted.decrypted_name),"
_RANK: Final = """     ORDER BY (pg_catalog.starts_with(names.legal, search.term)
               OR pg_catalog.starts_with(names.social, search.term)) DESC,
              pg_catalog.lower(decrypted.decrypted_name),"""

REVERSE_SQL: Final = "SET LOCAL ROLE clinic_owner;\n" + _COUNT + _PAGE + "RESET ROLE;"
SQL: Final = (
    "SET LOCAL ROLE clinic_owner;\n"
    + _insert(_COUNT, _OLD, _MATCH)
    + _insert(_insert(_PAGE, _OLD, _MATCH), _ORDER, _RANK)
    + "RESET ROLE;"
)
