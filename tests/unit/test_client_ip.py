from types import SimpleNamespace

import pytest
from starlette.requests import Request

from app.core.rate_limit import RateLimitRule, client_ip


def _request(*, hops: int, forwarded: str | None, peer: str = "10.0.0.5") -> Request:
    headers = [(b"x-forwarded-for", forwarded.encode())] if forwarded is not None else []
    app = SimpleNamespace(state=SimpleNamespace(settings=SimpleNamespace(TRUSTED_PROXY_HOPS=hops)))
    scope = {"type": "http", "headers": headers, "client": (peer, 12345), "app": app}
    return Request(scope)


def test_without_trusted_proxies_the_peer_address_is_used() -> None:
    assert client_ip(_request(hops=0, forwarded="1.2.3.4")) == "10.0.0.5"


def test_behind_one_proxy_the_last_forwarded_hop_is_the_client() -> None:
    assert client_ip(_request(hops=1, forwarded="203.0.113.9")) == "203.0.113.9"


def test_spoofed_leading_entries_are_ignored() -> None:
    # A client can prepend anything; only the entry appended by our proxy is trusted.
    request = _request(hops=1, forwarded="6.6.6.6, 203.0.113.9")
    assert client_ip(request) == "203.0.113.9"


def test_missing_header_falls_back_to_peer() -> None:
    assert client_ip(_request(hops=1, forwarded=None)) == "10.0.0.5"


@pytest.mark.parametrize(("limit", "period"), [(0, 60), (5, 0), (-1, 10)])
def test_invalid_rules_are_rejected(limit: int, period: float) -> None:
    with pytest.raises(ValueError, match="limit"):
        RateLimitRule(limit, period)
