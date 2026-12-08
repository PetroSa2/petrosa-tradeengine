"""Drawdown from the equity peak on the wallet basis (no unrealized P&L), exposed on /state.

Recorded rule 5 of PetroSa2/petrosa_k8s#1239 sets drawdown steps relative to the equity peak, not to the day's
realized loss (``global_drawdown_pct`` stays exactly as it is, a separate backstop). Equity here is the wallet
balance only (te#872), sampled every minute. The peak follows data-manager's rolling equity peak
(``/api/v1/risk/inputs``, ``peak_window_days``, default 7): it is seeded from it at startup and re-read every
``RESEED_SECONDS``, so it ages out. A wallet above that peak raises it locally until data-manager's window
catches up. The stored value is only the fallback when data-manager does not answer, and only inside the
window. This module only exposes the drawdown; the reduce and halt steps are applied in CIO.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)

COLLECTION = "risk_equity_peak"
SCOPE = {"scope": "tradeengine"}
SAMPLE_SECONDS = 60
#: A new high is saved at most this often (the peak can rise on every sample in a rally).
SAVE_MIN_SECONDS = 60
RISK_INPUTS_URL = "/api/v1/risk/inputs"
#: How often the peak is re-read from data-manager so an old peak ages out.
RESEED_SECONDS = 600
#: Used when data-manager does not state ``peak_window_days`` (its own default).
DEFAULT_PEAK_WINDOW_DAYS = 7


def _within_window(peak_at: Any, days: int) -> bool:
    """True when ``peak_at`` parses and is at most ``days`` old. Unparsable counts as expired."""
    if not isinstance(peak_at, str):
        return False
    try:
        at = datetime.fromisoformat(peak_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return datetime.now(UTC) - at <= timedelta(days=days)


def window_days_from_risk_inputs(body: Any) -> int:
    equity = body.get("equity") if isinstance(body, dict) else None
    days = equity.get("peak_window_days") if isinstance(equity, dict) else None
    return (
        days
        if isinstance(days, int) and not isinstance(days, bool) and days > 0
        else DEFAULT_PEAK_WINDOW_DAYS
    )


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if number > 0 else None


def confirmed_no_history(body: Any) -> bool:
    """#839: data-manager answered that the ledger has no wallet days at all (not an error, not a gap)."""
    if not isinstance(body, dict):
        return False
    equity = body.get("equity")
    return (
        isinstance(equity, dict)
        and "error" not in equity
        and equity.get("available") is not False
        and equity.get("days") == 0
        and _number(equity.get("peak")) is None
    )


def peak_from_risk_inputs(body: Any) -> tuple[float, str | None] | None:
    """The equity peak (and its time) in a ``/api/v1/risk/inputs`` response, when it has one.

    Accepts ``{"equity": {"peak": <number>, "peak_at": <iso>}}`` and the flat
    ``{"equity_peak": <number>, "peak_at": <iso>}``.
    """
    if not isinstance(body, dict):
        return None
    equity = body.get("equity")
    source = equity if isinstance(equity, dict) else body
    peak = _number(source.get("peak", source.get("equity_peak")))
    if peak is None:
        return None
    at = source.get("peak_at")
    return peak, at if isinstance(at, str) else None


