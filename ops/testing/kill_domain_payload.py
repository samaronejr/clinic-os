"""Read one inherited, private execution record in the disposable workload."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Final

from ops.testing.kill_domain_lease import permitted

_ROOT: Final = Path(__file__).resolve().parents[2]
_BWRAP: Final = "/usr/bin/bwrap"


def _isolated(argv: list[str], env: dict[str, str]) -> list[str]:
    # Replace, rather than env-hide, the host manager endpoints. The nested
    # PID/mount/user namespaces prevent reaching the outer mount via procfs.
    runtime = f"/run/user/{os.getuid()}"
    sandbox = [
        _BWRAP,
        "--unshare-user",
        "--disable-userns",
        "--unshare-pid",
        "--unshare-cgroup",
        "--bind",
        "/",
        "/",
        "--ro-bind",
        "/sys",
        "/sys",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/run",
        "--perms",
        "0700",
        "--dir",
        runtime,
    ]
    # A Docker CLI operation is an explicit *external lease* by the renewal
    # controller. Never pass its daemon socket to a Python/Make/browser job.
    if permitted(argv):
        for name in tuple(env):
            if name.startswith(("LD_", "DOCKER_", "BASH_")):
                del env[name]
        env.update(
            HOME="/nonexistent",
            DOCKER_HOST="unix:///run/docker.sock",
            DOCKER_CONFIG="/nonexistent",
            PATH="/usr/bin:/bin",
        )
        sandbox.extend(("--bind", "/run/docker.sock", "/run/docker.sock"))
    for name in (
        "DBUS_SESSION_BUS_ADDRESS",
        "DBUS_SYSTEM_BUS_ADDRESS",
        "NOTIFY_SOCKET",
        "LISTEN_FDNAMES",
        "LISTEN_FDS",
        "LISTEN_PID",
        "SYSTEMD_BUS_ADDRESS",
    ):
        env.pop(name, None)
    return [*sandbox, "--", *argv]


def _load(number: str) -> tuple[list[str], dict[str, str], str | None, bool]:
    with os.fdopen(int(number), "rb") as source:
        record = json.load(source)
    if not isinstance(record, dict) or set(record) != {
        "argv",
        "cwd",
        "env",
        "posture_observer",
    }:
        message = "invalid workload record"
        raise ValueError(message)
    argv, env, cwd = record["argv"], record["env"], record["cwd"]
    if (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(a, str) for a in argv)
        or not Path(argv[0]).is_absolute()
    ):
        message = "expected one absolute executable"
        raise ValueError(message)
    if not isinstance(env, dict) or not all(
        isinstance(k, str) and k and "=" not in k and isinstance(v, str)
        for k, v in env.items()
    ):
        message = "invalid workload environment"
        raise ValueError(message)
    if cwd is not None and (not isinstance(cwd, str) or not Path(cwd).is_absolute()):
        message = "expected absolute working directory"
        raise ValueError(message)
    if not isinstance(record["posture_observer"], bool):
        message = "invalid observer mode"
        raise TypeError(message)
    return argv, env, cwd, record["posture_observer"]


def prepare(
    mode: str, number: str, stop_gate: list[str]
) -> tuple[list[str], dict[str, str]]:
    """Prepare a closed payload in the disposable process after admission."""
    if mode not in {"delegated-cgroup-v2", "no-delegated-cgroup-v2"}:
        message = "invalid kernel containment mode"
        raise ValueError(message)
    argv, env, cwd, observer = _load(number)
    if stop_gate:
        if len(stop_gate) != 1 or not stop_gate[0].isdecimal() or observer:
            message = "invalid application stop gate"
            raise ValueError(message)
        argv = [
            sys.executable,
            "-I",
            "-S",
            "-B",
            str(Path(__file__).with_name("kill_domain_launcher.py")),
            "--stoppable-exec",
            stop_gate[0],
            *argv,
        ]
    if cwd is not None:
        os.chdir(cwd)
    if observer:
        # This is the fixed outside observer of a *nested* Make job, not an
        # arbitrary executable with access to delegated controls.
        if argv != [sys.executable, "-m", "infra.posture_trace_worker"] or cwd != str(
            _ROOT
        ):
            message = "invalid fixed posture observer"
            raise ValueError(message)
        env["PYTHONPATH"] = os.pathsep.join(map(str, (_ROOT / "tests", _ROOT)))
        for name in ("PYTHONINSPECT", "PYTHONSTARTUP", "LD_PRELOAD", "LD_LIBRARY_PATH"):
            env.pop(name, None)
    elif mode == "delegated-cgroup-v2" and not (
        argv[:5]
        == [
            sys.executable,
            "-I",
            "-S",
            "-B",
            str(Path(__file__).with_name("kill_domain_launcher.py")),
        ]
        and argv[5:6] == ["--rename-no-replace"]
    ):
        argv = _isolated(argv, env)
    return argv, env
