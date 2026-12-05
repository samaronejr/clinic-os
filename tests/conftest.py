from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Protocol, cast
from uuid import UUID, uuid4

import psycopg
import pytest
from apps.ai import adapters as ai_adapters
from apps.core import integration
from apps.identity.enterprise_contract import TABLES as ENTERPRISE_TABLES
from apps.identity.models import Clinic, Organization, User, UserClinicRole
from apps.insurance.rls import TABLES as INSURANCE_TABLES
from apps.interop.rls import IMPORT_RLS_TABLES as INTEROP_IMPORT_TABLES
from apps.inventory.rls import CUSTOM_RLS_TABLES as INVENTORY_TABLES
from apps.tenancy.models import TenantProbe
from django.db import connection, connections, transaction
from django.test import Client

from database_urls import database_url_for_name
from isolated_pg_fixtures import clean_posture_environment, migrated_pg_cluster
from migration_rewind_guard import refuse_irreversible_rewinds
from rbac_fixtures import RbacGraph, rbac_graph
from tenant_key_support import issue_tenant_key_for, synthetic_secret_backend
from tenant_probe_support import tenant_probe_pair
from workspace_refusal_observer import RefusalObserver
from workspace_refusal_support import GUARD_STATS

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator

    from _pytest.terminal import TerminalReporter