class EquityPeakTracker:
    """Tracks equity (wallet balance, no unrealized P&L), its windowed peak and the drawdown from it."""

    def __init__(
        self,
        client: Any = None,
        exchange: Any = None,
        position_manager: Any = None,
        clock: Any = time.monotonic,
    ) -> None:
        self.client = client
        self.exchange = exchange
        self.position_manager = position_manager
        self._clock = clock
        self.equity_now: float | None = None
        self.equity_peak: float | None = None
        self.peak_at: str | None = None
        self.as_of: str | None = None
        self._last_save: float | None = None
        self._last_reseed: float | None = None
        self.peak_window_days = DEFAULT_PEAK_WINDOW_DAYS
        self._unsaved = False
        # #839: until a source answers, the peak is unknown and so is the drawdown (never 0).
        self.seeded = False
        #: risk_inputs | stored | wallet_high | first_sample_fallback (labelled: confirmed empty history only)
        self.peak_source: str | None = None
        self._first_sample_allowed = False

    def configure(self, client: Any, exchange: Any, position_manager: Any) -> None:
        self.client = client
        self.exchange = exchange
        self.position_manager = position_manager

    # -- persistence -------------------------------------------------------------------------------
    async def seed(self) -> bool:
        """Start from data-manager's windowed equity peak; the stored value only if it does not answer.

        #839: returns whether the tracker is seeded. With neither source answering, the peak stays
        unknown (``from_peak_pct`` None, never 0) and ``sample`` retries. Only a confirmed empty
        history (data-manager answers with no ledger days and the store answers with no row) lets
        the first sample start the peak, as a labelled fallback.
        """
        candidates: list[tuple[float, str | None, str]] = []
        dm_empty = store_empty = False
        try:
            body = await self.client.request("GET", RISK_INPUTS_URL)
            found = peak_from_risk_inputs(body)
            self.peak_window_days = window_days_from_risk_inputs(body)
            self._last_reseed = self._clock()
            if found:
                candidates.append((found[0], found[1], "risk_inputs"))
            dm_empty = confirmed_no_history(body)
        except Exception as exc:
            logger.info("No equity peak from %s (%s)", RISK_INPUTS_URL, exc)
        try:
            stored = await self.client.query(
                database="mongodb", collection=COLLECTION, filter=SCOPE, limit=1
            )
            rows = stored.get("data") or []
            if rows:
                peak = _number(rows[0].get("equity_peak"))
                # A stored peak may hold old unrealized P&L, so it counts only inside the window. With a
                # data-manager peak it counts only when saved as a wallet high (an in-window high a
                # restart must not lose); unlabelled rows are the fallback when data-manager has none.
                row_source = rows[0].get("peak_source")
                if (
                    peak is not None
                    and (not candidates or row_source == "wallet_high")
                    and _within_window(rows[0].get("peak_at"), self.peak_window_days)
                ):
                    label = "wallet_high" if row_source == "wallet_high" else "stored"
                    candidates.append((peak, rows[0].get("peak_at"), label))
            else:
                store_empty = True
        except Exception as exc:
            logger.warning("Could not read the stored equity peak: %s", exc)
        if candidates:
            self.equity_peak, self.peak_at, self.peak_source = max(
                candidates, key=lambda c: c[0]
            )
            self.seeded = True
            logger.info("Equity peak seeded at %s (%s)", self.equity_peak, self.peak_at)
            # A data-manager seed replaces the stored value with the first new sample.
            self._unsaved = self.peak_source == "risk_inputs"
        elif dm_empty and store_empty:
            self._first_sample_allowed = True
            logger.warning(
                "EQUITY_PEAK_FALLBACK: data-manager reports no ledger history and no peak is stored; "
                "the first equity sample starts the peak (labelled first_sample_fallback)"
            )
        else:
            logger.warning(
                "EQUITY_PEAK_UNSEEDED: no equity peak from data-manager or the store; the drawdown "
                "is reported unknown until a source answers (retrying each sample)"
            )
        return self.seeded or self._first_sample_allowed

    async def _reseed(self) -> None:
        """Re-read data-manager's windowed peak so an old peak ages out. A failed read changes nothing."""
        self._last_reseed = self._clock()
        try:
            body = await self.client.request("GET", RISK_INPUTS_URL)
        except Exception as exc:
            logger.info("Equity peak re-seed failed (%s)", exc)
            return
        found = peak_from_risk_inputs(body)
        if not found:
            return
        self.peak_window_days = window_days_from_risk_inputs(body)
        peak, at = found
        # A wallet high newer than data-manager's last close stays until the window moves past it.
        if (
            self.equity_peak is not None
            and self.peak_source == "wallet_high"
            and self.equity_peak > peak
            and _within_window(self.peak_at, self.peak_window_days)
        ):
            return
        # CIO keys its halt lifecycle on peak_at: keep it while the peak value is the same.
        if peak != self.equity_peak:
            logger.info(
                "Equity peak re-seeded %s -> %s (%s)", self.equity_peak, peak, at
            )
            self.equity_peak, self.peak_at, self.peak_source = peak, at, "risk_inputs"
            self._unsaved = True

    async def _save(self) -> None:
        now = self._clock()
        if self._last_save is not None and now - self._last_save < SAVE_MIN_SECONDS:
            return
        self._last_save = now
        try:
            await self.client.upsert_one(
                database="mongodb",
                collection=COLLECTION,
                filter=SCOPE,
                record={
                    **SCOPE,
                    "equity_peak": self.equity_peak,
                    "peak_at": self.peak_at,
                    "peak_source": self.peak_source,
                    "updated_at": datetime.now(UTC).isoformat(),
                },
            )
            self._unsaved = False
        except Exception as exc:
            self._unsaved = True
            logger.warning("Could not persist the equity peak: %s", exc)

    # -- sampling ----------------------------------------------------------------------------------
    async def sample(self) -> bool:
        """One equity sample: the wallet balance only (te#872). A failure keeps the last value."""
        try:
            account = await self.exchange.get_account_info()
            wallet = float(account["total_wallet_balance"])
        except Exception as exc:
            logger.warning("Equity sample failed: %s", exc)
            return False
        self.equity_now = wallet
        self.as_of = datetime.now(UTC).isoformat()
        if not self.seeded and not self._first_sample_allowed:
            await self.seed()
        if not self.seeded and not self._first_sample_allowed:
            return True  # equity known, peak unknown: the drawdown stays None
        if (
            self.peak_source != "first_sample_fallback"
            and self._clock() - (self._last_reseed or 0.0) >= RESEED_SECONDS
        ):
            await self._reseed()
        if self.equity_peak is None:
            self.peak_source = "first_sample_fallback"
            self.seeded = True
        if self.equity_peak is None or self.equity_now > self.equity_peak:
            self.equity_peak = self.equity_now
            self.peak_at = self.as_of
            if self.peak_source != "first_sample_fallback":
                self.peak_source = "wallet_high"
            self._unsaved = True
        if self._unsaved:
            await self._save()
        return True

    async def run(self, interval_seconds: float = SAMPLE_SECONDS) -> None:
        """Seed, then sample every ``interval_seconds`` until cancelled."""
        await self.seed()
        while True:
            await self.sample()
            await asyncio.sleep(interval_seconds)

    # -- /state ------------------------------------------------------------------------------------
    def state(self) -> dict[str, Any]:
        """``/state`` ``drawdown``: equity, peak, drawdown from the peak and net notional over equity."""
        now, peak = self.equity_now, self.equity_peak
        from_peak = (
            max(0.0, (peak - now) / peak)
            if self.seeded and now is not None and peak
            else None
        )
        net_ratio = None
        if now and now > 0 and self.position_manager is not None:
            try:
                net_ratio = self.position_manager.get_notional_summary()[1] / now
            except Exception as exc:
                logger.warning("Net notional unavailable: %s", exc)
        return {
            "equity_now": now,
            "equity_peak": peak,
            "peak_at": self.peak_at,
            "from_peak_pct": from_peak,
            "net_notional_ratio": net_ratio,
            "as_of": self.as_of,
            "seeded": self.seeded,
            "peak_source": self.peak_source,
        }


equity_peak_tracker = EquityPeakTracker()
