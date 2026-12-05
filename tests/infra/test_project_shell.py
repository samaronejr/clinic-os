from unittest.mock import Mock

import pytest
import sentry_sdk
from apps.core import views
from config.celery import app as celery_app
from django.conf import settings
from django.db import connections
from django.test import Client


def test_healthz_reports_liveness_without_database_access(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A preceding rollback-only DB test can leave an idle wrapper behind.
    idle = Mock(spec_set=["close"])
    default = connections["default"]
    default.close()
    monkeypatch.setattr(default, "connection", idle)
    client: Client = request.getfixturevalue("no_db_client")

    # When: the liveness endpoint is requested
    # Then: it answers 200 without touching the database
    response = client.get("/healthz")

    idle.close.assert_called_once_with()
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_readyz_reports_ready_when_the_database_probe_succeeds(
    no_db_client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given: the bounded production readiness contract succeeds
    monkeypatch.setattr(views, "probe_database_ready", lambda: True)

    # When: the readiness endpoint is requested
    response = no_db_client.get("/readyz")

    # Then: it reports ready
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_readyz_reports_unavailable_when_the_database_probe_fails(
    no_db_client: Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given: the bounded production readiness contract rejects its dependency
    monkeypatch.setattr(views, "probe_database_ready", lambda: False)

    # When: the readiness endpoint is requested
    response = no_db_client.get("/readyz")

    # Then: it reports unavailable with a 503 while liveness semantics stay separate
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}


def test_index_renders_the_public_website(no_db_client: Client) -> None:
    # Given: the landing route, which todo 70 gave to the product website
    # When: the index page is requested anonymously
    response = no_db_client.get("/")
    content = response.content.decode()

    # Then: the accessible, script-free website shell is rendered
    assert response.status_code == 200
    assert "css/clinic-os-website.css" in content
    assert "<script" not in content
    assert '<main id="main-content"' in content
    assert 'class="skip-link"' in content


def test_authentication_screens_keep_the_htmx_base_shell(no_db_client: Client) -> None:
    content = no_db_client.get("/auth/login/").content.decode()

    assert "htmx.min.js" in content
    assert '<main id="main-content"' in content


def test_rest_framework_defaults_to_session_auth_and_authenticated() -> None:
    # Given: the Phase 0 DRF baseline settings
    rest_framework = settings.REST_FRAMEWORK

    # Then: session authentication, authenticated-by-default, and throttling apply
    assert rest_framework["DEFAULT_AUTHENTICATION_CLASSES"] == [
        "rest_framework.authentication.SessionAuthentication",
    ]
    assert rest_framework["DEFAULT_PERMISSION_CLASSES"] == [
        "rest_framework.permissions.IsAuthenticated",
    ]
    assert rest_framework["DEFAULT_THROTTLE_CLASSES"] == [
        "rest_framework.throttling.AnonRateThrottle",
        "rest_framework.throttling.UserRateThrottle",
    ]
    assert set(rest_framework["DEFAULT_THROTTLE_RATES"]) == {"anon", "user"}


def test_sentry_stays_dormant_without_a_dsn() -> None:
    # Given: no SENTRY_DSN is configured in the environment
    # Then: settings expose an empty DSN and the SDK is never initialized
    assert settings.SENTRY_DSN == ""
    assert not sentry_sdk.is_initialized()


def test_celery_app_registers_only_delivered_project_tasks() -> None:
    # Given: the celery application behind the integration job boundary
    # When: the delivered task modules are imported and tasks are inspected
    # Registration is deferred until each shared task module is imported.
    import apps.ai.tasks  # noqa: PLC0415
    import apps.comms.tasks  # noqa: PLC0415
    import apps.ehr.tasks  # noqa: PLC0415
    import apps.interop.tasks  # noqa: PLC0415
    import apps.prescription.tasks  # noqa: PLC0415
    import apps.retention.tasks  # noqa: PLC0415
    import apps.scheduling.tasks  # noqa: PLC0415
    import apps.scribe.tasks  # noqa: PLC0415
    import apps.workflows.tasks  # noqa: F401, PLC0415

    project_tasks = [
        name for name in celery_app.tasks if not name.startswith("celery.")
    ]

    # Then: only the delivered project tasks exist
    # beyond built-ins (registration order is not part of the contract)
    assert sorted(project_tasks) == [
        "apps.ai.tasks.execute",
        "apps.ai.tasks.execute_agent",
        "apps.ehr.tasks.refresh_timeline",
        "apps.interop.tasks.build_export",
        "apps.interop.tasks.commit_batch",
        "apps.interop.tasks.dispatch_due_exports",
        "apps.interop.tasks.expire_exports",
        "apps.retention.tasks.apply_policy",
        "apps.retention.tasks.purge_artifact",
        "apps.retention.tasks.scan_due",
        "apps.scheduling.tasks.expire_holds",
        "apps.scribe.tasks.execute",
        "apps.scribe.tasks.transcribe",
        "apps.workflows.tasks.care_run",
        "apps.workflows.tasks.care_scan",
        "apps.workflows.tasks.escalate",
        "apps.workflows.tasks.execute_step",
        "apps.workflows.tasks.scan_due",
        "comms.dispatch_due_reminders",
        "comms.execute_operation",
        "comms.recover_pending_operations",
        "prescription.dispatch_signature",
    ]
    routed = celery_app.amqp.router.route({}, "apps.ai.tasks.execute")
    assert routed["queue"].name == "ai-batch"
    assert celery_app.conf.task_routes["prescription.dispatch_signature"] == {
        "queue": "clinic-integrations",
    }
    routed = celery_app.amqp.router.route({}, "prescription.dispatch_signature")
    assert routed["queue"].name == "clinic-integrations"
