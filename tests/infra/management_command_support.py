from __future__ import annotations

import errno
import logging
import os
import pty
import secrets
import selectors
import signal
import sys
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import psycopg

from otp_test_support import totp_generator

if TYPE_CHECKING:
    from collections.abc import Callable
    from uuid import UUID

    from django_otp.plugins.otp_totp.models import TOTPDevice

LOGGER = logging.getLogger(__name__)
PROJECT_ROOT = Path(__file__).resolve().parents[2]
COMMAND_TIMEOUT_SECONDS = 20.0
type PromptResponse = tuple[str, str | Callable[[], str]]


class CommandCancelledError(Exception):
    """The owning test released the gate and cancelled its PTY commands."""


@dataclass(frozen=True, slots=True)
class CommandResult:
    exit_code: int
    output: str


def generated_password() -> str:
    return f"Clinic!{secrets.token_urlsafe(24)}Aa7"


@dataclass(slots=True)
class PromptToken:
    """Sample the verifier clock at the prompt, not before process startup."""

    device: TOTPDevice = field(repr=False)
    value: str = field(init=False, repr=False)
    counter: int = field(init=False)

    def __call__(self) -> str:
        generator = totp_generator(self.device)
        self.value = f"{generator.token():0{self.device.digits}d}"
        self.counter = generator.t()
        return self.value


def assert_totp_committed(
    database_url: str,
    owner_id: UUID,
    device_id: int,
    counter: int,
) -> None:
    """The password prompt must follow a separately visible token decision."""
    with psycopg.connect(database_url) as observer:
        observer.execute("SET LOCAL ROLE clinic_app")
        observer.execute(
            "SELECT pg_catalog.set_config('app.current_user_id', %s, true)",
            [str(owner_id)],
        )
        row = observer.execute(
            "SELECT last_t FROM clinic_app.otp_totp_totpdevice WHERE id = %s",
            [device_id],
        ).fetchone()
    assert row == (counter,), "management token decision did not commit"


def _read_pty(
    selector: selectors.BaseSelector,
    master_fd: int,
    cancellation_fd: int | None,
    pending: list[PromptResponse],
    timeout_seconds: float,
) -> bytearray:
    output = bytearray()
    started = time.monotonic()
    deadline = started + timeout_seconds
    prompts = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            message = f"management command timed out after {prompts} prompts"
            raise AssertionError(message)
        ready = selector.select(remaining)
        if any(key.fd == cancellation_fd for key, _ in ready):
            raise CommandCancelledError
        if not ready:
            continue
        try:
            chunk = os.read(master_fd, 4096)
        except OSError as error:
            if error.errno == errno.EIO:
                break
            raise
        if not chunk:
            break
        output.extend(chunk)
        if pending and pending[0][0].encode() in output:
            prompts += 1
            LOGGER.info("PTY prompt %d at %.3fs", prompts, time.monotonic() - started)
            _, response = pending.pop(0)
            if callable(response):
                response = response()
            os.write(master_fd, response.encode() + b"\n")
    return output


def _wait_for_child(pid: int, cancellation_fd: int | None, remaining: float) -> None:
    """A child that closes its PTY early must remain cancellable until it exits."""
    child_fd = os.pidfd_open(pid)
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(child_fd, selectors.EVENT_READ)
            if cancellation_fd is not None:
                selector.register(cancellation_fd, selectors.EVENT_READ)
            ready = selector.select(remaining)
            if any(key.fd == cancellation_fd for key, _ in ready):
                raise CommandCancelledError
            if not ready:
                message = "management command did not exit after closing its PTY"
                raise AssertionError(message)
    finally:
        os.close(child_fd)


def run_management_command(
    arguments: tuple[str, ...],
    *,
    database_url: str,
    hidden_responses: tuple[PromptResponse, ...],
    cancellation_fd: int | None = None,
    timeout_seconds: float = COMMAND_TIMEOUT_SECONDS,
) -> CommandResult:
    started = time.monotonic()
    pid, master_fd = pty.fork()
    if pid == 0:
        environment = os.environ.copy()
        environment["DJANGO_SETTINGS_MODULE"] = "config.settings.test"
        environment["MIGRATION_DATABASE_URL"] = database_url
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        argv = (sys.executable, str(PROJECT_ROOT / "manage.py"), *arguments)
        os.execve(sys.executable, argv, environment)  # noqa: S606

    selector = selectors.DefaultSelector()
    reaped = False
    try:
        selector.register(master_fd, selectors.EVENT_READ)
        if cancellation_fd is not None:
            selector.register(cancellation_fd, selectors.EVENT_READ)
        output = _read_pty(
            selector,
            master_fd,
            cancellation_fd,
            list(hidden_responses),
            timeout_seconds,
        )
        _wait_for_child(
            pid, cancellation_fd, started + timeout_seconds - time.monotonic()
        )
        _, status = os.waitpid(pid, 0)
        reaped = True
        LOGGER.info("PTY exit at %.3fs", time.monotonic() - started)
    finally:
        selector.close()
        with suppress(OSError):
            os.close(master_fd)
        if not reaped:
            # This caller alone can reap this specific fork; its PID cannot
            # be reassigned before waitpid. Never signal a name or a group.
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
    return CommandResult(
        exit_code=os.waitstatus_to_exitcode(status),
        output=output.decode("utf-8", errors="replace"),
    )
