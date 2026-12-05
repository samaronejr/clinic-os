"""Start and retire a private release checkout by receipt; never adopt a previous run.

The receipt lives outside all cleanup roots. A new independent clone avoids
mutable shared worktree administration. Verification tools may create files
only through the run allocator, not by discovering and adopting them later.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast

from ops.testing.retirement_census import (
    Census,
    RetirementRefusedError,
    allocate_census,
    allocate_file,
    check_census,
    remove_receipted,
    remove_tree_receipt,
)
from ops.testing.retirement_inventory import (
    HEAD,
    PROTECTED,
    baseline,
    git_bytes,
    snapshot,
)

if TYPE_CHECKING:
    from collections.abc import Sequence


def _refuse(reason: str) -> None:
    raise RetirementRefusedError(reason)


def _store(receipt: Path, census: Census) -> None:
    wire = json.dumps(census, sort_keys=True, separators=(",", ":")).encode()
    with receipt.open("xb") as dest:
        dest.write(wire)
    receipt.chmod(0o400)
    with receipt.with_suffix(".sha256").open("x") as checksum:
        checksum.write(hashlib.sha256(wire).hexdigest() + "\n")
    receipt.with_suffix(".sha256").chmod(0o400)


def _load(receipt: Path) -> Census:
    wire = receipt.read_bytes()
    if (
        hashlib.sha256(wire).hexdigest()
        != receipt.with_suffix(".sha256").read_text().strip()
    ):
        _refuse("ownership receipt digest mismatch")
    return cast("Census", json.loads(wire))


def _paths(delivery: Path, scratch: Path, receipt: Path) -> tuple[Path, Path]:
    for base in (delivery, scratch.parent, receipt.parent):
        if base.resolve(strict=True) != base:
            _refuse("noncanonical startup path")
    exact = scratch / "exact"
    if (
        scratch.is_relative_to(delivery)
        or delivery.is_relative_to(scratch)
        or receipt.is_relative_to(scratch)
        or receipt.is_relative_to(delivery)
        or receipt.suffix != ".json"
    ):
        _refuse("overlapping roots or receipt")
    return exact, exact / ".git"


def begin(delivery: Path, scratch: Path, receipt: Path) -> None:
    """Issue the ownership receipt before any verification workload."""
    exact, admin = _paths(delivery, scratch, receipt)
    if receipt.exists() or receipt.with_suffix(".sha256").exists():
        _refuse("existing ownership receipt")
    source = baseline(delivery, {delivery})
    if not source[HEAD]:
        _refuse("the delivery root is not a Git checkout")
    commit = bytes(source[HEAD]).decode("ascii")
    scratch.mkdir(mode=0o700)
    # --no-local forbids shared or hardlinked objects; --no-checkout lets us
    # select the exact commit regardless of which branch the source exposes.
    git_bytes(
        delivery,
        "clone",
        "--quiet",
        "--no-local",
        "--no-checkout",
        "--",
        str(delivery),
        str(exact),
    )
    git_bytes(exact, "checkout", "--quiet", "--detach", commit)
    census = allocate_census({delivery: {}, exact: {}, scratch: {}})
    if census[str(delivery)] != source or census[str(exact)][HEAD] != source[HEAD]:
        _refuse("source changed during isolated checkout creation")
    # Everything below the new clone's private .git was created by this run;
    # shared/source Git metadata never receives deletion authority.
    census[str(admin)] = snapshot(admin, {admin}, checkout=False)
    _store(receipt, census)


def _split(
    delivery: Path,
    scratch: Path,
    receipt: Path,
) -> tuple[list[Path], Census, dict[str, list[int]]]:
    exact, admin = _paths(delivery, scratch, receipt)
    census = _load(receipt)
    if set(census) != {str(x) for x in (delivery, exact, admin, scratch)}:
        _refuse("receipt roots do not match the actual plan")
    git_admin = census.pop(str(admin))
    roots = [delivery, exact, scratch]
    check_census(roots, census, scratch=scratch)
    if snapshot(admin, {admin}, checkout=False) != git_admin:
        _refuse("foreign retirement entry in private Git administration")
    return roots, census, git_admin


@dataclass(frozen=True)
class Allocation:
    """One exclusively created file in a registered root."""

    root: Path
    name: Path
    data: bytes


def issue(
    delivery: Path,
    scratch: Path,
    receipt: Path,
    item: Allocation,
    next_receipt: Path,
) -> None:
    """Extend a receipt by exclusive allocation, never by adoption."""
    root, name, data = item.root, item.name, item.data
    roots, census, admin = _split(delivery, scratch, receipt)
    if (
        root not in roots
        or next_receipt.parent != receipt.parent
        or next_receipt.suffix != ".json"
    ):
        _refuse("invalid allocation roots")
    if (
        next_receipt.exists()
        or next_receipt.with_suffix(".sha256").exists()
        or any(
            (root / name).is_relative_to(other)
            for other in roots
            if other != root and other.is_relative_to(root)
        )
    ):
        _refuse("receipt or allocated path overlaps an existing owner")
    allocate_file(root, name, data, census)
    check_census(roots, census)
    census[str(scratch / "exact/.git")] = admin
    _store(next_receipt, census)


def retire(delivery: Path, scratch: Path, receipt: Path) -> None:
    """Preflight all roots, then retire issued artifacts and the private clone."""
    _, census, admin = _split(delivery, scratch, receipt)
    exact = scratch / "exact"
    # Freeze an ordinary physical deletion plan before removal makes Git's
    # status unavailable. Each later unlink/rmdir is identity-checked, and no
    # recursive remover can consume a late foreign file.
    known = dict(census[str(scratch)])
    del known[HEAD]
    del known[PROTECTED + "exact"]
    for rel, rec in census[str(exact)].items():
        if rel == HEAD:
            continue
        known[str(Path("exact") / rel.removeprefix(PROTECTED))] = rec
    for rel, rec in admin.items():
        known[str(Path("exact/.git") / rel)] = rec
    snapshot_now = snapshot(scratch, {scratch}, checkout=False)
    if snapshot_now != known:
        _refuse("physical removal plan differs from the issued receipt")
    # Delivery is a retained checkout. Remove only files the run itself issued.
    remove_receipted([delivery], {str(delivery): census[str(delivery)]})
    remove_tree_receipt(scratch, known)


def main(argv: Sequence[str] | None = None) -> None:
    """Run exactly one requested operation; never clean up on refusal."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["begin", "check", "issue", "retire"])
    for name in ("delivery", "scratch", "receipt"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--path", type=Path)
    parser.add_argument("--source", type=Path)
    parser.add_argument("--next-receipt", type=Path)
    args = parser.parse_args(argv)
    # Lock the existing external directory; do not even create a lock file in
    # a possibly foreign tree on a refusing retirement.
    fd = os.open(args.receipt.parent, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == "begin":
            begin(args.delivery, args.scratch, args.receipt)
        elif args.action == "retire":
            retire(args.delivery, args.scratch, args.receipt)
        elif args.action == "issue":
            if None in (args.root, args.path, args.source, args.next_receipt):
                parser.error(
                    "issue requires --root, --path, --source and --next-receipt"
                )
            issue(
                args.delivery,
                args.scratch,
                args.receipt,
                Allocation(args.root, args.path, args.source.read_bytes()),
                args.next_receipt,
            )
        else:
            _split(args.delivery, args.scratch, args.receipt)
    finally:
        os.close(fd)


if __name__ == "__main__":
    main()
