"""Supervise the real renewal browser route against task-owned PostgreSQL.

``browser --suite <name>`` captures the current worktree source identity
through the task-3 snapshot contract, provisions a unique claimed PostgreSQL
container, migrates and seeds it through the owner role, serves the product
through a supervised Gunicorn master bound to loopback as ``clinic_app`` with
the real middleware/CSRF/RLS stack, and drives the registered pytest browser
suite through a real browser engine: Chromium by default (CI parity), or the
Playwright-managed Firefox/WebKit selected by ``--engine`` or
``CLINIC_BROWSER_ENGINE``. An unavailable engine fails the run; it never falls
back to another engine. ``ci`` runs the static, migration, coverage,
dependency, current-source image/TLS, and browser gates in order.

Only resources created by this runner are removed; the artifact root is
retained as evidence.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Final, Never, cast
from urllib.parse import quote, urlsplit
from uuid import uuid4

from config.display import (
    DEFAULT_DENSITY,
    DEFAULT_THEME,
    DENSITY_VARIABLE,
    THEME_VARIABLE,
    DisplayValueError,
    resolve_display,
)
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright

from ops.testing.browser_server_controller import reserve_listener, wait_until_ready
from ops.testing.browser_server_supervisor import (
    SupervisedMaster,
    SupervisorError,
    require_released_port,
    start_master,
    supervised_argv,
)
from ops.testing.ci_postgres_settings import TEST_DATABASE_SETTINGS
from ops.testing.ci_process import close_gate_environment, gate_environment
from ops.testing.current_source_snapshot import (
    capture_current_source,
    verify_current_source_record,
)
from ops.testing.isolation_common import (
    MODE_DIRECTORY,
    MODE_PRIVATE,
    IsolationError,
    JsonObject,
    JsonValue,
    canonical_bytes,
    ensure_private_directory,
    utc_now,
    write_no_replace,
)
from ops.testing.kill_domain_client import LAUNCHER
from ops.testing.pidfd_command import Command, run_bytes
from ops.testing.pidfd_preflight import (
    PidfdUnavailableError,
    require_pidfd_support,
    write_hosted_record,
)
from ops.testing.realtime_stack import browser_endpoint, realtime_broker
from ops.testing.runtime_paths import runtime_directory
from ops.testing.sentinel_runtime import (
    RECEIPT,
    broker_tap,
    scan_suite_runtime,
    suite_injects_sentinels,
)
from ops.testing.tls_contract import POSTGRES_IMAGE

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

SUITES: Final = {
    "onboarding": (
        "tests/renewal/browser/test_onboarding.py",
        "tests/renewal/browser/test_onboarding_security.py",
        "tests/renewal/browser/test_passkeys.py",
    ),
    "clinic-settings": ("tests/renewal/browser/test_clinic_settings.py",),
    "billing": (
        "tests/renewal/browser/test_billing.py",
        "tests/renewal/browser/test_billing_psp.py",
    ),
    "prescription-draft": ("tests/renewal/browser/test_prescription_draft.py",),
    "prescribing": ("tests/renewal/browser/test_prescribing.py",),
    "document-verification": ("tests/renewal/browser/test_document_verification.py",),
    "consent": ("tests/renewal/browser/test_consent.py",),
    "amendments": ("tests/renewal/browser/test_amendments.py",),
    "attachments": ("tests/renewal/browser/test_attachments.py",),
    "clinical-history": ("tests/renewal/browser/test_clinical_history.py",),
    "clinician-video": ("tests/renewal/browser/test_clinician_video.py",),
    "video-recovery": ("tests/renewal/browser/test_video_recovery.py",),
    "encounter": ("tests/renewal/browser/test_encounter.py",),
    "patient-workspace": ("tests/renewal/browser/test_patient_workspace.py",),
    "scribe-capture": (
        "tests/renewal/browser/test_scribe_capture.py",
        "tests/renewal/browser/test_scribe_ingress.py",
        "tests/renewal/browser/test_scribe_privacy.py",
        "tests/renewal/browser/test_scribe_accessibility.py",
    ),
    "end-to-end": ("tests/renewal/browser/test_end_to_end.py",),
    "agenda": ("tests/renewal/browser/test_agenda.py",),
    "agenda-slice": ("tests/renewal/browser/test_agenda_slice.py",),
    "agenda-grid": ("tests/renewal/browser/test_agenda_grid.py",),
    "reception": ("tests/renewal/browser/test_reception.py",),
    "realtime": ("tests/renewal/browser/test_realtime.py",),
    "availability": ("tests/renewal/browser/test_availability.py",),
    "contacts": ("tests/renewal/browser/test_contacts.py",),
    "locale": ("tests/renewal/browser/test_locale.py",),
    "patient-access": ("tests/renewal/browser/test_patient_access.py",),
    "patient-video": ("tests/renewal/browser/test_patient_video.py",),
    "questionnaires": ("tests/renewal/browser/test_questionnaires.py",),
    "self-booking": ("tests/renewal/browser/test_self_booking.py",),
    "waitlist": ("tests/renewal/browser/test_waitlist.py",),
    "reminders": ("tests/renewal/browser/test_reminders.py",),
    "teleconsult": ("tests/renewal/browser/test_teleconsult.py",),
    "retention": ("tests/renewal/browser/test_retention.py",),
    "primitives": ("tests/renewal/browser/test_primitives.py",),
    "smoke": ("tests/renewal/browser/test_smoke.py",),
    "staff-intake": ("tests/renewal/browser/test_staff_intake.py",),
    "workspace": (
        "tests/renewal/browser/test_workspace.py",
        "tests/renewal/browser/test_workspace_navigation.py",
    ),
    # Task 31: keep this registration block separate from active lanes.
    "results": ("tests/renewal/browser/test_results.py",),
    # Task 32: Clinical Inbox and clinician Today.
    "clinical-inbox": ("tests/renewal/browser/test_clinical_inbox.py",),
    "portal": ("tests/renewal/browser/test_portal.py",),
    # Task 51: the omnichannel inbox, appended as its own registration block.
    "messages": ("tests/renewal/browser/test_messages.py",),
    # Task 53: care-coordination proposals, appended as its own registration block.
    "care-coordination": ("tests/renewal/browser/test_care_coordination.py",),
    "public-booking": ("tests/renewal/browser/test_public_booking.py",),
    "reports": ("tests/renewal/browser/test_reports.py",),
    # Task 69: the ADR-013 capability study (emulation only, never device proof).
    "device-capabilities": ("tests/renewal/browser/test_device_capabilities.py",),
    # Task 70: the public website and help center (no fixtures, no session).
    "website": ("tests/renewal/browser/test_website.py",),
    # Task 72: core work while the in-request providers are faulted.
    "resilience": ("tests/renewal/browser/test_resilience.py",),
    # Task 78: masked support diagnostics under a customer-approved grant.
    "support-diagnostics": ("tests/renewal/browser/test_support_diagnostics.py",),
    # Task 75: flagship journeys J1-J7 and the sec.12 acceptance scenarios,
    # appended as their own registration block.
    "journey-first-day": ("tests/renewal/browser/test_journey_first_day.py",),
    "journey-consultation": ("tests/renewal/browser/test_journey_consultation.py",),
    "journey-reception-pressure": (
        "tests/renewal/browser/test_journey_reception_pressure.py",
    ),
    "journey-disrupted-session": (
        "tests/renewal/browser/test_journey_disrupted_session.py",
    ),
    "journey-results": ("tests/renewal/browser/test_journey_results.py",),
    "journey-financial-close": (
        "tests/renewal/browser/test_journey_financial_close.py",
    ),
    "journey-network-governance": (
        "tests/renewal/browser/test_journey_network_governance.py",
    ),
    "acceptance-scenarios": (
        "tests/renewal/browser/test_acceptance_clinical.py",
        "tests/renewal/browser/test_acceptance_operations.py",
    ),
}
# Task 75: the flagship suites run on the reference clinic with every
# synthetic provider adapter of the product configured, as one fully set-up
# clinic (the realtime stack only where their proofs need it, below).
# Each writes <browser root>/<suite>/flagship.json (adapters, EG legs).
FLAGSHIP_REPORT: Final = "flagship.json"
FLAGSHIP_SUITES: Final = frozenset(
    {
        "journey-first-day",
        "journey-consultation",
        "journey-reception-pressure",
        "journey-disrupted-session",
        "journey-results",
        "journey-financial-close",
        "journey-network-governance",
        "acceptance-scenarios",
    }
)
# The exact adapters each flagship suite must label and the exact provider
# capabilities it must assert BLOCKED-ON-EG: a dropped or added entry fails.
FLAGSHIP_EXPECTED: Final[dict[str, tuple[frozenset[str], frozenset[str]]]] = {
    "journey-first-day": (
        frozenset({"email", "import", "runtime"}),
        frozenset(
            {
                "asr",
                "attachment_scanning",
                "attachment_storage",
                "competitor_import_formats",
                "data_at_rest",
                "email",
                "hosted_pitr",
                "llm_inference",
                "managed_secrets",
                "nfse",
                "object_storage_media",
                "pdf_rendering",
                "physician_registration",
                "pix",
                "psp_card",
                "qualified_signing",
                "rnds",
                "signature_verification",
                "sms",
                "sncr",
                "tenant_key_management",
                "tiss",
                "tls_transport",
                "video",
                "whatsapp",
            }
        ),
    ),
    "journey-consultation": (
        frozenset(
            {
                "asr_llm",
                "email_delivery",
                "media_devices",
                "outbox_worker",
                "pdf_rendering",
                "physician_registry",
                "pix",
                "psp",
                "record_export",
                "runtime",
                "signature_provider",
                "video_room",
            }
        ),
        frozenset(
            {
                "asr",
                "email",
                "llm_inference",
                "physician_registration",
                "pix",
                "psp_card",
                "qualified_signing",
                "tiss",
                "video",
            }
        ),
    ),
    "journey-reception-pressure": (
        frozenset({"realtime", "runtime", "whatsapp"}),
        frozenset({"email", "sms", "whatsapp"}),
    ),
    "journey-disrupted-session": (
        frozenset({"media", "psp", "runtime", "signature", "video_room"}),
        frozenset({"asr", "pix", "psp_card", "qualified_signing", "video"}),
    ),
    "journey-results": (
        frozenset({"extraction", "lab", "runtime"}),
        frozenset({"attachment_scanning", "email", "llm_inference", "rnds"}),
    ),
    "journey-financial-close": (
        frozenset({"journal", "nfse", "pix", "psp", "runtime", "tiss"}),
        frozenset({"nfse", "pix", "psp_card", "tiss"}),
    ),
    "journey-network-governance": (
        frozenset({"identity_provider", "partner_api", "runtime"}),
        frozenset({"hosted_pitr", "managed_secrets", "tenant_key_management"}),
    ),
    "acceptance-scenarios": (
        frozenset(
            {"agent_executor", "asr", "import", "llm", "psp", "realtime", "runtime"}
        ),
        frozenset(
            {
                "asr",
                "competitor_import_formats",
                "email",
                "hosted_pitr",
                "llm_inference",
                "object_storage_media",
                "pix",
                "psp_card",
                "saas_collection",
                "sms",
                "tenant_key_management",
                "whatsapp",
            }
        ),
    ),
}
# Suites whose fixtures seed synthetic staff through the owner DSN.
FIXTURE_SUITES: Final = frozenset(
    {
        "scribe-capture",
        "onboarding",
        "agenda",
        "agenda-slice",
        "agenda-grid",
        "reception",
        "realtime",
        "clinic-settings",
        "billing",
        "prescription-draft",
        "prescribing",
        "document-verification",
        "amendments",
        "attachments",
        "encounter",
        "patient-workspace",
        "end-to-end",
        "clinical-history",
        "clinician-video",
        "video-recovery",
        "availability",
        "contacts",
        "consent",
        "locale",
        "patient-access",
        "patient-video",
        "questionnaires",
        "self-booking",
        "waitlist",
        "reminders",
        "teleconsult",
        "retention",
        "staff-intake",
        "workspace",
        "results",
        "clinical-inbox",
        "portal",
        "messages",
        "care-coordination",
        "public-booking",
        "reports",
        "resilience",
        "support-diagnostics",
    }
    | FLAGSHIP_SUITES
)
# Suites served through the task-owned Redis, SSE process and same-origin proxy.
# Flagship suites whose re-run proofs need the realtime stack; the others re-run
# proofs written for a runtime without it (their manual refresh paths).
REALTIME_SUITES: Final = frozenset(
    {
        "realtime",
        "agenda-slice",
        "agenda-grid",
        "reception",
        "messages",
        "journey-first-day",
        "journey-reception-pressure",
        "acceptance-scenarios",
    }
)
# Suites that exercise the synthetic room provider through the real outbox.
# ``realtime`` drives teleconsult status refetches from realtime hints (todo 37).
VIDEO_SUITES: Final = frozenset(
    {
        "realtime",
        "teleconsult",
        "patient-video",
        "clinician-video",
        "video-recovery",
        "end-to-end",
    }
    | FLAGSHIP_SUITES
)
# Suites that drive the synthetic signing provider and physician registry.
SIGNING_SUITES: Final = (
    frozenset({"document-verification", "prescribing", "end-to-end"}) | FLAGSHIP_SUITES
)
# Suites that exercise the synthetic, explicitly non-payable PIX rehearsal.
PAYMENT_SUITES: Final = frozenset({"billing", "end-to-end", "portal"}) | FLAGSHIP_SUITES
# Browser engines a suite can run on; chromium keeps CI parity as the default.
ENGINES: Final = ("chromium", "firefox", "webkit")
DEFAULT_ENGINE: Final = "chromium"
# The settings the browser pytest child names for itself. config.celery no longer
# defaults DJANGO_SETTINGS_MODULE (R21-3-LOCKS), and pytest-django would fall back
# to the ini value, config.settings.test, whose MD5 hasher makes fixture passwords
# the served app cannot verify. Measured against the child's closed environment:
# base selects the manifest static storage, so it raises on a clean checkout and
# the primitives and locale suites, which render identity/showcase.html in-process,
# would emit hashed URLs the server does not serve; renewal refuses to import
# without the serving DSN. dev is the one existing module that fits, and it is what
# this child resolved to before config.celery stopped defaulting.
PYTEST_SETTINGS_MODULE: Final = "config.settings.dev"
CI_GATES: Final = (
    "static",
    "migration",
    "coverage",
    "dependency",
    "image-tls",
    "browser",
)
# The same committed authority as the CI driver. Reading a flag file must
# not import the CI driver's PostgreSQL client into this process.
COVERAGE_TARGETS: Final = tuple(
    line
    for line in Path(__file__)
    .with_name("coverage-targets.txt")
    .read_text(encoding="utf-8")
    .splitlines()
    if line and not line.startswith("#")
)
CONTAINER_ID_LENGTH: Final = 64
POSTGRES_CONTAINER_PORT: Final = 5432
PROTECTED_DATABASE_PORT: Final = 5432
APP_ROLE: Final = "clinic_app"
OWNER_ROLE: Final = "clinic_owner"
SUPER_ROLE: Final = "clinic_super"
LOCK_ROLE: Final = "clinic_lock"
LOOPBACK_HOSTS: Final = frozenset({"127.0.0.1", "localhost", "::1"})
BROWSER_CANDIDATES: Final = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
)
EXCLUDED_COMPONENTS: Final = frozenset(
    {
        ".agents",
        ".claude",
        ".codex",
        ".git",
        ".omo",
        ".omx",
        ".venv",
        "__pycache__",
        "evidence",
        "node_modules",
        "venv",
    }
)
EXCLUDED_NAMES: Final = frozenset(
    {
        ".env",
        ".env.local",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "credentials",
        "credentials.json",
        "id_rsa",
        "id_ed25519",
    }
)
EXCLUDED_SUFFIXES: Final = (".pem", ".key", ".p12", ".pfx")
DATABASE_READY_TIMEOUT_SECONDS: Final = 90
DATABASE_POLL_SECONDS: Final = 0.5
MIGRATION_TIMEOUT_SECONDS: Final = 600
PROVISION_TIMEOUT_SECONDS: Final = 300
PYTEST_TIMEOUT_SECONDS: Final = 900
COMMAND_TIMEOUT_SECONDS: Final = 60
STATIC_GATE_TIMEOUT_SECONDS: Final = 900
# One deadline for the whole canonical coverage command (ops.testing.ci_pytest:
# collection, then the parallel and serial phases). It measured 41:13 on a
# quiet host and was cut at 60:00 with no failed test.
COVERAGE_TIMEOUT_SECONDS: Final = 5400
# Same worker count as the hosted job and ``make ci``.
CI_PYTEST_WORKERS: Final = 8
DEPENDENCY_TIMEOUT_SECONDS: Final = 900
IMAGE_TLS_TIMEOUT_SECONDS: Final = 3600
BUILD_TIMEOUT_SECONDS: Final = 3600
MAX_LOG_TAIL_BYTES: Final = 4000
KEK_SECRET_FILE: Final = "tenant-kek.secret"  # noqa: S105 - a file name
_BROWSER_OPTIONS: Final = frozenset(
    {
        "--artifact-root",
        "--density",
        "--engine",
        "--record",
        "--run-root",
        "--suite",
        "--theme",
    }
)
_BROWSER_SHARD_OPTIONS: Final = frozenset(
    {
        "--artifact-root",
        "--density",
        "--record",
        "--run-root",
        "--suites",
        "--theme",
    }
)
_CI_OPTIONS: Final = frozenset({"--artifact-root", "--run-root"})


class RenewalRunnerError(IsolationError):
    """Reject a malformed or unprovable renewal-runner invocation."""


class RenewalInterruptError(RenewalRunnerError):
    """Abort the run while still unwinding every owned resource."""


def _fail(message: str) -> Never:
    raise RenewalRunnerError(message)


@dataclass(frozen=True, slots=True)
class ProvisionedDatabase:
    """Endpoint and credential values for one runner-created database."""

    app_dsn: str
    app_password: str
    # The full ID this run's allocation returned: ci-pidfd's lease identity.
    container: str
    # The owned clinic_renewal_db_* name: the only container reference the
    # kill-domain lease grants a Docker command.
    container_name: str
    database: str
    lock_dsn: str
    lock_password: str
    owner_dsn: str
    owner_password: str
    port: int
    postgres_password: str
    super_dsn: str
    super_password: str
    volume: str
    posture_password: str = field(default_factory=secrets.token_urlsafe, repr=False)


def _excluded(path: str) -> bool:
    """Mirror the snapshot exclusion contract for allowlist computation."""
    for part in PurePosixPath(path).parts:
        if part in EXCLUDED_COMPONENTS or part in EXCLUDED_NAMES:
            return True
        if part.startswith(".env.") and part != ".env.example":
            return True
        if part.endswith(EXCLUDED_SUFFIXES):
            return True
    return False


def _repository() -> Path:
    root = Path.cwd()
    if not root.is_absolute() or root.is_symlink():
        _fail("renewal runner must run from a canonical repository root")
    resolved = root.resolve(strict=True)
    if resolved != root:
        _fail("renewal runner repository root is noncanonical")
    git = shutil.which("git")
    if git is None:
        _fail("git executable is unavailable")
    completed = run_bytes(
        (git, "-C", str(root), "rev-parse", "--show-toplevel"),
        Command(COMMAND_TIMEOUT_SECONDS),
    )
    if completed.returncode != 0:
        _fail("renewal runner must run inside a Git checkout")
    try:
        top = Path(completed.stdout.decode("ascii").strip()).resolve(strict=True)
    except (OSError, UnicodeDecodeError) as error:
        message = "renewal runner repository root is not canonical"
        raise RenewalRunnerError(message) from error
    if top != resolved:
        _fail("renewal runner must run from the Git checkout root")
    return resolved


def _artifact_root(raw: str | None, repository: Path) -> Path:
    """Resolve the retained artifact root; it must never poison the snapshot."""
    if raw is None:
        root = (
            repository
            / ".omo"
            / "renewal-runs"
            / f"{utc_now().replace(':', '-')}-{secrets.token_hex(4)}"
        )
    else:
        root = Path(raw)
    if not root.is_absolute() or root.is_symlink():
        _fail("renewal artifact root must be an absolute non-symlink path")
    resolved_parent = root.parent.resolve(strict=False)
    resolved = resolved_parent / root.name
    if resolved != root:
        _fail("renewal artifact root is noncanonical")
    try:
        relative = resolved.relative_to(repository)
    except ValueError:
        relative = None
    if relative is not None and not _excluded(str(PurePosixPath(*relative.parts))):
        _fail("renewal artifact root inside the repository must be excluded")
    resolved.parent.mkdir(mode=MODE_DIRECTORY, parents=True, exist_ok=True)
    ensure_private_directory(resolved)
    return resolved


def _run_root(raw: str | None, artifact_root: Path) -> Path:
    root = artifact_root / "run" if raw is None else Path(raw)
    if not root.is_absolute() or root.is_symlink():
        _fail("renewal run root must be an absolute non-symlink path")
    root.parent.mkdir(mode=MODE_DIRECTORY, parents=True, exist_ok=True)
    ensure_private_directory(root)
    return root


def _resolve_engine(option: str | None) -> str:
    """Return the engine chosen by ``--engine``/``CLINIC_BROWSER_ENGINE``."""
    environment = os.environ.get("CLINIC_BROWSER_ENGINE", "")
    if option is not None and environment and option != environment:
        _fail("--engine and CLINIC_BROWSER_ENGINE name different engines")
    engine = option if option is not None else environment or DEFAULT_ENGINE
    if engine not in ENGINES:
        _fail(f"renewal browser engine is not supported: {engine}")
    return engine


@dataclass(frozen=True, slots=True)
class DisplayRequest:
    """The run's ``--theme``/``--density``; ``None`` keeps today's light/comfortable.

    Width stays per suite: every suite fixes its own widths, so there is no
    ``--widths``.
    """

    theme: str | None = None
    density: str | None = None

    def environment(self) -> dict[str, str]:
        """Return the served app's display variables; refuse an unknown value."""
        chosen = {
            THEME_VARIABLE: DEFAULT_THEME if self.theme is None else self.theme,
            DENSITY_VARIABLE: DEFAULT_DENSITY if self.density is None else self.density,
        }
        try:
            resolve_display(chosen)
        except DisplayValueError as error:
            _fail(str(error))
        return chosen


