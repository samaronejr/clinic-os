"""Verify neutral and protected starts in fresh, contained Python processes."""

import json
import sys
from pathlib import Path

import pytest
from ops.testing.pidfd_command import Command, run_text

from infra.native_role_probe import NEUTRAL, PROTECTED

ROOT = Path(__file__).resolve().parents[2]
VECTORS = ROOT / "tests/fixtures/kek-native-refusals.json"


@pytest.mark.parametrize("module", NEUTRAL)
def test_neutral_import_supports_real_shared_state(module: str) -> None:
    raw = run_text(
        (
            sys.executable,
            "-I",
            "-B",
            str(Path(__file__).with_name("native_role_probe.py")),
            module,
            "cold",
        ),
        Command(12, cwd=ROOT, env={"PATH": "/usr/bin:/bin", "LANG": "C"}),
    )
    assert raw.returncode == 0, "neutral import or shared-memory operation failed"
    assert json.loads(raw.stdout) == {"value": 1, "array": [0, 1]}


@pytest.mark.parametrize("temperature", ["cold", "warm"])
@pytest.mark.parametrize("module", PROTECTED)
def test_protected_root_refuses_before_its_body(module: str, temperature: str) -> None:
    vectors = json.loads(VECTORS.read_bytes())
    raw = run_text(
        (
            sys.executable,
            "-I",
            "-B",
            str(Path(__file__).with_name("native_role_probe.py")),
            module,
            temperature,
        ),
        Command(12, cwd=ROOT, env={"PATH": "/usr/bin:/bin", "LANG": "C"}),
    )
    assert raw.returncode == 0, "protected startup failed"
    facts = json.loads(raw.stdout)
    assert facts["before_body"] == vectors["audit_events"], (
        "protected root missed a pre-body refusal"
    )
    assert facts["after_body"] == vectors["audit_events"]
    assert facts["refused"] == vectors["first_party_imports"]
    assert facts["facade_loaded"] is (temperature == "warm")


def test_decision_discloses_native_scope_and_valid_wait_oracle() -> None:
    security = " ".join((ROOT / "docs/SECURITY.md").read_text().split())
    for phrase in (
        "tripwire, not a sandbox",
        "already-resolved native callables",
        "no unrelated child is reaped",
        "no loader or symbol lookup is exempted",
        "simultaneous loss of both cleanup owners",
    ):
        assert phrase in security.lower()
