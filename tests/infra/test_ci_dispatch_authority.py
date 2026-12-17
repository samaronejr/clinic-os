"""Inert sentries for the process and target authority of certified CI."""

from __future__ import annotations

import argparse
import ast
import asyncio
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
import yaml
from ops.testing import (
    ci_database_dispatch,
    ci_hosted_gate,
    ci_local,
    ci_postgres_runtime,
    ci_process,
    https_image_controller,
    tls_export,
    tls_materializer,
)
from ops.testing.ci_database_dispatch import DatabaseTarget
from ops.testing.ci_workflow_dispatch import workflow_dispatches
from ops.testing.isolation_common import IsolationError
from ops.testing.renewal_acceptance import _workflow_guard_failures

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

pytest_plugins = ("gate_environment_support",)
pytestmark = pytest.mark.usefixtures("unchanged_process_environment")

ROOT = Path(__file__).resolve().parents[2]
SOURCE = (ROOT / ".github/workflows/ci.yml").read_text()
OWNED_ID = "a" * 64
FOREIGN_ID = "b" * 64
SELECTOR = re.compile(
    r"^(?:PATH$|UV_|PYTHON|PIP_|CONDA_|DOCKER_|COMPOSE_|POSTGRES_|PG[A-Z]|LD_)"
    r"|^(?:VIRTUAL_ENV|DJANGO_SETTINGS_MODULE)$"
    r"|_(?:PYTHON|URL|DSN|HOST|PORT|CONTAINER|BIN)$"
)


def _derived_roots() -> list[tuple[str, str]]:
    return [
        (site.module, site.verb)
        for job, record in yaml.safe_load(SOURCE)["jobs"].items()
        for site in workflow_dispatches(job, record["steps"])[0]
    ]


@pytest.mark.parametrize(("module", "verb"), _derived_roots())
def test_each_hosted_driver_checks_before_dispatch(
    module: str, verb: str, tmp_path: Path
) -> None:
    before = set(tmp_path.iterdir())
    command = (
        "import os, runpy, sys\n"
        "del os.pidfd_open\n"
        "module = sys.argv.pop(1)\n"
        "runpy.run_module(module, run_name='__main__', alter_sys=True)\n"
    )
    result = subprocess.run(  # noqa: S603 - checked argv, inert environment.
        (sys.executable, "-c", command, module, verb, str(tmp_path / "artifact")),
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT)},
        capture_output=True,
        check=False,
        text=True,
        timeout=30,
    )
    assert result.returncode == 1
    assert "lacks required Linux pidfd APIs: os.pidfd_open" in result.stderr
    assert set(tmp_path.iterdir()) == before


def test_capable_parent_cannot_authorize_incapable_migration_child(
    tmp_path: Path,
) -> None:
    marker = tmp_path / "entered"
    (tmp_path / "manage.py").write_text(
        "from pathlib import Path\nPath('entered').touch()\n"
    )
    parent = (
        "import subprocess, sys\n"
        "from ops.testing.pidfd_preflight import require_pidfd_at_startup\n"
        "require_pidfd_at_startup()\n"
        "print('checked parent', flush=True)\n"
        "raise SystemExit(subprocess.call([sys.executable, '-c', sys.argv[1]]))\n"
    )
    incapable = (
        "import os, runpy, sys\n"
        "del os.pidfd_open\n"
        "sys.argv.extend(['manage.py', 'migrate'])\n"
        "runpy.run_module('ops.testing.ci_python_workload', run_name='__main__')\n"
    )
    result = subprocess.run(  # noqa: S603 - fixed instrumentation and entrypoint.
        (sys.executable, "-c", parent, incapable),
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT)},
        capture_output=True,
        check=False,
        text=True,
        timeout=30,
    )
    assert result.stdout == "checked parent\n"
    assert result.returncode == 1
    assert "lacks required Linux pidfd APIs: os.pidfd_open" in result.stderr
    assert not marker.exists()
    capable = subprocess.run(
        (
            sys.executable,
            "-m",
            "ops.testing.ci_python_workload",
            "manage.py",
            "migrate",
        ),
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin", "PYTHONPATH": str(ROOT)},
        check=False,
        timeout=30,
    )
    assert capable.returncode == 0
    assert marker.is_file()


def test_allow_list_excludes_ambient_selectors() -> None:
    assert not [key for key in ci_process.AMBIENT_KEYS if SELECTOR.search(key)]
    assert SELECTOR.search("CLINIC_GATE_PYTHON")
    assert SELECTOR.search("PGNEW_SELECTOR")


