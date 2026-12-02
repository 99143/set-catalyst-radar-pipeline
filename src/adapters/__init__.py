"""Pluggable data-source adapters for SET Catalyst Radar."""

from src.adapters.market_price import (
    FixturePriceAdapter,
    MarketPriceAdapter,
    YFinancePriceAdapter,
    compute_snapshot_from_bars,
)
from src.adapters.news_source import (
    FixtureNewsAdapter,
    NewsSourceAdapter,
    SetNewsAdapter,
    SettradeRssAdapter,
    session_window_ict,
)

__all__ = [
    "NewsSourceAdapter",
    "SetNewsAdapter",
    "SettradeRssAdapter",
    "FixtureNewsAdapter",
    "session_window_ict",
    "MarketPriceAdapter",
    "YFinancePriceAdapter",
    "FixturePriceAdapter",
    "compute_snapshot_from_bars",
]
