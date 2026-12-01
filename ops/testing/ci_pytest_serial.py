"""Opt-in serial CI census and read-only proof over its two broker populations."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
from contextlib import ExitStack, contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal, cast
from urllib.parse import urlsplit

import pytest

from ops.testing.ci_census_privacy import (
    PHASE_LINE,
    UNION_LINE,
    inspect_census,
    rewrite_junit,
    verify_junit,
)
from ops.testing.ci_pytest_partition import public_nodeid
from ops.testing.isolation_common import (
    IsolationError,
    JsonObject,
    JsonValue,
    canonical_bytes,
    ensure_private_directory,
    load_json,
    write_no_replace,
)

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence
    from typing import Never

type Population = Literal["memory", "broker"]
type Phase = Literal["reference", "memory", "broker"]
type Partition = dict[Population, list[str]]

POPULATIONS: Final[tuple[Population, ...]] = ("memory", "broker")
REPORTS: Final = ["setup:passed", "call:passed", "teardown:passed"]
REDIS_FIXTURES: Final = frozenset({"real_redis", "redis_url", "metered_broker"})
REPOSITORY: Final = Path(__file__).resolve().parents[2]
NODE_ID: Final = re.compile(r"tests/[a-z0-9_/]+\.py::sha256-[a-f0-9]{64}")
PID_MAX: Final = 4_194_304  # Linux PID_MAX_LIMIT


def _fail(message: str) -> Never:
    raise IsolationError(message)


def _population(item: pytest.Item) -> Population:
    fixtures = set(getattr(item, "fixturenames", ()))
    if item.get_closest_marker("release_real_broker") or REDIS_FIXTURES & fixtures:
        return "broker"
    return "memory"


class Census:
    """Observe the real ordered collection and every setup/call/teardown."""

    def __init__(self, phase: Phase, expected: Partition | None) -> None:
        """Start with empty observations for one pytest process."""
        self.phase = phase
        self.expected = expected
        self.items: Partition = {"memory": [], "broker": []}
        self.reports: dict[str, list[str]] = {}
        self.raw_selected: list[str] = []

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_collection_modifyitems(
        self, config: pytest.Config, items: list[pytest.Item]
    ) -> Generator[None, None, None]:
        """Record the final ordered population, then deselect the other broker."""
        yield
        selected: list[pytest.Item] = []
        excluded: list[pytest.Item] = []
        for item in items:
            population = _population(item)
            self.items[population].append(public_nodeid(item.nodeid))
            (selected if population == self.phase else excluded).append(item)
        _partition(cast("JsonValue", self.items))
        if self.phase == "reference":
            return
        if self.items != self.expected:
            message = "live collection order or broker partition differs from reference"
            raise pytest.UsageError(message)
        config.hook.pytest_deselected(items=excluded)
        items[:] = selected
        self.raw_selected = [item.nodeid for item in selected]

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        """Retain every report, including repeats and non-passing outcomes."""
        # A non-strict XPASS can otherwise look like an ordinary pass.
        outcome = "xfail-or-xpass" if hasattr(report, "wasxfail") else report.outcome
        node = public_nodeid(report.nodeid)
        self.reports.setdefault(node, []).append(f"{report.when}:{outcome}")


def _partition(value: JsonValue) -> Partition:
    if not isinstance(value, dict) or set(value) != set(POPULATIONS):
        _fail("census partition populations differ")
    partition: Partition = {"memory": [], "broker": []}
    for phase in POPULATIONS:
        entries = value[phase]
        if not isinstance(entries, list) or not all(
            isinstance(node, str) and NODE_ID.fullmatch(node) for node in entries
        ):
            _fail("invalid census node encoding")
        partition[phase] = [str(node) for node in entries]
    nodes = partition["memory"] + partition["broker"]
    if not nodes or len(set(nodes)) != len(nodes):
        _fail("census partition is empty or repeats a node")
    return partition


def _receipt(root: Path, phase: Phase, selector_hash: str) -> JsonObject:
    value, _ = load_json(root / f"{phase}.json")
    if (
        set(value)
        != {"phase", "selectors_sha256", "items", "reports", "exit", "pid", "source"}
        or value["phase"] != phase
        or value["selectors_sha256"] != selector_hash
        or type(value["exit"]) is not int
        or value["exit"] != 0
        or not isinstance(value["pid"], int)
        or isinstance(value["pid"], bool)
        or not 0 < value["pid"] <= PID_MAX
    ):
        _fail(f"{phase} census receipt is incomplete, mismatched, or red")
    source = value["source"]
    if (
        not isinstance(source, dict)
        or set(source) != {"commit", "tree", "ignored_status_bytes"}
        or source["ignored_status_bytes"] != 0
        or not all(
            isinstance(source[key], str)
            and re.fullmatch("[0-9a-f]{40}", str(source[key]))
            for key in ("commit", "tree")
        )
    ):
        _fail(f"{phase} census source proof is invalid")
    return value


def _reference(root: Path, selector_hash: str) -> Partition:
    receipt = _receipt(root, "reference", selector_hash)
    if receipt["reports"] != {}:
        _fail("reference collection executed tests")
    return _partition(receipt["items"])


def verify(
    root: Path, selector_hash: str, *, source: JsonObject | None = None
) -> dict[Population, int]:
    """Require the reference union to pass exactly once across both executions."""
    inspect_census(root)
    reference = _reference(root, selector_hash)
    expected_files = {"reference.json"} | {
        f"{phase}.{suffix}"
        for phase in POPULATIONS
        if reference[phase]
        for suffix in ("json", "xml")
    }
    inspect_census(root, expected_files)
    reference_source = _receipt(root, "reference", selector_hash)["source"]
    if source is not None and reference_source != source:
        _fail("reference census is not from the current clean source")
    for phase in POPULATIONS:
        if not reference[phase]:
            continue
        result = _receipt(root, phase, selector_hash)
        if result["source"] != reference_source:
            _fail(f"{phase} receipt is not from the reference source")
        if _partition(result["items"]) != reference:
            _fail(f"{phase} live partition differs from reference")
        reports = result["reports"]
        if not isinstance(reports, dict) or set(reports) != set(reference[phase]):
            _fail(f"{phase} reports do not cover their exact partition")
        for node, phases in reports.items():
            if phases != REPORTS:
                _fail(f"{phase} node {node} did not pass setup, call and teardown once")
        verify_junit(root / f"{phase}.xml", reference[phase])
    return {phase: len(reference[phase]) for phase in POPULATIONS}


def _options(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="ci_pytest --serial-census")
    parser.add_argument(
        "--phase", choices=("reference", *POPULATIONS, "verify"), required=True
    )
    parser.add_argument("--selectors", type=Path, required=True)
    parser.add_argument("--artifact-root", type=Path, required=True)
    return parser.parse_args(argv)


def _selectors(path: Path) -> tuple[list[str], str]:
    raw = path.read_bytes()
    selectors = raw.decode("utf-8").splitlines()
    if not selectors or len(set(selectors)) != len(selectors):
        _fail("selectors must be nonempty and distinct")
    tests = REPOSITORY / "tests"
    for selector in selectors:
        path = Path(selector.split("::", 1)[0])
        if (
            not path.parts
            or path.parts[0] != "tests"
            or ".." in path.parts
            or not (REPOSITORY / path).resolve(strict=True).is_relative_to(tests)
        ):
            _fail("selectors must resolve inside the repository tests tree")
    return selectors, hashlib.sha256(raw).hexdigest()


def _validate_environment(phase: Phase) -> None:
    if phase == "broker":
        worker = urlsplit(os.environ.get("CLINIC_WORKER_GATE_BROKER_URL", ""))
        if (
            os.environ.get("CLINIC_BROKER_GATE") != "required"
            or worker.scheme != "redis"
            or worker.hostname != "127.0.0.1"
            or worker.port in (None, 6379)
            or worker.path != "/0"
            or worker.username is not None
            or worker.password is not None
            or worker.query
            or worker.fragment
        ):
            _fail("broker census requires the owned release_broker.sh endpoint")
    elif (
        os.environ.get("CELERY_BROKER_URL") != "memory://"
        or "CLINIC_BROKER_GATE" in os.environ
        or "CLINIC_WORKER_GATE_BROKER_URL" in os.environ
    ):
        _fail("memory and reference census require the CI memory broker environment")
    overrides = {"PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTEST_DISABLE_PLUGIN_AUTOLOAD"}
    if overrides & os.environ.keys():
        _fail("serial census does not accept pytest environment overrides")


def _git(*argv: str) -> bytes:
    return subprocess.check_output(  # noqa: S603 - fixed Git executable and args
        ["/usr/bin/git", "--no-optional-locks", *argv], cwd=REPOSITORY
    )


def _source() -> JsonObject:
    commit, tree = _git("rev-parse", "HEAD", "HEAD^{tree}").decode().splitlines()
    # The fresh clone's in-tree venv is a runtime input, not checkout content.
    # No other ignored, untracked, or modified path is permitted.
    if _git("ls-files", "-z", "--", ".venv") or _git(
        "status",
        "--porcelain=v1",
        "--ignored",
        "--untracked-files=all",
        "-z",
        "--",
        ".",
        ":(exclude).venv",
    ):
        _fail("serial census source is not clean (including ignored files)")
    return {"commit": commit, "tree": tree, "ignored_status_bytes": 0}


@contextmanager
def _discard_raw_reporter() -> Generator[None, None, None]:
    """Suppress Python, native and child-process output until safe reporting."""
    with ExitStack() as stack:
        discard = stack.enter_context(Path(os.devnull).open("w", encoding="utf-8"))
        for target in (1, 2):
            previous = os.dup(target)
            stack.callback(os.close, previous)
            stack.callback(os.dup2, previous, target)
            os.dup2(discard.fileno(), target)
        stack.enter_context(redirect_stdout(discard))
        stack.enter_context(redirect_stderr(discard))
        yield


@contextmanager
def _junit_memory() -> Generator[Path, None, None]:
    """Keep the stock reporter's temporary raw names off persistent storage."""
    descriptor = os.memfd_create("pytest-junit", os.MFD_CLOEXEC)
    try:
        yield Path(f"/proc/self/fd/{descriptor}")
    finally:
        os.close(descriptor)