def _display_receipt(
    request: DisplayRequest, server_environment: Mapping[str, str]
) -> JsonObject:
    """Record the requested display and the one the served app resolves.

    Signed-in pages render the server default for users without a stored
    preference; public pages render no display attributes (light, DESIGN.md).
    """
    theme, density = resolve_display(server_environment)
    return {
        "effective": {
            "public": {"density": DEFAULT_DENSITY, "theme": DEFAULT_THEME},
            "signed_in": {"density": density, "theme": theme},
        },
        "requested": {"density": request.density, "theme": request.theme},
        "signed_in_scope": "users without a stored display preference",
    }


def _managed_executable(engine: str) -> str:
    """Return the Playwright-managed executable path for ``engine``."""
    try:
        with sync_playwright() as driver:
            browser_type = {"firefox": driver.firefox, "webkit": driver.webkit}[engine]
            return browser_type.executable_path
    except PlaywrightError as error:
        message = f"renewal browser engine {engine} is unavailable"
        raise RenewalRunnerError(message) from error


def _resolve_browser(engine: str = DEFAULT_ENGINE) -> str:
    """Return the real executable for ``engine`` or reject the run."""
    override = os.environ.get("CLINIC_RENEWAL_BROWSER_EXECUTABLE", "")
    if engine != DEFAULT_ENGINE:
        if override:
            _fail("renewal browser executable override is Chromium-only")
        candidate = Path(_managed_executable(engine))
        if (
            candidate.is_absolute()
            and candidate.is_file()
            and os.access(candidate, os.X_OK)
        ):
            return str(candidate)
        _fail(
            f"renewal browser engine {engine} is unavailable;"
            f" run `uv run playwright install {engine}`"
        )
    if override:
        candidate = Path(override)
        if (
            candidate.is_absolute()
            and not candidate.is_symlink()
            and candidate.is_file()
            and os.access(candidate, os.X_OK)
        ):
            return str(candidate)
        _fail("renewal browser executable override is not executable")
    for name in BROWSER_CANDIDATES:
        resolved = shutil.which(name)
        if resolved:
            return resolved
    _fail("renewal browser executable is unavailable")


