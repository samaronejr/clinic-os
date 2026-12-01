"""Positive receipts issued at creation, never discovered at deletion time."""

from __future__ import annotations

import os
import stat
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

from ops.testing.retirement_inventory import (
    PROTECTED,
    Census,
    RetirementRefusedError,
    baseline,
    compare,
    directory,
    identity,
    snapshot,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

__all__ = (
    "Census",
    "RetirementRefusedError",
    "RetirementStep",
    "allocate_census",
    "allocate_file",
    "check_census",
    "remove_receipted",
    "remove_tree_receipt",
    "retire_after_census",
)
_NEW: Final = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW


@dataclass(frozen=True)
class RetirementStep:
    """An external effect to revalidate before performing."""

    perform: Callable[[], None]
    removes: tuple[Path, ...] = ()


def allocate_file(root: Path, path: Path, data: bytes, census: Census) -> None:
    """Record freshly created objects under verified parents."""
    if (
        path.is_absolute()
        or not path.parts
        or ".." in path.parts
        or ".git" in path.parts
    ):
        msg = "invalid release allocation path"
        raise RetirementRefusedError(msg)
    known = census[str(root)]
    with ExitStack() as stack:
        fd = stack.enter_context(directory(root))
        if identity(os.fstat(fd)) != known["."]:
            msg = "registered root changed"
            raise RetirementRefusedError(msg)
        parent = Path()
        for part in path.parts[:-1]:
            parent /= part
            entry = str(parent)
            if entry not in known and PROTECTED + entry not in known:
                os.mkdir(part, mode=0o700, dir_fd=fd)
                known[entry] = identity(os.stat(part, dir_fd=fd, follow_symlinks=False))
            fd = stack.enter_context(directory(Path(part), fd))
            if identity(os.fstat(fd)) != known.get(entry, known.get(PROTECTED + entry)):
                msg = "allocation parent changed"
                raise RetirementRefusedError(msg)
        with os.fdopen(os.open(path.name, _NEW, 0o400, dir_fd=fd), "wb") as f:
            f.write(data)
            known[str(path)] = identity(os.fstat(f.fileno()))


def allocate_census(layout: Mapping[Path, Mapping[Path, bytes]]) -> Census:
    """Check every root for foreign contents before issuing any allocation."""
    roots = set(layout)
    census = {str(root): baseline(root, roots) for root in roots}
    for root, files in layout.items():
        for path, data in files.items():
            if any(
                other != root
                and (root / path).is_relative_to(other)
                and other.is_relative_to(root)
                for other in roots
            ):
                msg = "overlapping release allocation"
                raise RetirementRefusedError(msg)
            allocate_file(root, path, data, census)
    check_census(tuple(roots), census)
    return census


def check_census(
    roots: Sequence[Path], census: Census, *, scratch: Path | None = None
) -> None:
    """Compare every root in the destruction scope."""
    if (
        len(roots) != len(census)
        or {str(r) for r in roots} != census.keys()
        or (scratch is not None and scratch not in roots)
    ):
        msg = "incorrect retirement roots"
        raise RetirementRefusedError(msg)
    for root in roots:
        compare(root, set(roots), census[str(root)])


def _remove(root: Path, rel: Path, known: dict[str, list[int]]) -> None:
    with ExitStack() as stack:
        fd = stack.enter_context(directory(root))
        if identity(os.fstat(fd)) != known["."]:
            msg = "retirement root identity changed"
            raise RetirementRefusedError(msg)
        parent = Path()
        for part in rel.parts[:-1]:
            parent /= part
            fd = stack.enter_context(directory(Path(part), fd))
            if identity(os.fstat(fd)) != known.get(
                str(parent), known.get(PROTECTED + str(parent))
            ):
                msg = "retirement parent identity changed"
                raise RetirementRefusedError(msg)
        rec = identity(os.stat(rel.name, dir_fd=fd, follow_symlinks=False))
        if rec != known[str(rel)]:
            msg = "retirement leaf identity changed"
            raise RetirementRefusedError(msg)
        if stat.S_ISDIR(rec[2]):
            os.rmdir(rel.name, dir_fd=fd)
        else:
            os.unlink(rel.name, dir_fd=fd)


def remove_receipted(roots: Sequence[Path], census: Census) -> None:
    """Remove issued leaves and empty directories; retain baseline objects."""
    remaining = {k: dict(v) for k, v in census.items()}
    check_census(roots, remaining)
    for root in roots:
        known = remaining[str(root)]
        paths = [Path(k) for k in known if k != "." and not k.startswith("\0")]
        for path in sorted(paths, key=lambda p: (-len(p.parts), p)):
            check_census(roots, remaining)
            _remove(root, path, known)
            del known[str(path)]
    check_census(roots, remaining)


def remove_tree_receipt(root: Path, known: dict[str, list[int]]) -> None:
    """Remove the verified private clone using only its creation receipt."""
    if snapshot(root, {root}, checkout=False) != known:
        msg = "foreign retirement entry before removing issued files"
        raise RetirementRefusedError(msg)
    remaining = dict(known)
    for rel in sorted(
        (Path(k) for k in known if k != "."), key=lambda p: (-len(p.parts), p)
    ):
        _remove(root, rel, remaining)
        del remaining[str(rel)]
    with directory(root.parent) as fd:
        if (
            identity(os.stat(root.name, dir_fd=fd, follow_symlinks=False))
            != remaining["."]
        ):
            msg = "retired root was replaced"
            raise RetirementRefusedError(msg)
        os.rmdir(root.name, dir_fd=fd)


def retire_after_census(
    roots: Sequence[Path],
    census: Census,
    steps: Sequence[RetirementStep],
    *,
    scratch: Path | None = None,
) -> None:
    """Protect external effects; recursive deletion callbacks are not authorized."""
    check_census(roots, census, scratch=scratch)
    if any(step.removes for step in steps):
        msg = "use receipt-only retirement, not an external recursive deletion"
        raise RetirementRefusedError(msg)
    for step in steps:
        check_census(roots, census, scratch=scratch)
        step.perform()
    check_census(roots, census, scratch=scratch)