SYNTHETIC_AUTH_VALUE_A = "synthetic-hash-a"
SYNTHETIC_AUTH_VALUE_B = "synthetic-hash-b"
AUDIT_ROW_TRIGGER = "audit_event_immutable_row"
AUDIT_TRUNCATE_TRIGGER = "audit_event_immutable_truncate"
PASSKEY_TRUNCATE_TRIGGER = "identity_passkey_no_truncate"
RECEPTION_TABLES = (
    "scheduling_queueentry",
    "scheduling_roomstatus",
    "scheduling_cliniciandelay",
    "scheduling_displaydevice",
)
# Raw-SQL migrations create tables with no Django model, so the flush that ends a
# transactional test never empties them. Whatever a test commits there would
# reach the next test on the worker, and the upgrade-seed replay fixture refuses
# a database that holds any row. tests/infra/test_unflushed_tables_census.py
# derives the set from the live catalog and fails when this tuple is incomplete.
UNFLUSHED_TABLES = ("comms_providermacsecret", "ehr_discarded_content")
# Model-less tables the teardown deliberately leaves alone: Django's own migration
# recorder, which no test writes and the replay fixture treats as reference data.
RECORDER_TABLES = ("django_migrations",)
TRUNCATE_GUARDS = (
    *(
        (table, "interop_no_truncate")
        for table in (*sorted(INTEROP_IMPORT_TABLES), "interop_hiddenenrollment")
    ),
    *(
        (f"interop_{table}", "interop_retained_truncate")
        for table in (
            "apiclient",
            "apiclientsecret",
            "apiaccesstoken",
            "apiwritereceipt",
            "webhooksubscription",
            "webhookdelivery",
            "webhookattempt",
            "organizationexport",
            "organizationexportpart",
        )
    ),
    ("interop_rndssubmission", "interop_rnds_retained_truncate"),
    *(
        (f"crm_{table}", "crm_no_truncate")
        for table in (
            "referralsource",
            "lead",
            "marketingpreference",
            "campaign",
            "campaignsend",
            "satisfactionsurvey",
            "publicbookingprofile",
        )
    ),
    *(
        (table, "fiscal_no_truncate")
        for table in (
            "billing_fiscalconfiguration",
            "billing_fiscaldocument",
            "billing_fiscaltransition",
        )
    ),
    ("analytics_metricdefinitionversion", "analytics_immutable"),
    ("analytics_readmodelrefresh", "analytics_immutable"),
    ("analytics_savedreport", "analytics_immutable"),
    ("analytics_analystreview", "analytics_immutable"),
    *(
        (table, "subscription_retained_truncate")
        for table in (
            "subscriptions_plan",
            "subscriptions_entitlement",
            "subscriptions_subscription",
            "subscriptions_subscriptionevent",
            "subscriptions_seat",
            "subscriptions_usageevent",
            "subscriptions_usagerollup",
        )
    ),
    ("ai_evaluationprotocol", "evaluation_no_truncate"),
    ("ai_evaluationrun", "evaluation_no_truncate"),
    ("ai_evaluationrating", "evaluation_no_truncate"),
    ("ai_modelchangerequest", "evaluation_no_truncate"),
    ("ai_extractionjob", "extraction_no_truncate"),
    ("ai_extractioncandidate", "extraction_no_truncate"),
    ("ai_careproposal", "care_no_truncate"),
    ("ai_knowledgearticle", "front_desk_truncate"),
    ("ai_frontdeskthread", "front_desk_truncate"),
    ("ai_frontdeskturn", "front_desk_truncate"),
    ("workflows_releasenoticetemplate", "coordination_truncate"),
    ("workflows_releasedelivery", "coordination_truncate"),
    ("workflows_urgentcoveragepolicy", "coordination_truncate"),
    ("workflows_urgentconcern", "coordination_truncate"),
    ("scribe_aidraft", "draft_no_truncate"),
    ("scribe_draftsectionsuggestion", "draft_no_truncate"),
    ("scribe_draftactionproposal", "draft_no_truncate"),
    ("scribe_reviewdecision", "draft_no_truncate"),
    *((table, "enterprise_no_truncate") for table in ENTERPRISE_TABLES),
    *((table, "reception_guard_truncate") for table in RECEPTION_TABLES),
    *(
        (table, "billing_no_truncate")
        for table in (
            "billing_journalbook",
            "billing_account",
            "billing_journalentry",
            "billing_journalline",
            "billing_practitionerpayoutrule",
            "billing_invoiceterms",
            "billing_journalsettlement",
            "billing_settlementallocation",
            "billing_refund",
            "billing_payout",
            "billing_transferconfirmation",
            "billing_cashsession",
            "billing_cashsessionevent",
        )
    ),
    *(
        (table, "billing_psp_no_truncate")
        for table in (
            "billing_psppolicy",
            "billing_pspintent",
            "billing_pspbinding",
            "billing_pspevidence",
            "billing_pspreceipt",
        )
    ),
    ("ehr_specialtypack", "specialty_no_truncate"),
    ("ehr_specialtyentry", "specialty_no_truncate"),
    ("scribe_chunktranscription", "transcript_no_truncate"),
    ("scribe_transcriptversion", "transcript_no_truncate"),
    ("scribe_transcriptsegment", "transcript_no_truncate"),
    ("retention_artifactpurge", "retention_purge_no_truncate"),
    (
        "prescription_prescriptionissuance",
        "prescription_prescriptionissuance_no_truncate",
    ),
    (
        "prescription_sncrnumberallocation",
        "prescription_sncrnumberallocation_no_truncate",
    ),
    *((table, "inventory_no_truncate") for table in sorted(INVENTORY_TABLES)),
    *((table, "insurance_no_truncate") for table in INSURANCE_TABLES),
)
__all__: Final = (
    "RbacGraph",
    "clean_posture_environment",
    "migrated_pg_cluster",
    "rbac_graph",
    "synthetic_secret_backend",
    "tenant_probe_pair",
)


