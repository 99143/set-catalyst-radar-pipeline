"""Pluggable MarketPriceAdapter implementations using throttled yfinance (.BK tickers)."""

from __future__ import annotations

import json
import logging
import time
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Callable, Sequence

from src.models import MarketSnapshot, normalize_symbol

logger = logging.getLogger(__name__)


def compute_snapshot_from_bars(
    symbol: str,
    closes: Sequence[float],
    volumes: Sequence[float],
    market_cap_mb: float | None = None,
) -> MarketSnapshot:
    """Compute EOD close, %1D, %5D, latest volume, and 5D volume ratio from OHLCV series."""
    clean_sym = normalize_symbol(symbol)
    if not clean_sym or not closes:
        return MarketSnapshot(symbol=clean_sym or str(symbol).upper())

    valid_closes = [float(c) for c in closes if c is not None and float(c) > 0]
    valid_volumes = [max(0.0, float(v)) for v in volumes if v is not None]
    if not valid_closes:
        return MarketSnapshot(symbol=clean_sym)

    latest_close = round(valid_closes[-1], 2)

    pct_1d: float | None = None
    if len(valid_closes) >= 2 and valid_closes[-2] > 0:
        pct_1d = round(((valid_closes[-1] - valid_closes[-2]) / valid_closes[-2]) * 100.0, 2)

    pct_5d: float | None = None
    if len(valid_closes) >= 2:
        # Compare latest close to close 5 trading sessions ago (index -6), or earliest available
        ref_idx = -6 if len(valid_closes) >= 6 else 0
        ref_close = valid_closes[ref_idx]
        if ref_close > 0:
            pct_5d = round(((valid_closes[-1] - ref_close) / ref_close) * 100.0, 2)

    latest_vol: int | None = None
    vol_ratio_5d: float | None = None
    if valid_volumes:
        latest_vol = int(round(valid_volumes[-1]))
        prev_window = valid_volumes[-6:-1] if len(valid_volumes) >= 2 else []
        if prev_window:
            avg_prev = sum(prev_window) / len(prev_window)
            if avg_prev > 0:
                vol_ratio_5d = round(valid_volumes[-1] / avg_prev, 2)

    return MarketSnapshot(
        symbol=clean_sym,
        close_price=latest_close,
        pct_change_1d=pct_1d,
        pct_change_5d=pct_5d,
        volume=latest_vol,
        vol_ratio_5d=vol_ratio_5d,
        market_cap_mb=round(market_cap_mb, 2) if market_cap_mb is not None else None,
    )


class MarketPriceAdapter(ABC):
    """Abstract base class for pluggable EOD market price & volume sources (Spec Section 1.1)."""

    @abstractmethod
    def fetch_snapshots(self, symbols: Sequence[str]) -> dict[str, MarketSnapshot]:
        """Return a mapping of normalized SET symbol -> MarketSnapshot."""


class FixturePriceAdapter(MarketPriceAdapter):
    """Offline fixture adapter for --dry-run and deterministic tests."""

    def __init__(self, fixture_path: Path | None = None) -> None:
        self.fixture_path = fixture_path or (
            Path(__file__).resolve().parent.parent / "fixtures" / "sample_data.json"
        )

    def fetch_snapshots(self, symbols: Sequence[str]) -> dict[str, MarketSnapshot]:
        raw = json.loads(self.fixture_path.read_text(encoding="utf-8"))
        store = raw.get("market_snapshots", {})
        snapshots: dict[str, MarketSnapshot] = {}
        for sym in symbols:
            clean = normalize_symbol(sym)
            if not clean:
                continue
            entry = store.get(clean)
            if isinstance(entry, dict):
                snapshots[clean] = MarketSnapshot(
                    symbol=clean,
                    close_price=entry.get("close_price"),
                    pct_change_1d=entry.get("pct_change_1d"),
                    pct_change_5d=entry.get("pct_change_5d"),
                    volume=entry.get("volume"),
                    vol_ratio_5d=entry.get("vol_ratio_5d"),
                    market_cap_mb=entry.get("market_cap_mb"),
                )
            else:
                snapshots[clean] = MarketSnapshot(symbol=clean)
        return snapshots


class YFinancePriceAdapter(MarketPriceAdapter):
    """Fetches Thai SET EOD OHLCV data via yfinance (.BK tickers) with throttling & 429 retry."""

    def __init__(
        self,
        sleep_seconds: float = 0.75,
        max_retries: int = 3,
        backoff_base: float = 2.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        ticker_fetcher: Callable[[str], tuple[list[float], list[float]]] | None = None,
    ) -> None:
        self.sleep_seconds = max(0.0, sleep_seconds)
        self.max_retries = max(1, max_retries)
        self.backoff_base = max(1.0, backoff_base)
        self._sleep = sleep_fn
        self._ticker_fetcher = ticker_fetcher

    def fetch_snapshots(self, symbols: Sequence[str]) -> dict[str, MarketSnapshot]:
        unique_symbols: list[str] = []
        for raw in symbols:
            clean = normalize_symbol(raw)
            if clean and clean not in unique_symbols:
                unique_symbols.append(clean)

        results: dict[str, MarketSnapshot] = {}
        for idx, sym in enumerate(unique_symbols):
            if idx > 0 and self.sleep_seconds > 0:
                self._sleep(self.sleep_seconds)
            results[sym] = self._fetch_single_with_retry(sym)
        return results

    def _fetch_single_with_retry(self, symbol: str) -> MarketSnapshot:
        bk_ticker = f"{symbol}.BK"
        for attempt in range(1, self.max_retries + 1):
            try:
                if self._ticker_fetcher is not None:
                    closes, volumes = self._ticker_fetcher(bk_ticker)
                else:
                    closes, volumes = self._fetch_via_yfinance(bk_ticker)
                return compute_snapshot_from_bars(symbol=symbol, closes=closes, volumes=volumes)
            except Exception as exc:  # noqa: BLE001 - yfinance raises varied HTTP/rate-limit errors
                msg = str(exc)
                is_rate_limit = "429" in msg or "too many requests" in msg.lower()
                if attempt < self.max_retries:
                    delay = (self.backoff_base ** attempt) * (2.0 if is_rate_limit else 1.0)
                    logger.warning(
                        "yfinance fetch failed for %s (attempt %d/%d): %s; retrying in %.1fs",
                        bk_ticker,
                        attempt,
                        self.max_retries,
                        exc,
                        delay,
                    )
                    self._sleep(delay)
                else:
                    logger.error(
                        "yfinance fetch exhausted retries for %s: %s; returning empty snapshot.",
                        bk_ticker,
                        exc,
                    )
        return MarketSnapshot(symbol=symbol)

    @staticmethod
    def _fetch_via_yfinance(bk_ticker: str) -> tuple[list[float], list[float]]:
        import yfinance as yf  # type: ignore[import-untyped]

        ticker = yf.Ticker(bk_ticker)
        hist = ticker.history(period="1mo", interval="1d", auto_adjust=False)
        if hist is None or hist.empty:
            return [], []
        closes = [float(x) for x in hist["Close"].dropna().tolist()]
        volumes = [float(x) for x in hist["Volume"].dropna().tolist()]
        return closes, volumes
