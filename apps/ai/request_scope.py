"""Request-scoped denial is the default. A route name alone is never a capability."""

from __future__ import annotations

import logging
import weakref
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from typing import TYPE_CHECKING, Final, Literal
from uuid import UUID

from django.http import FileResponse, HttpResponse, JsonResponse
from django.http.response import StreamingHttpResponse
from django.utils.cache import patch_cache_control, patch_vary_headers
from django.utils.module_loading import import_string

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterator, Mapping

    from django.http import HttpRequest, HttpResponseBase

type Access = Literal["denied", "review", "source", "sealed", "worker"]

# These handlers own an actual human decision (including use/discard and
# correct/finalize). This permits their typed RLS/fenced operations, not raw ORM.
_REVIEWS: Final = {
    "ai:agents": "apps.ai.agent_views.agent_queue",
    "ai:care-coordination": "apps.ai.care_views.care_coordination",
    "ai:decision-support": "apps.ai.decision_views.decision_support",
    "ai:extraction": "apps.ai.extraction_views.extraction_view",
    "ai:revenue-cycle": "apps.ai.revenue_views.revenue_cycle_page",
    "analytics:reports": "apps.analytics.views.reports",
    "comms:inbox": "apps.comms.inbox_views.inbox",
    "scribe:review": "apps.scribe.review_views.note_review",
    "scribe:transcript": "apps.scribe.transcript_views.transcript_review",
}


@dataclass(slots=True)
class Scope:
    """An ended/copy-inherited scope stays restricted: never revert it to a worker."""

    access: Access = "denied"
    clinic: UUID | None = None
    operation: UUID | None = None
    input_ref: UUID | None = None
    request: weakref.ReferenceType[HttpRequest] | None = None
    denial: HttpResponseBase | None = None
    live: bool = True
    refused: bool = False
    lifetime: ExitStack = field(default_factory=ExitStack)


_CURRENT: ContextVar[Scope | None] = ContextVar("pending_http_scope", default=None)
_LOG = logging.getLogger(__name__)


def current() -> Scope | None:
    """Return the current boundary, including a stale or already-denied scope."""
    return _CURRENT.get()


@contextmanager
def restricted_scope() -> Iterator[Scope]:
    """Start with no grant, irrespective of the caller's enclosing context."""
    scope = Scope()
    token = _CURRENT.set(scope)
    try:
        yield scope
    finally:
        scope.live = False
        try:
            scope.lifetime.close()
        finally:
            _CURRENT.reset(token)


def note_denial() -> None:
    """Refuse the whole response even if a renderer catches the exception."""
    scope = current()
    if scope is not None and not scope.refused:
        scope.refused = True
        _LOG.warning("pending output read denied")


def bind_view(
    request: HttpRequest, callback: object, kwargs: Mapping[str, object]
) -> None:
    """Bind both the resolver identity and the exact installed callable."""
    scope = current()
    match = request.resolver_match
    if (
        scope is None
        or not scope.live
        or scope.refused
        or match is None
        or match.func is not callback
        or match.kwargs != kwargs
    ):
        return
    name = match.view_name
    if name == "analytics:reports" and (
        request.method != "POST"
        or request.POST.getlist("action")
        not in (["ask"], ["proposal"], ["accepted"], ["rejected"])
    ):
        # Metric queries, dashboards and saved reports are not review actions.
        return
    clinic = kwargs.get("clinic_id")
    if isinstance(clinic, UUID):
        path = _REVIEWS.get(name)
        if path is not None and callback is import_string(path):
            scope.access, scope.clinic = "review", clinic
        elif name == "ai:chart-assistant" and callback is import_string(
            "apps.ai.brief_views.chart_assistant"
        ):
            # This drawer is NOT an accept/reject screen. It can use the
            # bound input and original human sources, never a machine reply.
            scope.access, scope.clinic = "source", clinic
    elif name == "interop:management" and callback is import_string(
        "apps.interop.views.manage"
    ):
        # Only an archive with no pending origins can leave this request.
        scope.access = "sealed"


def refusal(request: HttpRequest) -> HttpResponse:
    """Return a private refusal without rendering or reflecting input."""
    response = (
        JsonResponse(
            {"code": "access_denied", "message_key": "api.error.access_denied"},
            status=403,
        )
        if request.path_info.startswith("/api/")
        else HttpResponse(status=403)
    )
    patch_cache_control(
        response, private=True, no_store=True, no_cache=True, must_revalidate=True
    )
    patch_vary_headers(response, ("Cookie", "HX-Request"))
    scope = current()
    if scope is not None:
        scope.denial = response
    return response


def guard_stream(request: HttpRequest, response: HttpResponseBase) -> None:
    """Reject arbitrary deferred application work before headers or bytes are sent."""
    if not isinstance(response, StreamingHttpResponse):
        return
    match = request.resolver_match
    if (
        match is None
        and request.path_info.startswith("/static/")
        and isinstance(response, FileResponse)
    ):
        return
    if (
        response.is_async
        and match is not None
        and match.view_name == "realtime-stream"
        and match.func is import_string("apps.realtime.views.stream_view")
    ):
        # Only the reviewed SSE transport streams; keep default denial around
        # every anext, including work in its async iterator after dispatch.
        content = response.streaming_content

        async def protected() -> AsyncIterator[bytes]:
            with restricted_scope():
                if hasattr(content, "__aiter__"):
                    async for chunk in content:
                        yield chunk

        response.streaming_content = protected()
        return
    note_denial()


@contextmanager
def preparation(clinic: UUID, operation: UUID, *, inference: bool) -> Iterator[None]:
    """Restrict adapter preparation to the governed inference input."""
    if current() is not None:
        # An inline adapter must never elevate a request to worker authority.
        yield
    else:
        with restricted_scope() as scope:
            if inference:
                scope.access, scope.clinic, scope.operation = (
                    "worker",
                    clinic,
                    operation,
                )
            yield


def guard_response[M](
    func: Callable[[M, HttpRequest], HttpResponseBase],
) -> Callable[[M, HttpRequest], HttpResponseBase]:
    """Enclose the downstream request and its rendering in an unprivileged scope."""

    @wraps(func)
    def wrapped(middleware: M, request: HttpRequest) -> HttpResponseBase:
        existing = current()
        if (
            existing is not None
            and existing.live
            and existing.request is not None
            and existing.request() is request
        ):
            return func(middleware, request)
        with restricted_scope() as scope:
            scope.request = weakref.ref(request)
            response = func(middleware, request)
            guard_stream(request, response)
            return (
                refusal(request)
                if scope.refused and response is not scope.denial
                else response
            )

    return wrapped
