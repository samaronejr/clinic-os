"""Answer Landlock's version query as a kernel of a given ABI would.

Only the version query is changed; every other call goes to the real libc, so a
ruleset built for the emulated ABI is enforced by the real kernel. A ceiling of 0
answers ``ENOSYS``, as a kernel without Landlock does. The answer is never above
the real kernel's: an emulation can lower the ABI but cannot enforce rights the
kernel lacks, so a ceiling above it behaves as the kernel's own ABI. There is no
production switch: a test loads this as a pytest plugin (``-p``) in a subprocess,
where it reads ``LANDLOCK_CEILING``, or calls ``install`` before the policy is
used.
"""

import ctypes
import errno
import os

SYS_CREATE_RULESET = 444
CREATE_RULESET_VERSION = 1


def install(ceiling: int) -> None:
    """Make ``ctypes.CDLL`` a kernel whose Landlock version query says ``ceiling``."""

    class EmulatedKernel(ctypes.CDLL):
        def syscall(self, number: int, *arguments: object) -> int:
            asks = (
                number == SYS_CREATE_RULESET
                and len(arguments) == 3
                and arguments[2] == CREATE_RULESET_VERSION
            )
            if not asks:
                return int(self["syscall"](number, *arguments))
            if ceiling == 0:
                ctypes.set_errno(errno.ENOSYS)
                return -1
            real = int(self["syscall"](number, *arguments))
            return min(ceiling, real) if real > 0 else real

    vars(ctypes)["CDLL"] = EmulatedKernel


def pytest_configure() -> None:
    """Emulate the ceiling named by the environment before any test imports."""
    ceiling = os.environ.get("LANDLOCK_CEILING")
    if ceiling is not None:
        install(int(ceiling))
