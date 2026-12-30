"""One retry for a timed-out Binance read, never for an order (#1003).

Only the network is faked: requests, urllib3 and python-binance run for real, so the
error texts and the signing are the ones production sees.
"""

import importlib.util
import itertools
import logging
import time
import traceback
from urllib.parse import parse_qs, urlparse

import pytest
import requests
import urllib3

from tradeengine.exchange import binance_client
from tradeengine.exchange.binance_client import BinanceRestClient, redact_secrets


class _Network(requests.adapters.BaseAdapter):
    """Fails the first ``failures`` requests, then answers ``[]``."""

    def __init__(self, failures: int, error: type[Exception]) -> None:
        super().__init__()
        self.failures, self.error = failures, error
        self.sent: list[requests.PreparedRequest] = []

    def send(self, request, **kwargs):  # type: ignore[no-untyped-def]
        self.sent.append(request)
        if len(self.sent) <= self.failures:
            pool = urllib3.HTTPSConnectionPool("testnet.binancefuture.com", 443)
            cause = urllib3.exceptions.ConnectTimeoutError(None, "timed out")
            try:
                raise urllib3.exceptions.MaxRetryError(pool, request.path_url, cause)
            except urllib3.exceptions.MaxRetryError as error:
                raise self.error(error, request=request) from error
        response = requests.Response()
        response.status_code, response._content = 200, b"[]"
        response.request = request
        return response

    def close(self) -> None: ...


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    calls: list[float] = []
    monkeypatch.setattr(binance_client.time, "sleep", calls.append)
    return calls


def _client(
    failures: int = 1, error: type[Exception] = requests.ConnectTimeout
) -> tuple[BinanceRestClient, _Network]:
    client = BinanceRestClient("key", "secret", testnet=True, ping=False)
    network = _Network(failures, error)
    client.session.mount("https://", network)
    return client, network


READS = {
    "ping": lambda c: c.futures_ping(),
    "positionRisk": lambda c: c.futures_position_information(symbol="BTCUSDT"),
    "openOrders": lambda c: c.futures_get_open_orders(symbol="BTCUSDT"),
    "account": lambda c: c.futures_account(),
}
SENT_ONCE = {
    "place order": lambda c: c.futures_create_order(
        symbol="BTCUSDT", side="BUY", type="MARKET", quantity=1
    ),
    "cancel order": lambda c: c.futures_cancel_order(symbol="BTCUSDT", orderId=1),
    "cancel all": lambda c: c.futures_cancel_all_open_orders(symbol="BTCUSDT"),
    "place algo order": lambda c: c._request_futures_api(
        "post", "algoOrder", signed=True, data={"symbol": "BTCUSDT"}
    ),
    "cancel algo order": lambda c: c._request_futures_api(
        "delete", "algoOrder", signed=True, force_params=True, data={"algoId": 1}
    ),
    "leverage": lambda c: c.futures_change_leverage(symbol="BTCUSDT", leverage=2),
    # The path of a retried read, but not a GET.
    "post to a read path": lambda c: c._request_futures_api(
        "post", "account", signed=True, data={}
    ),
    "read one order": lambda c: c.futures_get_order(symbol="BTCUSDT", orderId=1),
    "spot ping": lambda c: c.ping(),
}


@pytest.mark.parametrize("error", [requests.ConnectTimeout, requests.ReadTimeout])
@pytest.mark.parametrize("name", READS)
def test_a_timed_out_read_is_sent_once_more(name, error, sleeps):
    client, network = _client(1, error)

    assert READS[name](client) == []
    assert [urlparse(r.url).path.rsplit("/", 1)[-1] for r in network.sent] == [name] * 2
    assert len(sleeps) == 1
    assert 0.2 <= sleeps[0] <= 0.5


def test_a_read_that_keeps_timing_out_fails_after_the_second_try(sleeps):
    client, network = _client(failures=9)

    with pytest.raises(requests.ConnectTimeout):
        client.futures_position_information()
    assert len(network.sent) == 2


@pytest.mark.parametrize("error", [requests.ConnectTimeout, requests.ReadTimeout])
@pytest.mark.parametrize("name", SENT_ONCE)
def test_everything_else_is_sent_exactly_once(name, error, sleeps):
    client, network = _client(1, error)

    with pytest.raises(error):
        SENT_ONCE[name](client)
    assert len(network.sent) == 1
    assert sleeps == []


def test_other_errors_are_not_retried(sleeps):
    client, network = _client(1, requests.ConnectionError)

    with pytest.raises(requests.ConnectionError):
        client.futures_position_information()
    assert len(network.sent) == 1


def test_the_retry_is_signed_again(monkeypatch, sleeps):
    client, network = _client()
    ticks = itertools.count(1_000)
    monkeypatch.setattr(time, "time", lambda: next(ticks))

    client.futures_position_information(symbol="BTCUSDT")

    first, second = (parse_qs(urlparse(r.url).query) for r in network.sent)
    assert int(second["timestamp"][0]) > int(first["timestamp"][0])
    assert first["signature"] != second["signature"]
    assert len(second["signature"]) == 1
    assert second["symbol"] == ["BTCUSDT"]


@pytest.mark.parametrize("name", ["positionRisk", "cancel algo order"])
def test_a_logged_error_has_no_signature(name, sleeps, caplog):
    client, network = _client(failures=9)
    try:
        {**READS, **SENT_ONCE}[name](client)
    except requests.ConnectTimeout as error:
        logging.getLogger("test").exception("Failed: %s", error)
        printed = "".join(traceback.format_exception(error))

    signature = parse_qs(urlparse(network.sent[-1].url).query)["signature"][0]
    for text in (caplog.text, printed):
        assert signature not in text
        assert "signature=" not in text
        assert "timestamp=" in text  # the rest of the URL is still there


def test_redaction_covers_the_api_key_and_keeps_the_rest():
    url = "/fapi/v1/x?apiKey=AAA&symbol=BTCUSDT&signature=BBB (Caused by X)"
    assert redact_secrets(url) == "/fapi/v1/x&symbol=BTCUSDT (Caused by X)"


def test_the_exchange_uses_this_client():
    # conftest replaces ``Client`` in the loaded module, so look at a fresh copy.
    from tradeengine.exchange import binance

    spec = importlib.util.spec_from_file_location("fresh_binance", binance.__file__)
    assert spec and spec.loader
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    assert fresh.Client is BinanceRestClient
