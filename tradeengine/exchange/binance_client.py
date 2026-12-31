"""Binance REST client: one retry for a few reads, no signature in error texts (#1003)."""

import logging
import random
import re
import time
from typing import Any

import requests
from binance.client import Client

logger = logging.getLogger(__name__)

# Reads that may be sent a second time. Everything else is sent once: after a timeout
# nobody knows whether Binance accepted an order, so a second one could trade twice.
# Only futures URLs match. The spot ping in Client.__init__ runs on the event loop.
_RETRYABLE_READ = re.compile(r"/fapi/v\d+/(?:ping|positionRisk|openOrders|account)$")
_RETRY_DELAY_SECONDS = (0.2, 0.5)

_SECRET_PARAM = re.compile(r"[?&]?\b(?:signature|api_?key)=[^&\s'\")]*", re.IGNORECASE)


def redact_secrets(text: str) -> str:
    """``text`` without its ``signature`` and ``apiKey`` URL parameters."""
    return _SECRET_PARAM.sub("", text)


class BinanceRestClient(Client):
    """``Client`` with the retry and the redaction. Every REST call passes ``_request``."""

    def _request(
        self,
        method: str,
        uri: str,
        signed: bool,
        force_params: bool = False,
        **kwargs: Any,
    ) -> Any:
        if method.lower() == "get" and _RETRYABLE_READ.search(uri):
            # The library adds timestamp and signature to ``data``, so the first
            # attempt gets a copy and the second one is signed again.
            first = dict(kwargs)
            if isinstance(first.get("data"), dict):
                first["data"] = dict(first["data"])
            try:
                return self._send(method, uri, signed, force_params, **first)
            except requests.Timeout as error:
                delay = random.uniform(*_RETRY_DELAY_SECONDS)
                logger.warning(
                    "Binance read %s timed out (%s), retrying once in %.0f ms",
                    uri.rsplit("/", 1)[-1],
                    type(error).__name__,
                    delay * 1000,
                )
            time.sleep(delay)
        return self._send(method, uri, signed, force_params, **kwargs)

    def _send(
        self, method: str, uri: str, signed: bool, force_params: bool, **kwargs: Any
    ) -> Any:
        try:
            return super()._request(method, uri, signed, force_params, **kwargs)
        except requests.RequestException as error:
            clean = _scrubbed(error)
        # Raised outside the handler: the urllib3 errors behind the original carry the
        # URL too, and a logged traceback would print them.
        raise clean


def _clean_arg(arg: Any) -> Any:
    text = str(arg)
    clean = redact_secrets(text)
    return arg if clean == text else clean


def _scrubbed(error: requests.RequestException) -> requests.RequestException:
    """The same exception object (same type, same constructor needs) with clean text.

    Nothing is rebuilt, so types such as the Requests JSONDecodeError (which needs
    msg, doc and pos) keep working. It never raises: on a surprise the error is returned as is.
    """
    try:
        # An arg may be another exception (urllib3 MaxRetryError): its text has the URL.
        error.args = tuple(_clean_arg(a) for a in error.args)
        for name in ("msg", "doc"):  # JSONDecodeError keeps its parts as attributes
            value = getattr(error, name, None)
            if isinstance(value, str):
                setattr(error, name, redact_secrets(value))
        error.__cause__ = None
        error.__context__ = None
    except Exception:  # noqa: BLE001 - the redactor must never mask the real failure
        pass
    return error
