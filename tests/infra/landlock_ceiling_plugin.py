"""Select an emulated Landlock ABI for the kernel probes of one test process.

A test process started with ``-p landlock_ceiling_plugin`` and
``LANDLOCK_CEILING=<n>`` asks the kernel through ``landlock_probe``, which answers
as a kernel of ABI ``n`` would (never above the real kernel's; 0 answers
``ENOSYS``, as a kernel without Landlock does). The emulation itself lives in
``landlock_emulated_kernel`` and runs in the probe subprocess: this plugin loads no
native code and patches nothing, so it survives KEK's tripwire. There is no
production switch: without the plugin the variable is ignored.
"""

import os


def pytest_configure() -> None:
    """Refuse a malformed ceiling before any test asks for the kernel."""
    ceiling = os.environ.get("LANDLOCK_CEILING")
    if ceiling is not None:
        int(ceiling)
