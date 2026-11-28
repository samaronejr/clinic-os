"""The Landlock tests collect on a kernel of any ABI, and skip only what they must.

Collection must never fail because of the kernel: a hosted runner has an older
ABI than a workstation, and a module that asks the kernel at import and raises
takes the whole suite down before one test runs. Each case runs pytest in a
subprocess with the policy's version query answering a ceiling.
"""

import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest
from ops.testing.migration_upgrade_landlock import kernel_abi

ROOT = Path(__file__).resolve().parents[2]
INFRA = Path(__file__).resolve().parent
FILES = (
    "tests/infra/test_migration_upgrade_landlock.py",
    "tests/infra/test_migration_upgrade_sandbox.py",
)
# What a kernel without the ABI 9 and ABI 10 rights cannot run, by test name.
NEEDS_ABI_9 = {"test_a_pathname_unix_socket_is_refused"}
NEEDS_ABI_10 = {
    "test_no_datagram_is_sent_bound_or_connected_while_tcp_ports_are_named",
    "test_a_fetching_child_reaches_only_the_dns_port_over_udp",
}


def _pytest(ceiling: int | None, *arguments: str) -> subprocess.CompletedProcess[str]:
    environment = {**os.environ, "PYTHONPATH": f"{INFRA}{os.pathsep}{ROOT}"}
    plugin = []
    if ceiling is not None:
        environment["LANDLOCK_CEILING"] = str(ceiling)
        plugin = ["-p", "landlock_ceiling_plugin"]
    return subprocess.run(  # noqa: S603 - fixed pytest in a throwaway process
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *plugin, *arguments],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


def _ids(ceiling: int | None) -> tuple[int, set[str]]:
    result = _pytest(ceiling, "--collect-only", "-q", *FILES)
    return result.returncode, {
        line for line in result.stdout.splitlines() if "::" in line
    }


@pytest.mark.parametrize("ceiling", [0, 3, 8, 9])
def test_collection_survives_a_kernel_of_any_abi(ceiling: int) -> None:
    _, baseline = _ids(None)

    code, found = _ids(ceiling)

    assert code == 0, ceiling
    assert found == baseline
    assert len(found) > 10


@pytest.mark.parametrize("ceiling", [8, 9])
def test_a_hosted_kernel_runs_every_test_but_the_newer_abi_ones(
    tmp_path: Path, ceiling: int
) -> None:
    # The emulation never answers above the real kernel, so on a runner whose own
    # ABI is 8 a ceiling of 9 is a kernel of ABI 8.
    effective = min(ceiling, kernel_abi())
    skipped = (NEEDS_ABI_9 if effective < 9 else set()) | (
        NEEDS_ABI_10 if effective < 10 else set()
    )
    report = tmp_path / "junit.xml"

    result = _pytest(
        ceiling,
        "-q",
        "-o",
        "junit_family=xunit1",
        f"--junitxml={report}",
        f"--basetemp={tmp_path / 'tmp'}",
        *FILES,
    )

    cases = list(ET.parse(report).getroot().iter("testcase"))  # noqa: S314
    failed = [c.get("name") for c in cases if c.find("failure") is not None]
    skips = {c.get("name") for c in cases if c.find("skipped") is not None}
    assert result.returncode == 0, result.stdout[-3000:]
    assert failed == []
    assert skips == skipped


def test_a_kernel_without_landlock_skips_the_enforcing_tests_and_fails_none(
    tmp_path: Path,
) -> None:
    report = tmp_path / "junit.xml"

    result = _pytest(
        0,
        "-q",
        "-o",
        "junit_family=xunit1",
        f"--junitxml={report}",
        f"--basetemp={tmp_path / 'tmp'}",
        FILES[0],
    )

    cases = list(ET.parse(report).getroot().iter("testcase"))  # noqa: S314
    assert result.returncode == 0, result.stdout[-3000:]
    assert [c.get("name") for c in cases if c.find("failure") is not None] == []
    assert any(c.find("skipped") is not None for c in cases)
