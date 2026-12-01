from __future__ import annotations

import os
import re
import stat
import warnings
from pathlib import Path
from typing import TYPE_CHECKING, Final, Never
from urllib.parse import parse_qsl, unquote, urlsplit

import environ
from django.core.exceptions import ImproperlyConfigured

if TYPE_CHECKING:
    from collections.abc import Mapping

BASE_QUERY_KEYS: Final = frozenset({"connect_timeout", "sslmode", "sslrootcert"})
MAX_CONNECT_TIMEOUT: Final = 3
# The DSN ``env.db("APP_DATABASE_URL")`` falls back to when the variable is
# absent; the synthetic isolation check must derive the same effective
# endpoint, so the default lives here next to the DSN contract.
DEFAULT_APP_DATABASE_URL: Final = (
    "postgresql://clinic_app:clinic_app_password@localhost:5432/clinic"
)
# The development lock-session identity base and test settings use when
# LOCKS_DATABASE_URL is absent (as APP_DATABASE_URL has its default above). It
# is clinic_lock, never the runtime role; serving and release settings take no
# default and refuse to start without an explicit clinic_lock DSN.
DEFAULT_LOCKS_DATABASE_URL: Final = (
    "postgresql://clinic_lock:clinic_lock_password@localhost:5432/clinic"
)


def postgres_options() -> dict[str, object]:
    """Keep values off the SQL text without enabling prepared statements."""
    return {
        "options": "-c search_path=clinic_app,public",
        "prepare_threshold": None,
        "server_side_binding": True,
    }


def resolve_app_database_config(environment: Mapping[str, str]) -> dict[str, object]:
    """Return the database config ``env.db("APP_DATABASE_URL")`` derives.

    Settings modules resolve ``APP_DATABASE_URL`` through
    ``environ.Env.db``, whose ``get_value`` resolves ``$VARIABLE`` proxy
    indirection recursively — a missing proxy target falls back to the
    default — before ``db_url_config`` parses the result. The startup
    isolation check must evaluate that same effective configuration, so
    it resolves through the identical ``env.db`` call against the
    supplied environment rather than re-reading the raw variable. A
    proxy cycle raises ``RecursionError`` and an unparseable result
    raises ``TypeError``/``ValueError``; callers fail closed on both.
    """
    resolver = environ.Env()
    resolver.ENVIRON = environment
    with warnings.catch_warnings():
        # environ warns on unrecognized schemes; the warning policy must
        # not change what the caller derives (pytest runs -W error).
        warnings.simplefilter("ignore")
        config: dict[str, object] = resolver.db(
            "APP_DATABASE_URL", default=DEFAULT_APP_DATABASE_URL
        )
    return config


def agent_database_config(
    environment: Mapping[str, str],
    *,
    primary: Mapping[str, object],
    strict_tls: bool = False,
) -> dict[str, dict[str, object]]:
    """Resolve an optional, separate machine login on the same database endpoint.

    Missing configuration disables the alias; it never borrows staff credentials.
    Production uses the exact verified-TLS contract. Synthetic URLs still reject
    libpq role/routing overrides, arbitrary options and different databases.
    """
    if "AGENT_DATABASE_URL" not in environment:
        return {}
    resolver = environ.Env()
    resolver.ENVIRON = environment
    try:
        value = resolver.str("AGENT_DATABASE_URL")
        parsed = urlsplit(value)
        role = unquote(parsed.username or "")
        query = parse_qsl(parsed.query, strict_parsing=True, keep_blank_values=True)
        port = parsed.port
    except (ImproperlyConfigured, RecursionError, TypeError, ValueError):
        _fail()
    if (
        parsed.scheme != "postgresql"
        or not re.fullmatch(r"clinic_agent(?:_[a-z0-9_]+)?", role)
        or not parsed.password
        or not parsed.hostname
        or port is None
        or parsed.fragment
        or len(query) != len(dict(query))
        or not {key for key, _ in query} <= BASE_QUERY_KEYS
    ):
        _fail()
    if strict_tls:
        config = parse_database_url(value, required_role=role)
    else:
        config = resolver.db_url_config(value)
        config["ATOMIC_REQUESTS"] = False
        # Same pooling-safe runtime contract as the primary (ADR-018): the
        # agent reaches the same endpoint, possibly behind a transaction pool.
        config["DISABLE_SERVER_SIDE_CURSORS"] = True
        config.setdefault("OPTIONS", {}).update(postgres_options())
    if any(
        str(config.get(key, "")) != str(primary.get(key, ""))
        for key in ("ENGINE", "HOST", "PORT", "NAME")
    ):
        _fail()
    return {"agent": config}


