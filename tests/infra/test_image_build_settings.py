"""The image's build stage imports the settings with no environment at all.

The Dockerfile runs ``manage.py collectstatic`` under the base settings module in
a stage that has no database URL. Settings that insist on one at import time fail
there with a misleading ``KeyError: 'collectstatic'`` (Django swallows the settings
error and reports an unknown command), so the image cannot be built and no hosted
job that needs it can pass. This runs that exact command, taken from the
Dockerfile, in an empty environment.
"""

import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
BUILD_COMMAND = re.compile(
    r"RUN [^\n]*DJANGO_SETTINGS_MODULE=(?P<settings>\S+) \S+ manage\.py collectstatic"
)


def test_the_dockerfile_collects_static_files_under_a_settings_module() -> None:
    found = BUILD_COMMAND.search((ROOT / "Dockerfile").read_text(encoding="utf-8"))

    assert found is not None, "the Dockerfile no longer runs collectstatic as expected"


def test_the_build_stage_can_collect_static_files_without_any_environment(
    tmp_path: Path,
) -> None:
    found = BUILD_COMMAND.search((ROOT / "Dockerfile").read_text(encoding="utf-8"))
    if found is None:
        pytest.fail("the Dockerfile no longer runs collectstatic as expected")

    result = subprocess.run(
        [sys.executable, "manage.py", "collectstatic", "--dry-run", "--noinput"],
        cwd=ROOT,
        env={
            "PATH": str(Path(sys.executable).parent),
            "HOME": str(tmp_path),
            "DJANGO_SETTINGS_MODULE": found["settings"],
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr[-1500:]
    assert "static files" in result.stdout
