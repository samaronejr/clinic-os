"""Ask the kernel what the Landlock policy sees; print typed facts as JSON.

Run as a throwaway subprocess by ``landlock_probe``, so the test process never
loads native code (KEK's tripwire refuses it there). With ``LANDLOCK_CEILING`` in
the environment the answer is that of a kernel of that ABI, never above the real one.
"""

import importlib.util
import json
import os
import sys
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        message = f"{name} is not loadable"
        raise SystemExit(message)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> None:
    """Print the kernel's ABI and the policy's own refusal of it, if any."""
    landlock = _load(
        "upgrade_landlock", ROOT / "ops/testing/migration_upgrade_landlock.py"
    )
    ceiling = os.environ.get("LANDLOCK_CEILING")
    if ceiling is not None:
        emulation = _load(
            "landlock_emulated_kernel",
            Path(__file__).resolve().with_name("landlock_emulated_kernel.py"),
        )
        emulation.install(landlock, int(ceiling))
    refusal = None
    try:
        landlock.abi()
    except landlock.LandlockUnavailableError as error:
        refusal = str(error.args[1])
    facts = {"kernel_abi": landlock.kernel_abi(), "refusal": refusal}
    sys.stdout.write(json.dumps(facts) + "\n")


main()
