"""The real release entry never adopts working files or recursively deletes a root."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest
from ops.testing.release_retirement import main
from ops.testing.retirement_census import RetirementRefusedError

from isolation.test_full_retirement_inventory import clean_checkout

if TYPE_CHECKING:
    from pathlib import Path


@pytest.mark.parametrize(
    "placement", ["clean", "delivery", "exact", "scratch", "admin"]
)
def test_actual_receipted_retirement(
    tmp_path: Path, placement: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    delivery, scratch = tmp_path / "delivery", tmp_path / "fresh"
    clean_checkout(delivery)
    receipt, updated = tmp_path / "initial.json", tmp_path / "with-log.json"
    common = [str(delivery), str(scratch)]
    main(["begin", *common, str(receipt)])
    source = tmp_path / "source"
    _ = source.write_bytes(b"test run output")
    main(
        [
            "issue",
            *common,
            str(receipt),
            "--root",
            str(scratch),
            "--path",
            "temp/a.log",
            "--source",
            str(source),
            "--next-receipt",
            str(updated),
        ]
    )
    if placement == "clean":
        main(["retire", *common, str(updated)])
        assert not scratch.exists()
        assert (delivery / ".gitignore").is_file()
        assert (delivery / ".git").is_dir()
        return
    marker = {
        "delivery": delivery / "evidence/marker",
        "exact": scratch / "exact/var/marker",
        "scratch": scratch / "temp/plain",
        "admin": scratch / "exact/.git/sentinel",
    }[placement]
    marker.parent.mkdir(parents=True, exist_ok=True)
    _ = marker.write_bytes(b"never owned")
    before = marker.read_bytes(), marker.stat()

    def mutation(*args: object, **kwargs: object) -> None:
        pytest.fail("retirement attempted an effect with an incomplete receipt")

    with monkeypatch.context() as guard:
        guard.setattr(os, "unlink", mutation)
        guard.setattr(os, "rmdir", mutation)
        with pytest.raises(RetirementRefusedError):
            main(["retire", *common, str(updated)])
    assert (marker.read_bytes(), marker.stat().st_ino, marker.stat().st_mtime_ns) == (
        before[0],
        before[1].st_ino,
        before[1].st_mtime_ns,
    )
    assert (scratch / "temp/a.log").read_bytes() == b"test run output"
