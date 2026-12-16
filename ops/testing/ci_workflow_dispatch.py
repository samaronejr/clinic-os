"""Derive and validate the hosted interpreter-selection inventory."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

from ops.testing.validate_action_pins import SNAPSHOT

_HOSTED: Final = "ops.testing.ci_hosted_gate"
_ROOTS: Final = {
    "actionlint": ((_HOSTED, "actionlint"),),
    "contracts": ((_HOSTED, "contracts"),),
    "migration-upgrade": ((_HOSTED, "migration-upgrade"),),
    "python-coverage": (("ops.testing.ci_pytest_artifacts", ""),),
    "renewal-acceptance": (
        ("ops.testing.ci_pidfd_producers", ""),
        ("ops.testing.renewal_acceptance", ""),
    ),
    "renewal-browser": ((_HOSTED, "renewal-browser"),),
    "test": ((_HOSTED, "test"),),
    "worker-integration": ((_HOSTED, "worker-integration"),),
}
_LEASE_JOBS: Final = {"contracts", "migration-upgrade", "test", "worker-integration"}
_PG_DUMP_JOBS: Final = _LEASE_JOBS | {"renewal-browser"}
_PG_DUMP_SETUP: Final = (
    "uv run --locked --all-groups --no-env-file "
    'python -m ops.testing.ci_pg_dump "$RUNNER_TEMP"'
)
_TEST_SCOPE: Final = (
    "/usr/bin/systemd-run --user --scope --quiet --property=Delegate=yes "
)
_TEST_SCOPE_SETUP: Final = (
    'sudo /usr/bin/systemctl start "user@$(/usr/bin/id -u).service"',
    'export XDG_RUNTIME_DIR="/run/user/$(/usr/bin/id -u)"',
    "unset DBUS_SESSION_BUS_ADDRESS",
)
_PREFLIGHT: Final = "uv run --locked python -m ops.testing.pidfd_preflight"
_BYTECODE_STEP: Final[dict[str, object]] = {
    "name": "Prepare locked dependency bytecode",
    "run": "uv sync --locked --all-groups --compile-bytecode",
}
_LINK = 'ln -sfnT "$GITHUB_WORKSPACE" "$GITHUB_WORKSPACE/.omo"'
_NATIVE_PREPARATION: Final = {
    "Bind job-owned authority and TLS identity": {
        "install -d -m 0700 /tmp/opencode",
        _LINK,
        'echo "127.0.0.1 phase1a-db.qa.clinic-os.dev '
        'phase1a-restore-db.qa.clinic-os.dev phase1a.qa.clinic-os.dev"'
        " | sudo tee -a /etc/hosts",
        # The upgrade rehearsal's sandbox launcher needs an unprivileged user
        # namespace, which Ubuntu's AppArmor policy withholds by default.
        "if [ -e /proc/sys/kernel/apparmor_restrict_unprivileged_userns ]; then",
        "sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0",
        "if [ -e /etc/apparmor.d/bwrap-userns-restrict ]; then",
        "sudo apparmor_parser -R /etc/apparmor.d/bwrap-userns-restrict",
        "fi",
    },
    "Bind task-owned evidence root": {_LINK},
    "Install PDF inspection prerequisites": {
        "sudo apt-get update",
        "sudo apt-get install -y poppler-utils",
        "command -v pdftotext",
        "command -v pdftoppm",
        "pdftotext -v 2>&1 | head -1",
    },
    "Verify browser prerequisites": {
        "command -v google-chrome || command -v google-chrome-stable"
        " || command -v chromium",
        "google-chrome --version 2>/dev/null || google-chrome-stable"
        " --version 2>/dev/null || chromium --version",
    },
    "Install the broker prerequisite": {
        "sudo apt-get update",
        "sudo apt-get install -y redis-server",
        "command -v redis-server",
        "redis-server --version",
    },
    "Collect job outcomes": {
        """printf '%s' "$NEEDS_JSON" > "$RUNNER_TEMP/needs.json" """.strip(),
    },
}
_DRIVER = re.compile(
    r"(?:CLINIC_CI_ARTIFACT=renewal-actionlint )?uv run "
    r"(?:--locked(?: --all-groups --no-env-file)?|--frozen --no-sync --no-env-file) "
    r"python -m (ops\.testing\.\w+)(?: (.*))?"
)
_LEASE = re.compile(r' --database-lease "\$RUNNER_TEMP/[a-z-]+-lease\.json"(?: |$)')
_SHELL_CONTROL = re.compile(r"[;&|`<>]|\$\(")


@dataclass(frozen=True, slots=True)
class DriverSite:
    """One source-derived invocation of a checked hosted driver."""

    module: str
    verb: str


def _pg_dump_failures(job: str, steps: list[dict[str, object]]) -> list[str]:
    setup = [i for i, step in enumerate(steps) if step.get("run") == _PG_DUMP_SETUP]
    if job not in _PG_DUMP_JOBS:
        return [f"workflow {job}: unexpected pg_dump preparation"] if setup else []
    if len(setup) != 1:
        return [f"workflow {job}: expected exactly one pinned pg_dump preparation"]
    index = setup[0]
    if {"if", "continue-on-error"} & steps[index].keys() or any(
        _HOSTED in str(step.get("run", "")) for step in steps[:index]
    ):
        return [f"workflow {job}: pg_dump preparation must run before the driver"]
    return []


def _bytecode_failures(job: str, steps: list[dict[str, object]]) -> list[str]:
    if job not in {"test", "renewal-browser"}:
        if _BYTECODE_STEP in steps:
            return [f"workflow {job}: unexpected bytecode step"]
        return []
    if steps.count(_BYTECODE_STEP) == 1:
        index = steps.index(_BYTECODE_STEP)
        runs = [step.get("run") for step in steps]
        if runs.count(_PREFLIGHT) == 1 and runs.index(_PREFLIGHT) + 1 == index:
            return []
    return [f"workflow {job}: expected locked bytecode setup after preflight"]


def _commands(job: str, step: dict[str, object], run: str) -> list[str] | None:
    # YAML scalar style is already resolved; fold shell continuations once.
    folded = run.replace("\\\n", " ")
    commands = [" ".join(line.split()) for line in folded.splitlines()]
    if job != "test" or _HOSTED not in run:
        return commands
    if (
        tuple(commands[:-1]) != _TEST_SCOPE_SETUP
        or not commands[-1].startswith(_TEST_SCOPE)
        or "continue-on-error" in step
    ):
        return None
    return [commands[-1].removeprefix(_TEST_SCOPE)]


def workflow_dispatches(
    job: str, steps: list[dict[str, object]]
) -> tuple[list[DriverSite], list[str]]:
    """Reject unknown or additional interpreter selections and missing drivers."""
    sites: list[DriverSite] = []
    failures = _pg_dump_failures(job, steps)
    failures.extend(_bytecode_failures(job, steps))
    for step in steps:
        run = step.get("run")
        if not isinstance(run, str):
            continue
        if run in {SNAPSHOT, _PREFLIGHT, _PG_DUMP_SETUP} or step == _BYTECODE_STEP:
            continue
        commands = _commands(job, step, run)
        if commands is None:
            failures.append(f"workflow {job}: quality gate needs a delegated scope")
            continue
        for command in commands:
            name = step.get("name")
            if isinstance(name, str) and command in _NATIVE_PREPARATION.get(name, ()):
                continue
            parsed = _DRIVER.fullmatch(command)
            if parsed is None:
                failures.append(f"workflow {job}: unclassified selection {command}")
                continue
            module, args = parsed.group(1), parsed.group(2) or ""
            verb = args.split(maxsplit=1)[0] if args and module == _HOSTED else ""
            if not _valid_arguments(job, step, args):
                failures.append(f"workflow {job}: invalid checked driver arguments")
            sites.append(DriverSite(module, verb))
    if [(site.module, site.verb) for site in sites] != list(_ROOTS.get(job, ())):
        failures.append(f"workflow {job}: incorrect checked driver inventory")
    return sites, failures


# The jobs that run uv take it as the gate's explicit --uv input.
_UV_ARGUMENT: Final = ' --uv "$(command -v uv)"'
_FIXED_SUFFIXES: Final = {
    "migration-upgrade": ' --base-sha "$(git merge-base origin/main HEAD)"'
    + _UV_ARGUMENT,
    "test": _UV_ARGUMENT,
}


def _valid_arguments(job: str, step: dict[str, object], args: str) -> bool:
    suffix = _FIXED_SUFFIXES.get(job)
    if suffix is not None:
        if not args.endswith(suffix):
            return False
        args = args.removesuffix(suffix)
    return (
        "if" not in step
        and not _SHELL_CONTROL.search(args)
        and (job not in _LEASE_JOBS or _LEASE.search(args) is not None)
    )