def _run(root: Path, phase: Phase, selectors: list[str], selector_hash: str) -> int:
    _validate_environment(phase)
    source = _source()
    ensure_private_directory(root)
    inspect_census(root)
    target = root / f"{phase}.json"
    if target.exists() or target.is_symlink():
        _fail("census phase already has a receipt")
    expected = None if phase == "reference" else _reference(root, selector_hash)
    if phase != "reference" and expected is not None and not expected[phase]:
        _fail(f"{phase} census has no selected tests")
    if phase != "reference" and (
        _receipt(root, "reference", selector_hash)["source"] != source
    ):
        _fail("serial census source differs from reference")
    observer = Census(phase, expected)
    junit = root / f"{phase}.xml"
    if junit.exists() or junit.is_symlink():
        _fail("census phase already has a JUnit report")
    with _junit_memory() as raw_junit:
        args = ["-n0", "--reuse-db", "-p", "no:cacheprovider"]
        if phase == "reference":
            args.extend(("--collect-only", "-qq"))
        else:
            args.extend(("-o", "junit_family=xunit1", f"--junitxml={raw_junit}"))
        # Never retain console output or diff/capture/error text from pytest.
        with _discard_raw_reporter():
            result = int(pytest.main([*args, *selectors], plugins=[observer]))
        if phase != "reference":
            safe = rewrite_junit(
                raw_junit, observer.raw_selected, observer.items[phase]
            )
            write_no_replace(junit, safe, mode=0o400)
    if _source() != source:
        _fail("serial census source changed during execution")
    receipt: JsonObject = {
        "phase": phase,
        "selectors_sha256": selector_hash,
        "items": cast("JsonValue", observer.items),
        "reports": cast("JsonValue", observer.reports),
        "exit": result,
        "pid": os.getpid(),
        "source": source,
    }
    write_no_replace(target, canonical_bytes(receipt), mode=0o400)
    inspect_census(root)
    sys.stdout.write(PHASE_LINE.format(phase=phase, status=result))
    return result


def main(argv: Sequence[str]) -> int:
    """Dispatch one serial phase or verify the retained union, without retries."""
    args = _options(argv)
    try:
        root: Path = args.artifact_root
        if (
            Path.cwd() != REPOSITORY
            or not root.is_absolute()
            or root.resolve().is_relative_to(REPOSITORY)
            or root.resolve() != root
        ):
            _fail("run from the repository with an absolute external artifact root")
        selectors, selector_hash = _selectors(args.selectors)
        if args.phase == "verify":
            result = verify(root, selector_hash, source=_source())
            sys.stdout.write(UNION_LINE.format(**result))
            return 0
        return _run(root, args.phase, selectors, selector_hash)
    except (
        IsolationError,
        OSError,
        ValueError,
        subprocess.CalledProcessError,
    ):
        sys.stderr.write("ci-pytest serial census: refused; check phase receipts\n")
        return 2