@pytest.mark.parametrize("failure", [False, True])
def test_embedded_gate_never_touches_its_callers_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, failure: bool
) -> None:
    monkeypatch.setattr(os, "environ", dict(os.environ))
    parent_inputs = {
        "APP_DATABASE_URL": "explicit-parent-app-route",
        "TEST_SUPERUSER_DATABASE_URL": "explicit-parent-admin-route",
        "DJANGO_SETTINGS_MODULE": "explicit.parent.settings",
        "CLINIC_CI_PYTHON": "not-a-child-launcher",
    }
    for key, value in parent_inputs.items():
        monkeypatch.setenv(key, value)
    monkeypatch.chdir(tmp_path)
    report = tmp_path / "source.json"
    run_root = tmp_path / "runs"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "controller",
            "smoke-current-source",
            "--record",
            str(report),
            "--run-root",
            str(run_root),
        ],
    )
    before = dict(os.environ)

    def verify(repository: Path, record: Path, root: Path) -> object:
        assert (repository, record, root) == (tmp_path, report, run_root)
        assert os.environ == before
        if failure:
            message = "explicit source verification failed"
            raise IsolationError(message)
        return {
            "images": {"application": "image", "browser-runner": "probe"},
            "contexts": {
                "application": {"contract": {}},
                "browser-runner": {"contract": {}},
            },
        }

    calls: list[Path] = []

    def smoke(repository: Path, *_args: object, **_kwargs: object) -> None:
        assert os.environ == before
        calls.append(repository)

    monkeypatch.setattr(https_image_controller, "verify_current_source_record", verify)
    monkeypatch.setattr(https_image_controller, "_run_stack_phases", smoke)
    if failure:
        with pytest.raises(IsolationError, match="explicit source verification failed"):
            https_image_controller.main()
    else:
        https_image_controller.main()
    assert calls == ([] if failure else [tmp_path])
    assert os.environ == before


