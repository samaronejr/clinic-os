"""Verify the gate's own Redis binary and PING a private instance it actually starts."""

from __future__ import annotations

import hashlib
import os
import re
import select
import shutil
import socket
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Final

from ops.testing.kill_domain_client import Launch, launched, output_pipe
from ops.testing.pidfd_command import Command, run_text
from ops.testing.runtime_paths import runtime_directory

REDIS_SHA256: Final = "acf84fdf1c977253714617a7470b0acf5237c4b0bc1b36c3842b332c8dce491b"
VERSION: Final = "7.4.11"
_TIMEOUT: Final = 10
_LOG_LIMIT: Final = 65536
_PRIVATE_MODE: Final = 0o700


class RedisPreflightError(RuntimeError):
    """Required local broker executable could not be authenticated or exercised."""


def _fail(reason: str) -> None:
    raise RedisPreflightError(reason)


def _ready(fd: int, until: float) -> None:
    log = bytearray()
    while b"Ready to accept connections" not in log:
        if (
            len(log) >= _LOG_LIMIT
            or not select.select([fd], [], [], max(0, until - time.monotonic()))[0]
        ):
            _fail("private redis-server readiness not observed")
        piece = os.read(fd, 4096)
        if not piece:
            _fail("private redis-server exited before readiness")
        log.extend(piece)


def attest(root: Path) -> dict[str, object]:
    """Run in the gate itself, after PATH setup and before the one-shot marker."""
    if os.environ.get("CLINIC_BROKER_GATE") != "required":
        _fail("required broker gate is not enabled")
    if "CLINIC_PSP_GATE_BROKER_URL" in os.environ:
        _fail("PSP must use its own fixture instance")
    binary = root / "bin/redis-server"
    resolved = shutil.which("redis-server")
    if resolved != str(binary) or binary.resolve() != binary:
        _fail("required staged redis-server is absent from the effective PATH")
    if (
        root.stat().st_uid != os.getuid()
        or root.stat().st_mode & 0o777 != _PRIVATE_MODE
    ):
        _fail("Redis staging root is not private")
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    if digest != REDIS_SHA256:
        _fail("staged redis-server digest differs")
    env = {"LANG": "C", "PATH": "/usr/bin:/bin"}
    version = run_text(
        (str(binary), "--version"), Command(_TIMEOUT, env=env), check=True
    ).stdout.strip()
    if re.search(r"\bv=7\.4\.11\b", version) is None:
        _fail("staged redis-server version differs")
    with (
        runtime_directory(root, purpose="redis-ready") as directory,
        ExitStack() as stack,
    ):
        path = directory / "r"
        rd, wr = output_pipe(directory, "log", stack)
        null = stack.enter_context(Path(os.devnull).open("rb"))
        until = time.monotonic() + _TIMEOUT
        cmd = (
            str(binary),
            "--port",
            "0",
            "--unixsocket",
            str(path),
            "--unixsocketperm",
            "600",
            "--save",
            "",
            "--appendonly",
            "no",
            "--daemonize",
            "no",
            "--dir",
            str(directory),
        )
        with launched(
            Launch(
                cmd,
                until,
                null.fileno(),
                wr.fileno(),
                wr.fileno(),
                cwd=directory,
                env=env,
            )
        ):
            wr.close()
            _ready(rd.fileno(), until)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(max(0, until - time.monotonic()))
                probe.connect(str(path))
                probe.sendall(b"*1\r\n$4\r\nPING\r\n")
                with probe.makefile("rb") as stream:
                    if stream.readline(16) != b"+PONG\r\n":
                        _fail("private redis-server did not acknowledge PING")
    return {
        "path": str(binary),
        "version": version,
        "sha256": digest,
        "private_startup_and_ping": True,
    }
