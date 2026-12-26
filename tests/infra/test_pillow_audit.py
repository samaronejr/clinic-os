"""Temporary owner-approved Pillow exception and its removal conditions."""

from __future__ import annotations

import ast
import json
import runpy
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from ops.testing import ci_python_workload, pillow_audit

ROOT = Path(__file__).resolve().parents[2]
TODAY = datetime(2026, 12, 26, tzinfo=UTC)
EXPIRY = datetime(2027, 1, 9, tzinfo=UTC)
CVE = "CVE-2026-137940"
GHSA = "GHSA-rr9w-vmjp-9cg9"


def _package(name: str, *ids: str, version: str = "13.0.0") -> dict[str, object]:
    return {
        "name": name,
        "version": version,
        "vulns": [{"id": key, "fix_versions": []} for key in ids],
    }


def _report(*packages: dict[str, object]) -> str:
    return json.dumps({"dependencies": packages, "fixes": []})


VALID = _report(_package("pillow", CVE), _package("sqlparse", version="0.6.1"))


@pytest.mark.parametrize("key", [CVE, GHSA])
def test_accepts_only_announced_finding(
    key: str, capsys: pytest.CaptureFixture[str]
) -> None:
    for now in (TODAY, EXPIRY - timedelta(seconds=1)):
        pillow_audit.check(
            _report(_package("pillow", key)), 1, now=now, installed="13.0.0"
        )
        output = capsys.readouterr().out
        assert key in output
        assert "pillow 13.0.0" in output
        assert "2027-01-09T00:00:00Z" in output


@pytest.mark.parametrize("now", [EXPIRY, EXPIRY + timedelta(seconds=1)])
def test_expired(now: datetime) -> None:
    with pytest.raises(SystemExit, match="expired"):
        pillow_audit.check(VALID, 1, now=now, installed="13.0.0")


def test_changed_installation_or_report_requires_removal() -> None:
    upgraded = _report(_package("pillow", CVE, version="13.1.0"))
    for report, installed in ((VALID, "13.1.0"), (upgraded, "13.0.0")):
        with pytest.raises(SystemExit, match="remove"):
            pillow_audit.check(report, 1, now=TODAY, installed=installed)


@pytest.mark.parametrize(
    "report",
    [
        _report(_package("pillow", "other")),
        _report(_package("other", CVE)),
        _report(_package("pillow", CVE, "other")),
        _report(_package("pillow", CVE), _package("other", "another")),
        _report(_package("other", "another"), _package("pillow", GHSA)),
        _report(_package("pillow", CVE), _package("pillow", CVE)),
        _report(_package("pillow", CVE), {"name": "other", "skip_reason": "error"}),
        _report(_package("pillow", CVE), {"vulns": None}),
        VALID.replace('"vulns":', '"vulns": [], "vulns":', 1),
        _report(_package("pillow")),
        _report(),
        "",
        "not JSON",
        "{}",
        "null",
    ],
)
def test_never_hides_another_finding_or_unreadable_report(report: str) -> None:
    with pytest.raises(SystemExit):
        pillow_audit.check(report, 1, now=TODAY, installed="13.0.0")


@pytest.mark.parametrize("status", [-9, 0, 2])
def test_crash_or_inconsistent_status_cannot_pass(status: int) -> None:
    with pytest.raises(SystemExit):
        pillow_audit.check(VALID, status, now=TODAY, installed="13.0.0")


def test_workload_cannot_add_ignore_flags(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        sys, "argv", ["ci", "pip_audit", "--local", "--ignore-vuln", CVE]
    )
    with pytest.raises(SystemExit, match="--local"):
        ci_python_workload.main()


@pytest.mark.parametrize(
    ("status", "report"),
    [
        (2, VALID),
        (1, ""),
        (1, _report(_package("pillow", CVE), _package("other", "another"))),
    ],
)
def test_workload_propagates_scanner_failure(
    monkeypatch: pytest.MonkeyPatch, status: int, report: str
) -> None:
    def scanner(module: str, **kwargs: object) -> None:
        assert module == "pip_audit"
        assert "--strict" in sys.argv
        assert "--ignore-vuln" not in sys.argv
        sys.stdout.write(report)
        raise SystemExit(status)

    clock = Mock()
    clock.now.return_value = TODAY
    monkeypatch.setattr(pillow_audit, "datetime", clock)
    monkeypatch.setattr(pillow_audit, "version", lambda _: "13.0.0")
    monkeypatch.setattr(sys, "argv", ["ci", "pip_audit", "--local"])
    monkeypatch.setattr(runpy, "run_module", scanner)
    with pytest.raises(SystemExit, match="pip-audit:"):
        ci_python_workload.main()


def test_policy_matches_security_document() -> None:
    document = " ".join((ROOT / "docs/SECURITY.md").read_text().split())
    assert pillow_audit.EXPIRY == EXPIRY
    assert {CVE, GHSA} == pillow_audit.IDS
    assert pillow_audit.VERSION == "13.0.0"
    for text in (
        CVE,
        GHSA,
        "pillow 13.0.0",
        "2026-12-26",
        "2027-01-09T00:00:00Z",
        "test_application_never_imports_imagemath",
        "13.1.0",
    ):
        assert text in document


def test_application_never_imports_imagemath() -> None:
    for directory in ("apps", "config"):
        for path in (ROOT / directory).rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.alias):
                    name = node.name
                elif isinstance(node, ast.ImportFrom):
                    name = node.module or ""
                elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                    name = node.value
                elif isinstance(node, ast.Attribute):
                    name = node.attr
                else:
                    continue
                assert not {"ImageMath", "_imagingmath"}.intersection(
                    name.split(".")
                ), path
