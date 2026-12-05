"""Reject control-plane capabilities on workload file actions before admission."""

from __future__ import annotations

import json
import os
import socket
import stat
import sys
from pathlib import Path
from typing import Final

_LIMIT: Final = 4 * 1024 * 1024
_RENAME_ARITY: Final = 10
_NATIVE: Final = Path(__file__).with_name("kill_domain_launcher.py")


def _socket_allowed(fd: int) -> bool:
    with socket.socket(fileno=os.dup(fd)) as stream:
        if stream.family == socket.AF_INET:
            return (
                bool(stream.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN))
                and stream.getsockname()[0] == "127.0.0.1"
            )
        # Only an unnamed local socket pair, never a named /run or abstract
        # manager endpoint. It carries test coordination or a private barrier.
        if stream.family != socket.AF_UNIX or stream.getsockname() not in ("", b""):
            return False
        try:
            return stream.getpeername() in ("", b"")
        except OSError:
            return False


def _rename_dirs(spec: int, inherited: tuple[int, ...]) -> bool:
    raw = os.pread(spec, _LIMIT + 1, 0)
    if len(raw) > _LIMIT:
        return False
    argv = json.loads(raw)["argv"]
    # Only this single native operation consumes directory handles. They are
    # never passed on to an ordinary Python/Make/browser workload.
    return (
        isinstance(argv, list)
        and len(argv) == _RENAME_ARITY
        and argv[:6]
        == [sys.executable, "-I", "-S", "-B", str(_NATIVE), "--rename-no-replace"]
        and set(inherited) == {int(argv[6]), int(argv[8])}
    )


def validate(spec: int, standard: tuple[int, ...], inherited: tuple[int, ...]) -> None:
    """Admit regular IO, private barriers and loopback listeners, not control FDs."""
    for fd in {*standard, *inherited}:
        mode = os.fstat(fd).st_mode
        target = Path(f"/proc/self/fd/{fd}").readlink()
        if target == Path("/dev/null") or stat.S_ISFIFO(mode):
            continue
        if stat.S_ISSOCK(mode) and _socket_allowed(fd):
            continue
        # Kernel controls can report S_IFREG. Use the actual open file's
        # mount identity, not a possibly aliased bind-mount pathname.
        fields = Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines()
        mount = next(row.split()[1] for row in fields if row.startswith("mnt_id:"))
        rows = Path("/proc/self/mountinfo").read_text().splitlines()
        filesystems = {
            row.partition(" - ")[2].split()[0]
            for row in rows
            if row.split()[0] == mount
        }
        if filesystems in ({"ext4"}, {"tmpfs"}, {"btrfs"}, {"xfs"}, {"overlay"}):
            if stat.S_ISREG(mode):
                continue
            if stat.S_ISDIR(mode) and fd in inherited and _rename_dirs(spec, inherited):
                continue
        message = "workload requested a control or unrecognized file descriptor"
        raise ValueError(message)
