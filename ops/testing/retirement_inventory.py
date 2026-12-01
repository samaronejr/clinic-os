"""Inventory untracked, ignored and physically present paths, including empty dirs."""

from __future__ import annotations

import os
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Final

from ops.testing.process_helpers import run_process

if TYPE_CHECKING:
    from collections.abc import Iterator

type Census = dict[str, dict[str, list[int]]]
PROTECTED: Final = "\0protected:"
HEAD: Final = "\0checkout"
DIR: Final = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class RetirementRefusedError(RuntimeError):
    """Preserve resources when ownership or completeness cannot be proved."""


def identity(st: os.stat_result) -> list[int]:
    """Reject links and foreign objects; encode a stable device/inode receipt."""
    if (
        st.st_uid != os.getuid()
        or st.st_gid != os.getgid()
        or not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode))
        or (stat.S_ISREG(st.st_mode) and st.st_nlink != 1)
    ):
        msg = "foreign retirement entry: owner, type, or link count"
        raise RetirementRefusedError(msg)
    return [st.st_dev, st.st_ino, st.st_mode, st.st_uid, st.st_gid]


@contextmanager
def directory(name: Path, parent: int | None = None) -> Iterator[int]:
    """Hold the named directory without following a final symlink."""
    fd = os.open(name, DIR, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def git_bytes(root: Path, *args: str) -> bytes:
    """Use fixed Git argv with no hooks or optional index writes."""
    result = run_process(
        (
            "/usr/bin/git",
            "--no-optional-locks",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-C",
            str(root),
            *args,
        ),
        timeout_seconds=180,
    )
    if result.returncode:
        msg = "Git could not verify the release checkout"
        raise RetirementRefusedError(msg)
    return os.fsencode(result.stdout)


def git_inventory(root: Path) -> tuple[bytes, set[str], set[str]]:
    """Read NUL-framed Git paths without guessing ignore rules."""
    if (root / ".git").is_symlink():
        msg = "foreign retirement entry: linked Git administration"
        raise RetirementRefusedError(msg)
    if not os.path.lexists(root / ".git"):
        return b"", set(), set()
    if (
        Path(
            os.fsdecode(
                git_bytes(root, "rev-parse", "--show-toplevel").removesuffix(b"\n")
            )
        )
        != root
    ):
        msg = "foreign retirement entry: not the registered checkout"
        raise RetirementRefusedError(msg)
    status = git_bytes(
        root, "status", "--porcelain=v1", "-z", "--ignored", "--untracked-files=all"
    )
    other: set[str] = set()
    for record in filter(None, status.split(b"\0")):
        if record[:3] not in {b"?? ", b"!! "}:
            msg = "foreign retirement entry: modified checkout"
            raise RetirementRefusedError(msg)
        other.add(os.fsdecode(record[3:]).rstrip("/"))
    tracked = {
        os.fsdecode(k)
        for k in git_bytes(root, "ls-files", "--cached", "-z").split(b"\0")
        if k
    }
    return git_bytes(root, "rev-parse", "HEAD").strip(), tracked, other


def _walk(
    fd: int,
    root: Path,
    rel: Path,
    stop: set[Path],
    found: dict[str, list[int]],
) -> None:
    for name in os.listdir(fd):
        child = rel / name
        rec = identity(os.stat(name, dir_fd=fd, follow_symlinks=False))
        found[str(child)] = rec
        if rec[0] != found["."][0]:
            msg = "foreign retirement entry on another device"
            raise RetirementRefusedError(msg)
        if stat.S_ISDIR(rec[2]) and root / child not in stop:
            with directory(Path(name), fd) as sub:
                if identity(os.fstat(sub)) != rec:
                    msg = "retirement directory replaced during enumeration"
                    raise RetirementRefusedError(msg)
                _walk(sub, root, child, stop, found)


def snapshot(root: Path, roots: set[Path], *, checkout: bool) -> dict[str, list[int]]:
    """Enumerate all physical children up to another registered root."""
    if root.resolve(strict=True) != root:
        msg = "noncanonical retirement root"
        raise RetirementRefusedError(msg)
    stops = roots - {root}
    if checkout:
        # Git administration is retained, never descended into or removed.
        stops = stops | {root / ".git"}
    with directory(root) as fd:
        rec = identity(os.fstat(fd))
        result = {".": rec}
        _walk(fd, root, Path(), stops, result)
    return result


def baseline(root: Path, roots: set[Path]) -> dict[str, list[int]]:
    """Snapshot the clean initial scope, refusing to adopt pre-existing debris."""
    head, tracked, untracked = git_inventory(root)
    present = snapshot(root, roots, checkout=bool(head))
    admitted = {Path(rel) for rel in tracked}
    if head:
        admitted.add(Path(".git"))
    admitted.update(
        sub.relative_to(root)
        for sub in roots
        if sub != root and sub.is_relative_to(root)
    )
    admitted.update(parent for rel in tuple(admitted) for parent in rel.parents)
    if untracked or set(present) - {str(rel) for rel in admitted} - {"."}:
        msg = "unclaimed or foreign retirement entry at run start"
        raise RetirementRefusedError(msg)
    result = {PROTECTED + k: v for k, v in present.items() if k != "."}
    result["."] = present["."]
    result[HEAD] = list(head)
    return result


def compare(root: Path, roots: set[Path], expected: dict[str, list[int]]) -> None:
    """Compare both the Git classification and every physical entry."""
    head, _, untracked = git_inventory(root)
    owned = {k for k in expected if not k.startswith("\0")}
    if list(head) != expected[HEAD] or not untracked <= owned:
        msg = "foreign retirement entry in checkout status"
        raise RetirementRefusedError(msg)
    present = snapshot(root, roots, checkout=bool(head))
    known = {k.removeprefix(PROTECTED): v for k, v in expected.items() if k != HEAD}
    if present != known:
        msg = "missing, replaced, or foreign retirement entry in the complete inventory"
        raise RetirementRefusedError(msg)
