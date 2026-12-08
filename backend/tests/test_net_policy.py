import pytest

from app.core.errors import EgressPolicyViolation
from app.core.net_policy import assert_public_request


def test_public_allowlisted_get_is_allowed() -> None:
    assert_public_request(
        "GET",
        "https://api.binance.com/api/v3/time",
        {},
    )


@pytest.mark.parametrize(
    ("method", "url", "headers"),
    [
        (
            "POST",
            "https://api.binance.com/api/v3/time",
            {},
        ),
        (
            "GET",
            "https://example.com/",
            {},
        ),
        (
            "GET",
            "https://api.binance.com/api/v3/order",
            {},
        ),
        (
            "GET",
            "https://api.binance.com/api/v3/time",
            {"X-MBX-APIKEY": "secret"},
        ),
        (
            "GET",
            "https://api.binance.com/api/v3/time?signature=x",
            {},
        ),
    ],
)
def test_private_or_unlisted_requests_are_denied(
    method,
    url,
    headers,
) -> None:
    with pytest.raises(EgressPolicyViolation):
        assert_public_request(method, url, headers)