REFUSAL_OBSERVER: pytest.StashKey[RefusalObserver] = pytest.StashKey()
REFUSAL_INTEGRITY: pytest.StashKey[Callable[[], list[str]]] = pytest.StashKey()
REFUSAL_SESSION_ERRORS: pytest.StashKey[Callable[..., list[str]]] = pytest.StashKey()
REFUSAL_BEFORE: pytest.StashKey[int] = pytest.StashKey()
REFUSAL_COUNTS: pytest.StashKey[tuple[int, int, int]] = pytest.StashKey()
REFUSAL_DEFER_EXITS: pytest.StashKey[bool] = pytest.StashKey()
REFUSAL_SEAL: pytest.StashKey[tuple[tuple[str, object, str, object], ...]] = (
    pytest.StashKey()
)
TAMPERING_BEFORE: pytest.StashKey[int] = pytest.StashKey()
REFUSAL_ISSUES: pytest.StashKey[list[str]] = pytest.StashKey()
REFUSAL_FAILED: pytest.StashKey[bool] = pytest.StashKey()
REFUSAL_RECEIPTS: pytest.StashKey[list[object]] = pytest.StashKey()
_AIProviders = dict[str, ai_adapters.ProviderProtocol]
AI_PROVIDER_BEFORE: pytest.StashKey[tuple[_AIProviders, _AIProviders]] = (
    pytest.StashKey()
)
EXIT_GATE: Final = "test_all_workspace_refusal_exits_are_executed"
WORKER_RECEIPT: Final = "workspace_refusal_receipt"
# The summary-line category for session-level guard failures.
GUARD_FAILED: Final = "refusal guard failed"


@pytest.fixture(scope="session", autouse=True)
def irreversible_rewinds_refused() -> Iterator[None]:
    """No test unapplies part of a backward plan that crosses an irreversible node."""
    with pytest.MonkeyPatch.context() as patch:
        refuse_irreversible_rewinds(patch)
        yield


@pytest.fixture
def no_db_client() -> Client:
    """Start offline without a wrapper retained by a rollback-only DB test."""
    connections.close_all()
    return Client()


