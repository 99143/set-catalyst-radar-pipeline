"""Unit tests for NewsSourceAdapter and MarketPriceAdapter implementations."""

from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock

import pytest
import requests

from src.adapters.market_price import YFinancePriceAdapter, compute_snapshot_from_bars
from src.adapters.news_source import (
    FixtureNewsAdapter,
    SetNewsAdapter,
    SettradeRssAdapter,
    session_window_ict,
)


def test_session_window_ict_am_and_pm() -> None:
    target = date(2026, 12, 1)
    am_start, am_end = session_window_ict("AM", target)
    assert am_start.isoformat() == "2026-11-30T17:00:00+07:00"
    assert am_end.isoformat() == "2026-12-01T09:00:00+07:00"

    pm_start, pm_end = session_window_ict("PM", target)
    assert pm_start.isoformat() == "2026-12-01T09:00:00+07:00"
    assert pm_end.isoformat() == "2026-12-01T17:30:00+07:00"

    with pytest.raises(ValueError):
        session_window_ict("NOON", target)


def test_set_news_adapter_parses_json_and_filters_window() -> None:
    mock_http = MagicMock(spec=requests.Session)
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.headers = {"Content-Type": "application/json; charset=utf-8"}
    mock_resp.json.return_value = {
        "newsInfoList": [
            {
                "symbol": "ADVANC",
                "headline": "สรุปผลการดำเนินงาน (F45) กำไรโต +35% YoY",
                "datetime": "2026-12-01T08:10:00+07:00",
                "url": "/th/market/news-and-alert/newsdetails?id=101",
                "pdfUrl": "/dat/mds_news/news/101.pdf",
                "source": "SET",
            },
            {
                "symbol": "OLDCO",
                "headline": "Out-of-window old news",
                "datetime": "2026-11-28T10:00:00+07:00",
                "url": "/th/market/news-and-alert/newsdetails?id=99",
            },
        ]
    }
    mock_http.get.return_value = mock_resp

    adapter = SetNewsAdapter(session_http=mock_http)
    items = adapter.fetch_news(session="AM", target_date=date(2026, 12, 1))
    assert len(items) == 1
    assert items[0].symbol == "ADVANC"
    assert items[0].source_url == "https://www.set.or.th/th/market/news-and-alert/newsdetails?id=101"
    assert items[0].pdf_url == "https://www.set.or.th/dat/mds_news/news/101.pdf"


def test_set_news_adapter_graceful_fallback_on_403_block() -> None:
    mock_http = MagicMock(spec=requests.Session)
    blocked = MagicMock()
    blocked.status_code = 403
    blocked.headers = {"Content-Type": "text/html"}
    blocked.text = "Access Denied"
    mock_http.get.return_value = blocked

    # Without fallback -> empty list, no crash
    adapter_no_fb = SetNewsAdapter(session_http=mock_http)
    assert adapter_no_fb.fetch_news("AM", date(2026, 12, 1)) == []

    # With fallback -> fixture items
    adapter_with_fb = SetNewsAdapter(session_http=mock_http, fallback_adapter=FixtureNewsAdapter())
    items = adapter_with_fb.fetch_news("AM", date(2026, 12, 1))
    assert len(items) >= 5


def test_settrade_rss_xml_parser() -> None:
    xml_sample = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Settrade IAA</title>
      <item>
        <title>DELTA: บทวิเคราะห์คาดกำไร Q4 เติบโตโดดเด่น</title>
        <description>เป้าหมาย 135 บาท</description>
        <link>https://www.settrade.com/th/research/iaa/delta</link>
        <pubDate>Tue, 01 Dec 2026 08:20:00 +0700</pubDate>
      </item>
    </channel></rss>
    """
    items = SettradeRssAdapter.parse_rss_xml(xml_sample)
    assert len(items) == 1
    assert items[0].symbol == "DELTA"
    assert items[0].source_url == "https://www.settrade.com/th/research/iaa/delta"


def test_compute_snapshot_from_bars_math() -> None:
    # 6 days of closes: 10.0 -> 12.0 (+20% 5D), prev close 11.0 -> 12.0 (+9.09% 1D)
    closes = [10.0, 10.2, 10.5, 10.8, 11.0, 12.0]
    # Prev 5 volumes avg = 1,000,000; latest volume = 2,500,000 -> vol_ratio_5d = 2.5
    volumes = [1_000_000, 1_000_000, 1_000_000, 1_000_000, 1_000_000, 2_500_000]
    snap = compute_snapshot_from_bars("advanc.bk", closes, volumes)
    assert snap.symbol == "ADVANC"
    assert snap.close_price == 12.0
    assert snap.pct_change_1d == 9.09
    assert snap.pct_change_5d == 20.0
    assert snap.volume == 2_500_000
    assert snap.vol_ratio_5d == 2.5


def test_yfinance_adapter_throttling_and_429_retry() -> None:
    sleeps: list[float] = []
    calls: dict[str, int] = {}

    def fake_fetcher(bk_ticker: str) -> tuple[list[float], list[float]]:
        calls[bk_ticker] = calls.get(bk_ticker, 0) + 1
        if bk_ticker == "AOT.BK" and calls[bk_ticker] == 1:
            raise RuntimeError("HTTP 429 Too Many Requests")
        return [50.0, 51.0, 52.0, 53.0, 54.0, 55.0], [100, 100, 100, 100, 100, 200]

    adapter = YFinancePriceAdapter(
        sleep_seconds=0.5,
        max_retries=3,
        backoff_base=2.0,
        sleep_fn=sleeps.append,
        ticker_fetcher=fake_fetcher,
    )
    snaps = adapter.fetch_snapshots(["AOT", "PTT"])
    assert set(snaps.keys()) == {"AOT", "PTT"}
    assert snaps["AOT"].close_price == 55.0
    assert calls["AOT.BK"] == 2
    assert calls["PTT.BK"] == 1
    # Must include 429 backoff (4.0s) and inter-ticker throttle (0.5s)
    assert 4.0 in sleeps
    assert 0.5 in sleeps
