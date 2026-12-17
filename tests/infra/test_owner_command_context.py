# pyright: reportImplicitRelativeImport=false

from __future__ import annotations

import os
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from typing import TYPE_CHECKING
from uuid import uuid4

import psycopg
import pytest
from apps.identity.models import Clinic, Organization, User, UserClinicRole
from apps.scheduling.locks import clinic_lock_key
from django.contrib.auth.hashers import make_password
from django.db import connection, transaction

from database_urls import database_url_for_name
from infra import test_lifecycle_lock_races as race
from infra.management_command_support import (
    COMMAND_TIMEOUT_SECONDS,
    CommandResult,
    PromptResponse,
    PromptToken,
    assert_totp_committed,
    generated_password,
    run_management_command,
)
from otp_test_support import create_totp_device, get_totp_device

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.django_db(transaction=True)


def test_valid_token_commits_before_a_later_domain_failure() -> None:
    organization_id = uuid4()
    clinic_id = uuid4()
    owner_id = uuid4()
    existing_id = uuid4()
    owner = User.objects.create(
        id=owner_id,
        username=f"synthetic-owner-{uuid4().hex}",
        password=make_password(generated_password()),
    )
    User.objects.create(
        id=existing_id,
        username="synthetic.duplicate",
        email="existing.synthetic@example.invalid",
        password=make_password(generated_password()),
    )
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_catalog.set_config('app.current_tenant', %s, true)",
            [str(organization_id)],
        )
        organization = Organization.objects.create(
            id=organization_id,
            name="Synthetic Failure Organization",
            cnpj="00000000000000",
        )
        clinic = Clinic.objects.create(
            id=clinic_id,
            organization=organization,
            name="Synthetic Failure Clinic",
            crm_uf="SP",
            timezone="America/Sao_Paulo",
        )
        UserClinicRole.objects.create(
            user=owner,
            organization=organization,
            clinic=clinic,
            role=UserClinicRole.Role.OWNER,
        )
    device = create_totp_device(owner_id, confirmed=True)
    token = PromptToken(device)
    password = generated_password()
    target_id = uuid4()
    database_url = database_url_for_name(
        os.environ["MIGRATION_DATABASE_URL"],
        str(connection.settings_dict["NAME"]),
    )

    result = run_management_command(
        (
            "provision_staff",
            "--operator-id",
            str(owner_id),
            "--organization-id",
            str(organization_id),
            "--clinic-id",
            str(clinic_id),
            "--staff-user-id",
            str(target_id),
            "--username",
            "Synthetic.Duplicate",
            "--email",
            "new.synthetic@example.invalid",
            "--role",
            UserClinicRole.Role.RECEPTIONIST,
        ),
        database_url=database_url,
        hidden_responses=(
            ("Authentication code: ", token),
            ("Password: ", password),
        ),
    )

    assert result.exit_code != 0
    assert token.value not in result.output
    assert password not in result.output
    assert not User.objects.filter(pk=target_id).exists()
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM clinic_app.audit_event WHERE organization_id = %s",
            [organization_id],
        )
        assert cursor.fetchone() == (0,)
    refreshed = get_totp_device(owner_id, confirmed=True)
    assert refreshed.last_t == token.counter


@contextmanager
def _command_at_lock(
    arguments: tuple[str, ...],
    database_url: str,
    responses: tuple[PromptResponse, ...],
    ready: threading.Event,
    gate: tuple[int, str],
) -> Iterator[Future[CommandResult]]:
    holder, label = gate
    cancel_read, cancel_write = os.pipe()
    # On every exit wake the PTY selector, join the worker, then retire its fd.
    with (
        os.fdopen(cancel_read, "rb"),
        ThreadPoolExecutor(max_workers=1) as pool,
        os.fdopen(cancel_write, "wb"),
    ):
        worker = pool.submit(
            run_management_command,
            arguments,
            database_url=database_url,
            hidden_responses=responses,
            cancellation_fd=cancel_read,
        )
        worker.add_done_callback(lambda _: ready.set())
        assert ready.wait(COMMAND_TIMEOUT_SECONDS), "no password prompt"
        if worker.done():
            worker.result()
            pytest.fail("command exited before the password response")
        deadline = time.monotonic() + 10
        with psycopg.connect(database_url, autocommit=True) as observer:
            while not race._gate_waiters(observer, holder, (label,)):
                if worker.done():
                    worker.result()
                    pytest.fail("command exited before the clinic lock")
                assert time.monotonic() < deadline, "no clinic lock waiter"
        yield worker


