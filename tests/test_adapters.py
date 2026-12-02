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
    ThaiStockRssNewsAdapter,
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


def test_thai_stock_rss_parser_extracts_tickers_and_filters_noise_and_window() -> None:
    from datetime import datetime, timedelta, timezone

    ict = timezone(timedelta(hours=7))
    win_end = datetime(2026, 12, 2, 9, 0, tzinfo=ict)
    win_start = win_end - timedelta(hours=48)

    xml_sample = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Thai Stock News</title>
      <item>
        <title>GUNKUL ผนึกสยามพิวรรธน์ Direct PPA 300 MW ต่อยอดโมเดล Solar-plus-Battery</title>
        <description>&lt;p&gt;คว้างานใหญ่ 300 MW&lt;/p&gt;</description>
        <link>https://www.mitihoon.com/2026/12/02/701624/</link>
        <pubDate>Wed, 02 Dec 2026 02:38:09 +0000</pubDate>
        <category>AI</category>
      </item>
      <item>
        <title>CFRESH–ASIAN–TFM สะเทือน! วิกฤตกุ้งไทยลาม หวั่นฉุดกำไรปี 70</title>
        <description>ผลกระทบกลุ่มส่งออก</description>
        <link>https://www.mitihoon.com/2026/12/02/701594/</link>
        <pubDate>Wed, 02 Dec 2026 02:04:17 +0000</pubDate>
      </item>
      <item>
        <title>‘ทีทีบี’ ซื้อหุ้นคืนครบ 3.5 หมื่นล้านบาท เร็วกว่าแผน 2 ปี</title>
        <description>โครงการซื้อหุ้นคืน</description>
        <link>https://hoonsmart.com/archives/451604</link>
        <pubDate>Tue, 01 Dec 2026 10:43:00 +0000</pubDate>
        <category>Breaking News</category>
        <category>TTB</category>
      </item>
      <item>
        <title>CGSI มอง SET ไซด์เวย์ รับหุ้น AI ฟื้น</title>
        <description>ภาพรวมตลาด</description>
        <link>https://www.kaohoon.com/news/886252</link>
        <pubDate>Wed, 02 Dec 2026 02:32:49 +0000</pubDate>
      </item>
      <item>
        <title>PTT ข่าวเก่าเกิน 48 ชั่วโมง</title>
        <description>ข่าวเก่า</description>
        <link>https://www.kaohoon.com/news/old</link>
        <pubDate>Sat, 28 Nov 2026 08:00:00 +0700</pubDate>
      </item>
    </channel></rss>
    """
    items = ThaiStockRssNewsAdapter.parse_rss_xml(
        xml_sample,
        source_label="Thai Stock RSS (test)",
        window_start=win_start,
        window_end=win_end,
    )
    symbols = [it.symbol for it in items]
    # GUNKUL (1), CFRESH + ASIAN (capped at 2 per headline), TTB (via category tag)
    # CGSI/SET/AI macro item must be skipped; old PTT item (>48h) must be skipped
    assert symbols == ["GUNKUL", "CFRESH", "ASIAN", "TTB"]
    assert items[0].summary_text == "คว้างานใหญ่ 300 MW"


def test_thai_stock_rss_rejects_xxe_doctype() -> None:
    malicious_xml = """<?xml version="1.0"?>
    <!DOCTYPE foo [ <!ENTITY xxe SYSTEM "file:///etc/passwd"> ]>
    <rss><channel><item><title>PTT &xxe;</title></item></channel></rss>
    """
    with pytest.raises(ValueError, match="Unsafe XML declaration"):
        ThaiStockRssNewsAdapter.parse_rss_xml(malicious_xml)


def test_set_news_adapter_falls_back_to_thai_stock_rss_on_403() -> None:
    mock_http = MagicMock(spec=requests.Session)

    blocked = MagicMock()
    blocked.status_code = 403
    blocked.headers = {"Content-Type": "text/html"}
    blocked.text = "Incapsula block"

    rss_ok = MagicMock()
    rss_ok.status_code = 200
    rss_ok.headers = {"Content-Type": "application/rss+xml; charset=UTF-8"}
    rss_ok.text = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Mitihoon</title>
      <item>
        <title>AMATA ยอดขายที่ดีดตัวพุ่ง กูรูคาดโตยาวถึงปี 70</title>
        <description>ยอดขายที่ดินนิคมฯ พุ่ง</description>
        <link>https://www.mitihoon.com/2026/12/02/701587/</link>
        <pubDate>Wed, 02 Dec 2026 01:57:43 +0000</pubDate>
      </item>
    </channel></rss>
    """

    mock_http.get.side_effect = [blocked, blocked, rss_ok]
    rss_adapter = ThaiStockRssNewsAdapter(
        rss_urls=["https://www.mitihoon.com/feed"],
        session_http=mock_http,
    )
    set_adapter = SetNewsAdapter(session_http=mock_http, fallback_adapter=rss_adapter)
    items = set_adapter.fetch_news(session="AM", target_date=date(2026, 12, 2))
    assert len(items) == 1
    assert items[0].symbol == "AMATA"
    assert items[0].source_url == "https://www.mitihoon.com/2026/12/02/701587/"
