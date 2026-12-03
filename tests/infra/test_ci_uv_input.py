"""The gate's uv is one declared, pinned input (decision A3).

ci-pidfd's gate environment projects PATH to the interpreter's directory and
/usr/bin:/bin, so no stage finds uv by lookup. KEK's posture handoff runs
``make db-posture``, whose recipe runs ``$(UV)``; the gate hands the pytest
stage the uv it verified instead. A missing or other uv is refused before any
lease, database or workload starts.
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest
import yaml
from ops.testing import ci_hosted_gate, ci_local, ci_process

ROOT = Path(__file__).resolve().parents[2]


def _fake_uv(directory: Path, reported: str, *, marker: Path | None = None) -> Path:
    binary = directory / "uv"
    ran = f"touch {marker}\n" if marker is not None else ""
    binary.write_text(f"#!/bin/sh\n{ran}echo '{reported}'\n")
    binary.chmod(0o700)
    return binary


def _pin(monkeypatch: pytest.MonkeyPatch, binary: Path) -> None:
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    monkeypatch.setattr(ci_process, "UV_SHA256", digest)


@pytest.mark.parametrize(
    "path",
    [None, Path("uv"), Path("/nonexistent/uv")],
    ids=["absent", "relative", "missing"],
)
def test_gate_refuses_a_missing_uv(path: Path | None) -> None:
    with pytest.raises(SystemExit, match="absolute path of the pinned uv"):
        ci_process.pinned_uv(path)


def test_gate_refuses_another_uv_before_running_it(tmp_path: Path) -> None:
    marker = tmp_path / "ran"
    binary = _fake_uv(tmp_path, f"uv {ci_process.UV_VERSION}", marker=marker)
    with pytest.raises(SystemExit, match="not the pinned uv"):
        ci_process.pinned_uv(binary)
    assert not marker.exists()


def test_gate_refuses_the_pinned_digest_reporting_another_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = _fake_uv(tmp_path, "uv 0.10.6 (x86_64-unknown-linux-gnu)")
    _pin(monkeypatch, binary)
    with pytest.raises(SystemExit, match="does not report uv"):
        ci_process.pinned_uv(binary)


def test_gate_returns_the_verified_uv_by_its_real_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = _fake_uv(
        tmp_path, f"uv {ci_process.UV_VERSION} (x86_64-unknown-linux-gnu)"
    )
    link = tmp_path / "on-path" / "uv"
    link.parent.mkdir()
    link.symlink_to(binary)
    _pin(monkeypatch, binary)
    assert ci_process.pinned_uv(link) == binary.resolve()


def test_pin_is_the_uv_release_the_workflow_installs() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    versions = {
        step["with"]["version"]
        for job in workflow["jobs"].values()
        for step in job["steps"]
        if str(step.get("uses", "")).startswith("astral-sh/setup-uv@")
    }
    assert versions == {ci_process.UV_VERSION}


def test_local_quality_gate_refuses_another_uv_before_any_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[str] = []

    async def quality(workers: str, uv: Path) -> None:
        started.append(workers)

    binary = _fake_uv(tmp_path, f"uv {ci_process.UV_VERSION}")
    monkeypatch.setattr(ci_local, "_quality", quality)
    for argv in (
        ["ci_local", "quality", "--workers", "1"],
        ["ci_local", "quality", "--workers", "1", "--uv", str(binary)],
    ):
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit, match="ci-gate: "):
            ci_local.main()
    assert started == []


@pytest.mark.parametrize("job", ["test", "migration-upgrade"])
def test_hosted_uv_jobs_refuse_another_uv_before_any_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, job: str
) -> None:
    started: list[str] = []
    monkeypatch.setattr(
        ci_hosted_gate, "_database_job", lambda *_: started.append("lease")
    )
    monkeypatch.setattr(
        ci_hosted_gate, "write_hosted_record", lambda *_: started.append("record")
    )
    binary = _fake_uv(tmp_path, f"uv {ci_process.UV_VERSION}")
    selector = ["--shard", "1"] if job == "test" else ["--base-sha", "0" * 40]
    for uv in ([], ["--uv", str(binary)]):
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "ci_hosted_gate",
                job,
                str(tmp_path / "artifact"),
                "--database-lease",
                str(tmp_path / "lease.json"),
                *selector,
                *uv,
            ],
        )
        with pytest.raises(SystemExit, match="ci-gate: "):
            ci_hosted_gate.main()
    assert started == []