def test_checked_process_projects_environment_and_python_children(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    unknown_key = f"RANDOM_{uuid4().hex.upper()}"
    monkeypatch.setattr(os, "environ", dict(os.environ))
    for name in (
        unknown_key,
        "PATH",
        "PYTHONPATH",
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "UV_PYTHON",
        "UV_PROJECT_ENVIRONMENT",
        "CLINIC_CI_PYTHON",
    ):
        monkeypatch.setenv(name, "/poison")
    captured: list[tuple[tuple[str, ...], dict[str, str]]] = []

    class Process:
        returncode = 0
        pid = os.getpid()  # Not our child: the pidfd pin refuses it.

        @staticmethod
        async def communicate() -> tuple[bytes, None]:
            return b"", None

    async def execute(
        *argv: str, env: dict[str, str], stdout: int | None, start_new_session: bool
    ) -> Process:
        assert start_new_session
        captured.append((argv, env))
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", execute)
    monkeypatch.setattr(os, "environ", ci_process.gate_environment(tmp_path))
    fixed = {
        "PATH",
        "LANG",
        "DOCKER_CONTEXT",
        "PYTHONDONTWRITEBYTECODE",
        "PYTHONPATH",
        "PYTHONTZPATH",
    }
    asyncio.run(ci_local.run_python("ruff", "check", ".", workload=True))
    [(argv, environment)] = captured
    assert argv == (
        sys.executable,
        "-m",
        "ops.testing.ci_python_workload",
        "ruff",
        "check",
        ".",
    )
    assert set(environment) <= {*ci_process.AMBIENT_KEYS, *fixed}
    assert unknown_key not in environment
    assert "/poison" not in environment.values()
    assert environment["PYTHONPATH"] == str(tmp_path)
    assert environment["PATH"] == f"{Path(sys.executable).parent}:/usr/bin:/bin"


def _target() -> DatabaseTarget:
    return DatabaseTarget(
        OWNED_ID,
        "clinic",
        55440,
        "clinic.renewal.run",
        "our-grant",
        "postgresql://clinic_app:app@127.0.0.1:55440/clinic",
        "postgresql://clinic_owner:owner@127.0.0.1:55440/clinic",
        "postgresql://clinic_super:super@127.0.0.1:55440/clinic",
        "app",
        "owner",
        "super",
        "postgres",
        "ours_pgdata",
        "postgresql://clinic_lock:lock@127.0.0.1:55440/clinic",
        "lock",
        "posture",
    )


def _inspect(container_id: str = OWNED_ID, *, grant: str = "our-grant") -> str:
    return json.dumps(
        [
            {
                "Id": container_id,
                "Name": (
                    "/clinic_renewal_db_our_grant"
                    if container_id == OWNED_ID
                    else "/axrm-foreign"
                ),
                "State": {"Running": True},
                "Config": {"Labels": {"clinic.renewal.run": grant}},
                "Mounts": [
                    {
                        "Destination": "/var/lib/postgresql/data",
                        "RW": True,
                        "Type": "volume",
                        "Name": "ours_pgdata",
                    }
                ],
                "NetworkSettings": {
                    "Ports": {
                        "5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "55440"}]
                    }
                },
            }
        ]
    )


def test_poisoned_target_cannot_redirect_bootstrap_or_client(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(os, "environ", dict(os.environ))
    for name in (
        "APP_DATABASE_URL",
        "MIGRATION_DATABASE_URL",
        "TEST_SUPERUSER_DATABASE_URL",
    ):
        monkeypatch.setenv(name, "postgresql://bad:bad@127.0.0.1:5432/foreign")
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", "app_mei")
    monkeypatch.setenv("POSTGRES_CONTAINER", "axrm-pg-048")
    monkeypatch.setenv("DOCKER_HOST", "unix:///foreign-daemon")
    monkeypatch.setattr(os, "environ", ci_process.gate_environment(ROOT))
    calls: list[tuple[str, ...]] = []

    def inspect(arguments: tuple[str, ...]) -> str:
        assert arguments == ("container", "inspect", OWNED_ID)
        return _inspect()

    def dispatch(
        argv: tuple[str, ...], **kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        calls.append(argv)
        environment = kwargs["env"]
        assert isinstance(environment, dict)
        assert "COMPOSE_PROJECT_NAME" not in environment
        assert "DOCKER_HOST" not in environment
        assert "APP_DATABASE_URL" not in environment
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(ci_database_dispatch, "run_docker_command", inspect)
    monkeypatch.setattr(subprocess, "run", dispatch)
    target = _target()
    lease = tmp_path / "lease.json"
    ci_database_dispatch.write_lease(lease, ROOT, target)
    validated = ci_database_dispatch.leased(lease, ROOT, target)
    ci_database_dispatch.bootstrap(ROOT, validated, initialize_main=True)
    assert len(calls) == 3
    assert all(OWNED_ID in command and FOREIGN_ID not in command for command in calls)
    assert all(":5432/" not in dsn for dsn in validated.environment().values())


@pytest.mark.parametrize(
    "mutate",
    [
        lambda target: replace(target, port=5432),
        lambda target: replace(target, app_dsn=target.app_dsn + "?port=55441"),
        lambda target: replace(target, owner_dsn=target.app_dsn),
        lambda target: replace(
            target, super_dsn=target.super_dsn.replace("55440", "55449")
        ),
        lambda target: replace(target, lock_dsn=target.app_dsn),
    ],
)
def test_foreign_routes_refused_before_even_inspecting(
    monkeypatch: pytest.MonkeyPatch,
    mutate: Callable[[DatabaseTarget], DatabaseTarget],
) -> None:
    def no_inspect(arguments: tuple[str, ...]) -> str:
        pytest.fail(f"foreign target touched: {arguments}")

    monkeypatch.setattr(ci_database_dispatch, "run_docker_command", no_inspect)
    with pytest.raises(IsolationError):
        ci_database_dispatch.verify_live(mutate(_target()))


@pytest.mark.parametrize(
    "observed",
    [
        "[]",
        json.dumps([{}, {}]),
        _inspect(FOREIGN_ID),
        _inspect(grant="foreign-grant"),
        _inspect().replace("55440", "5432"),
        _inspect().replace("127.0.0.1", "0.0.0.0"),  # noqa: S104 - inert metadata.
        _inspect().replace("true", "false"),
        _inspect().replace("ours_pgdata", "foreign_pgdata"),
    ],
)
def test_live_binding_rejects_replaced_or_retired_resources(
    monkeypatch: pytest.MonkeyPatch, observed: str
) -> None:
    monkeypatch.setattr(ci_database_dispatch, "run_docker_command", lambda _: observed)
    with pytest.raises(IsolationError):
        ci_database_dispatch.verify_live(_target())


def test_self_consistent_foreign_lease_is_not_this_invocations_grant(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    target = _target()
    foreign = replace(target, grant="foreign-grant", container=FOREIGN_ID)
    lease = tmp_path / "other-lease.json"
    ci_database_dispatch.write_lease(lease, ROOT, foreign)
    calls: list[tuple[str, ...]] = []

    def inspect(arguments: tuple[str, ...]) -> str:
        calls.append(arguments)
        return _inspect(FOREIGN_ID, grant="foreign-grant")

    monkeypatch.setattr(ci_database_dispatch, "run_docker_command", inspect)
    assert ci_database_dispatch.leased(lease, ROOT, foreign) is foreign
    calls.clear()
    with pytest.raises(IsolationError, match="does not match"):
        ci_database_dispatch.leased(lease, ROOT, target)
    assert calls == []


@pytest.mark.parametrize("key", ["worktree", "boot", "issuer_pid", "volume", "port"])
def test_lease_metadata_must_match_the_live_issuer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str
) -> None:
    lease = tmp_path / "lease.json"
    target = _target()
    ci_database_dispatch.write_lease(lease, ROOT, target)
    contents = json.loads(lease.read_text())
    contents[key] = "changed"
    lease.write_text(json.dumps(contents))
    monkeypatch.setattr(
        ci_database_dispatch,
        "run_docker_command",
        lambda _: pytest.fail("a mismatched grant must be rejected before inspection"),
    )
    with pytest.raises(IsolationError, match="does not match"):
        ci_database_dispatch.leased(lease, ROOT, target)


@pytest.mark.parametrize(
    ("job", "posture", "next_step"),
    [
        ("test", True, "quality"),
        ("contracts", True, "contracts"),
        ("worker-integration", False, "pytest"),
        ("migration-upgrade", False, "upgrade"),
    ],
)
def test_hosted_jobs_prepare_only_their_grant_before_any_workload(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    job: str,
    posture: bool,
    next_step: str,
) -> None:
    target = _target()
    calls: list[tuple[str, DatabaseTarget | None, bool | None]] = []

    async def prepare(
        database: DatabaseTarget, *, initialize_main: bool, posture: bool
    ) -> None:
        assert initialize_main
        calls.append(("prepare", database, posture))

    async def quality(database: DatabaseTarget, *_: str, uv: Path) -> None:
        assert uv == tmp_path / "verified-uv"
        calls.append(("quality", database, None))

    async def contracts(database: DatabaseTarget) -> None:
        calls.append(("contracts", database, None))

    async def python(
        module: str, *_: str, workload: bool, extra: dict[str, str]
    ) -> None:
        assert workload
        assert extra["APP_DATABASE_URL"] == target.app_dsn
        calls.append((module, target, None))

    async def upgrade(_: argparse.Namespace, database: DatabaseTarget) -> None:
        calls.append(("upgrade", database, None))

    monkeypatch.setattr(ci_hosted_gate, "prepare_database", prepare)
    monkeypatch.setattr(ci_hosted_gate, "run_quality", quality)
    monkeypatch.setattr(ci_hosted_gate, "_contracts", contracts)
    monkeypatch.setattr(ci_hosted_gate, "run_python", python)
    monkeypatch.setattr(ci_hosted_gate, "_upgrade", upgrade)
    arguments = argparse.Namespace(
        job=job,
        shard="1",
        database_lease=tmp_path / "lease",
        artifact=tmp_path,
        uv=tmp_path / "verified-uv",
    )
    asyncio.run(ci_hosted_gate._run_job(arguments, target))
    assert calls == [("prepare", target, posture), (next_step, target, None)]


@pytest.mark.parametrize("failure", [False, True])
def test_hosted_lease_lives_until_the_last_owned_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, failure: bool
) -> None:
    lease = tmp_path / "lease.json"
    target = _target()
    events: list[str] = []

    @contextmanager
    def grant(name: str) -> Iterator[object]:
        events.append(f"acquire-{name}")
        try:
            yield object()
        finally:
            assert lease.is_file()
            events.append(f"release-{name}")

    async def workload(_: argparse.Namespace, database: DatabaseTarget) -> None:
        assert database is target
        assert lease.is_file()
        events.append("work")
        if failure:
            message = "inert workload failure"
            raise RuntimeError(message)

    monkeypatch.setattr(tls_materializer, "materializer_lease", lambda _: grant("tls"))
    monkeypatch.setattr(tls_export, "public_ca_export", lambda _: grant("ca"))
    monkeypatch.setattr(
        ci_postgres_runtime, "ci_database_lease", lambda *_, **_kw: grant("pg")
    )
    monkeypatch.setattr(ci_database_dispatch, "hosted_target", lambda _: target)
    monkeypatch.setattr(ci_database_dispatch, "verify_live", lambda _: None)
    monkeypatch.setattr(ci_hosted_gate, "_run_job", workload)
    arguments = argparse.Namespace(job="contracts", database_lease=lease)
    if failure:
        with pytest.raises(RuntimeError, match="inert workload failure"):
            ci_hosted_gate._database_job(arguments, tmp_path)
    else:
        ci_hosted_gate._database_job(arguments, tmp_path)
    assert not lease.exists()
    assert events == [
        "acquire-tls",
        "acquire-ca",
        "acquire-pg",
        "work",
        "release-pg",
        "release-ca",
        "release-tls",
    ]


@pytest.mark.parametrize(
    "command",
    [
        "uv run python manage.py migrate",
        'exec "$UNEXPECTED_PYTHON" manage.py migrate',
        "ops/testing/f2_gate.sh",
        "uv run --locked python -m ops.testing.ci_hosted_gate contracts ./artifact",
    ],
)
def test_production_acceptance_rejects_unchecked_or_unleased_work(command: str) -> None:
    assert not _workflow_guard_failures(SOURCE)
    jobs = yaml.safe_load(SOURCE)["jobs"]
    [step] = [
        step
        for step in jobs["contracts"]["steps"]
        if step.get("name") == "Run claimed migration and contract gates"
    ]
    assert _workflow_guard_failures(SOURCE.replace(step["run"], command))


@pytest.mark.parametrize(
    "job",
    ["test", "contracts", "renewal-browser", "worker-integration", "migration-upgrade"],
)
def test_hosted_migrations_require_an_unconditional_pg_dump_setup(job: str) -> None:
    steps = yaml.safe_load(SOURCE)["jobs"][job]["steps"]
    setup = next(
        (
            i
            for i, step in enumerate(steps)
            if "python -m ops.testing.ci_pg_dump" in step.get("run", "")
        ),
        None,
    )
    assert setup is not None
    assert not workflow_dispatches(job, steps)[1]
    prep = steps[setup]
    before, after = steps[:setup], steps[setup + 1 :]
    for mutation in (
        [*before, *after],
        [*before, *after, prep],
        [*before, {**prep, "if": "false"}, *after],
        [*before, {**prep, "continue-on-error": True}, *after],
    ):
        assert workflow_dispatches(job, mutation)[1]


@pytest.mark.parametrize("job", ["test", "renewal-browser"])
def test_locked_bytecode_preparation_is_exact_and_unconditional(job: str) -> None:
    jobs = yaml.safe_load(SOURCE)["jobs"]
    steps = jobs[job]["steps"]
    command = "uv sync --locked --all-groups --compile-bytecode"
    prep: dict[str, object] = {
        "name": "Prepare locked dependency bytecode",
        "run": command,
    }
    index = steps.index(prep)
    before, after = steps[:index], steps[index + 1 :]
    assert not workflow_dispatches(job, steps)[1]
    for mutation in (
        [*before, *after],
        [*before, *after, prep],
        [*before, prep, prep, *after],
        [*before, {**prep, "if": "false"}, *after],
        [*before, {**prep, "continue-on-error": True}, *after],
        [*before, {**prep, "run": command.replace("--locked ", "")}, *after],
    ):
        assert workflow_dispatches(job, mutation)[1]
    assert workflow_dispatches("contracts", [*jobs["contracts"]["steps"], prep])[1]


def test_python_shards_refuse_to_dispatch_without_their_delegated_scope() -> None:
    steps = yaml.safe_load(SOURCE)["jobs"]["test"]["steps"]
    index = next(
        i
        for i, step in enumerate(steps)
        if "python -m ops.testing.ci_hosted_gate test " in step.get("run", "")
    )
    step = steps[index]
    raw = step["run"]
    assert not workflow_dispatches("test", steps)[1]
    unscoped = "uv run " + raw.split("uv run ", 1)[1].strip()
    without_delegate = raw.replace("--property=Delegate=yes", "--property=Delegate=no")
    for candidate in (
        {**step, "run": unscoped},
        {**step, "run": without_delegate},
        {**step, "continue-on-error": True},
    ):
        replaced = [*steps[:index], candidate, *steps[index + 1 :]]
        assert workflow_dispatches("test", replaced)[1]


@pytest.mark.parametrize(
    "slot", yaml.safe_load(SOURCE)["jobs"]["test"]["strategy"]["matrix"]["shard"]
)
def test_workflow_python_shard_reaches_hosted_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slot: int
) -> None:
    steps = yaml.safe_load(SOURCE)["jobs"]["test"]["steps"]
    entrypoint = "python -m ops.testing.ci_hosted_gate "
    (arguments,) = [
        line.split(entrypoint, 1)[1]
        for step in steps
        for line in step.get("run", "").splitlines()
        if entrypoint in line
    ]
    uv = tmp_path / "uv"
    argv = shlex.split(
        arguments.replace("${{ matrix.shard }}", str(slot))
        .replace("$RUNNER_TEMP", str(tmp_path))
        .replace("$(command -v uv)", str(uv))
    )
    received: list[object] = []

    def dispatch(args: argparse.Namespace, _repository: Path) -> None:
        received.append(args.shard)

    monkeypatch.setattr(sys, "argv", ["ci_hosted_gate", *argv])
    monkeypatch.setattr(ci_hosted_gate, "pinned_uv", lambda path: path)
    monkeypatch.setattr(ci_hosted_gate, "_database_job", dispatch)
    assert ci_hosted_gate.main() == 0
    assert received == [str(slot)]


def test_direct_partition_refuses_an_effective_protected_port(tmp_path: Path) -> None:
    target = _target()
    environment = {
        "PATH": "/usr/bin:/bin",
        "PYTHONPATH": str(ROOT),
        **target.environment(),
        "MIGRATION_DATABASE_URL": target.owner_dsn + "?port=5432",
    }
    result = subprocess.run(  # noqa: S603 - fixed driver and private paths.
        (
            sys.executable,
            "-m",
            "ops.testing.ci_pytest",
            "--partition-only",
            "--workers=1",
            f"--work-root={tmp_path / 'work'}",
            f"--artifact-root={tmp_path / 'artifact'}",
        ),
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        check=False,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0
    assert "loopback host port is invalid" in result.stderr
    assert not (tmp_path / "artifact").exists()
    assert not (tmp_path / "work").exists()


def test_ci_phase_refuses_incapable_worker_before_conftest(tmp_path: Path) -> None:
    marker = tmp_path / "entered"
    (tmp_path / "conftest.py").write_text(
        "from pathlib import Path\nPath('entered').touch()\n"
    )
    script = (
        "import os, pytest\n"
        "del os.pidfd_open\n"
        "raise SystemExit(pytest.main(['-p', 'ops.testing.ci_pytest_plugin', "
        "'--ci-pytest-phase=collect', '--collect-only']))\n"
    )
    refused = subprocess.run(  # noqa: S603 - only inert instrumentation is executed.
        (sys.executable, "-c", script),
        cwd=tmp_path,
        env={
            "PATH": "/usr/bin:/bin",
            "PYTHONPATH": str(ROOT),
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        },
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert refused.returncode != 0
    assert "lacks required Linux pidfd APIs" in refused.stderr
    assert not marker.exists()


def _exemptions() -> set[tuple[Path, int]]:
    testing = ROOT / "ops/testing"
    result = set()
    for row in (testing / "ci-review-exemptions.txt").read_text().splitlines():
        if not row or row.startswith("#"):
            continue
        file, number, digest = row.split()
        path, index = testing / file, int(number)
        source = path.read_text().splitlines()[index - 1].strip()
        assert hashlib.sha256(source.encode()).hexdigest() == digest, (file, index)
        result.add((path, index))
    assert len(result) == 22
    return result


SHELL_SELECTION = re.compile(
    r"(?:(?:^|[\s/(])(?:uv\s+(?:run|sync)|python(?:3)?\s|\S*/bin/python\s)"
    r'|"\$(?:python_bin|base_python|checked_python|uv_bin)"\s'
    r'|^\s*"\$launcher"\s+-I)'
)


# The upgrade gate's supervisor starts only sealed custody helpers: on the
# absolute system Python in isolated mode, or read from stdin inside its
# sandbox. It names the tools it needs in inventory loops. None is a workload;
# every workload it starts goes through "$guard" on a checked interpreter.
UPGRADE_SUPERVISOR = re.compile(
    r"/usr/bin/python3 -(?:B -)?I\b|\bsandboxed python3 - "
    r"|\bfor (?:required|sandbox_tool) in "
)
# The systemd-only broker probe for the opt-in census, exempted as one exact line.
BROKER_PROBE = (
    "python -c 'import os,redis; assert redis.Redis.from_url("
    'os.environ["CLINIC_WORKER_GATE_BROKER_URL"],'
    "socket_connect_timeout=3,socket_timeout=3).ping()'"
)


def _unclassified_shell_sites(path: Path, source: str) -> list[int]:
    exemptions = _exemptions()
    failures = []
    for number, line in enumerate(source.splitlines(), 1):
        if not SHELL_SELECTION.search(line) or line.lstrip().startswith(("#", "[[")):
            continue
        if (path, number) in exemptions:
            continue
        if '"$python_bin" -m ops.testing.' in line and any(
            f"ops.testing.{module}" in line
            for module in (
                "browser_runner_controller",
                "ci_postgres_controller",
                "image_smoke_controller",
                "tls_stack_controller",
            )
        ):
            continue
        if path.name == "migration_upgrade.sh" and (
            '"$guard"' in line
            or '"$uv_bin" sync --no-config' in line
            or '"$uv_bin" --no-config python dir' in line
            or UPGRADE_SUPERVISOR.search(line)
        ):
            continue
        if path == ROOT / "ops/container/release.sh" and line.startswith(
            "/app/.venv/bin/python "
        ):
            continue  # Product release, not a CI workload launcher.
        if path == ROOT / "ops/testing/isolated_db.sh" and line.startswith(
            'readonly -a ledger=("$python_bin" "$ledger_program")'
        ):
            continue  # Explicit developer lifecycle, not certified CI.
        if path == ROOT / "ops/testing/release_broker.sh" and line == BROKER_PROBE:
            continue  # systemd-only broker probe for the opt-in census, not CI.
        failures.append(number)
    return failures


def test_shell_selection_inventory_and_unknown_launch_mutation() -> None:
    for path in ROOT.glob("ops/**/*.sh"):
        assert _unclassified_shell_sites(path, path.read_text()) == [], path
    path = ROOT / "ops/testing/image_smoke.sh"
    source = path.read_text() + "\nuv run python manage.py migrate\n"
    assert _unclassified_shell_sites(path, source) == [len(source.splitlines())]
    # The broker probe is exempt only as itself: anything appended is a launch.
    path = ROOT / "ops/testing/release_broker.sh"
    lines = path.read_text().splitlines()
    probe = lines.index(BROKER_PROBE) + 1
    lines[probe - 1] += " && python -m pytest"
    assert _unclassified_shell_sites(path, "\n".join(lines)) == [probe]


LOCAL_DRIVERS = {
    "ops.testing.ci_local",
    "ops.testing.renewal_runner",
    "ops.testing.ci_pytest",
    "ops.testing.browser_runner_controller",
    "ops.testing.image_smoke_controller",
    "ops.testing.tls_stack_controller",
}


def _reachable_modules(
    roots: set[str], *, override: dict[str, str] | None = None
) -> dict[str, ast.Module]:
    modules: dict[str, ast.Module] = {}
    pending = list(roots)
    while pending:
        name = pending.pop()
        path = ROOT.joinpath(*name.split(".")).with_suffix(".py")
        if name in modules or not path.is_file():
            continue
        tree = ast.parse((override or {}).get(name, path.read_text()))
        modules[name] = tree
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "ops.testing":
                pending.extend(f"ops.testing.{alias.name}" for alias in node.names)
            elif (
                isinstance(node, ast.ImportFrom)
                and node.module
                and node.module.startswith("ops.testing.")
            ):
                pending.append(node.module)
            elif isinstance(node, ast.Import):
                pending.extend(
                    alias.name
                    for alias in node.names
                    if alias.name.startswith("ops.testing.")
                )
            elif (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and re.fullmatch(r"ops\.testing\.\w+", node.value)
            ):
                pending.append(node.value)
    return modules


def _exempt_calls(modules: dict[str, ast.Module]) -> list[str]:
    filenames = {path.name for path, _ in _exemptions()}
    # A checked replacement is not an exemption just because it shares a stem.
    modules_exempt = {"ops.testing.isolation_review_commands"}
    return [
        module
        for module, tree in modules.items()
        if module in modules_exempt
        or any(
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and Path(node.value).name in filenames
            for node in ast.walk(tree)
        )
    ]


def test_checked_paths_cannot_reach_final_wave_f2_or_review_exemptions() -> None:
    roots = LOCAL_DRIVERS | {module for module, _ in _derived_roots()}
    assert _exempt_calls(_reachable_modules(roots)) == []
    name = "ops.testing.ci_local"
    path = ROOT / "ops/testing/ci_local.py"
    source = (
        path.read_text()
        + '\nasync def mutant(): await _run("ops/testing/f2_gate.sh")\n'
    )
    assert _exempt_calls(_reachable_modules(roots, override={name: source})) == [name]


def _scrubs(tree: ast.AST) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and ast.unparse(node.func).split(".")[-1]
        in {"enter_gate", "close_gate_environment"}
    ]


def _in_process_scrubs(tree: ast.Module) -> list[int]:
    owned = {
        node
        for statement in tree.body
        if isinstance(statement, ast.If)
        and ast.unparse(statement.test) == "__name__ == '__main__'"
        for body in statement.body
        for node in _scrubs(body)
    }
    return [node.lineno for node in _scrubs(tree) if node not in owned]


def test_scrubbing_entrypoints_are_process_owned() -> None:
    sources = {path: path.read_text() for path in (ROOT / "ops/testing").glob("*.py")}
    derived = {path: ast.parse(source) for path, source in sources.items()}
    assert any(_scrubs(tree) for tree in derived.values())
    assert {
        path: names
        for path, tree in derived.items()
        if (names := _in_process_scrubs(tree))
    } == {}
    source = sources[ROOT / "ops/testing/https_image_controller.py"]
    mutant = source.replace(
        "    require_pidfd_at_startup()\n",
        "    close_gate_environment(repository)\n",
    )
    assert len(_in_process_scrubs(ast.parse(mutant))) == 1


def test_environment_invariant_detects_in_process_scrub_mutation(
    tmp_path: Path,
) -> None:
    case = tmp_path / "test_process_owner.py"
    source = (
        "from pathlib import Path\n"
        "import pytest\n"
        "from ops.testing.ci_process import close_gate_environment\n"
        "pytestmark = pytest.mark.usefixtures('unchanged_process_environment')\n"
        "def test_embedded_main():\n"
    )
    argv = (
        sys.executable,
        "-m",
        "pytest",
        "-p",
        "gate_environment_support",
        "-q",
        str(case),
    )
    environment = {
        "PYTHONPATH": f"{ROOT}:{ROOT / 'tests'}",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "APP_DATABASE_URL": "explicit-parent-route",
    }
    for statement, exit_code in (
        ("pass", 0),
        ("close_gate_environment(Path.cwd())", 1),
    ):
        case.write_text(f"{source}    {statement}\n")
        completed = subprocess.run(  # noqa: S603 - fixed inert pytest canary.
            argv,
            cwd=tmp_path,
            env=environment,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert completed.returncode == exit_code, completed.stdout + completed.stderr
        assert (
            "test leaked process environment keys: APP_DATABASE_URL" in completed.stdout
        ) is bool(exit_code)


def _ambient_selector_reads(tree: ast.Module) -> list[str]:
    routing_exceptions = {"CLINIC_RENEWAL_BROWSER_EXECUTABLE"}
    allowed = {*ci_process.AMBIENT_KEYS, *routing_exceptions}
    reads = []
    for node in ast.walk(tree):
        value = None
        if (
            isinstance(node, ast.Call)
            and ast.unparse(node.func) in {"os.getenv", "os.environ.get"}
            and node.args
        ):
            value = node.args[0]
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.ctx, ast.Load)
            and ast.unparse(node.value) == "os.environ"
        ):
            value = node.slice
        if (
            isinstance(value, ast.Constant)
            and isinstance(value.value, str)
            and (value.value not in allowed or SELECTOR.search(value.value))
        ):
            reads.append(value.value)
        elif value is not None and not isinstance(value, ast.Constant):
            reads.append(ast.unparse(value))
    return reads


def test_target_sources_are_closed_to_the_two_issuers() -> None:
    roots = {
        "ops.testing.ci_local",
        "ops.testing.ci_hosted_gate",
        "ops.testing.renewal_runner",
        "ops.testing.ci_database_dispatch",
    }
    closure = _reachable_modules(roots)
    sites = [
        name
        for name, tree in closure.items()
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and ast.unparse(node.func) == "DatabaseTarget"
    ]
    assert sites == ["ops.testing.ci_database_dispatch"] * 2
    for name in roots:
        assert _ambient_selector_reads(closure[name]) == []
    assert _ambient_selector_reads(ast.parse('os.environ.get("OTHER_TARGET_URL")')) == [
        "OTHER_TARGET_URL"
    ]
    assert _ambient_selector_reads(ast.parse('os.getenv("PICK_RUNTIME")')) == [
        "PICK_RUNTIME"
    ]


def _raw_python_launches(tree: ast.Module) -> list[str]:
    raw = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        if ast.unparse(node.func).split(".")[-1] not in {
            "_run",
            "_run_bounded",
            "create_subprocess_exec",
            "run",
            "Popen",
        }:
            continue
        command = node.args[0]
        words = command.elts if isinstance(command, ast.List | ast.Tuple) else node.args
        if not words or not isinstance(words[0], ast.Constant):
            continue
        value = words[0].value
        if isinstance(value, str) and re.fullmatch(
            r"(?:uvx?|make|python(?:3(?:\.\d+)?)?|pytest|mypy|ruff|pip-audit)",
            Path(value).name,
        ):
            raw.append(value)
    return raw


@pytest.mark.parametrize(
    "unchecked",
    ["/usr/bin/python3", "/usr/bin/make", "uv", "/checkout/.venv/bin/mypy"],
)
def test_checked_driver_has_no_raw_selection_even_in_imported_helper(
    unchecked: str,
) -> None:
    roots = LOCAL_DRIVERS | {module for module, _ in _derived_roots()}
    drivers = _reachable_modules(roots)
    assert not {name for name, tree in drivers.items() if _raw_python_launches(tree)}
    helper = "ops.testing.realtime_stack"
    source = (ROOT / "ops/testing/realtime_stack.py").read_text()
    mutation = f"\nasync def mutant(): await _run({unchecked!r}, 'manage.py')\n"
    mutated = _reachable_modules(roots, override={helper: source + mutation})
    assert {
        name: raw
        for name, tree in mutated.items()
        if (raw := _raw_python_launches(tree))
    } == {helper: [unchecked]}


UPGRADE_NONCE = "0123456789abcdef0123456789abcdef"
UPGRADE_COMMIT = "c" * 40


def _upgrade_verdict(tmp_path: Path, **changes: object) -> Path:
    verdict = {
        "result": "PASS",
        "run_id": "ci-1-1",
        "commit_sha": UPGRADE_COMMIT,
        "run_nonce": UPGRADE_NONCE,
        "landlock_abi": 6,
        **changes,
    }
    path = tmp_path / "verdict.json"
    path.write_text(json.dumps(verdict), encoding="utf-8")
    return path


def test_hosted_upgrade_accepts_only_its_own_confined_pass(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    output = f"migration-upgrade: run_nonce={UPGRADE_NONCE}\nmigration-upgrade: PASS\n"
    ci_hosted_gate.require_upgrade_verdict(
        _upgrade_verdict(tmp_path), output, "ci-1-1", UPGRADE_COMMIT
    )
    assert capsys.readouterr().out == "upgrade verdict: landlock_abi 6\n"


@pytest.mark.parametrize(
    ("changes", "announced", "message"),
    [
        ({"result": "FAIL"}, [UPGRADE_NONCE], "does not belong"),
        ({"run_id": "ci-1-2"}, [UPGRADE_NONCE], "does not belong"),
        ({"commit_sha": "d" * 40}, [UPGRADE_NONCE], "does not belong"),
        ({}, ["f" * 32], "does not belong"),
        ({}, [UPGRADE_NONCE, "f" * 32], "does not belong"),
        ({"landlock_abi": 5}, [UPGRADE_NONCE], "no usable Landlock ABI"),
        ({"landlock_abi": None}, [UPGRADE_NONCE], "no usable Landlock ABI"),
        # The opt-in Wave H differential skips F6's domain rehearsal.
        ({"differential": {"result": "PASS"}}, [UPGRADE_NONCE], "opt-in differential"),
    ],
)
def test_hosted_upgrade_refuses_a_verdict_it_did_not_produce(
    tmp_path: Path, changes: dict[str, object], announced: list[str], message: str
) -> None:
    output = "".join(f"migration-upgrade: run_nonce={nonce}\n" for nonce in announced)
    with pytest.raises(SystemExit, match=message):
        ci_hosted_gate.require_upgrade_verdict(
            _upgrade_verdict(tmp_path, **changes), output, "ci-1-1", UPGRADE_COMMIT
        )
