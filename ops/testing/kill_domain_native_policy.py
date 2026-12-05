"""Deny native imports and resolution from test/KEK code, including cached imports."""

from __future__ import annotations

import builtins
import importlib
import inspect
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Final

from ops.testing.kill_domain_optional_finder import absent_finder

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import FrameType, ModuleType

_NATIVE: Final = frozenset({"ctypes", "_ctypes", "cffi", "_cffi_backend"})
_REPO: Final = Path(__file__).resolve().parents[2]
_FIRST_PARTY: Final = tuple(str(_REPO / p) + "/" for p in ("apps", "ops", "config"))
_LOADER: Final = frozenset(
    {
        "ctypes.dlopen",
        "ctypes.dlsym",
        "ctypes.dlsym/handle",
        "ctypes.cdata",
        "ctypes.cdata/buffer",
        "ctypes.call_function",
    }
)
_IMPORT: Final = builtins.__import__
_DYNAMIC: Final = importlib.import_module
_INSTALLED: set[str] = set()


def native_executable() -> bool:
    """Recognize the kernel's immutable exec form, not Python's writable argv."""
    if not sys.flags.isolated or not sys.flags.no_site:
        return False
    command = Path("/proc/self/cmdline").read_bytes().split(b"\0")
    launcher = str(Path(__file__).with_name("kill_domain_launcher.py")).encode()
    return command[1:5] == [b"-I", b"-S", b"-B", launcher]


class NativeAccessError(ImportError):
    """Native symbols belong to the isolated launcher, not to its client."""


def _scope(frame: FrameType | None) -> bool:
    while frame is not None:
        path = frame.f_code.co_filename.replace("\\", "/")
        name = frame.f_globals.get("__name__")
        if name == __name__ or path.startswith("<frozen importlib"):
            frame = frame.f_back
            continue
        if isinstance(name, str) and name.split(".", 1)[0] in _NATIVE:
            frame = frame.f_back
            continue
        if "/tests/" in path or path.startswith("tests/"):
            return True
        if "/ops/testing/" in path or path.startswith(("ops/testing/", *_FIRST_PARTY)):
            return True
        # An audited resolution in an ordinary third-party dependency is not
        # an authorization to expose a native object to a lane module.
        if "/site-packages/" in path and not path.endswith("/importlib/__init__.py"):
            return False
        frame = frame.f_back
    return False


def _refuse() -> None:
    message = "native access refused outside the isolated KEK launcher"
    raise NativeAccessError(message)


def _audit(event: str, arguments: tuple[object, ...]) -> None:
    if event in _LOADER:
        _refuse()
    if event != "import":
        return
    if event == "import" and (
        not arguments
        or not isinstance(arguments[0], str)
        or arguments[0].split(".", 1)[0] not in _NATIVE
    ):
        return
    if _scope(inspect.currentframe()):
        _refuse()


def _checked[**P](operation: Callable[P, ModuleType]) -> Callable[P, ModuleType]:
    def checked(*args: P.args, **kwargs: P.kwargs) -> ModuleType:
        name = args[0] if args else kwargs.get("name")
        if name == "ctypes.util" and operation is _IMPORT:
            current = inspect.currentframe()
            denied = absent_finder(current.f_back if current else None)
            if denied is not None:
                return denied
        if (
            isinstance(name, str)
            and name.partition(".")[0] in _NATIVE
            and _scope(inspect.currentframe())
        ):
            _refuse()
        return operation(*args, **kwargs)

    return checked


def install() -> None:
    """Install once, before user tests are imported; no opt-out in the client."""
    if _INSTALLED or native_executable():
        return
    sys.addaudithook(_audit)
    builtins.__import__ = _checked(_IMPORT)
    importlib.import_module = _checked(_DYNAMIC)
    # A pre-existing audit hook can refuse a new hook without an exception.
    # Prove the refusal with a notification only; never open a library here.
    try:
        sys.audit("ctypes.dlopen", None)
    except NativeAccessError:
        pass
    else:
        message = "native tripwire did not arm before protected entry"
        raise NativeAccessError(message)
    _INSTALLED.add("active")
