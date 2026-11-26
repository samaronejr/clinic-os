"""Identity-bound census of ignored .omo trees used by a quiescent release run.

Record entries only when exclusively creating them, never by adopting what is
present just before cleanup. Callers keep the receipt outside the roots and
hold their run lock from the final read-only preflight through retirement.
"""

from __future__ import annotations

import os
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence

type Census = dict[str, dict[str, list[int]]]
_DIR: Final = os.O_DIRECTORY | os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
_NEW: Final = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW


class RetirementRefusedError(RuntimeError):
    """An unknown entry or changed ownership leaves the run in place."""


@dataclass(frozen=True)
class RetirementStep:
    """One external effect, optionally retiring entire registered checkouts."""

    perform: Callable[[], None]
    removes: tuple[Path, ...] = ()


def _identity(st: os.stat_result) -> list[int]:
    kind = stat.S_IFMT(st.st_mode)
    if (
        st.st_uid != os.getuid()
        or st.st_gid != os.getgid()
        or kind not in {stat.S_IFDIR, stat.S_IFREG}
        or (kind == stat.S_IFREG and st.st_nlink != 1)
    ):
        msg = "unexpected entry type, link count, or owner"
        raise RetirementRefusedError(msg)
    return [st.st_dev, st.st_ino, st.st_mode, st.st_uid, st.st_gid]


@contextmanager
def _directory(path: Path, parent: int | None = None) -> Iterator[int]:
    fd = os.open(path, _DIR, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def _name(path: Path) -> None:
    if path.is_absolute() or path.parts[:1] != (".omo",) or ".." in path.parts:
        msg = "release entries must be relative to the checkout's .omo directory"
        raise RetirementRefusedError(msg)


def _create(
    fd: int,
    path: Path,
    parts: tuple[str, ...],
    data: bytes,
    known: dict[str, list[int]],
) -> None:
    name, *rest = parts
    child = path / name
    key = str(child)
    if rest:
        if key not in known:
            os.mkdir(name, mode=0o700, dir_fd=fd)
            known[key] = _identity(os.stat(name, dir_fd=fd, follow_symlinks=False))
        with _directory(Path(name), fd) as child_fd:
            if _identity(os.fstat(child_fd)) != known[key]:
                msg = "owned parent changed during exclusive allocation"
                raise RetirementRefusedError(msg)
            _create(child_fd, child, tuple(rest), data, known)
        return
    with os.fdopen(os.open(name, _NEW, 0o400, dir_fd=fd), "wb") as f:
        f.write(data)
        known[key] = _identity(os.fstat(f.fileno()))


def allocate_census(layout: Mapping[Path, Mapping[Path, bytes]]) -> Census:
    """Register every root, including those required to have no .omo at all."""
    census: Census = {}
    for root, files in layout.items():
        if root.resolve(strict=True) != root or os.path.lexists(root / ".omo"):
            msg = "a checkout is noncanonical or already has an unclaimed .omo"
            raise RetirementRefusedError(msg)
        for path in files:
            _name(path)
        census[str(root)] = {".": _identity(root.lstat())}
    for root, files in layout.items():
        known = census[str(root)]
        with _directory(root) as fd:
            if _identity(os.fstat(fd)) != known["."]:
                msg = "checkout changed during exclusive allocation"
                raise RetirementRefusedError(msg)
            for path, data in files.items():
                _create(fd, Path(), path.parts, data, known)
    check_census(tuple(layout), census)
    return census


def _walk(fd: int, path: Path, known: dict[str, list[int]], seen: set[str]) -> None:
    # At the checkout root only .omo is in scope; within .omo every single
    # basename is in scope. Never descend into or open an unregistered entry.
    names = set(os.listdir(fd))
    if path == Path():
        names &= {".omo"}
    expected = {Path(k).name for k in known if k != "." and Path(k).parent == path}
    if names != expected:
        msg = f"missing or foreign retirement entry below {path}"
        raise RetirementRefusedError(msg)
    for name in sorted(names):
        child = path / name
        key = str(child)
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        if _identity(st) != known[key] or st.st_dev != known["."][0]:
            msg = f"retirement identity changed at {child}"
            raise RetirementRefusedError(msg)
        seen.add(key)
        if stat.S_ISDIR(st.st_mode):
            with _directory(Path(name), fd) as child_fd:
                if _identity(os.fstat(child_fd)) != known[key]:
                    msg = f"directory replaced at {child}"
                    raise RetirementRefusedError(msg)
                _walk(child_fd, child, known, seen)


def _unexpected_trees(scratch: Path, census: Census) -> None:
    """Reject unregistered .omo trees anywhere inside recursive cleanup scope."""
    allowed = {
        Path(root) / key
        for root, known in census.items()
        for key in known
        if Path(key).name == ".omo"
    }

    def refuse(error: OSError) -> None:
        raise error

    for directory, dirs, files in os.walk(scratch, onerror=refuse, followlinks=False):
        if ".omo" in dirs or ".omo" in files:
            child = Path(directory) / ".omo"
            if child not in allowed:
                msg = "foreign retirement entry in private scratch"
                raise RetirementRefusedError(msg)
            # _walk checks the complete contents and identity of a registered tree.
            if ".omo" in dirs:
                dirs.remove(".omo")


def check_census(
    roots: Sequence[Path], census: Census, *, scratch: Path | None = None
) -> None:
    """Read-only complete comparison, including missing, extra and replaced paths."""
    if len(roots) != len(census) or {str(root) for root in roots} != census.keys():
        msg = "retirement checkout census does not match the registered roots"
        raise RetirementRefusedError(msg)
    for root in roots:
        known = census[str(root)]
        with _directory(root) as fd:
            if (
                root.resolve(strict=True) != root
                or _identity(os.fstat(fd)) != known["."]
            ):
                msg = "retirement checkout root is not the registered directory"
                raise RetirementRefusedError(msg)
            seen = {"."}
            _walk(fd, Path(), known, seen)
            if seen != known.keys():
                msg = "unreachable entry in ownership receipt"
                raise RetirementRefusedError(msg)
    if scratch is not None:
        if str(scratch) not in census:
            msg = "scratch root was not registered in the retirement census"
            raise RetirementRefusedError(msg)
        _unexpected_trees(scratch, census)


def retire_after_census(
    roots: Sequence[Path],
    census: Census,
    steps: Sequence[RetirementStep],
    *,
    scratch: Path | None = None,
) -> None:
    """Check all roots before the first effect and again before each later one."""
    active = dict(census)
    retired: set[Path] = set()
    check_census(roots, active, scratch=scratch)
    planned = [root for step in steps for root in step.removes]
    if len(set(planned)) != len(planned) or not set(planned) <= set(roots):
        msg = "operation plans to retire an unknown or duplicated checkout"
        raise RetirementRefusedError(msg)
    for step in steps:
        if any(os.path.lexists(root) for root in retired):
            msg = "previously retired checkout reappeared"
            raise RetirementRefusedError(msg)
        check_census(
            [root for root in roots if root not in retired],
            active,
            scratch=None if scratch in retired else scratch,
        )
        step.perform()
        for root in step.removes:
            if os.path.lexists(root):
                msg = "retired checkout was not removed"
                raise RetirementRefusedError(msg)
            retired.add(root)
            del active[str(root)]
    check_census(
        [root for root in roots if root not in retired],
        active,
        scratch=None if scratch in retired else scratch,
    )
