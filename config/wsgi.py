import os

from django.core.exceptions import ImproperlyConfigured
from django.core.wsgi import get_wsgi_application

_settings_module = os.environ.get("DJANGO_SETTINGS_MODULE")
if not _settings_module:
    message = "DJANGO_SETTINGS_MODULE is required for WSGI startup"
    raise ImproperlyConfigured(message)
if (
    os.environ.get("CLINIC_PROCESS_PURPOSE") == "web"
    and _settings_module != "config.settings.prod"
):
    message = "The web image requires DJANGO_SETTINGS_MODULE=config.settings.prod"
    raise ImproperlyConfigured(message)

application = get_wsgi_application()