@pytest.fixture(autouse=True)
def isolated_integration_registrations(monkeypatch: pytest.MonkeyPatch) -> None:
    """Preserve startup adapters when a test clears its temporary registrations."""
    # Literal names keep each patch visible to the refusal guard's static scan.
    monkeypatch.setattr(integration, "_SEND_ADAPTERS", dict(integration._SEND_ADAPTERS))
    monkeypatch.setattr(
        integration, "_ACTION_ADAPTERS", dict(integration._ACTION_ADAPTERS)
    )
    monkeypatch.setattr(
        integration, "_ACTION_DISPATCHERS", dict(integration._ACTION_DISPATCHERS)
    )
    monkeypatch.setattr(
        integration,
        "_ACTION_RECOVERY_ADAPTERS",
        dict(integration._ACTION_RECOVERY_ADAPTERS),
    )
    monkeypatch.setattr(
        integration,
        "_CALLBACK_AUTHENTICATORS",
        dict(integration._CALLBACK_AUTHENTICATORS),
    )


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Include the session-lock mirror whenever a test uses the runtime database.

    Todo 8 splits session locks from transaction-pooled queries; both aliases
    address the same test database. Django must permit and close both, rather
    than bypassing its connection guard or leaking session locks across tests.
    Explicit non-default database selections remain unchanged. The refusal
    exit oracle runs last, after every scenario it aggregates.
    """
    for item in items:
        marker = item.get_closest_marker("django_db")
        if marker is None:
            continue
        aliases = marker.kwargs.get("databases")
        if aliases == "__all__":
            continue
        selected = set(aliases or ("default",))
        if "default" in selected:
            options = dict(marker.kwargs)
            options["databases"] = sorted(selected | {"locks"})
            item.add_marker(
                pytest.mark.django_db(*marker.args, **options), append=False
            )
    # Preserve every existing scenario's order; only the aggregate oracle is last.
    items.sort(key=lambda item: item.name == EXIT_GATE)


def pytest_sessionstart(session: pytest.Session) -> None:
    observer = RefusalObserver()
    # Only startup intent may defer an aggregate census to the hosted merger.
    # A fixture changing public options after collection must not disable it.
    session.config.stash[REFUSAL_DEFER_EXITS] = (
        session.config.getoption("--ci-pytest-shard", default=None) is not None
    )
    session.config.stash[REFUSAL_OBSERVER] = observer
    session.config.stash[REFUSAL_RECEIPTS] = []
    session.config.stash[GUARD_STATS] = observer.stats
    observer.start()
    # Liveness: one synthetic refusal through the real stack must be recorded.
    observer.positive_control()
    # Bound before tests run: later class patches cannot replace the checks.
    session.config.stash[REFUSAL_INTEGRITY] = observer.integrity_errors
    session.config.stash[REFUSAL_SESSION_ERRORS] = observer.session_errors
    # The verifier's own code and recorded state are held here, outside the
    # observer, so rewriting or emptying them cannot make it report nothing.
    session.config.stash[REFUSAL_SEAL] = observer.seal()


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    providers = ai_adapters._PROVIDERS
    item.stash[AI_PROVIDER_BEFORE] = (providers, providers.copy())
    observer = item.config.stash[REFUSAL_OBSERVER]
    item.stash[REFUSAL_BEFORE] = observer.stats.violations
    item.stash[REFUSAL_COUNTS] = observer.counters()
    item.stash[TAMPERING_BEFORE] = len(observer.tampering)
    item.stash[REFUSAL_ISSUES] = []
    item.stash[REFUSAL_FAILED] = False


def _check_observer(item: pytest.Item) -> None:
    observer = item.config.stash[REFUSAL_OBSERVER]
    errors = [
        f"Refusal guard root changed: {label}"
        for label, holder, name, value in item.config.stash[REFUSAL_SEAL]
        if getattr(holder, name, None) is not value
    ]
    errors.extend(item.config.stash[REFUSAL_INTEGRITY]())
    errors.extend(observer.count_errors(item.stash[REFUSAL_COUNTS]))
    item.stash[REFUSAL_ISSUES].extend(errors)
    observer.tampering.extend(errors)


@pytest.fixture(autouse=True)
def workspace_refusal_guard(request: pytest.FixtureRequest) -> Iterator[None]:
    """Fixture cleanup cannot silently remove the response observer."""
    yield
    _check_observer(request.node)


def _check_ai_providers(item: pytest.Item, report: pytest.TestReport) -> None:
    # Compare identities after fixture teardown, not while scoped fakes are active.
    original, before = item.stash[AI_PROVIDER_BEFORE]
    current = ai_adapters._PROVIDERS
    changed = sorted(
        key
        for key in before.keys() | current.keys()
        if before.get(key) is not current.get(key)
    )
    if original is current and not changed:
        return
    details = [
        f"{key} ({type(before.get(key)).__name__} -> {type(current.get(key)).__name__})"
        for key in changed
    ]
    if original is not current:
        details.append("registry object replaced")
    message = f"{item.nodeid} leaked AI provider registrations: {', '.join(details)}"
    if report.failed:
        message = f"{report.longreprtext}\n{message}"
    report.outcome = "failed"
    report.longrepr = message


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if call.when == "call":
        _check_observer(item)
    elif call.when == "teardown":
        _check_ai_providers(item, report)
    observer = item.config.stash[REFUSAL_OBSERVER]
    issues = [
        *item.stash[REFUSAL_ISSUES],
        *observer.tampering[item.stash[TAMPERING_BEFORE] :],
    ]
    if observer.stats.violations > item.stash[REFUSAL_BEFORE]:
        issues.append("The test produced a session-writing refusal")
    if issues and report.passed and not item.stash[REFUSAL_FAILED]:
        report.outcome = "failed"
        report.longrepr = "\n".join(sorted(set(issues)))
    if report.failed:
        item.stash[REFUSAL_FAILED] = True
    return report


class _XdistWorker(Protocol):
    """The parts of xdist's worker config and controller node used here."""

    config: pytest.Config
    workeroutput: dict[str, object]


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: object, error: object | None) -> None:
    """xdist controller: keep each worker's receipt (None when it sent none)."""
    output = getattr(node, "workeroutput", {})
    receipts = cast("_XdistWorker", node).config.stash[REFUSAL_RECEIPTS]
    receipts.append(output.get(WORKER_RECEIPT))


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    config = session.config
    observer = config.stash[REFUSAL_OBSERVER]
    worker = hasattr(config, "workerinput")
    if config.pluginmanager.hasplugin("dsession"):
        # xdist drops a worker's session exit status: merge every receipt here.
        observer.tampering.extend(
            observer.merge(
                config.stash[REFUSAL_RECEIPTS],
                require_exits=not config.stash[REFUSAL_DEFER_EXITS],
            )
        )
    errors = config.stash[REFUSAL_SESSION_ERRORS](totals=not worker)
    observer.tampering.extend(errors)
    if errors:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
    observer.stop()
    # Added: an xdist controller already holds its workers' merged time.
    observer.stats.trace_ns += observer.trace.elapsed_ns
    if worker:
        gate = any(item.name == EXIT_GATE for item in session.items)
        cast("_XdistWorker", config).workeroutput[WORKER_RECEIPT] = observer.receipt(
            errors, gate_selected=gate
        )
    elif config.getoption("--ci-pytest-phase", default=None) is not None:
        phase = config.getoption("--ci-pytest-phase")
        gate = any(item.name == EXIT_GATE for item in session.items) or any(
            isinstance(receipt, dict) and receipt.get("gate") is True
            for receipt in config.stash[REFUSAL_RECEIPTS]
        )
        receipt = observer.receipt(errors, gate_selected=gate)
        prefix = f"{Path(__file__).resolve().parents[1]}/"
        receipt["seen"] = sorted(
            site.location.removeprefix(prefix) for site in observer.trace.seen
        )
        receipt["exits"] = sorted(
            site.location.removeprefix(prefix) for site in observer.trace.exits
        )
        record = Path(config.getoption("--ci-pytest-record"))
        (record / f"{phase}-refusal.json").write_text(
            json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )


