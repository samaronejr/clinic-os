"""Additional same-person check for resubmitting a page after signing in."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.middleware.csrf import get_token
from django.utils.crypto import salted_hmac

from apps.identity.current_context import current_actor_id

if TYPE_CHECKING:
    from uuid import UUID

    from django.http import HttpRequest


def form_owner(user_id: UUID | str | None) -> str:
    """Opaque comparison marker, not a credential or a source of authority."""
    if user_id is None:
        raise PermissionDenied
    digest = salted_hmac("clinic.form-owner", str(user_id), algorithm="sha256")
    return digest.hexdigest()


def check_form_owner(
    request: HttpRequest, *, expected: str | None = None
) -> HttpResponse | None:
    """Check both the token refresh and the write, even if tabs race."""
    marker = request.headers.get("X-Form-Owner")
    if marker is None:
        return None
    if marker != (expected or form_owner(current_actor_id())):
        return HttpResponse(status=403, headers={"X-Form-Changed": "1"})
    if request.method == "GET":
        return HttpResponse(status=204, headers={"X-CSRFToken": get_token(request)})
    return None