def _validate_serving_dsn(dsn: str) -> str:
    """Accept only a loopback PostgreSQL DSN for the exact app role."""
    try:
        parsed = urlsplit(dsn)
        port = parsed.port
    except ValueError as error:
        message = "renewal serving DSN is malformed"
        raise RenewalRunnerError(message) from error
    role = parsed.username or ""
    host = parsed.hostname or ""
    database = parsed.path.removeprefix("/")
    if (
        parsed.scheme != "postgresql"
        or not parsed.password
        or not host
        or not database
        or "/" in database
        or parsed.fragment
        or port is None
    ):
        _fail("renewal serving DSN is malformed")
    if port == PROTECTED_DATABASE_PORT:
        _fail("renewal serving DSN targets the protected database port")
    if host not in LOOPBACK_HOSTS:
        _fail("renewal serving DSN must target the loopback host")
    if role != APP_ROLE:
        _fail("renewal serving DSN must use the clinic_app role")
    return dsn


def _require_app_role(dsn: str) -> None:
    """Prove the real serving role without instantiating libpq or FFI in the owner."""
    candidate = _validate_serving_dsn(dsn)
    result = run_bytes(
        (sys.executable, "-I", "-S", "-B", str(LAUNCHER), "--serving-role"),
        Command(10, stdin=candidate.encode()),
    )
    if result.returncode == os.EX_NOPERM:
        _fail("renewal serving DSN does not resolve to the clinic_app role")
    if result.returncode or result.stdout or result.stderr:
        _fail("renewal serving DSN cannot authenticate")


def _docker(
    *arguments: str,
    timeout: int = COMMAND_TIMEOUT_SECONDS,
    stdin: bytes | None = None,
    environment: dict[str, str] | None = None,
) -> str:
    executable = shutil.which("docker")
    if executable is None:
        _fail("docker executable is unavailable")
    try:
        completed = run_bytes(
            (executable, *arguments), Command(timeout, stdin=stdin, env=environment)
        )
    except subprocess.TimeoutExpired as error:
        message = "renewal docker command timed out"
        raise RenewalRunnerError(message) from error
    if completed.returncode != 0:
        tail = completed.stderr.decode("utf-8", errors="replace")[-500:]
        _fail(f"renewal docker command failed: {tail.strip()}")
    return completed.stdout.decode("utf-8", errors="replace")


def _unused_loopback_port() -> int:
    for _attempt in range(32):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = int(probe.getsockname()[1])
        if port != PROTECTED_DATABASE_PORT:
            return port
    _fail("no free loopback port")


def _dsn(role: str, password: str, port: int, database: str) -> str:
    encoded = quote(password, safe="")
    return f"postgresql://{role}:{encoded}@127.0.0.1:{port}/{database}"