def pytest_terminal_summary(
    terminalreporter: TerminalReporter, config: pytest.Config
) -> None:
    if GUARD_STATS in config.stash:
        terminalreporter.write_line(
            "REFUSAL_GUARD "
            + json.dumps(asdict(config.stash[GUARD_STATS]), sort_keys=True)
        )
        errors = sorted(set(config.stash[REFUSAL_OBSERVER].tampering))
        if not errors:
            return
        # A controller-only failure has no failed test to show, so the block
        # is marked and counted in pytest's final line, which follows it.
        terminalreporter.section(
            "REFUSAL GUARD FAILED: this session exits 1", sep="!", red=True, bold=True
        )
        for error in errors:
            terminalreporter.write_line(
                f"REFUSAL_GUARD_FAILURE {error}", red=True, bold=True
            )
        terminalreporter.stats.setdefault(GUARD_FAILED, []).extend(errors)


@dataclass(frozen=True, slots=True)
class TenantGraph:
    organization_a: UUID
    organization_b: UUID
    user_a: UUID
    user_b: UUID
    username_a: str


def _create_tenant_rows(
    organization_id: UUID,
    user: User,
    *,
    label: str,
) -> None:
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_catalog.set_config('app.current_tenant', %s, true)",
            [str(organization_id)],
        )
        organization = Organization.objects.create(
            id=organization_id,
            name=f"Synthetic Organization {label}",
            cnpj=f"{int(organization_id) % 10**14:014d}",
        )
        clinic = Clinic.objects.create(
            organization=organization,
            name=f"Synthetic Clinic {label}",
            crm_uf="SP",
            timezone="America/Sao_Paulo",
        )
        UserClinicRole.objects.create(
            user=user,
            organization=organization,
            clinic=clinic,
            role=UserClinicRole.Role.OWNER,
        )
        TenantProbe.objects.create(
            organization=organization,
            label=f"probe-{label.lower()}",
        )


@pytest.fixture
def tenant_graph(synthetic_secret_backend: Path) -> TenantGraph:
    organization_a = uuid4()
    organization_b = uuid4()
    username_a = f"synthetic-user-a-{uuid4().hex}"
    user_a = User.objects.create(username=username_a, password=SYNTHETIC_AUTH_VALUE_A)
    user_b = User.objects.create(
        username=f"synthetic-user-b-{uuid4().hex}",
        password=SYNTHETIC_AUTH_VALUE_B,
    )
    _create_tenant_rows(organization_a, user_a, label="A")
    _create_tenant_rows(organization_b, user_b, label="B")
    issue_tenant_key_for(organization_a)
    issue_tenant_key_for(organization_b)
    return TenantGraph(
        organization_a=organization_a,
        organization_b=organization_b,
        user_a=user_a.pk,
        user_b=user_b.pk,
        username_a=username_a,
    )


