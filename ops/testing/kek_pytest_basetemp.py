"""Budget the serial release suite's filesystem UNIX sockets before pytest starts."""

from __future__ import annotations

import os
import re
import socket
import stat
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

from ops.testing.isolation_common import (
    MODE_DIRECTORY,
    IsolationError,
    directory_identity,
)
from ops.testing.runtime_paths import runtime_directory

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

REFUSE_AT: Final = 104
BROWSER_FILE: Final = "tests/browser/test_browser_settings.py"
SOCKET_TESTS: Final = frozenset(
    {
        "test_browser_environment_is_closed_synthetic_and_claim_bound",
        "test_browser_rpc_receives_one_canonical_reserved_attestation",
        "test_browser_settings_import_uses_only_attested_app_runtime",
    }
)
_STEM_CHARS: Final = 30  # _pytest.tmpdir._mk_tmp; counters start at 0.
_SOCKET: Final = "ledger-rpc.sock"
_DIR: Final = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC


@contextmanager
def private_base(lane_root: Path, invocation: str) -> Iterator[Path]:
    """Keep pytest on the lane's disk, not a limited tmpfs or a symlink alias."""
    directory_identity(lane_root)
    if (
        not lane_root.is_absolute()
        or lane_root.resolve() != lane_root
        or stat.S_IMODE(lane_root.stat().st_mode) != MODE_DIRECTORY
        or not re.fullmatch("[0-9a-f]{32}", invocation)
    ):
        msg = "invalid private release root or invocation"
        raise IsolationError(msg)
    # Exclusive mkdir is the ownership acquisition. A collision is an error,
    # never permission to use, chmod, or remove the existing directory.
    parent = lane_root.parent
    name = "k" + invocation[:8]
    root = parent / name
    directory = os.open(parent, _DIR)
    try:
        info = os.fstat(directory)
        if info.st_uid != 0 or not info.st_mode & stat.S_ISVTX:
            msg = "expected a root-owned sticky temporary parent"
            raise IsolationError(msg)
        os.mkdir(name, MODE_DIRECTORY, dir_fd=directory)
        owner = os.open(name, _DIR, dir_fd=directory)
        try:
            with runtime_directory(root, purpose="p") as child:
                yield child / "b"
        finally:
            try:
                current = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if not os.path.samestat(os.fstat(owner), current):
                    msg = "short root was replaced; preserving it"
                    raise IsolationError(msg)
                os.rmdir(name, dir_fd=directory)  # Only the original, empty root.
            finally:
                os.close(owner)
    finally:
        os.close(directory)


@dataclass(frozen=True, slots=True)
class SocketBudget:
    """Encoded byte lengths, not character counts or kernel-specific limits."""

    browser_relative: Path
    browser_bytes: int
    redis_bytes: int
    socket_cases: int

    @property
    def longest(self) -> int:
        """Return the longest pathname created by these two independent owners."""
        return max(self.browser_bytes, self.redis_bytes)


def socket_budget(base: Path, nodes: Iterable[str], redis_root: Path) -> SocketBudget:
    """Model pytest's numbered children on a fresh, unsharded base.

    The three binders have names longer than pytest's 30-character stem, so
    hashing their parameter IDs in the collection reference does not change
    their stem. Count *all* possible users of each stem, regardless of order.
    The private Redis startup witness binds a separate socket under TMPDIR;
    unnamed socketpairs, TCP, and names read from a ledger create no pathname.
    """
    counts: Counter[str] = Counter()
    targets: dict[str, str] = {}
    cases = 0
    for node in nodes:
        module, _, address = node.rstrip("\n").partition("::")
        item = address.rsplit("::", 1)[-1]
        stem = re.sub(r"\W", "_", item)[:_STEM_CHARS]
        counts[stem.casefold()] += 1
        function = item.partition("[")[0]
        if module == BROWSER_FILE and function in SOCKET_TESTS:
            targets[function] = stem
            cases += 1
    if targets.keys() != SOCKET_TESTS:
        msg = "independent collection is missing a browser socket producer"
        raise IsolationError(msg)
    paths = (
        Path(f"{stem}{counts[stem.casefold()] - 1}") / _SOCKET
        for stem in targets.values()
    )
    relative = max(paths, key=lambda path: (len(os.fsencode(path)), path))
    # runtime_directory(..., purpose="redis-ready") adds 32 hex digits.
    redis = redis_root / ("redis-ready-" + "0" * 32) / "r"
    budget = SocketBudget(
        relative, len(os.fsencode(base / relative)), len(os.fsencode(redis)), cases
    )
    if budget.longest >= REFUSE_AT:
        msg = f"UNIX socket path is {budget.longest} bytes; refusing at {REFUSE_AT}"
        raise IsolationError(msg)
    return budget


def preflight(base: Path, nodes: Iterable[str], redis_root: Path) -> SocketBudget:
    """Reject oversized or unsafe geometry; test a real bind at the projected length."""
    budget = socket_budget(base, nodes, redis_root)
    if (
        base.name != "b"
        or base.resolve() != base
        or os.path.lexists(base)
        or base.parent.stat().st_mode & 0o777 != MODE_DIRECTORY
        or base.parent.stat().st_uid != os.geteuid()
    ):
        msg = "pytest basetemp must be absent inside its new private lease"
        raise IsolationError(msg)
    # Do not create the pytest base: pytest would recursively clear it. Its
    # equally long sibling belongs to the same exclusive runtime_directory.
    probe = base.with_name("q") / budget.browser_relative
    probe.parent.parent.mkdir(mode=MODE_DIRECTORY)
    probe.parent.mkdir(mode=MODE_DIRECTORY)
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as server:
        server.bind(os.fspath(probe))
    return budget