@contextmanager
def _provision_database(
    repository: Path,
    token: str,
    *,
    docker: Callable[..., str] = _docker,
    memory_backed: bool = False,
) -> Iterator[ProvisionedDatabase]:
    """Create one owned database; coverage may use bounded ephemeral memory."""
    container = f"clinic_renewal_db_{token}"
    volume = f"clinic_renewal_db_{token}_data"
    database = "clinic"
    port = _unused_loopback_port()
    passwords = {
        "POSTGRES_PASSWORD": secrets.token_urlsafe(24),
        "CLINIC_OWNER_PASSWORD": secrets.token_urlsafe(24),
        "CLINIC_APP_PASSWORD": secrets.token_urlsafe(24),
        "CLINIC_SUPER_PASSWORD": secrets.token_urlsafe(24),
        "CLINIC_LOCK_PASSWORD": secrets.token_urlsafe(24),
    }
    bootstrap = repository / "ops/db/bootstrap.sql"
    init = repository / "ops/db/init"
    if not bootstrap.is_file() or not init.is_dir():
        _fail("renewal database bootstrap inputs are missing")
    docker(
        "volume",
        "create",
        *(
            (
                "--driver",
                "local",
                "--opt",
                "type=tmpfs",
                "--opt",
                "device=tmpfs",
                "--opt",
                "o=size=2g,mode=0700",
            )
            if memory_backed
            else ()
        ),
        "--label",
        f"clinic.renewal.run={token}",
        volume,
    )
    owned = ""
    try:
        container_id = docker(
            "run",
            "--detach",
            "--name",
            container,
            "--label",
            f"clinic.renewal.run={token}",
            *(("--memory", "6g", "--memory-swap", "6g") if memory_backed else ()),
            "--publish",
            f"127.0.0.1:{port}:5432/tcp",
            "--env",
            f"POSTGRES_DB={database}",
            "--env",
            "POSTGRES_USER=postgres",
            *(
                argument
                for name, value in sorted(passwords.items())
                for argument in ("--env", f"{name}={value}")
            ),
            "--mount",
            f"type=volume,src={volume},dst=/var/lib/postgresql/data",
            "--mount",
            f"type=bind,src={bootstrap},dst=/opt/clinic/bootstrap.sql,readonly",
            "--mount",
            f"type=bind,src={init},dst=/docker-entrypoint-initdb.d,readonly",
            POSTGRES_IMAGE,
            *TEST_DATABASE_SETTINGS,
        ).strip()
        if len(container_id) != CONTAINER_ID_LENGTH or any(
            ch not in "0123456789abcdef" for ch in container_id
        ):
            _fail("renewal allocator did not return a full container ID")
        # Only this run's full ID proves the unique name is ours. Lease-governed
        # Docker commands address that owned name; the ID stays the identity.
        owned = container
        _await_database(owned, docker=docker)
        yield ProvisionedDatabase(
            _dsn(APP_ROLE, passwords["CLINIC_APP_PASSWORD"], port, database),
            passwords["CLINIC_APP_PASSWORD"],
            container_id,
            owned,
            database,
            _dsn(LOCK_ROLE, passwords["CLINIC_LOCK_PASSWORD"], port, database),
            passwords["CLINIC_LOCK_PASSWORD"],
            _dsn(OWNER_ROLE, passwords["CLINIC_OWNER_PASSWORD"], port, database),
            passwords["CLINIC_OWNER_PASSWORD"],
            port,
            passwords["POSTGRES_PASSWORD"],
            _dsn(SUPER_ROLE, passwords["CLINIC_SUPER_PASSWORD"], port, database),
            passwords["CLINIC_SUPER_PASSWORD"],
            volume,
        )
    finally:
        _remove_owned_database(owned, volume, docker)


def _remove_owned_resource(
    arguments: tuple[str, ...], docker: Callable[..., str]
) -> str | None:
    attempts = 6 if arguments[0] == "volume" else 1
    for attempt in range(attempts):
        try:
            docker(*arguments)
        except RenewalInterruptError:
            raise
        except RenewalRunnerError as error:
            message = str(error).lower()
            if "no such" in message:
                return None
            if "volume is in use" in message and attempt + 1 < attempts:
                time.sleep(0.5)
                continue
            return f"{' '.join(arguments)}: {error}"
        else:
            return None
    return None


def _remove_owned_database(
    container: str,
    volume: str,
    docker: Callable[..., str],
) -> None:
    """Remove both owned resources; never turn failed teardown into success.

    Every removal is attempted even when an earlier one fails or the run is
    interrupted again mid-teardown; resources the daemon reports as absent
    are already removed. Failures propagate with the owned-resource identity
    so recovery can find them, and an in-flight or fresh interruption always
    wins the exit contract.
    """
    pending = sys.exception()
    failures: list[str] = []
    interrupted: RenewalInterruptError | None = None
    for arguments in (
        ("container", "rm", "-f", container),
        ("volume", "rm", volume),
    ):
        if not arguments[-1]:
            continue
        try:
            failure = _remove_owned_resource(arguments, docker)
        except RenewalInterruptError as error:
            interrupted = error
        else:
            if failure is not None:
                failures.append(failure)
    detail = "; ".join(failures)
    if interrupted is not None or isinstance(pending, RenewalInterruptError):
        message = "renewal runner interrupted"
        if detail:
            message = f"{message}; teardown incomplete: {detail}"
        raise RenewalInterruptError(message) from interrupted or pending
    if failures:
        _fail(f"renewal teardown failed; owned resources retained: {detail}")


def _await_database(
    container: str,
    *,
    docker: Callable[..., str],
) -> None:
    deadline = time.monotonic() + DATABASE_READY_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        try:
            docker(
                "exec",
                container,
                "pg_isready",
                "-h",
                "127.0.0.1",
                "-U",
                "postgres",
            )
        except RenewalInterruptError:
            raise
        except RenewalRunnerError:
            time.sleep(DATABASE_POLL_SECONDS)
        else:
            return
    _fail("renewal PostgreSQL never became ready")


def _child_env(extra: dict[str, str]) -> dict[str, str]:
    return {**gate_environment(_repository()), **extra}


def _run_bounded(
    argv: list[str],
    environment: dict[str, str],
    log: Path,
    *,
    timeout: int,
    cwd: Path | None = None,
) -> int:
    """Run one child in its own process group with a hard wall-clock bound."""
    with log.open("wb") as stream:
        try:
            result = run_bytes(
                argv, Command(timeout, cwd=cwd, env=environment, log=stream)
            )
        except subprocess.TimeoutExpired:
            return 124
    return result.returncode


def _migrate(repository: Path, owner_dsn: str, log: Path, *, lock_dsn: str) -> None:
    code = _run_bounded(
        [
            sys.executable,
            "-m",
            "ops.testing.ci_python_workload",
            "manage.py",
            "migrate",
            "--no-input",
        ],
        _child_env(
            {
                "APP_DATABASE_URL": owner_dsn,
                "LOCKS_DATABASE_URL": lock_dsn,
                "CLINIC_DATA_MODE": "synthetic",
                "DJANGO_SETTINGS_MODULE": "config.settings.base",
            }
        ),
        log,
        timeout=MIGRATION_TIMEOUT_SECONDS,
        cwd=repository,
    )
    if code != 0:
        _fail(f"renewal owner-role migrations failed (exit {code})")


def _seed(
    repository: Path,
    owner_dsn: str,
    log: Path,
    secret_environment: dict[str, str] | None = None,
    *,
    lock_dsn: str,
) -> dict[str, str]:
    """Provision the smoke fixture through the owner bootstrap service.

    With a secret store, the organization also receives its tenant DEK so
    protected fields can be written; without one, protected writes fail
    closed exactly as the envelope contract requires.
    """
    organization_id = str(uuid4())
    clinic_id = str(uuid4())
    owner_id = str(uuid4())
    username = f"renewal-owner-{secrets.token_hex(4)}"
    password = secrets.token_urlsafe(18)
    code = _run_bounded(
        [sys.executable, "-m", "ops.testing.renewal_provision"],
        _child_env(
            {
                "APP_DATABASE_URL": owner_dsn,
                "CLINIC_DATA_MODE": "synthetic",
                "DJANGO_SETTINGS_MODULE": "config.settings.base",
                "LOCKS_DATABASE_URL": lock_dsn,
                "RENEWAL_CLINIC_ID": clinic_id,
                "RENEWAL_CLINIC_NAME": "Renewal Smoke Clinic",
                "RENEWAL_CNPJ": "11222333000181",
                "RENEWAL_CRM_UF": "SP",
                "RENEWAL_ORGANIZATION_ID": organization_id,
                "RENEWAL_ORGANIZATION_NAME": "Renewal Smoke Organization",
                "RENEWAL_OWNER_EMAIL": f"{username}@renewal.invalid",
                "RENEWAL_OWNER_ID": owner_id,
                "RENEWAL_OWNER_PASSWORD": password,
                "RENEWAL_OWNER_USERNAME": username,
                "RENEWAL_TIMEZONE": "America/Sao_Paulo",
                **(secret_environment or {}),
            }
        ),
        log,
        timeout=PROVISION_TIMEOUT_SECONDS,
        cwd=repository,
    )
    if code != 0:
        _fail(f"renewal owner-role provisioning failed (exit {code})")
    return {
        "clinic_id": clinic_id,
        "organization_id": organization_id,
        "owner_id": owner_id,
        "password": password,
        "username": username,
    }


@contextmanager
def _synthetic_secret_store(run_root: Path) -> Iterator[dict[str, str]]:
    """Mint one disposable synthetic tenant KEK for this run's runtime.

    Protected fields fail closed without a configured secret store
    (``apps/core/secrets.py``). The ``synthetic-file`` backend is the
    rehearsal stand-in for the approved managed store; its material lives in
    a private runtime child of the run root and is removed with it.
    """
    with runtime_directory(run_root, purpose="renewal-secrets") as root:
        write_no_replace(
            root / KEK_SECRET_FILE,
            secrets.token_hex(32).encode("ascii"),
            mode=MODE_PRIVATE,
        )
        write_no_replace(
            root / "psp-observer-v1.secret",
            secrets.token_hex(32).encode("ascii"),
            mode=MODE_PRIVATE,
        )
        yield {
            "CLINIC_SECRET_BACKEND": "synthetic-file",
            "CLINIC_SECRET_DIR": str(root),
        }


