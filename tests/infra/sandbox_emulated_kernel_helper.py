"""Run the sandbox launcher on a kernel of a given Landlock ABI (LANDLOCK_CEILING)."""

import importlib.util
import os
import sys
from collections.abc import Callable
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
    "landlock_emulated_kernel",
    Path(__file__).resolve().with_name("landlock_emulated_kernel.py"),
)
sandbox = _load("sandbox", Path(sys.argv[1]))
load_landlock: Callable[[], ModuleType] = vars(sandbox)["_load_landlock"]


def _emulated() -> ModuleType:
    module = load_landlock()
    emulation.install(module, int(os.environ["LANDLOCK_CEILING"]))
    return module


vars(sandbox)["_load_landlock"] = _emulated
vars(sandbox)["main"](sys.argv[2:])
