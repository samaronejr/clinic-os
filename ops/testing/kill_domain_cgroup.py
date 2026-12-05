"""A private, descriptor-relative cgroup lease for the KEK lifeline launcher."""

from __future__ import annotations

import errno
import math
import os
import secrets
import select
import stat
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Iterator

DIRECTORY: Final = os.O_CLOEXEC | os.O_NOFOLLOW | os.O_DIRECTORY | os.O_RDONLY
READ: Final = os.O_CLOEXEC | os.O_NOFOLLOW | os.O_RDONLY
WRITE: Final = os.O_CLOEXEC | os.O_NOFOLLOW | os.O_WRONLY
NO_DELEGATION: Final = "no-delegated-cgroup-v2"
_UNAVAILABLE: Final = {errno.EACCES, errno.EROFS, errno.EPERM}


class DomainError(RuntimeError):
    """The requested containment or its empty-domain evidence is unavailable."""


def _delegated_path() -> Path | None:
    # Never take a kill path, an ancestor path or a unit name from a client.
    lines = Path("/proc/self/cgroup").read_text(encoding="ascii").splitlines()
    unified = [line[3:] for line in lines if line.startswith("0::")]
    if not unified or not Path("/sys/fs/cgroup/cgroup.controllers").is_file():
        return None
    (name,) = unified
    path = Path(name)
    if path.anchor != "/" or ".." in path.parts or path == Path("/"):
        return None
    return Path("/sys/fs/cgroup").joinpath(*path.parts[1:])


@dataclass(frozen=True, slots=True)
class Domain:
    """Only a freshly created child has writable kill and readable event handles."""

    directory: int
    events: int
    kill_file: int

    def populated(self) -> bool:
        """Read current membership; a poll wakeup by itself is not evidence."""
        fields = [s.split() for s in os.pread(self.events, 4096, 0).splitlines()]
        match = [s[1:] for s in fields if s[:1] == [b"populated"]]
        if match not in ([[b"0"]], [[b"1"]]):
            message = "invalid cgroup.events populated field"
            raise DomainError(message)
        return match == [[b"1"]]

    def empty(self, until: float) -> None:
        """Kill this subtree atomically, then observe populated 0 before any reap."""
        command = b"1\n"
        if os.write(self.kill_file, command) != len(command):
            message = "incomplete private cgroup.kill write"
            raise DomainError(message)
        monitor = select.poll()
        monitor.register(self.events, select.POLLPRI | select.POLLERR)
        while self.populated():
            remaining = until - time.monotonic()
            if remaining <= 0:
                message = "private cgroup not confirmed empty"
                raise DomainError(message)
            monitor.poll(math.ceil(remaining * 1000))


def _open_child(
    stack: ExitStack,
    parent: int,
    name: str,
) -> Domain:
    def keep(component: str, flags: int, directory: int) -> int:
        fd = os.open(component, flags, dir_fd=directory)
        stack.callback(os.close, fd)
        return fd

    directory = keep(name, DIRECTORY, parent)
    expected = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISDIR(expected.st_mode) or not os.path.samestat(
        expected, os.fstat(directory)
    ):
        message = "private cgroup directory identity changed"
        raise DomainError(message)
    domain = Domain(
        directory,
        keep("cgroup.events", READ, directory),
        keep("cgroup.kill", WRITE, directory),
    )
    if domain.populated():
        message = "new private cgroup is already populated"
        raise DomainError(message)
    return domain


@contextmanager
def private_domain(*, required: bool) -> Iterator[Domain | None]:
    """Grant containment only below the current process; never touch a sibling.

    The disposable recovery process holds this context across launcher birth,
    exit and the final ECHILD. Both processes inherit the same kernel objects.
    A failed admission never substitutes signalling the caller's own cgroup.
    """
    path = _delegated_path()
    if path is None or not os.access(path, os.W_OK):
        if required:
            raise DomainError(NO_DELEGATION)
        yield None
        return
    with ExitStack() as stack:
        parent = os.open(path, DIRECTORY)
        stack.callback(os.close, parent)
        name = "clinic-kek-" + secrets.token_hex(16)
        try:
            os.mkdir(name, mode=0o700, dir_fd=parent)
        except OSError as exc:
            if exc.errno not in _UNAVAILABLE:
                raise
            if required:
                raise DomainError(NO_DELEGATION) from exc
            yield None
            return
        identity = os.stat(name, dir_fd=parent, follow_symlinks=False)
        try:
            with ExitStack() as child:
                domain = _open_child(child, parent, name)
                yield domain
                if domain.populated():
                    message = "refusing to release a populated private cgroup"
                    raise DomainError(message)
        finally:
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if not os.path.samestat(identity, current):
                message = "refusing to remove a replaced private cgroup"
                raise DomainError(message)
            # The kernel independently refuses removal while populated.
            os.rmdir(name, dir_fd=parent)