def _synthetic_adapters(suite: str) -> dict[str, str]:
    """Opt one suite's runtime into exactly the synthetic adapters it drives."""
    resilience_mode = os.environ.get("CLINIC_RENEWAL_RESILIENCE_MODE", "down")
    if suite == "resilience" and resilience_mode not in {"down", "slow", "ambiguous"}:
        _fail("invalid resilience fault mode")
    return {
        **(
            {"COMMS_SYNTHETIC_CHANNELS": "email,sms,whatsapp"}
            if suite in {"reminders", "messages"}
            else {}
        ),
        **({"TELECONSULT_SYNTHETIC_PROVIDER": "true"} if suite in VIDEO_SUITES else {}),
        **(
            {
                "PRESCRIPTION_SYNTHETIC_SIGNING": "true",
                "PHYSICIAN_SYNTHETIC_REGISTRY": "true",
                "COMMS_SYNTHETIC_CHANNELS": "email",
            }
            if suite in SIGNING_SUITES
            else {}
        ),
        **({"BILLING_SYNTHETIC_PIX": "true"} if suite in PAYMENT_SUITES else {}),
        **(
            {"BILLING_SYNTHETIC_PSP": "true"}
            if suite == "billing" or suite in FLAGSHIP_SUITES
            else {}
        ),
        **(
            {"ORDERS_SYNTHETIC_LAB_ENABLED": "true"}
            if suite == "results" or suite in FLAGSHIP_SUITES
            else {}
        ),
        # Each resilience run drives one mode through all five real boundaries.
        **(
            {
                "BILLING_SYNTHETIC_PIX": "true",
                "CLINIC_SYNTHETIC_FAULTS": ",".join(
                    f"{family}={resilience_mode}"
                    for family in ("ai", "video", "messaging", "payment", "signing")
                ),
                "CLINIC_RENEWAL_RESILIENCE_MODE": resilience_mode,
                "CLINIC_ENTERPRISE_SYNTHETIC": "true",
                "COMMS_SYNTHETIC_CHANNELS": "email,sms,whatsapp",
                "TELECONSULT_SYNTHETIC_PROVIDER": "true",
                "PHYSICIAN_SYNTHETIC_REGISTRY": "true",
                "PRESCRIPTION_SYNTHETIC_SIGNING": "true",
            }
            if suite == "resilience"
            else {}
        ),
        # Governance approves support grants only with the enterprise simulation.
        **(
            {"CLINIC_ENTERPRISE_SYNTHETIC": "true"}
            if suite == "support-diagnostics"
            else {}
        ),
        # Every channel, after the signing slice narrowed it to email.
        **(
            {"COMMS_SYNTHETIC_CHANNELS": "email,sms,whatsapp"}
            if suite in FLAGSHIP_SUITES
            else {}
        ),
        # A reserved .invalid address, so the contact page renders its link.
        **(
            {"CLINIC_WEBSITE_CONTACT_EMAIL": "equipe@clinic-ops.invalid"}
            if suite == "website"
            else {}
        ),
    }


def _server_environment(app_dsn: str, lock_dsn: str) -> dict[str, str]:
    return _child_env(
        {
            "ALLOWED_HOSTS": "127.0.0.1,localhost",
            "APP_DATABASE_URL": app_dsn,
            "LOCKS_DATABASE_URL": lock_dsn,
            # Browser journeys exercise real dispatch boundaries through
            # outbox records and worker subprocesses; the in-process
            # broker exists only so request-time apply_async does not
            # crash the view. Cross-process delivery is proven by the
            # real Redis broker gate.
            "CELERY_BROKER_URL": "memory://",
            "CLINIC_DATA_MODE": "synthetic",
            "DJANGO_SETTINGS_MODULE": "config.settings.renewal",
            "SECRET_KEY": secrets.token_urlsafe(48),
        }
    )


def _pytest_environment(  # noqa: PLR0913 - closed fixture inputs.
    *,
    base_url: str,
    artifact_root: Path,
    browser: str,
    engine: str,
    username: str,
    password: str,
    secret_key: str,
    lock_dsn: str,
) -> dict[str, str]:
    """Export only the private runner-to-fixture inputs to the suite child."""
    return _child_env(
        {
            # The suite's own settings and every worker it spawns need the
            # clinic_lock session DSN; workers get it as a fixture secret.
            # Named here, never inherited: see PYTEST_SETTINGS_MODULE.
            "DJANGO_SETTINGS_MODULE": PYTEST_SETTINGS_MODULE,
            "CLINIC_RENEWAL_LOCKS_DATABASE_URL": lock_dsn,
            "LOCKS_DATABASE_URL": lock_dsn,
            # Suite fixtures and worker subprocesses never reach a host Redis.
            "CELERY_BROKER_URL": "memory://",
            "CLINIC_DATA_MODE": "synthetic",
            "CLINIC_BROWSER_ENGINE": engine,
            "CLINIC_RENEWAL_ARTIFACT_ROOT": str(artifact_root),
            "CLINIC_RENEWAL_BASE_URL": base_url,
            "CLINIC_RENEWAL_BROWSER_EXECUTABLE": browser,
            "CLINIC_RENEWAL_PASSWORD": password,
            "CLINIC_RENEWAL_USERNAME": username,
            "SECRET_KEY": secret_key,
        }
    )


def _junit_verdict(path: Path) -> tuple[int, int, int, int]:
    """Return (tests, failures, errors, skipped) from the suite junit report."""
    if not path.is_file() or path.is_symlink():
        _fail("renewal suite produced no junit report")
    try:
        document = ET.parse(path)  # noqa: S314 - runner-owned file.
    except ET.ParseError as error:
        message = "renewal suite junit report is malformed"
        raise RenewalRunnerError(message) from error
    root = document.getroot()
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    if not suites:
        _fail("renewal suite junit report has no testsuite")
    counts = [0, 0, 0, 0]
    for suite in suites:
        for index, name in enumerate(("tests", "failures", "errors", "skipped")):
            raw = suite.get(name, "")
            if not raw.isdecimal():
                _fail("renewal suite junit report is malformed")
            counts[index] += int(raw)
    return counts[0], counts[1], counts[2], counts[3]


def _passing_tests(junit: Path, pytest_code: int) -> int:
    """Return the suite's test count, refusing a missing, empty or failed run."""
    if not junit.is_file():
        _fail(f"renewal suite produced no junit report (pytest exit {pytest_code})")
    tests, failures, errors, skipped = _junit_verdict(junit)
    if tests == 0:
        _fail("renewal suite ran zero tests")
    if skipped:
        _fail("renewal suite skipped tests; the run proves nothing")
    if pytest_code != 0 or failures or errors:
        _fail(f"renewal suite failed (pytest exit {pytest_code})")
    return tests


def _capture_source(
    repository: Path,
    run_root: Path,
    record: Path | None,
) -> tuple[JsonObject, str]:
    """Bind this run to the current worktree bytes through the snapshot contract."""
    if record is not None:
        verified = verify_current_source_record(repository, record, run_root)
        manifest = verified["snapshot_manifest"]
        if not isinstance(manifest, dict):
            _fail("renewal source record is malformed")
        digest = verified["snapshot_manifest_sha256"]
        if not isinstance(digest, str):
            _fail("renewal source record is malformed")
        return manifest, digest
    authorized = _authorized_untracked(repository)
    with runtime_directory(run_root, purpose="renewal-source") as staging:
        manifest, digest = capture_current_source(
            repository,
            staging,
            authorized_untracked=authorized,
        )
    return manifest, digest


def _authorized_untracked(repository: Path) -> tuple[str, ...]:
    git = shutil.which("git")
    if git is None:
        _fail("git executable is unavailable")
    completed = run_bytes(
        (
            git,
            "-C",
            str(repository),
            "ls-files",
            "--others",
            "--exclude-standard",
            "-z",
        ),
        Command(COMMAND_TIMEOUT_SECONDS),
    )
    if completed.returncode != 0:
        _fail("renewal untracked enumeration failed")
    paths = completed.stdout.decode("utf-8").split("\0")
    return tuple(sorted(path for path in paths if path and not _excluded(path)))


