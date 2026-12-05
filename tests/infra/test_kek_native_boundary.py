"""Import-graph controls are inert source, not attempts to access guard state."""

import os
import sys
from pathlib import Path

import pytest
from ops.testing.kek_native_boundary import checkout, verify_graph
from ops.testing.pidfd_command import Command, run_text


def test_transport_reaches_only_attested_non_native_modules() -> None:
    result = checkout(Path(__file__).resolve().parents[2])
    assert {
        "ops.testing.kill_domain_client",
        "ops.testing.kill_domain_protocol",
        "ops.testing.runtime_paths",
    } <= set(result)
    assert "ops.testing.kill_domain_launcher" not in result


@pytest.mark.parametrize(
    ("stub", "extra"),
    [
        ("import ctypes", {}),
        (
            "from ops.testing import reexport",
            {"ops.testing.reexport": "from _ctypes import CFuncPtr"},
        ),
        ("from importlib import import_module\nthing=import_module(name)", {}),
        ("from os import *", {}),
        ("from unknown_future_provider import native_api", {}),
        ("from ops.testing import kill_domain_launcher", {}),
        ("from os import environ\nunknown = registry[key](environ)", {}),
    ],
    ids=[
        "direct",
        "transitive",
        "dynamic",
        "wildcard",
        "unknown",
        "launcher",
        "unknown-expression",
    ],
)
def test_native_and_unknown_transport_edges_fail_closed(
    stub: str, extra: dict[str, str]
) -> None:
    with pytest.raises(ValueError, match="transport"):
        verify_graph({"ops.testing.client": stub, **extra}, ("ops.testing.client",))


@pytest.mark.parametrize(
    "module",
    [
        "ops.testing.renewal_runner",
        "ops.testing.ci_pytest",
        "ops.testing.ci_pytest_plugin",
    ],
)
def test_cold_cli_boots_without_native_finder_in_owner(module: str) -> None:
    # -I ignores sitecustomize and test/plugin preloading. A fresh process,
    # not a cached success from the pytest interpreter, is the discriminator.
    root = Path(__file__).resolve().parents[2]
    program = (
        "import importlib,json,sys; from pathlib import Path\n"
        "spec=json.loads(Path(sys.argv[3]).read_bytes());native=spec['module']\n"
        "assert native not in sys.modules; sys.path.insert(0,sys.argv[1])\n"
        "importlib.import_module(sys.argv[2]); assert native not in sys.modules\n"
        "try:sys.audit(spec['audit_events'][0],None)\n"
        "except ImportError:pass\n"
        "else:raise AssertionError('native resolution admitted')\n"
    )
    vectors = root / "tests/fixtures/kek-native-refusals.json"
    raw = run_text(
        (sys.executable, "-I", "-B", "-c", program, str(root), module, str(vectors)),
        Command(12, cwd=root, env=os.environ),
    )
    assert raw.returncode == 0, raw.stderr