def test_post_lock_reauthorization_rejects_an_owner_revoked_after_totp() -> None:
    organization_id = uuid4()
    clinic_id = uuid4()
    operator_id = uuid4()
    remaining_owner_id = uuid4()
    operator = User.objects.create(
        id=operator_id,
        username=f"synthetic-operator-{uuid4().hex}",
        password=make_password(generated_password()),
    )
    remaining_owner = User.objects.create(
        id=remaining_owner_id,
        username=f"synthetic-owner-{uuid4().hex}",
        password=make_password(generated_password()),
    )
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_catalog.set_config('app.current_tenant', %s, true)",
            [str(organization_id)],
        )
        organization = Organization.objects.create(
            id=organization_id,
            name="Synthetic Reauthorization Organization",
            cnpj="00000000000000",
        )
        clinic = Clinic.objects.create(
            id=clinic_id,
            organization=organization,
            name="Synthetic Reauthorization Clinic",
            crm_uf="SP",
            timezone="America/Sao_Paulo",
        )
        operator_role = UserClinicRole.objects.create(
            user=operator,
            organization=organization,
            clinic=clinic,
            role=UserClinicRole.Role.OWNER,
        )
        UserClinicRole.objects.create(
            user=remaining_owner,
            organization=organization,
            clinic=clinic,
            role=UserClinicRole.Role.OWNER,
        )
    device = create_totp_device(operator_id, confirmed=True)
    token = PromptToken(device)
    password = generated_password()
    target_id = uuid4()
    database_url = database_url_for_name(
        os.environ["MIGRATION_DATABASE_URL"],
        str(connection.settings_dict["NAME"]),
    )
    arguments = (
        "provision_staff",
        "--operator-id",
        str(operator_id),
        "--organization-id",
        str(organization_id),
        "--clinic-id",
        str(clinic_id),
        "--staff-user-id",
        str(target_id),
        "--username",
        "synthetic.postlock",
        "--email",
        "postlock.synthetic@example.invalid",
        "--role",
        UserClinicRole.Role.RECEPTIONIST,
    )
    ready = threading.Event()

    def respond_to_password() -> str:
        assert_totp_committed(database_url, operator_id, device.pk, token.counter)
        ready.set()
        return password

    with psycopg.connect(database_url) as lock_connection:
        lock_connection.execute(
            "SELECT pg_catalog.pg_advisory_xact_lock("
            "pg_catalog.hashtextextended(%s, 0))",
            [clinic_lock_key(clinic_id)],
        )
        with _command_at_lock(
            arguments,
            race._command_url(database_url, target_id),
            (("Authentication code: ", token), ("Password: ", respond_to_password)),
            ready,
            (lock_connection.info.backend_pid, race._command_label(target_id)),
        ) as worker:
            with psycopg.connect(database_url) as revoker:
                revoker.execute(
                    "SELECT pg_catalog.set_config('app.current_tenant', %s, true)",
                    [str(organization_id)],
                )
                changed = revoker.execute(
                    "UPDATE clinic_app.identity_userclinicrole "
                    "SET revoked_at = statement_timestamp() WHERE id = %s",
                    [operator_role.pk],
                )
                assert changed.rowcount == 1
            lock_connection.commit()
            result = worker.result(timeout=10)

    assert result.exit_code != 0
    assert token.value not in result.output
    assert password not in result.output
    assert not User.objects.filter(pk=target_id).exists()
    refreshed = get_totp_device(operator_id, confirmed=True)
    assert refreshed.last_t == token.counter
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM clinic_app.audit_event WHERE organization_id = %s",
            [organization_id],
        )
        assert cursor.fetchone() == (0,)
