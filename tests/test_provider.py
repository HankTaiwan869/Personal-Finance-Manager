from datetime import date
from decimal import Decimal

import httpx
import pytest

from financial_hub.exceptions import ProviderError, RateLimitError
from financial_hub.providers.finmind import FinMindProvider


def test_finmind_parses_latest_positive_quote():
    def handler(request):
        return httpx.Response(
            200,
            json={
                "status": 200,
                "data": [
                    {"date": "2025-01-02", "close": 10},
                    {"date": "2025-01-03", "close": 11.5},
                ],
            },
        )

    provider = FinMindProvider("secret", transport=httpx.MockTransport(handler))
    quote = provider.latest_quote("2330", date(2025, 1, 1))
    assert quote.close == Decimal("11.50")
    assert type(quote.close) is Decimal
    assert quote.market_date == date(2025, 1, 3)


def test_finmind_only_uses_closes_through_the_requested_date():
    def handler(request):
        assert request.url.params["start_date"] == "2022-12-26"
        assert request.url.params["end_date"] == "2022-12-31"
        return httpx.Response(
            200,
            json={
                "status": 200,
                "data": [
                    {"date": "2022-12-30", "close": 448.5},
                    {"date": "2023-01-03", "close": 453},
                    {"date": "2022-12-29", "close": 446},
                    {"date": "2022-12-31", "close": 0},
                ],
            },
        )

    provider = FinMindProvider("", transport=httpx.MockTransport(handler))
    quote = provider.latest_quote(
        "2330", date(2022, 12, 26), end_date=date(2022, 12, 31)
    )
    assert quote.market_date == date(2022, 12, 30)
    assert quote.close == Decimal("448.50")


def test_provider_redacts_token_and_normalizes_rate_limit():
    token = "do-not-leak"

    def failed(request):
        raise httpx.ConnectError(f"bad token {token}", request=request)

    with pytest.raises(ProviderError) as caught:
        FinMindProvider(token, transport=httpx.MockTransport(failed)).security_master()
    assert token not in str(caught.value)
    provider = FinMindProvider(
        token, transport=httpx.MockTransport(lambda request: httpx.Response(429))
    )
    with pytest.raises(RateLimitError):
        provider.security_master()
