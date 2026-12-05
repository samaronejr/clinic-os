# pyright: reportImplicitRelativeImport=false

from __future__ import annotations

import os
import sys
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID, uuid4

import psycopg
import pytest
from apps.identity.models import Clinic, Organization, User, UserClinicRole
from apps.scheduling.locks import identity_lock_keys
from django.contrib.auth.hashers import make_password
from django.db import connection, transaction

from database_urls import database_url_for_name
from infra.management_command_support import (
    CommandCancelledError,
    CommandResult,
    generated_password,
    run_management_command,
)
from otp_test_support import create_totp_device, token_for

if TYPE_CHECKING:
    from django_otp.plugins.otp_totp.models import TOTPDevice

pytestmark = pytest.mark.django_db(transaction=True)

HANG_CAP_SECONDS = 120.0


@dataclass(frozen=True, slots=True)
class OwnerSetup:
    organization_id: UUID
    clinic_id: UUID
    owner_id: UUID
    device: TOTPDevice


def _owner_setup(label: str) -> OwnerSetup:
    organization_id = uuid4()
    clinic_id = uuid4()
    owner_id = uuid4()
    owner = User.objects.create(
        id=owner_id,
        username=f"synthetic-owner-{label}-{uuid4().hex}",
        password=make_password(generated_password()),
    )
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_catalog.set_config('app.current_tenant', %s, true)",
            [str(organization_id)],
        )
        organization = Organization.objects.create(
            id=organization_id,
            name=f"Synthetic Race Organization {label}",
            cnpj=f"{int(organization_id) % 10**14:014d}",
        )
        clinic = Clinic.objects.create(
            id=clinic_id,
            organization=organization,
            name=f"Synthetic Race Clinic {label}",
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
    return OwnerSetup(
        organization_id=organization_id,
        clinic_id=clinic_id,
        owner_id=owner_id,
        device=device,
    )


def _arguments(setup: OwnerSetup, target_id: UUID, username: str) -> tuple[str, ...]:
    return (
        "provision_staff",
        "--operator-id",
        str(setup.owner_id),
        "--organization-id",
        str(setup.organization_id),
        "--clinic-id",
        str(setup.clinic_id),
        "--staff-user-id",
        str(target_id),
        "--username",
        username,
        "--email",
        "Shared.Identity@EXAMPLE.invalid",
        "--role",
        UserClinicRole.Role.RECEPTIONIST,
    )


def _device_consumed(database_url: str, setup: OwnerSetup) -> bool:
    with psycopg.connect(database_url) as observer:
        observer.execute("SET LOCAL ROLE clinic_app")
        observer.execute(
            "SELECT pg_catalog.set_config('app.current_user_id', %s, true)",
            [str(setup.owner_id)],
        )
        row = observer.execute(
            "SELECT last_t FROM clinic_app.otp_totp_totpdevice WHERE id = %s",
            [setup.device.pk],
        ).fetchone()
    return row is not None and row[0] >= 0


def _command_label(target_id: UUID) -> str:
    return f"lifecycle-race-{target_id.hex}"


def _command_url(database_url: str, target_id: UUID) -> str:
    url = urlsplit(database_url)
    options = dict(parse_qsl(url.query, keep_blank_values=True))
    options["application_name"] = _command_label(target_id)
    return urlunsplit(url._replace(query=urlencode(options)))


def _gate_waiters(
    observer: psycopg.Connection[tuple[object, ...]],
    holder: int,
    labels: tuple[str, str],
) -> set[tuple[str, int]]:
    rows = observer.execute(
        "SELECT a.application_name, a.pid FROM pg_catalog.pg_locks AS held "
        "JOIN pg_catalog.pg_locks AS w "
        "USING (locktype, database, classid, objid, objsubid, mode) "
        "JOIN pg_catalog.pg_stat_activity AS a ON a.pid = w.pid "
        "WHERE held.pid = %s AND held.granted AND NOT w.granted "
        "AND held.locktype = 'advisory' AND held.mode = 'ExclusiveLock' "
        "AND a.datid = held.database AND a.state = 'active' "
        "AND a.wait_event_type = 'Lock' AND a.wait_event = 'advisory' "
        "AND a.application_name = ANY(%s) "
        "AND held.pid = ANY(pg_catalog.pg_blocking_pids(w.pid))",
        (holder, list(labels)),
    ).fetchall()
    waiters: set[tuple[str, int]] = set()
    for label, pid in rows:
        assert isinstance(label, str)
        assert isinstance(pid, int)
        waiters.add((label, pid))
    return waiters


def _wait_for_both_commands(
    observer: psycopg.Connection[tuple[object, ...]],
    holder: int,
    labels: tuple[str, str],
) -> frozenset[tuple[str, int]]:
    # Each autocommit statement takes a fresh activity snapshot. Elapsed time
    # can only fail this test; it cannot establish that a command is waiting.
    deadline = time.monotonic() + HANG_CAP_SECONDS
    expected = set(labels)
    while True:
        blocked = _gate_waiters(observer, holder, labels)
        if {label for label, _ in blocked} == expected and len(
            {pid for _, pid in blocked}
        ) == len(labels):
            return frozenset(blocked)
        if time.monotonic() >= deadline:
            message = (
                "both lifecycle commands did not reach the held advisory lock "
                f"(observed {len(blocked)} waiter rows)"
            )
            raise AssertionError(message)


def _start_workers(
    workers: tuple[threading.Thread, threading.Thread],
    prompts: tuple[threading.Event, threading.Event],
) -> None:
    deadline = time.monotonic() + HANG_CAP_SECONDS
    for worker in workers:
        worker.start()
    # The password prompts follow committed TOTP verification. Start the
    # PostgreSQL observation budget here, not during Django startup.
    for prompt in prompts:
        assert prompt.wait(max(0, deadline - time.monotonic())), (
            "command did not reach its post-verification password prompt"
        )


def _finish_workers(
    workers: tuple[threading.Thread, threading.Thread],
    cancel_read: int,
    cancel_write: int,
    *,
    observed: bool,
    fault: BaseException | None,
) -> None:
    try:
        # On error the holder has already rolled its transaction back.
        # On success both processes must finish the real provision command.
        if not observed or fault is not None:
            os.close(cancel_write)
            cancel_write = -1
        started = [worker for worker in workers if worker.ident is not None]
        deadline = time.monotonic() + (HANG_CAP_SECONDS if cancel_write >= 0 else 10)
        for worker in started:
            worker.join(timeout=max(0, deadline - time.monotonic()))
        alive = [worker for worker in started if worker.is_alive()]
        if alive and cancel_write >= 0:
            os.close(cancel_write)
            cancel_write = -1
        for worker in alive:
            worker.join(timeout=10)
        survivors = [worker for worker in started if worker.is_alive()]
        assert not survivors, "lifecycle worker was not reaped"
        assert not alive, "lifecycle workers did not exit after gate release"
        assert len(started) == len(workers), "not all command workers started"
        if not observed:
            message = "both command workers were not observed before release"
            raise AssertionError(message) from fault
    finally:
        if cancel_write >= 0:
            os.close(cancel_write)
        os.close(cancel_read)


def _assert_hidden_responses(
    results: list[CommandResult], tokens: list[str], passwords: tuple[str, str]
) -> None:
    assert len(tokens) == 2
    assert all(
        value not in result.output
        for value in (*tokens, *passwords)
        for result in results
    )


def test_cross_clinic_equal_canonical_email_waits_on_one_global_gate() -> None:
    first, second = _owner_setup("A"), _owner_setup("B")
    first_target, second_target = uuid4(), uuid4()
    first_password, second_password = generated_password(), generated_password()
    database_url = database_url_for_name(
        os.environ["MIGRATION_DATABASE_URL"],
        str(connection.settings_dict["NAME"]),
    )
    results: list[CommandResult] = []
    tokens: list[str] = []
    prompts = (threading.Event(), threading.Event())

    def invoke(
        setup: OwnerSetup,
        target_id: UUID,
        username: str,
        password: str,
        password_prompt: threading.Event,
    ) -> None:
        def respond_to_authentication() -> str:
            # A slow child must not use a code generated before it started.
            token = token_for(setup.device)
            tokens.append(token)
            return token

        def respond_to_password() -> str:
            password_prompt.set()
            return password

        try:
            result = run_management_command(
                _arguments(setup, target_id, username),
                database_url=_command_url(database_url, target_id),
                cancellation_fd=cancel_read,
                timeout_seconds=3 * HANG_CAP_SECONDS,
                hidden_responses=(
                    ("Authentication code: ", respond_to_authentication),
                    ("Password: ", respond_to_password),
                ),
            )
        except CommandCancelledError:
            return
        results.append(result)

    email_gate = next(
        key
        for key in identity_lock_keys("synthetic-a", "Shared.Identity@EXAMPLE.invalid")
        if key.startswith("clinic-lock-v1:identity-email:")
    )
    labels = (_command_label(first_target), _command_label(second_target))
    workers = (
        threading.Thread(
            target=invoke,
            args=(first, first_target, "Synthetic.Race.A", first_password, prompts[0]),
        ),
        threading.Thread(
            target=invoke,
            args=(
                second,
                second_target,
                "Synthetic.Race.B",
                second_password,
                prompts[1],
            ),
        ),
    )
    # One level-triggered EOF wakes both selectors, including a worker which
    # registers after the observer fails. No sleep or PID discovery is needed.
    cancel_read, cancel_write = os.pipe()
    observed = False
    try:
        with psycopg.connect(database_url) as gate_connection:
            gate_connection.execute(
                "SELECT pg_catalog.pg_advisory_xact_lock("
                "pg_catalog.hashtextextended(%s, 0))",
                [email_gate],
            )
            _start_workers(workers, prompts)
            holder = gate_connection.info.backend_pid
            with psycopg.connect(database_url, autocommit=True) as observer:
                blocked = _wait_for_both_commands(observer, holder, labels)
                assert {label for label, _ in blocked} == set(labels), (
                    "gate release requires a simultaneous database waiter observation"
                )
                assert len({pid for _, pid in blocked}) == len(labels)
                observed = True
            assert _device_consumed(database_url, first)
            assert _device_consumed(database_url, second)
            assert results == []
            assert all(worker.is_alive() for worker in workers)
            gate_connection.commit()
    finally:
        _finish_workers(
            workers, cancel_read, cancel_write, observed=observed, fault=sys.exception()
        )

    assert observed
    assert all(not worker.is_alive() for worker in workers)
    assert sorted(result.exit_code for result in results) == [0, 1]
    _assert_hidden_responses(results, tokens, (first_password, second_password))
    assert User.objects.filter(email="shared.identity@example.invalid").count() == 1
    assert User.objects.filter(pk__in=(first_target, second_target)).count() == 1
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM clinic_app.audit_event "
            "WHERE event_type = 'identity.staff.provisioned'"
        )
        assert cursor.fetchone() == (1,)