def _run_browser_suite(  # noqa: PLR0913 - one suite run needs its full context
    repository: Path,
    suite: str,
    artifact_root: Path,
    run_root: Path,
    record: Path | None,
    engine: str = DEFAULT_ENGINE,
    display: DisplayRequest | None = None,
    *,
    shared_database: ProvisionedDatabase | None = None,
    shared_fixture: dict[str, str] | None = None,
    shared_secret_env: dict[str, str] | None = None,
) -> JsonObject:
    """Execute one registered suite against the real supervised runtime."""
    request = DisplayRequest() if display is None else display
    display_environment = request.environment()
    browser = _resolve_browser(engine)
    manifest, digest = _capture_source(repository, run_root, record)
    browser_root = artifact_root / "browser"
    ensure_private_directory(browser_root)
    junit = browser_root / f"junit-{suite}.xml"
    pytest_log = artifact_root / "pytest.log"
    server_log = artifact_root / "server.log"
    provisioned: ProvisionedDatabase | None = None
    fixture: dict[str, str] = {"password": "", "username": ""}
    sentinel_receipt: JsonObject | None = None
    secret_ctx = (
        contextlib.nullcontext(shared_secret_env)
        if shared_secret_env is not None
        else _synthetic_secret_store(run_root)
    )
    database_ctx = (
        contextlib.nullcontext(shared_database)
        if shared_database is not None
        else _provision_database(repository, secrets.token_hex(8))
    )
    with (
        secret_ctx as secret_environment,
        database_ctx as database,
        contextlib.ExitStack() as extra_processes,
    ):
        provisioned = database
        if shared_database is None or shared_fixture is None:
            _migrate(
                repository,
                provisioned.owner_dsn,
                pytest_log,
                lock_dsn=provisioned.lock_dsn,
            )
            fixture = _seed(
                repository,
                provisioned.owner_dsn,
                pytest_log,
                secret_environment,
                lock_dsn=provisioned.lock_dsn,
            )
        else:
            fixture = dict(shared_fixture)
        app_dsn, lock_dsn = (
            _validate_serving_dsn(provisioned.app_dsn),
            provisioned.lock_dsn,
        )
        _require_app_role(app_dsn)
        spawned: list[SupervisedMaster] = []
        server_environment = {
            **_server_environment(app_dsn, lock_dsn),
            **display_environment,
            **secret_environment,
            **_synthetic_adapters(suite),
            **(
                {
                    "SCRIBE_SYNTHETIC_CAPTURE": "1",
                    "SCRIBE_MEDIA_ROOT": str(run_root / "scribe-media"),
                }
                if suite == "scribe-capture" or suite in FLAGSHIP_SUITES
                else {}
            ),
        }
        extra_processes.enter_context(
            realtime_broker(
                repository,
                server_environment,
                run_root,
                enabled=suite in REALTIME_SUITES,
            )
        )
        frames = extra_processes.enter_context(
            broker_tap(
                server_environment["REALTIME_REDIS_URL"]
                if suite in REALTIME_SUITES
                else None
            )
        )
        try:
            with reserve_listener() as listener:
                port, listener_fd = int(listener.getsockname()[1]), listener.fileno()
                master = start_master(
                    [
                        sys.executable,
                        "-m",
                        "ops.testing.ci_python_workload",
                        *supervised_argv(
                            Path(sys.executable),
                            listener_fd,
                            artifact_root / "access.log",
                        )[2:],
                    ],
                    server_environment,
                    server_log,
                    owner=spawned,
                    pass_fds=(listener_fd,),
                )
            wait_until_ready(port, server_log, master.process)
            port_for_browser = extra_processes.enter_context(
                browser_endpoint(
                    repository,
                    server_environment,
                    run_root,
                    port,
                    enabled=suite in REALTIME_SUITES,
                )
            )
            base_url = f"http://127.0.0.1:{port_for_browser}"
            # Workers spawned by the suite read protected fields too.
            suite_environment = {
                **_pytest_environment(
                    base_url=base_url,
                    artifact_root=browser_root,
                    browser=browser,
                    engine=engine,
                    username=fixture["username"],
                    password=fixture["password"],
                    secret_key=server_environment["SECRET_KEY"],
                    lock_dsn=lock_dsn,
                ),
                **secret_environment,
                **(_synthetic_adapters(suite) if suite == "resilience" else {}),
                **(
                    {"CLINIC_BROWSER_FAKE_MEDIA": "1"}
                    if suite == "scribe-capture" or suite in FLAGSHIP_SUITES
                    else {}
                ),
            }
            # Owner access is fixture-only; Gunicorn retains clinic_app.
            suite_environment.update(
                {
                    "CLINIC_RENEWAL_FIXTURE_DATABASE_URL": provisioned.owner_dsn,
                    "CLINIC_RENEWAL_CLINIC_ID": fixture["clinic_id"],
                    "CLINIC_RENEWAL_ORGANIZATION_ID": fixture["organization_id"],
                    **(
                        {"CLINIC_RENEWAL_WORKER_DATABASE_URL": app_dsn}
                        if suite in {"agenda", "reminders", "messages", "resilience"}
                        or suite in VIDEO_SUITES
                        or suite in SIGNING_SUITES
                        else {}
                    ),
                    # Realtime workers store leases on the served stream's broker.
                    **(
                        {
                            "CLINIC_RENEWAL_REALTIME_REDIS_URL": server_environment[
                                "REALTIME_REDIS_URL"
                            ]
                        }
                        if suite in REALTIME_SUITES
                        else {}
                    ),
                }
                if suite in FIXTURE_SUITES and provisioned is not None
                else {}
            )
            pytest_code = _run_bounded(
                [
                    sys.executable,
                    "-m",
                    "ops.testing.ci_python_workload",
                    "pytest",
                    "-q",
                    "--tb=short",
                    "-p",
                    "no:cacheprovider",
                    f"--junitxml={junit}",
                    *SUITES[suite],
                ],
                suite_environment,
                pytest_log,
                timeout=PYTEST_TIMEOUT_SECONDS,
                cwd=repository,
            )
            if provisioned is not None and pytest_code == 0:
                sentinel_receipt = scan_suite_runtime(
                    suite=suite,
                    base_url=f"http://127.0.0.1:{port}",
                    artifact_root=artifact_root,
                    browser_root=browser_root,
                    frames=frames,
                    super_dsn=provisioned.super_dsn,
                    self_injecting=suite_injects_sentinels(SUITES[suite], repository),
                )
        finally:
            if spawned:
                _terminate_master(spawned[0], port=port)
    tests = _passing_tests(junit, pytest_code)
    entries = manifest.get("entries")
    flagship = (
        _flagship_report(browser_root, suite, sentinel_receipt)
        if suite in FLAGSHIP_SUITES
        else {}
    )
    return {
        **flagship,
        "artifact_root": str(artifact_root),
        "base_url": base_url,
        "browser": browser,
        "display": _display_receipt(request, server_environment),
        "engine": engine,
        "pytest_exit": pytest_code,
        "revision_sha": manifest.get("base_revision_sha"),
        "runtime_role": APP_ROLE,
        "schema_version": 1,
        "source_entry_count": len(entries) if isinstance(entries, list) else 0,
        "source_manifest_sha256": digest,
        "suite": suite,
        "tests": tests,
        "tree_sha": manifest.get("base_tree_sha"),
        "verified_record": str(record) if record is not None else None,
    }


def _require_flagship_sets(suite: str, adapters: set[str], legs: set[object]) -> None:
    """Fail unless the suite labels and blocks exactly its required entries."""
    expected_adapters, expected_legs = FLAGSHIP_EXPECTED[suite]
    if adapters != expected_adapters:
        _fail(f"flagship suite {suite} adapter set differs from its required set")
    if legs != expected_legs:
        _fail(f"flagship suite {suite} BLOCKED-ON-EG leg set differs from its set")


def _flagship_report(
    browser_root: Path, suite: str, sentinel: JsonObject | None
) -> JsonObject:
    """Bind a flagship suite's adapter labels, EG legs and sentinel scan.

    The suite writes ``<browser root>/<suite>/flagship.json``; every adapter
    must be labelled ``real`` or ``synthetic`` and every provider leg must be
    ``BLOCKED-ON-EG``, so a synthetic run can never read as live readiness.
    """
    if sentinel is None:
        _fail(f"flagship suite {suite} ran without the runtime sentinel scan")
    path = browser_root / suite / FLAGSHIP_REPORT
    if path.is_symlink() or not path.is_file():
        _fail(f"flagship suite {suite} wrote no {FLAGSHIP_REPORT}")
    try:
        flagship = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as error:
        message = f"flagship suite {suite} report is malformed"
        raise RenewalRunnerError(message) from error
    if not isinstance(flagship, dict) or flagship.get("suite") != suite:
        _fail(f"flagship suite {suite} report names another suite")
    adapters = flagship.get("adapters")
    legs = flagship.get("blocked_on_eg")
    if not isinstance(adapters, dict) or not adapters:
        _fail(f"flagship suite {suite} labels no adapter")
    if any(
        not isinstance(entry, dict) or entry.get("label") not in {"real", "synthetic"}
        for entry in adapters.values()
    ):
        _fail(f"flagship suite {suite} has an adapter without a real/synthetic label")
    if not isinstance(legs, list) or not legs:
        _fail(f"flagship suite {suite} asserts no BLOCKED-ON-EG provider leg")
    if any(
        not isinstance(leg, dict) or leg.get("status") != "BLOCKED-ON-EG"
        for leg in legs
    ):
        _fail(f"flagship suite {suite} reports a provider leg that is not blocked")
    _require_flagship_sets(
        suite, set(adapters), {leg.get("capability") for leg in legs}
    )
    findings = sentinel.get("findings")
    return {
        "adapters": adapters,
        "blocked_on_eg": legs,
        "covers": flagship.get("covers", []),
        "sentinel_scan": {
            "clean": sentinel.get("clean") is True,
            "findings": len(findings) if isinstance(findings, list) else None,
            "scanned": sentinel.get("scanned"),
            "receipt": RECEIPT,
        },
    }


def _gate_static(repository: Path, logs: Path) -> list[JsonObject]:
    results: list[JsonObject] = []
    for name, argv in (
        ("ruff-check", ["ruff", "check", "."]),
        ("ruff-format", ["ruff", "format", "--check", "."]),
        ("mypy", ["mypy", "."]),
    ):
        code = _run_bounded(
            [sys.executable, "-m", "ops.testing.ci_python_workload", *argv],
            _child_env({}),
            logs / f"gate-static-{name}.log",
            timeout=STATIC_GATE_TIMEOUT_SECONDS,
            cwd=repository,
        )
        results.append({"command": name, "exit": code})
    return results


def _terminate_master(master: SupervisedMaster, *, port: int | None = None) -> None:
    """Terminate the supervised group; propagate any observed interruption.

    The bounded TERM/KILL/reap is retried once so a second signal cannot
    abandon cleanup, but a cancellation observed during teardown is never
    swallowed: it is re-raised even when the retry succeeds.
    """
    interrupted: RenewalInterruptError | None = None
    for _attempt in range(2):
        try:
            master.terminate()
        except RenewalInterruptError as error:
            if interrupted is None:
                interrupted = error
        else:
            break
    if interrupted is not None:
        raise interrupted
    if port is not None:
        require_released_port(port)


def _gate_migration(
    repository: Path,
    logs: Path,
    token: str,
) -> list[JsonObject]:
    """Check migration drift against the task-owned database, not localhost."""
    with _provision_database(repository, f"mig{token}") as database:
        code = _run_bounded(
            [
                sys.executable,
                "-m",
                "ops.testing.ci_python_workload",
                "manage.py",
                "makemigrations",
                "--check",
                "--dry-run",
            ],
            _child_env(
                {
                    "DJANGO_SETTINGS_MODULE": "config.settings.test",
                    "MIGRATION_DATABASE_URL": database.owner_dsn,
                }
            ),
            logs / "gate-migration.log",
            timeout=MIGRATION_TIMEOUT_SECONDS,
            cwd=repository,
        )
    return [{"command": "makemigrations-check", "exit": code}]


