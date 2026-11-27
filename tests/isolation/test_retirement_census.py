"""A foreign or replaced ignored entry prevents *every* retirement effect."""

from __future__ import annotations

import os
from functools import partial
from pathlib import Path

import pytest
from ops.testing.retirement_census import (
    RetirementRefusedError,
    RetirementStep,
    allocate_census,
    check_census,
    retire_after_census,
)


@pytest.mark.parametrize(
    ("checkout", "relative"),
    [
        ("exact", ".omo/foreign-review-sentinel/marker"),
        ("delivery", ".omo/foreign-review-sentinel/marker"),
        ("exact", ".omo/renewal-runs/marker"),
        ("exact", ".omo/tmp/r9/foreign/marker"),
        ("green", ".omo/foreign-review-sentinel/marker"),
    ],
)
def test_foreign_entry_before_first_effect_refuses_without_touching_the_run(
    tmp_path: Path, checkout: str, relative: str
) -> None:
    roots = {name: tmp_path / name for name in ("delivery", "exact", "green")}
    for root in roots.values():
        root.mkdir()
    owned = Path(".omo/tmp/r9/broker.sh")
    census = allocate_census(
        {
            root: {owned: b"owned\n"} if name == "exact" else {}
            for name, root in roots.items()
        }
    )
    # The late plant is *after* successful allocation and the preliminary audit.
    check_census(tuple(roots.values()), census)
    marker = roots[checkout] / relative
    marker.parent.mkdir(parents=True, exist_ok=True)
    _ = marker.write_bytes(b"foreign\x00test sentinel\n")
    before = marker.read_bytes(), marker.stat().st_ino, marker.stat().st_mtime_ns
    calls: list[str] = []
    steps = tuple(
        RetirementStep(partial(calls.append, label))
        for label in (
            "stop",
            "volume removal",
            "checkout removal",
            "recursive deletion",
            "push",
        )
    )
    with pytest.raises(RetirementRefusedError, match="foreign retirement entry"):
        retire_after_census(tuple(roots.values()), census, steps)
    assert not calls
    assert (
        marker.read_bytes(),
        marker.stat().st_ino,
        marker.stat().st_mtime_ns,
    ) == before
    assert (roots["exact"] / owned).read_bytes() == b"owned\n"


@pytest.mark.parametrize("replacement", ["file", "directory", "symlink", "hardlink"])
def test_spelling_or_matching_bytes_do_not_confer_ownership(
    tmp_path: Path, replacement: str
) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    key = Path(".omo/tmp/owned")
    ledger = allocate_census({checkout: {key: b"same"}})
    original = checkout / key
    if replacement == "directory":
        saved = original.parent.rename(tmp_path / "saved")
        original.parent.mkdir(mode=0o700)
        _ = original.write_bytes((saved / key.name).read_bytes())
    else:
        saved = original.rename(tmp_path / "saved")
        if replacement == "symlink":
            original.symlink_to(saved)
        elif replacement == "hardlink":
            os.link(saved, original)
        else:
            _ = original.write_bytes(saved.read_bytes())
    with pytest.raises(RetirementRefusedError):
        retire_after_census(
            [checkout],
            ledger,
            [RetirementStep(lambda: pytest.fail("first effect reached"))],
        )
    assert original.read_bytes() == b"same"


def test_clean_census_admits_only_the_recorded_layout(tmp_path: Path) -> None:
    delivery, exact = tmp_path / "delivery", tmp_path / "exact"
    delivery.mkdir()
    exact.mkdir()
    artifact = Path(".omo/tmp/r9/broker.sh")
    census = allocate_census({delivery: {}, exact: {artifact: b"test data"}})
    record = census[str(exact)][str(artifact)]
    assert record[:2] == [
        (exact / artifact).stat().st_dev,
        (exact / artifact).stat().st_ino,
    ]
    calls: list[int] = []
    retire_after_census(
        [delivery, exact], census, [RetirementStep(lambda: calls.append(1))]
    )
    assert calls == [1]


def test_late_change_between_steps_prevents_the_next_effect(tmp_path: Path) -> None:
    root = tmp_path / "exact"
    root.mkdir()
    census = allocate_census({root: {Path(".omo/tmp/owned"): b"x"}})
    marker = root / ".omo/late"
    calls: list[str] = []

    def changed() -> None:
        calls.append("validated first step")
        _ = marker.write_bytes(b"untouched")

    with pytest.raises(RetirementRefusedError, match="foreign retirement entry"):
        retire_after_census(
            [root],
            census,
            [
                RetirementStep(changed),
                RetirementStep(lambda: calls.append("unsafe deletion")),
            ],
        )
    assert calls == ["validated first step"]
    assert marker.read_bytes() == b"untouched"


def test_allocation_refuses_to_adopt_existing_content(tmp_path: Path) -> None:
    marker = tmp_path / ".omo"
    _ = marker.write_bytes(b"other owner")
    with pytest.raises(RetirementRefusedError, match="unclaimed"):
        allocate_census({tmp_path: {}})
    assert marker.read_bytes() == b"other owner"


def test_foreign_ignored_tree_in_other_scratch_refuses_first_effect(
    tmp_path: Path,
) -> None:
    # The autouse synthetic secret store owns other files in tmp_path; it
    # must not be enrolled in this test's disposable scratch.
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    census = allocate_census({scratch: {}})
    marker = scratch / "temp" / "other" / ".omo" / "foreign"
    marker.parent.mkdir(parents=True)
    _ = marker.write_bytes(b"preserve from recursive removal")
    with pytest.raises(RetirementRefusedError, match="foreign retirement entry"):
        retire_after_census(
            [scratch],
            census,
            [RetirementStep(lambda: pytest.fail("first effect reached"))],
            scratch=scratch,
        )
    assert marker.read_bytes() == b"preserve from recursive removal"
