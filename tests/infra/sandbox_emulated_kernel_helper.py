"""Run the sandbox launcher on a kernel of a given Landlock ABI (LANDLOCK_CEILING)."""

import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        message = f"{name} is not loadable"
        raise SystemExit(message)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


emulation = _load(
    "landlock_ceiling_plugin",
    Path(__file__).resolve().with_name("landlock_ceiling_plugin.py"),
)
emulation.install(int(os.environ["LANDLOCK_CEILING"]))
_load("sandbox", Path(sys.argv[1])).main(sys.argv[2:])