def _create_test_database(
    repository: Path,
    database: ProvisionedDatabase,
    *,
    docker: Callable[..., str] = _docker,
) -> None:
    """Mirror ``make db-bootstrap``: owner-owned test DB plus role bootstrap."""
    test_name = f"test_{database.database}"
    docker(
        "exec",
        "-i",
        "-e",
        f"PGPASSWORD={database.postgres_password}",
        database.container_name,
        "psql",
        "-h",
        "127.0.0.1",
        "-U",
        "postgres",
        "-d",
        database.database,
        "-v",
        "ON_ERROR_STOP=1",
        "-c",
        f"CREATE DATABASE {test_name} OWNER {OWNER_ROLE}",
    )
    bootstrap = (repository / "ops/db/bootstrap.sql").read_bytes()
    docker(
        "exec",
        "-i",
        "-e",
        f"PGPASSWORD={database.postgres_password}",
        "-e",
        f"CLINIC_OWNER_PASSWORD={database.owner_password}",
        "-e",
        f"CLINIC_APP_PASSWORD={database.app_password}",
        "-e",
        f"CLINIC_SUPER_PASSWORD={database.super_password}",
        "-e",
        f"CLINIC_LOCK_PASSWORD={database.lock_password}",
        "-e",
        "CLINIC_POSTURE_PASSWORD",
        database.container_name,
        "psql",
        "-h",
        "127.0.0.1",
        "-U",
        "postgres",
        "-d",
        test_name,
        "-v",
        "ON_ERROR_STOP=1",
        "-v",
        f"database_name={test_name}",
        "-v",
        "app_schema=clinic_app",
        "-f",
        "-",
        stdin=bootstrap,
        environment={
            **os.environ,
            "CLINIC_POSTURE_PASSWORD": database.posture_password,
        },
    )


def _gate_coverage(
    repository: Path,
    logs: Path,
    token: str,
) -> list[JsonObject]:
    with _provision_database(repository, f"ci{token}", memory_backed=True) as database:
        _create_test_database(repository, database)
        _migrate(
            repository,
            database.owner_dsn,
            logs / "gate-coverage-migrate.log",
            lock_dsn=database.lock_dsn,
        )
        environment = _child_env(
            {
                "APP_DATABASE_URL": database.app_dsn,
                "LOCKS_DATABASE_URL": database.lock_dsn,
                # As in hosted CI: the default broker is a host Redis that
                # may belong to another project.
                "CELERY_BROKER_URL": "memory://",
                "CLINIC_POSTURE_PASSWORD": database.posture_password,
                # Keep profiles out of subsequent current-source image inputs.
                "COVERAGE_FILE": str(logs / "coverage.data"),
                "DJANGO_SETTINGS_MODULE": "config.settings.test",
                "MIGRATION_DATABASE_URL": database.owner_dsn,
                "TEST_SUPERUSER_DATABASE_URL": database.super_dsn,
            }
        )
        # The hosted job's own command: coverage-targets.txt, the 90% floor
        # and the parallel + serial phases live in ops.testing.ci_pytest.
        code = _run_bounded(
            [
                sys.executable,
                "-m",
                "ops.testing.ci_pytest",
                f"--workers={CI_PYTEST_WORKERS}",
                f"--work-root={logs / 'ci-pytest'}",
                "--",
                "-vv",
                "--durations=30",
            ],
            environment,
            logs / "gate-coverage.log",
            timeout=COVERAGE_TIMEOUT_SECONDS,
            cwd=repository,
        )
    return [{"command": "coverage", "exit": code}]


def _gate_dependency(repository: Path, logs: Path) -> list[JsonObject]:
    code = _run_bounded(
        [
            sys.executable,
            "-m",
            "ops.testing.ci_python_workload",
            "pip_audit",
            "--local",
        ],
        _child_env({}),
        logs / "gate-dependency.log",
        timeout=DEPENDENCY_TIMEOUT_SECONDS,
        cwd=repository,
    )
    return [{"command": "pip-audit", "exit": code}]


def _host_network_builder(context: Path, contract: JsonObject, iidfile: Path) -> None:
    """Build with ``--network=host`` for this workstation's VPN tunnel.

    The 1412-MTU route blackholes Docker bridge egress; image bytes and
    labels are identical to the stock builder.
    """
    suites = contract.get("available_suite_ids")
    if not isinstance(suites, list):
        _fail("current-source contract suites are invalid")
    docker = shutil.which("docker")
    if docker is None:
        _fail("docker executable is unavailable")
    code = _run_bounded(
        [
            docker,
            "build",
            "--network=host",
            "--platform=linux/amd64",
            "--file",
            str(context / "Dockerfile"),
            "--iidfile",
            str(iidfile),
            "--build-arg",
            "TARGETARCH=amd64",
            "--build-arg",
            f"CLINIC_REVISION_SHA={contract['revision_sha']}",
            "--build-arg",
            f"CLINIC_TREE_SHA={contract['tree_sha']}",
            "--build-arg",
            f"CLINIC_SOURCE_MANIFEST_SHA256={contract['source_manifest_sha256']}",
            "--build-arg",
            f"CLINIC_SOURCE_ENTRY_COUNT={contract['source_entry_count']}",
            "--build-arg",
            "CLINIC_AVAILABLE_SUITE_IDS=" + ",".join(str(item) for item in suites),
            str(context),
        ],
        _child_env({}),
        iidfile.parent / "docker-build.log",
        timeout=BUILD_TIMEOUT_SECONDS,
    )
    if code != 0:
        _fail("candidate image build failed")


def _gate_image_tls(
    repository: Path,
    logs: Path,
    run_root: Path,
) -> list[JsonObject]:
    """Build the current-source pair and run the real TLS smoke gate."""
    record = logs / "current-source-record.json"
    authorized = _authorized_untracked(repository)
    if os.environ.get("CLINIC_RENEWAL_BUILD_HOST_NETWORK") == "1":
        from ops.testing.current_source_snapshot import (  # noqa: PLC0415
            CONTEXT_KINDS,
            build_current_source_record,
        )

        build_current_source_record(
            repository,
            run_root,
            record,
            authorized_untracked=authorized,
            kinds=CONTEXT_KINDS,
            builders={
                "application": _host_network_builder,
                "browser-runner": _host_network_builder,
            },
        )
        build_code = 0
    else:
        allowlist = logs / "current-source-allowlist.txt"
        allowlist.write_text("".join(f"{path}\n" for path in authorized))
        allowlist.chmod(MODE_PRIVATE)
        build_code = _run_bounded(
            [
                sys.executable,
                "-m",
                "ops.testing.current_source_snapshot",
                "build",
                "--repository",
                str(repository),
                "--run-root",
                str(run_root),
                "--report",
                str(record),
                "--allowlist",
                str(allowlist),
            ],
            _child_env({}),
            logs / "gate-image-tls-build.log",
            timeout=BUILD_TIMEOUT_SECONDS,
            cwd=repository,
        )
    results: list[JsonObject] = [
        {"command": "current-source-build", "exit": build_code}
    ]
    if build_code != 0:
        return results
    smoke_code = _run_bounded(
        [
            sys.executable,
            "-m",
            "ops.testing.https_image_controller",
            "smoke-current-source",
            "--record",
            str(record),
            "--run-root",
            str(run_root),
        ],
        _child_env({}),
        logs / "gate-image-tls-smoke.log",
        timeout=IMAGE_TLS_TIMEOUT_SECONDS,
        cwd=repository,
    )
    results.append({"command": "smoke-current-source", "exit": smoke_code})
    return results


def _gate_browser(
    repository: Path,
    artifact_root: Path,
    run_root: Path,
) -> list[JsonObject]:
    results: list[JsonObject] = []
    for suite in sorted(SUITES):
        suite_root = artifact_root / f"ci-{suite}"
        ensure_private_directory(suite_root)
        try:
            report = _run_browser_suite(
                repository, suite, suite_root, run_root, None, DEFAULT_ENGINE
            )
            code = 0
        except RenewalInterruptError:
            raise
        except (IsolationError, OSError) as error:
            report = {"error": str(error)}
            code = 2
        write_no_replace(
            suite_root / "report.json",
            canonical_bytes(report),
            mode=MODE_PRIVATE,
        )
        results.append({"command": f"browser-{suite}", "exit": code})
    return results


def _run_ci(repository: Path, artifact_root: Path, run_root: Path) -> int:
    """Run every renewal CI gate in order and aggregate the exits."""
    logs = artifact_root / "gates"
    ensure_private_directory(logs)
    token = secrets.token_hex(6)
    gates: dict[str, JsonValue] = {}
    gate_functions: dict[str, Callable[[], list[JsonObject]]] = {
        "static": lambda: _gate_static(repository, logs),
        "migration": lambda: _gate_migration(repository, logs, token),
        "coverage": lambda: _gate_coverage(repository, logs, token),
        "dependency": lambda: _gate_dependency(repository, logs),
        "image-tls": lambda: _gate_image_tls(repository, logs, run_root),
        "browser": lambda: _gate_browser(repository, artifact_root, run_root),
    }
    for name in CI_GATES:
        results: list[JsonObject]
        try:
            results = gate_functions[name]()
        except RenewalInterruptError as error:
            # Cancellation is not a gate failure: record the interrupted gate,
            # keep a best-effort partial report, and stop scheduling gates.
            gates[name] = cast(
                "list[JsonValue]",
                [{"command": name, "exit": 130, "error": str(error)}],
            )
            with contextlib.suppress(IsolationError, OSError):
                _write_ci_report(artifact_root, gates)
            raise
        except (IsolationError, OSError) as error:
            results = [{"command": name, "exit": 2, "error": str(error)}]
        gates[name] = cast("list[JsonValue]", results)
    exits = _write_ci_report(artifact_root, gates)
    return 0 if exits and all(code == 0 for code in exits) else 1


