"""Temporary, owner-approved Pillow exception. Remove with Pillow 13.1.0."""

from __future__ import annotations

import json
import runpy
import sys
from contextlib import redirect_stdout
from datetime import UTC, datetime
from importlib.metadata import version
from io import StringIO
from typing import Final

VERSION: Final = "13.0.0"
IDS: Final = frozenset({"CVE-2026-137940", "GHSA-rr9w-vmjp-9cg9"})
EXPIRY: Final = datetime(2027, 1, 9, tzinfo=UTC)
INVALID: Final = "pip-audit: unreadable or incomplete report"
REMOVE: Final = "pip-audit: Pillow version changed; remove the exception"


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise SystemExit(INVALID)
    return fields


def _findings(report: str) -> list[tuple[str, str, str]]:
    try:
        data = json.loads(report, object_pairs_hook=_unique)
    except ValueError as error:
        raise SystemExit(INVALID) from error
    match data:
        case {"dependencies": list(packages), "fixes": [], **extra} if (
            packages and not extra
        ):
            pass
        case _:
            raise SystemExit(INVALID)
    seen: set[str] = set()
    findings = []
    for package in packages:
        match package:
            case {
                "name": str(name),
                "version": str(pin),
                "vulns": list(items),
                **extra,
            } if name and pin and name not in seen and not extra:
                seen.add(name)
            case _:
                raise SystemExit(INVALID)
        if name == "pillow" and pin != VERSION:
            raise SystemExit(REMOVE)
        for item in items:
            match item:
                case {"id": str(key), "fix_versions": list(fixes), **extra} if (
                    key and not extra and all(isinstance(fix, str) for fix in fixes)
                ):
                    findings.append((name, pin, key))
                case _:
                    raise SystemExit(INVALID)
    return findings


def check(report: str, status: int, *, now: datetime, installed: str) -> None:
    """Require exactly one known finding and the scanner's finding exit code."""
    if installed != VERSION:
        raise SystemExit(REMOVE)
    if now >= EXPIRY:
        message = "pip-audit: Pillow exception expired; remove the exception"
        raise SystemExit(message)
    findings = _findings(report)
    for name, pin, key in findings:
        sys.stdout.write(f"{name} {pin} {key}\n")
    if (
        status != 1
        or len(findings) != 1
        or findings[0][:2] != ("pillow", VERSION)
        or findings[0][2] not in IDS
    ):
        message = "pip-audit: expected only the approved Pillow finding; audit failed"
        raise SystemExit(message)
    sys.stdout.write(f"Owner-approved exception expires {EXPIRY:%Y-%m-%dT%H:%M:%SZ}\n")


def run() -> None:
    """Run the checked interpreter's scanner without ignoring any advisory."""
    sys.argv = [
        "pip_audit",
        "--local",
        "--strict",
        "--format=json",
        "--aliases=off",
        "--desc=off",
    ]
    output = StringIO()
    with redirect_stdout(output):
        try:
            runpy.run_module("pip_audit", run_name="__main__", alter_sys=True)
        except SystemExit as error:
            if error.code != 1:
                message = "pip-audit: scanner did not complete"
                raise SystemExit(message) from error
            status = 1
        else:
            status = 0
    check(output.getvalue(), status, now=datetime.now(UTC), installed=version("pillow"))