def parse_database_url(
    value: str,
    *,
    required_role: str,
    required_host: str | None = None,
    required_hostaddr: str | None = None,
    database_prefix: str | None = None,
) -> dict[str, object]:
    try:
        parsed = urlsplit(value)
        port = parsed.port
        query_items = parse_qsl(
            parsed.query, keep_blank_values=True, strict_parsing=True
        )
    except ValueError:
        _fail()
    query = _query(query_items, required_hostaddr)
    role = unquote(parsed.username or "")
    password = unquote(parsed.password or "")
    host = parsed.hostname or ""
    database = parsed.path.removeprefix("/")
    if (
        parsed.scheme != "postgresql"
        or role != required_role
        or not password
        or not host
        or parsed.fragment
        or not database
        or "/" in database
        or port is None
    ):
        _fail()
    if required_host is not None and host != required_host:
        _fail()
    if database_prefix is not None and not database.startswith(database_prefix):
        _fail()
    ca = _canonical_ca(query["sslrootcert"])
    timeout_text = query["connect_timeout"]
    if (
        query["sslmode"] != "verify-full"
        or not timeout_text.isdecimal()
        or str(int(timeout_text)) != timeout_text
        or not 1 <= int(timeout_text) <= MAX_CONNECT_TIMEOUT
    ):
        _fail()
    options: dict[str, object] = {
        **postgres_options(),
        "connect_timeout": int(timeout_text),
        "sslmode": "verify-full",
        "sslrootcert": str(ca),
    }
    if required_hostaddr is not None:
        options["hostaddr"] = required_hostaddr
    return {
        "ATOMIC_REQUESTS": False,
        "DISABLE_SERVER_SIDE_CURSORS": True,
        "ENGINE": "django.db.backends.postgresql",
        "HOST": host,
        "NAME": database,
        "OPTIONS": options,
        "PASSWORD": password,
        "PORT": str(port),
        "USER": role,
    }


def _query(
    items: list[tuple[str, str]], required_hostaddr: str | None
) -> dict[str, str]:
    expected = set(BASE_QUERY_KEYS)
    if required_hostaddr is not None:
        expected.add("hostaddr")
    if len(items) != len(expected) or {name for name, _ in items} != expected:
        _fail()
    query = dict(items)
    if required_hostaddr is not None and query.get("hostaddr") != required_hostaddr:
        _fail()
    return query


def _canonical_ca(value: str) -> Path:
    path = Path(value)
    try:
        identity = path.lstat()
        resolved = path.resolve(strict=True)
    except OSError:
        _fail()
    if (
        not path.is_absolute()
        or path.is_symlink()
        or resolved != path
        or not stat.S_ISREG(identity.st_mode)
        or identity.st_uid != os.geteuid()
        or identity.st_gid != os.getegid()
        or not os.access(path, os.R_OK, effective_ids=True)
    ):
        _fail()
    return path


def _fail() -> Never:
    message = "database settings violate the fail-closed database contract"
    # Parser exceptions can include the complete credential-bearing authority.
    # Keep refusal observable without rendering that untrusted exception chain.
    raise ImproperlyConfigured(message) from None
