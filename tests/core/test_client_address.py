"""Client identity honours X-Real-IP only from a configured proxy hop."""

from __future__ import annotations

import pytest
from apps.core.client_address import client_address
from config.settings.contracts import resolve_trusted_proxy_networks
from django.core.exceptions import ImproperlyConfigured
from django.test import RequestFactory, override_settings


def _address(**meta: str) -> str:
    request = RequestFactory().get("/")
    request.META.pop("REMOTE_ADDR", None)
    request.META.update(meta)
    return client_address(request)


def test_direct_peer_is_the_client_when_no_proxy_is_trusted() -> None:
    with override_settings(CLINIC_TRUSTED_PROXY_NETWORKS=()):
        assert (
            _address(REMOTE_ADDR="10.0.0.5", HTTP_X_REAL_IP="203.0.113.7") == "10.0.0.5"
        )


@override_settings(CLINIC_TRUSTED_PROXY_NETWORKS=("10.0.0.0/8", "fd00::/8"))
def test_trusted_hop_names_the_client() -> None:
    assert (
        _address(REMOTE_ADDR="10.0.0.5", HTTP_X_REAL_IP="203.0.113.7") == "203.0.113.7"
    )
    assert (
        _address(REMOTE_ADDR="fd00::5", HTTP_X_REAL_IP="2001:db8::0:1") == "2001:db8::1"
    )


@override_settings(CLINIC_TRUSTED_PROXY_NETWORKS=("10.0.0.0/8",))
def test_untrusted_or_malformed_headers_fall_back_to_the_peer() -> None:
    assert (
        _address(REMOTE_ADDR="198.51.100.4", HTTP_X_REAL_IP="203.0.113.7")
        == "198.51.100.4"
    )
    assert _address(REMOTE_ADDR="10.0.0.5", HTTP_X_REAL_IP="not-an-ip") == "10.0.0.5"
    assert (
        _address(REMOTE_ADDR="10.0.0.5", HTTP_X_REAL_IP="203.0.113.7, 10.0.0.9")
        == "10.0.0.5"
    )
    assert _address(REMOTE_ADDR="10.0.0.5") == "10.0.0.5"
    assert _address(REMOTE_ADDR="", HTTP_X_REAL_IP="203.0.113.7") == ""


def test_trusted_proxy_networks_parse_or_fail_closed() -> None:
    assert resolve_trusted_proxy_networks({}) == ()
    assert resolve_trusted_proxy_networks(
        {"CLINIC_TRUSTED_PROXY_NETWORKS": " 10.1.2.3/8 , 172.18.0.2 "}
    ) == ("10.0.0.0/8", "172.18.0.2/32")
    with pytest.raises(ImproperlyConfigured):
        resolve_trusted_proxy_networks(
            {"CLINIC_TRUSTED_PROXY_NETWORKS": "10.0.0.0/8,x"}
        )
