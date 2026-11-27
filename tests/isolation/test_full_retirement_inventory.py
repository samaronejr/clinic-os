"""Every candidate removal is bounded by a complete creation-time inventory."""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

import pytest
from ops.testing.process_helpers import run_process
from ops.testing.retirement_census import (
    RetirementRefusedError,
    RetirementStep,
    allocate_census,
    retire_after_census,
)

if TYPE_CHECKING:
    from pathlib import Path


def clean_checkout(root: Path) -> None:
    root.mkdir()
    _ = (root / ".gitignore").write_text(".omx/\nvar/\nevidence/\n.env.*\n*.log\n")
    for args in (
        ["init", "-q"],
        ["add", ".gitignore"],
        [
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "synthetic",
        ],
    ):
        assert run_process(("/usr/bin/git", "-C", str(root), *args)).returncode == 0


@pytest.mark.parametrize(
    ("where", "name"),
    [
        ("scratch", "temp/ordinary"),
        ("scratch", "unrelated.log"),
        ("scratch", "census/nested/file"),
        ("scratch", "no-extension"),
        ("exact", ".omx/session/marker"),
        ("exact", "var/fresh"),
        ("delivery", "evidence/independent.txt"),
        ("delivery", ".env.synthetic"),
        ("delivery", "nonignored/ordinary"),
        ("exact", "empty-directory"),
    ],
)
def test_any_unreceipted_entry_refuses_before_external_effect(
    tmp_path: Path, where: str, name: str
) -> None:
    roots = {k: tmp_path / k for k in ("exact", "delivery", "scratch")}
    for k in ("exact", "delivery"):
        clean_checkout(roots[k])
    roots["scratch"].mkdir()
    ledger = allocate_census({p: {} for p in roots.values()})
    marker = roots[where] / name
    marker.parent.mkdir(exist_ok=True, parents=True)
    if name == "empty-directory":
        marker.mkdir()
    else:
        _ = marker.write_bytes(b"independent bytes")
    before = marker.stat()
    effects: list[str] = []
    with pytest.raises(RetirementRefusedError):
        retire_after_census(
            tuple(roots.values()),
            ledger,
            [RetirementStep(partial(effects.append, "first destructive effect"))],
            scratch=roots["scratch"],
        )
    after = marker.stat()
    assert (after.st_dev, after.st_ino, after.st_mtime_ns) == (
        before.st_dev,
        before.st_ino,
        before.st_mtime_ns,
    )
    assert not effects
    if marker.is_file():
        assert marker.read_bytes() == b"independent bytes"


def test_initial_inventory_cannot_adopt_ordinary_scratch_file(tmp_path: Path) -> None:
    marker = tmp_path / "already-here"
    _ = marker.write_bytes(b"never issued")
    with pytest.raises(RetirementRefusedError):
        allocate_census({tmp_path: {}})
    assert marker.read_bytes() == b"never issued"
