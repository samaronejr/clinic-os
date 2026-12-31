"""Serving settings for the renewal runner's supervised local runtime.

Real middleware, CSRF, sessions, and RLS apply exactly as in production; the
only relaxations are loopback HTTP (no TLS requirement) and direct static
storage so no collectstatic step is needed. The serving DSN must still
resolve to the ``clinic_app`` role on a loopback host.
"""

from __future__ import annotations

import os
from copy import deepcopy
from urllib.parse import unquote, urlsplit

import environ
from django.core.exceptions import ImproperlyConfigured

from config.display import DisplayValueError, resolve_display

from . import base
from .contracts import require_locks_database_url
from .database import agent_database_config, postgres_options

env = environ.Env()

base.export_settings(globals())

SECRET_KEY = env("SECRET_KEY")
SECRET_KEY_CONFIGURED = True
ALLOWED_HOSTS = env.list("ALLOWED_HOSTS", default=["127.0.0.1", "localhost"])
CLINIC_PROCESS_ROLE = "clinic_app"

_app_dsn = os.environ.get("APP_DATABASE_URL", "")
_parsed = urlsplit(_app_dsn)
if (
    _parsed.scheme != "postgresql"
    or unquote(_parsed.username or "") != CLINIC_PROCESS_ROLE
    or (_parsed.hostname or "") not in {"127.0.0.1", "localhost", "::1"}
):
    message = "renewal serving DSN must use the clinic_app role on loopback"
    raise ImproperlyConfigured(message)

DATABASES = {"default": env.db("APP_DATABASE_URL")}
DATABASES["default"]["ATOMIC_REQUESTS"] = False
DATABASES["default"].setdefault("OPTIONS", {}).update(postgres_options())
DATABASES["default"]["DISABLE_SERVER_SIDE_CURSORS"] = True
# The lock session is a separate clinic_lock login on the same loopback DB.
DATABASES["locks"] = {
    **deepcopy(DATABASES["default"]),
    **env.db_url_config(require_locks_database_url(os.environ)),
}
DATABASES["locks"]["OPTIONS"] = deepcopy(DATABASES["default"]["OPTIONS"])
DATABASES.update(agent_database_config(os.environ, primary=DATABASES["default"]))

DEBUG = False
SECURE_SSL_REDIRECT = False
SESSION_COOKIE_SECURE = False
CSRF_COOKIE_SECURE = False
SECURE_PROXY_SSL_HEADER = None
# WebAuthn requires a domain origin, even on loopback. Passkey journeys use
# localhost with the runner's ephemeral port, never an IP-address RP ID.
WEBAUTHN_RP_ID = env("CLINIC_WEBAUTHN_RP_ID", default="localhost")
STATICFILES_BACKEND = "django.contrib.staticfiles.storage.StaticFilesStorage"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": STATICFILES_BACKEND},
}
WHITENOISE_AUTOREFRESH = True
WHITENOISE_USE_FINDERS = True
# The snapshot is fixed for the run. Avoid WebKit's split font revalidation.
WHITENOISE_MAX_AGE = 3600

# The runner's --theme/--density, as the display default of signed-in pages for
# users without a stored preference; an unknown value refuses to serve.
try:
    CLINIC_DISPLAY_DEFAULT_THEME, CLINIC_DISPLAY_DEFAULT_DENSITY = resolve_display(
        os.environ
    )
except DisplayValueError as error:
    raise ImproperlyConfigured(str(error)) from error
