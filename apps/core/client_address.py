"""Client identity for anonymous rate limits behind a trusted reverse proxy."""

from __future__ import annotations

import ipaddress
from typing import TYPE_CHECKING

from django.conf import settings

if TYPE_CHECKING:
    from django.http import HttpRequest


def client_address(request: HttpRequest) -> str:
    """Return the client address, honouring ``X-Real-IP`` only from a trusted hop.

    The direct peer (``REMOTE_ADDR``) is the identity unless it falls inside
    ``CLINIC_TRUSTED_PROXY_NETWORKS``; only then does the proxy-set
    ``X-Real-IP`` name the client. A client-supplied header from any other
    peer, or a malformed value, is ignored.
    """
    peer = str(request.META.get("REMOTE_ADDR") or "")
    try:
        peer_ip = ipaddress.ip_address(peer)
    except ValueError:
        return peer
    trusted = settings.CLINIC_TRUSTED_PROXY_NETWORKS
    if not any(peer_ip in ipaddress.ip_network(network) for network in trusted):
        return peer
    forwarded = str(request.META.get("HTTP_X_REAL_IP") or "").strip()
    try:
        return str(ipaddress.ip_address(forwarded))
    except ValueError:
        return peer