def _write_ci_report(artifact_root: Path, gates: dict[str, JsonValue]) -> list[int]:
    """Persist and echo the aggregated gate report; return the exits."""
    exits = [
        int(str(item["exit"]))
        for results in gates.values()
        for item in cast("list[JsonObject]", results)
    ]
    report: JsonObject = {
        "artifact_root": str(artifact_root),
        "gates": gates,
        "ok": all(code == 0 for code in exits),
        "schema_version": 1,
    }
    write_no_replace(
        artifact_root / "ci-report.json",
        canonical_bytes(report),
        mode=MODE_PRIVATE,
    )
    sys.stdout.write(canonical_bytes(report).decode())
    return exits


def _options(arguments: list[str], allowed: frozenset[str]) -> dict[str, str]:
    options: dict[str, str] = {}
    index = 0
    while index < len(arguments):
        name = arguments[index]
        if (
            name not in allowed
            or name in options
            or index + 1 >= len(arguments)
            or arguments[index + 1].startswith("--")
        ):
            _fail("invalid renewal-runner command grammar")
        options[name] = arguments[index + 1]
        index += 2
    return options


def _browser(arguments: list[str]) -> int:
    options = _options(arguments, _BROWSER_OPTIONS)
    suite = options.get("--suite", "")
    if suite not in SUITES:
        _fail(f"renewal browser suite is not registered: {suite or '(missing)'}")
    engine = _resolve_engine(options.get("--engine"))
    display = DisplayRequest(options.get("--theme"), options.get("--density"))
    display.environment()  # refuse an unknown value before any provisioning
    capabilities = require_pidfd_support()
    repository = _repository()
    artifact_root = _artifact_root(options.get("--artifact-root"), repository)
    write_hosted_record(
        artifact_root,
        suite if engine == DEFAULT_ENGINE else f"{suite}@{engine}",
        capabilities,
    )
    run_root = _run_root(options.get("--run-root"), artifact_root)
    record = options.get("--record")
    report = _run_browser_suite(
        repository,
        suite,
        artifact_root,
        run_root,
        Path(record) if record else None,
        engine,
        display,
    )
    write_no_replace(
        artifact_root / "report.json",
        canonical_bytes(report),
        mode=MODE_PRIVATE,
    )
    sys.stdout.write(canonical_bytes(report).decode())
    return 0


def _psql_admin(database: ProvisionedDatabase, sql_text: str) -> None:
    _docker(
        "exec",
        "-i",
        "-e",
        f"PGPASSWORD={database.postgres_password}",
        database.container_name,
        "psql",
        "-h",
        "127.0.0.1",
        "-U",
        "postgres",
        "-d",
        "postgres",
        "-v",
        "ON_ERROR_STOP=1",
        "-c",
        sql_text,
    )


def _clone_suite_database(
    template: ProvisionedDatabase, clone_name: str
) -> ProvisionedDatabase:
    if not re.fullmatch(r"clinic_leg_[0-9]{1,3}", clone_name):
        _fail(f"invalid clone database name: {clone_name}")
    if template.database != "clinic":
        _fail(f"invalid template database name: {template.database}")
    _psql_admin(
        template,
        "SELECT pg_catalog.pg_terminate_backend(pid) "
        "FROM pg_catalog.pg_stat_activity "
        "WHERE datname = 'clinic' AND pid <> pg_backend_pid()",
    )
    _psql_admin(
        template,
        f"CREATE DATABASE {clone_name} TEMPLATE clinic OWNER clinic_owner",
    )
    # Database-level privileges are not copied from a template; replay
    # bootstrap.sql's exact REVOKE FROM PUBLIC + GRANT CONNECT grants.
    _psql_admin(
        template,
        f"REVOKE ALL ON DATABASE {clone_name} FROM PUBLIC; "
        f"GRANT CONNECT ON DATABASE {clone_name} TO "
        "clinic_owner, clinic_app, clinic_agent, clinic_super, "
        "clinic_lock, clinic_posture",
    )
    return replace(
        template,
        database=clone_name,
        app_dsn=_dsn(APP_ROLE, template.app_password, template.port, clone_name),
        lock_dsn=_dsn(LOCK_ROLE, template.lock_password, template.port, clone_name),
        owner_dsn=_dsn(OWNER_ROLE, template.owner_password, template.port, clone_name),
        super_dsn=_dsn(SUPER_ROLE, template.super_password, template.port, clone_name),
    )


def _drop_suite_database(template: ProvisionedDatabase, clone_name: str) -> None:
    if not re.fullmatch(r"clinic_leg_[0-9]{1,3}", clone_name):
        return
    with contextlib.suppress(RenewalRunnerError):
        _psql_admin(template, f"DROP DATABASE IF EXISTS {clone_name} WITH (FORCE)")


def _secret_free_log_tail(
    log_path: Path, database: ProvisionedDatabase, fixture: dict[str, str]
) -> str:
    if not log_path.is_file():
        return "(no pytest.log)"
    raw = log_path.read_bytes()[-MAX_LOG_TAIL_BYTES:].decode("utf-8", errors="replace")
    for value in (
        database.app_password,
        database.owner_password,
        database.lock_password,
        database.super_password,
        database.postgres_password,
        fixture.get("password", ""),
    ):
        if value:
            raw = raw.replace(value, "[REDACTED]")
    return re.sub(r"://[^:/@\s]+:[^@\s]+@", "://[REDACTED]@", raw)


def _browser_shard(arguments: list[str]) -> int:
    options = _options(arguments, _BROWSER_SHARD_OPTIONS)
    raw_suites = options.get("--suites", "")
    if not raw_suites:
        _fail("renewal browser-shard requires --suites")
    entries: list[tuple[str, str, str]] = []
    for item in raw_suites.split(","):
        suite, sep, engine_part = item.partition("@")
        if suite not in SUITES or (sep and not engine_part):
            _fail(f"renewal browser suite is not registered: {item or '(missing)'}")
        engine = _resolve_engine(engine_part or None)
        label = suite if engine == DEFAULT_ENGINE else f"{suite}@{engine}"
        entries.append((suite, engine, label))
    display = DisplayRequest(options.get("--theme"), options.get("--density"))
    display.environment()
    capabilities = require_pidfd_support()
    repository = _repository()
    artifact_root = _artifact_root(options.get("--artifact-root"), repository)
    run_root = _run_root(options.get("--run-root"), artifact_root)
    record = Path(options["--record"]) if options.get("--record") else None
    template_log = artifact_root / "template-setup.log"
    failed = False
    with (
        _synthetic_secret_store(run_root) as secret_environment,
        _provision_database(repository, secrets.token_hex(8)) as template_db,
    ):
        _migrate(
            repository,
            template_db.owner_dsn,
            template_log,
            lock_dsn=template_db.lock_dsn,
        )
        fixture = _seed(
            repository,
            template_db.owner_dsn,
            template_log,
            secret_environment,
            lock_dsn=template_db.lock_dsn,
        )
        for index, (suite, engine, label) in enumerate(entries):
            entry_artifact = artifact_root / label
            ensure_private_directory(entry_artifact)
            write_hosted_record(entry_artifact, label, capabilities)
            entry_run_root = run_root / f"leg_{index}_{suite.replace('-', '_')}"
            ensure_private_directory(entry_run_root)
            clone_name = f"clinic_leg_{index}"
            cloned_db = _clone_suite_database(template_db, clone_name)
            try:
                report = _run_browser_suite(
                    repository,
                    suite,
                    entry_artifact,
                    entry_run_root,
                    record,
                    engine,
                    display,
                    shared_database=cloned_db,
                    shared_fixture=fixture,
                    shared_secret_env=secret_environment,
                )
                write_no_replace(
                    entry_artifact / "report.json",
                    canonical_bytes(report),
                    mode=MODE_PRIVATE,
                )
                sys.stdout.write(canonical_bytes(report).decode())
            except RenewalInterruptError:
                raise
            except (IsolationError, OSError, ValueError, RuntimeError) as error:
                failed = True
                tail = _secret_free_log_tail(
                    entry_artifact / "pytest.log", template_db, fixture
                )
                sys.stderr.write(
                    f"renewal-runner: suite {label} failed: {error}\n"
                    f"--- pytest.log tail ({label}) ---\n{tail}\n"
                )
            finally:
                _drop_suite_database(template_db, clone_name)
    return int(failed)


def _ci(arguments: list[str]) -> int:
    options = _options(arguments, _CI_OPTIONS)
    require_pidfd_support()
    repository = _repository()
    artifact_root = _artifact_root(options.get("--artifact-root"), repository)
    run_root = _run_root(options.get("--run-root"), artifact_root)
    return _run_ci(repository, artifact_root, run_root)


def _interrupted(_signum: int, _frame: object) -> Never:
    message = "renewal runner interrupted"
    raise RenewalInterruptError(message)


def main(argv: list[str] | None = None) -> int:
    """Dispatch the closed browser/ci grammar; rejections exit 2."""
    arguments = sys.argv[1:] if argv is None else argv
    previous_term = signal.signal(signal.SIGTERM, _interrupted)
    previous_int = signal.signal(signal.SIGINT, _interrupted)
    try:
        if not arguments:
            _fail("invalid renewal-runner command grammar")
        operation, rest = arguments[0], arguments[1:]
        if operation == "browser":
            return _browser(rest)
        if operation == "browser-shard":
            return _browser_shard(rest)
        if operation == "ci":
            return _ci(rest)
        _fail("invalid renewal-runner command grammar")
    except RenewalInterruptError as error:
        sys.stderr.write(f"renewal-runner: {error}\n")
        return 130
    except (
        IsolationError,
        OSError,
        PidfdUnavailableError,
        SupervisorError,
        ValueError,
    ) as error:
        sys.stderr.write(f"renewal-runner: {error}\n")
        return 2
    finally:
        signal.signal(signal.SIGTERM, previous_term)
        signal.signal(signal.SIGINT, previous_int)


if __name__ == "__main__":
    close_gate_environment(Path.cwd())
    raise SystemExit(main())
