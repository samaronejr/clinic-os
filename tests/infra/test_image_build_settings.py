"""Exercise the image's distinct build and web settings paths without a DB."""

import json
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlencode

import pytest

from infra.test_production_settings import VALID_HOSTS, VALID_RUNTIME_TOKEN

ROOT = Path(__file__).resolve().parents[2]


def test_the_build_stage_can_collect_static_files_without_any_environment(
    tmp_path: Path,
) -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    commands = re.findall(
        r"^RUN (.*manage\.py collectstatic.*)$", dockerfile, re.MULTILINE
    )
    assert len(commands) == 1
    # Resolve BASE_DIR into this private build tree so collectstatic writes its
    # output here without adding test-only flags or modifying the real checkout.
    shutil.copytree(ROOT / "config", tmp_path / "config")
    shutil.copyfile(ROOT / "manage.py", tmp_path / "manage.py")
    for name in ("apps", "locale", "ops", "static", "templates", "uv.lock"):
        (tmp_path / name).symlink_to(ROOT / name)

    command = commands[0].replace("/app/.venv/bin/python", shlex.quote(sys.executable))
    result = subprocess.run(  # noqa: S603 - fixed /bin/sh, command from the Dockerfile
        ["/bin/sh", "-ec", command],
        cwd=tmp_path,
        env={},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "staticfiles" / "staticfiles.json").is_file()


@pytest.mark.parametrize(
    ("settings_module", "missing", "refusal"),
    [
        (None, None, "DJANGO_SETTINGS_MODULE is required for WSGI startup"),
        ("config.settings.dev", None, "The web image requires DJANGO_SETTINGS_MODULE"),
        ("config.settings.base", None, "The web image requires DJANGO_SETTINGS_MODULE"),
        (
            "config.settings.prod",
            "LOCKS_DATABASE_URL",
            "LOCKS_DATABASE_URL must be set",
        ),
        ("config.settings.prod", "APP_DATABASE_URL", "fail-closed database contract"),
    ],
    ids=["unset-settings", "dev", "build-settings", "unset-locks", "unset-app"],
)
def test_default_web_entrypoint_refuses_invalid_settings(
    tmp_path: Path, settings_module: str | None, missing: str | None, refusal: str
) -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    entrypoint = json.loads(
        re.findall(r"^ENTRYPOINT (.+)$", dockerfile, re.MULTILINE)[0]
    )
    command = json.loads(re.findall(r"^CMD (.+)$", dockerfile, re.MULTILINE)[0])
    assert command[0] == "gunicorn"
    assert command[-1] == "config.wsgi:application"
    environment = {"CLINIC_PROCESS_PURPOSE": "web", "HOME": str(tmp_path)}
    if settings_module is not None:
        environment["DJANGO_SETTINGS_MODULE"] = settings_module
    if missing is not None:
        ca = tmp_path / "db-ca.pem"
        ca.write_text("synthetic CA fixture\n", encoding="ascii")
        ca.chmod(0o444)
        query = urlencode(
            {"connect_timeout": "2", "sslmode": "verify-full", "sslrootcert": ca}
        )
        environment.update(
            {
                name: (
                    f"postgresql://{role}:synthetic@db.qa.clinic-os.dev:15432/"
                    f"clinic?{query}"
                )
                for name, role in (
                    ("APP_DATABASE_URL", "clinic_app"),
                    ("LOCKS_DATABASE_URL", "clinic_lock"),
                )
                if name != missing
            }
        )
        environment.update(ALLOWED_HOSTS=VALID_HOSTS, SECRET_KEY=VALID_RUNTIME_TOKEN)

    result = subprocess.run(  # noqa: S603 - fixed /bin/sh and gunicorn, closed argv
        [
            "/bin/sh",
            entrypoint[0].removeprefix("/app/"),
            sys.executable,
            "-m",
            "gunicorn",
            "--check-config",
            *(arg.replace("/app/", str(ROOT) + "/") for arg in command[1:]),
        ],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )

    assert result.returncode != 0, result.stdout
    assert refusal in result.stderr, result.stderr