@pytest.fixture
def app_database_url() -> str:
    database_name = str(connection.settings_dict["NAME"])
    return database_url_for_name(os.environ["APP_DATABASE_URL"], database_name)


@pytest.fixture
def superuser_database_url() -> str:
    database_name = str(connection.settings_dict["NAME"])
    return database_url_for_name(
        os.environ["TEST_SUPERUSER_DATABASE_URL"], database_name
    )


def _test_superuser_database_url() -> str:
    database_name = str(connection.settings_dict["NAME"])
    return database_url_for_name(
        os.environ["TEST_SUPERUSER_DATABASE_URL"], database_name
    )


def _empty_unflushed_tables(raw_connection: psycopg.Connection[Any]) -> None:
    for table in UNFLUSHED_TABLES:
        present = raw_connection.execute(
            "SELECT to_regclass(%s) IS NOT NULL", ["clinic_app." + table]
        ).fetchone()
        if present == (True,):
            raw_connection.execute(
                psycopg.sql.SQL("DELETE FROM clinic_app.{}").format(
                    psycopg.sql.Identifier(table)
                )
            )


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(
    item: pytest.Item,
    nextitem: pytest.Item | None,
) -> Generator[None, None, None]:
    # Check before other fixtures (notably monkeypatch) can undo tampering.
    _check_observer(item)
    marker = item.get_closest_marker("django_db")
    transactional = marker is not None and bool(marker.kwargs.get("transaction", False))
    if not transactional:
        yield
        return
    database_url = _test_superuser_database_url()
    triggers_present = False
    started_enabled = True
    passkey_trigger_present = False
    passkey_started_enabled = True
    truncate_triggers: list[tuple[str, str, str]] = []
    with psycopg.connect(database_url) as raw_connection:
        for table, trigger in TRUNCATE_GUARDS:
            truncate_trigger = raw_connection.execute(
                "SELECT tgenabled FROM pg_trigger "
                "WHERE tgrelid = to_regclass(%s) "
                "AND tgname = %s",
                ["clinic_app." + table, trigger],
            ).fetchone()
            if truncate_trigger is not None:
                truncate_triggers.append((table, trigger, truncate_trigger[0]))
                raw_connection.execute(
                    psycopg.sql.SQL(
                        "ALTER TABLE clinic_app.{} DISABLE TRIGGER {}"
                    ).format(
                        psycopg.sql.Identifier(table), psycopg.sql.Identifier(trigger)
                    )
                )
        passkey_trigger = raw_connection.execute(
            "SELECT tgenabled FROM pg_trigger "
            "WHERE tgrelid = to_regclass('clinic_app.identity_passkey') "
            "AND tgname = %s",
            [PASSKEY_TRUNCATE_TRIGGER],
        ).fetchone()
        if passkey_trigger is not None:
            passkey_trigger_present = True
            passkey_started_enabled = passkey_trigger == ("O",)
            raw_connection.execute(
                "ALTER TABLE clinic_app.identity_passkey DISABLE TRIGGER "
                f"{PASSKEY_TRUNCATE_TRIGGER}"
            )
        rows = raw_connection.execute(
            "SELECT tgname, tgenabled FROM pg_trigger "
            "WHERE tgrelid = to_regclass('clinic_app.audit_event') "
            "AND tgname IN (%s, %s) ORDER BY tgname",
            [AUDIT_ROW_TRIGGER, AUDIT_TRUNCATE_TRIGGER],
        ).fetchall()
        if len(rows) == 2:
            triggers_present = True
            started_enabled = all(row[1] == "O" for row in rows)
            raw_connection.execute(
                f"ALTER TABLE clinic_app.audit_event ENABLE TRIGGER {AUDIT_ROW_TRIGGER}"
            )
            raw_connection.execute(
                "ALTER TABLE clinic_app.audit_event ENABLE TRIGGER "
                f"{AUDIT_TRUNCATE_TRIGGER}"
            )
            raw_connection.execute(
                "ALTER TABLE clinic_app.audit_event DISABLE TRIGGER "
                f"{AUDIT_ROW_TRIGGER}"
            )
            raw_connection.execute(
                "ALTER TABLE clinic_app.audit_event DISABLE TRIGGER "
                f"{AUDIT_TRUNCATE_TRIGGER}"
            )
    try:
        yield
    finally:
        with psycopg.connect(database_url) as raw_connection:
            _empty_unflushed_tables(raw_connection)
            for table, trigger, started in truncate_triggers:
                raw_connection.execute(
                    psycopg.sql.SQL(
                        "ALTER TABLE clinic_app.{} ENABLE TRIGGER {}"
                    ).format(
                        psycopg.sql.Identifier(table), psycopg.sql.Identifier(trigger)
                    )
                )
                assert raw_connection.execute(
                    "SELECT tgenabled FROM pg_trigger "
                    "WHERE tgrelid = to_regclass(%s) "
                    "AND tgname = %s",
                    ["clinic_app." + table, trigger],
                ).fetchone() == ("O",)
                assert started == "O"
        if passkey_trigger_present:
            with psycopg.connect(database_url) as raw_connection:
                raw_connection.execute(
                    "ALTER TABLE clinic_app.identity_passkey ENABLE TRIGGER "
                    f"{PASSKEY_TRUNCATE_TRIGGER}"
                )
                assert raw_connection.execute(
                    "SELECT tgenabled FROM pg_trigger "
                    "WHERE tgrelid = 'clinic_app.identity_passkey'::regclass "
                    "AND tgname = %s",
                    [PASSKEY_TRUNCATE_TRIGGER],
                ).fetchone() == ("O",)
            assert passkey_started_enabled is True
        if triggers_present:
            with psycopg.connect(database_url) as raw_connection:
                raw_connection.execute(
                    "ALTER TABLE clinic_app.audit_event ENABLE TRIGGER "
                    f"{AUDIT_ROW_TRIGGER}"
                )
                raw_connection.execute(
                    "ALTER TABLE clinic_app.audit_event ENABLE TRIGGER "
                    f"{AUDIT_TRUNCATE_TRIGGER}"
                )
                rows = raw_connection.execute(
                    "SELECT tgname, tgenabled FROM pg_trigger "
                    "WHERE tgrelid = 'clinic_app.audit_event'::regclass "
                    "AND tgname IN (%s, %s) ORDER BY tgname",
                    [AUDIT_ROW_TRIGGER, AUDIT_TRUNCATE_TRIGGER],
                ).fetchall()
            assert rows == [
                (AUDIT_ROW_TRIGGER, "O"),
                (AUDIT_TRUNCATE_TRIGGER, "O"),
            ]
        assert started_enabled is True


@pytest.fixture(scope="session")
def audit_triggers_finally_enabled(
    django_db_setup: None,
) -> Iterator[None]:
    yield
    with psycopg.connect(_test_superuser_database_url()) as raw_connection:
        raw_connection.execute(
            f"ALTER TABLE clinic_app.audit_event ENABLE TRIGGER {AUDIT_ROW_TRIGGER}"
        )
        raw_connection.execute(
            "ALTER TABLE clinic_app.audit_event ENABLE TRIGGER "
            f"{AUDIT_TRUNCATE_TRIGGER}"
        )
        rows = raw_connection.execute(
            "SELECT tgname, tgenabled FROM pg_trigger "
            "WHERE tgrelid = 'clinic_app.audit_event'::regclass "
            "AND tgname IN (%s, %s) ORDER BY tgname",
            [AUDIT_ROW_TRIGGER, AUDIT_TRUNCATE_TRIGGER],
        ).fetchall()
    assert rows == [
        (AUDIT_ROW_TRIGGER, "O"),
        (AUDIT_TRUNCATE_TRIGGER, "O"),
    ]
