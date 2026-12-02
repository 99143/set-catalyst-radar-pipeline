"""Pluggable NewsSourceAdapter implementations for SET corporate news & Settrade RSS."""

from __future__ import annotations

import json
import logging
import re
import xml.etree.ElementTree as ET
from abc import ABC, abstractmethod
from datetime import date, datetime, time, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import requests

from src.models import ALLOWED_SESSIONS, NewsItem, normalize_symbol, sanitize_http_url

logger = logging.getLogger(__name__)

ICT_TZ = timezone(timedelta(hours=7))

_DEFAULT_HEADERS: dict[str, str] = {
    "User-Agent": (
        "SET-Catalyst-Radar-Personal/1.0 "
        "(Personal non-commercial investor tool; polite 2x/day batch)"
    ),
    "Accept": "application/json, text/html, application/xml;q=0.9, */*;q=0.8",
    "Accept-Language": "th-TH,th;q=0.9,en;q=0.8",
}

_SYMBOL_BRACKET_RE = re.compile(r"\b([A-Z0-9]{2,10}(?:-[A-Z0-9]{1,4})?)\b")
_STRICT_TICKER_RE = re.compile(r"(?<![A-Za-z0-9])([A-Z][A-Z0-9]{1,9})(?![A-Za-z0-9])")

# Default public Thai stock news RSS 2.0 feeds accessible without WAF/login
DEFAULT_THAI_STOCK_RSS_URLS: tuple[str, ...] = (
    "https://www.mitihoon.com/feed",
    "https://hoonsmart.com/feed",
    "https://www.kaohoon.com/feed",
)

# Max RSS XML payload size (2 MB) to guard against memory exhaustion
_MAX_RSS_BYTES = 2 * 1024 * 1024

# Common non-ticker uppercase acronyms/brokers/macro terms appearing in Thai stock headlines
_NON_TICKER_TOKENS: frozenset[str] = frozenset(
    {
        # Market & financial acronyms
        "SET", "MAI", "SET50", "SET100", "SSET", "SETHD", "TFEX", "NVDR", "IPO", "ETF",
        "DR", "DRX", "DW", "REIT", "IFF", "PF", "ESG", "CG", "AGM", "EGM", "F45", "MDA",
        "XD", "XM", "XR", "XW", "XI", "XT", "XA", "XE", "XN", "XB", "SP", "NP", "NC",
        "CB", "CS", "CC", "CF", "T1", "T2", "T3", "H", "C", "RO", "PP", "PO", "ESOP",
        "EPS", "PE", "PBV", "ROE", "ROA", "EBITDA", "EBIT", "GPM", "NPM", "NAV", "AUM",
        "NPL", "NIM", "CASA", "CAR", "LTV", "YOY", "QOQ", "MOM", "YTD", "EOD", "VWAP",
        "Q1", "Q2", "Q3", "Q4", "H1", "H2", "FY", "1H", "2H", "9M", "6M", "3M", "12M",
        # Macro / currencies / commodities / tech buzzwords
        "AI", "EV", "IT", "ICT", "IOT", "ESG", "GDP", "CPI", "PCE", "PMI", "NFP", "VIX",
        "FED", "FOMC", "ECB", "BOJ", "BOE", "PBOC", "BOT", "SEC", "IMF", "OPEC", "WTO",
        "USD", "THB", "EUR", "JPY", "CNY", "GBP", "HKD", "SGD", "AUD", "WTI", "LNG",
        "BTC", "ETH", "MW", "GW", "KW", "PPA", "COD", "EPC", "OEM", "ODM", "B2B", "B2C",
        "CEO", "CFO", "COO", "CTO", "CIO", "PR", "IR", "HR", "CSR", "API", "APP", "RSS",
        "PDF", "URL", "HTTP", "HTTPS", "HTML", "XML", "JSON", "NEWS", "LIVE", "TOP",
        "US", "USA", "UK", "EU", "CN", "JP", "TH", "SG", "HK", "CLMV", "ASEAN", "EEC",
        "CHATGPT", "GEMINI", "GPT", "LLM", "CLOUD", "DATA", "TECH", "DIGITAL", "GREEN",
        # Broker & media abbreviations frequently appearing in headlines/categories
        "CGSI", "CGS", "CIMB", "KGI", "FSS", "KSS", "ASPS", "YUANTA", "CNS", "DBS", "BLS", "DAOL",
        "PI", "MST", "LHS", "TRINITY", "GLOBLEX", "UOBKH", "INVX", "SCBS", "KS", "TISCOSEC",
        "KKPS", "KTBST", "TNS", "MAYBANK", "PHATRA", "FINANSIA", "ASIAPLUS",
        "KTX", "BEYOND", "NOMURA", "JPM", "MS", "GS", "UBS", "CITI", "HSBC", "BAML",
        "CARDX", "DAP", "FINNET", "IAA", "SAA", "FETCO", "TFPA", "THAIBMA", "NDID",
        "KAOHOON", "HOONSMART", "MITIHOON", "THUNHOON", "INFOQUEST", "SETTRADE",
        "EFIN", "EFINANCETHAI", "BLOOMBERG", "REUTERS", "CNBC", "WSJ", "FT",
        "BREAKING", "EXCLUSIVE", "HOT", "UPDATE", "TODAY", "SPECIAL", "REPORT",
    }
)


def _extract_thai_stock_symbols(title: str, categories: list[str] | None = None) -> list[str]:
    """Extract plausible SET/mai ticker symbols from a Thai news title and RSS categories."""
    found: list[str] = []
    seen: set[str] = set()

    def _collect(text: str) -> None:
        # Normalize Unicode dashes so patterns like "CFRESH–ASIAN–TFM" or "DELTA-GULF" split cleanly
        normalized = re.sub(r"[–—/|,():\[\]\"'“”‘’]+", " ", text)
        for token in _STRICT_TICKER_RE.findall(normalized):
            if token in _NON_TICKER_TOKENS:
                continue
            # Reject pure-digit-heavy tokens like Q1, 2026, M1
            if not any(ch.isalpha() for ch in token):
                continue
            sym = normalize_symbol(token)
            if sym and sym not in _NON_TICKER_TOKENS and sym not in seen:
                seen.add(sym)
                found.append(sym)

    # 1) Prioritize tickers explicitly appearing in the headline
    _collect(title)
    # 2) If none in headline, inspect clean single-token RSS category tags (e.g. "TTB", "AOT")
    if not found and categories:
        for cat in categories:
            cat_clean = cat.strip()
            if re.fullmatch(r"[A-Z][A-Z0-9]{1,9}", cat_clean) and cat_clean not in _NON_TICKER_TOKENS:
                sym = normalize_symbol(cat_clean)
                if sym and sym not in seen:
                    seen.add(sym)
                    found.append(sym)
    return found


def _safe_parse_xml(xml_text: str) -> ET.Element:
    """Parse RSS XML while rejecting DOCTYPE/ENTITY declarations (XXE/entity expansion defense)."""
    if len(xml_text.encode("utf-8", errors="ignore")) > _MAX_RSS_BYTES:
        raise ValueError("RSS payload exceeds maximum allowed size.")
    if re.search(r"<!\s*(DOCTYPE|ENTITY)\b", xml_text, re.IGNORECASE):
        raise ValueError("Unsafe XML declaration (DOCTYPE/ENTITY) rejected.")
    return ET.fromstring(xml_text)


def session_window_ict(session: str, target_date: date) -> tuple[datetime, datetime]:
    """Compute ICT (UTC+7) inclusive time window for AM or PM session (Spec Section 1.1)."""
    if session not in ALLOWED_SESSIONS:
        raise ValueError(f"Unsupported session: {session!r}. Expected AM or PM.")

    if session == "AM":
        # Yesterday 17:00 ICT through today 09:00 ICT
        start_dt = datetime.combine(target_date - timedelta(days=1), time(17, 0), tzinfo=ICT_TZ)
        end_dt = datetime.combine(target_date, time(9, 0), tzinfo=ICT_TZ)
    else:
        # Today 09:00 ICT through today 17:30 ICT
        start_dt = datetime.combine(target_date, time(9, 0), tzinfo=ICT_TZ)
        end_dt = datetime.combine(target_date, time(17, 30), tzinfo=ICT_TZ)
    return start_dt, end_dt


def _parse_iso_or_rfc_datetime(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ICT_TZ)
        return dt.astimezone(ICT_TZ)
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ICT_TZ)
        return dt.astimezone(ICT_TZ)
    except (TypeError, ValueError):
        return None


class NewsSourceAdapter(ABC):
    """Abstract base class for pluggable SET/mai news sources (Spec Section 1.1)."""

    @abstractmethod
    def fetch_news(self, session: str, target_date: date) -> list[NewsItem]:
        """Fetch and return normalized NewsItem entries for the given session and date."""


class FixtureNewsAdapter(NewsSourceAdapter):
    """Offline fixture adapter for --dry-run and deterministic automated testing."""

    def __init__(self, fixture_path: Path | None = None) -> None:
        self.fixture_path = fixture_path or (
            Path(__file__).resolve().parent.parent / "fixtures" / "sample_data.json"
        )

    def fetch_news(self, session: str, target_date: date) -> list[NewsItem]:
        _ = session_window_ict(session, target_date)  # validate session
        raw = json.loads(self.fixture_path.read_text(encoding="utf-8"))
        items: list[NewsItem] = []
        for entry in raw.get("news", []):
            sym = normalize_symbol(entry.get("symbol"))
            if not sym:
                continue
            items.append(
                NewsItem(
                    symbol=sym,
                    headline=str(entry.get("headline", "")).strip(),
                    category=str(entry.get("category", "News")).strip(),
                    published_at=str(entry.get("published_at", "")).strip(),
                    summary_text=str(entry.get("summary_text", "")).strip(),
                    source_url=sanitize_http_url(entry.get("source_url")),
                    pdf_url=sanitize_http_url(entry.get("pdf_url")),
                )
            )
        return items


class SetNewsAdapter(NewsSourceAdapter):
    """Fetches public SET corporate news/announcements for personal non-commercial use.

    Attempts SET's public JSON endpoint first, then falls back to HTML parsing of the
    public news page. If SET blocks (HTTP 403/429), times out, or changes layout,
    degrades gracefully to an optional fallback adapter or returns an empty list.
    """

    SET_BASE_URL = "https://www.set.or.th"
    SET_API_URL = "https://www.set.or.th/api/set/news/search"
    SET_HTML_URL = "https://www.set.or.th/th/market/news-and-alert/news"

    def __init__(
        self,
        timeout_seconds: float = 15.0,
        session_http: requests.Session | None = None,
        fallback_adapter: NewsSourceAdapter | None = None,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.http = session_http or requests.Session()
        self.fallback_adapter = fallback_adapter

    def fetch_news(self, session: str, target_date: date) -> list[NewsItem]:
        start_dt, end_dt = session_window_ict(session, target_date)
        params = {
            "fromDate": start_dt.strftime("%d/%m/%Y"),
            "toDate": end_dt.strftime("%d/%m/%Y"),
            "lang": "th",
        }

        # 1) Try public SET JSON search endpoint
        try:
            resp = self.http.get(
                self.SET_API_URL,
                params=params,
                headers={**_DEFAULT_HEADERS, "Referer": self.SET_HTML_URL},
                timeout=self.timeout_seconds,
            )
            if resp.status_code == 200 and "application/json" in resp.headers.get("Content-Type", ""):
                parsed = self._parse_set_json(resp.json(), start_dt, end_dt)
                if parsed:
                    return parsed
            else:
                logger.warning(
                    "SET JSON endpoint returned status=%s content-type=%s; trying HTML fallback.",
                    resp.status_code,
                    resp.headers.get("Content-Type", ""),
                )
        except (requests.RequestException, ValueError) as exc:
            logger.warning("SET JSON endpoint failed (%s); trying HTML fallback.", exc)

        # 2) Try public SET HTML news page
        try:
            resp_html = self.http.get(
                self.SET_HTML_URL,
                headers=_DEFAULT_HEADERS,
                timeout=self.timeout_seconds,
            )
            if resp_html.status_code == 200 and resp_html.text:
                parsed_html = self._parse_set_html(resp_html.text, target_date)
                if parsed_html:
                    return parsed_html
            else:
                logger.warning("SET HTML page returned status=%s.", resp_html.status_code)
        except requests.RequestException as exc:
            logger.warning("SET HTML page fetch failed: %s", exc)

        # 3) Graceful fallback if configured
        if self.fallback_adapter is not None:
            logger.warning("Falling back to %s because live SET feed was unavailable.", type(self.fallback_adapter).__name__)
            return self.fallback_adapter.fetch_news(session=session, target_date=target_date)

        logger.warning("No SET news retrieved for %s %s; returning empty list.", target_date, session)
        return []

    def _parse_set_json(
        self,
        payload: Any,
        start_dt: datetime,
        end_dt: datetime,
        lookback_hours: int = 48,
    ) -> list[NewsItem]:
        records = payload.get("newsInfoList", []) if isinstance(payload, dict) else []
        if not isinstance(records, list):
            return []

        fallback_start = end_dt - timedelta(hours=max(24, lookback_hours))
        in_window: list[NewsItem] = []
        in_lookback: list[NewsItem] = []

        for row in records:
            if not isinstance(row, dict):
                continue
            sym = normalize_symbol(row.get("symbol"))
            headline = str(row.get("headline") or "").strip()
            if not sym or not headline:
                continue

            raw_dt = str(row.get("datetime") or row.get("publishedAt") or "").strip()
            parsed_dt = _parse_iso_or_rfc_datetime(raw_dt)

            raw_url = row.get("url") or row.get("newsUrl")
            full_url = urljoin(self.SET_BASE_URL, str(raw_url)) if raw_url else None
            raw_pdf = row.get("pdfUrl") or row.get("attachmentUrl")
            full_pdf = urljoin(self.SET_BASE_URL, str(raw_pdf)) if raw_pdf else None

            category = str(row.get("source") or row.get("newsType") or "SET Announcement").strip()
            summary = str(row.get("summary") or headline).strip()

            item = NewsItem(
                symbol=sym,
                headline=headline,
                category=category,
                published_at=parsed_dt.isoformat() if parsed_dt else raw_dt or end_dt.isoformat(),
                summary_text=summary,
                source_url=sanitize_http_url(full_url),
                pdf_url=sanitize_http_url(full_pdf),
            )

            if parsed_dt is None or (start_dt <= parsed_dt <= end_dt):
                in_window.append(item)
            elif fallback_start <= parsed_dt <= end_dt:
                in_lookback.append(item)

        return in_window if in_window else in_lookback

    def _parse_set_html(self, html_text: str, target_date: date) -> list[NewsItem]:
        """Best-effort HTML parser for SET news detail links if JSON API is unavailable."""
        items: list[NewsItem] = []
        try:
            from bs4 import BeautifulSoup  # type: ignore[import-untyped]

            soup = BeautifulSoup(html_text, "html.parser")
            for link in soup.find_all("a", href=True):
                href = str(link["href"])
                if "newsdetails" not in href.lower():
                    continue
                headline = " ".join(link.get_text(" ", strip=True).split())
                if not headline:
                    continue
                parent_text = " ".join(link.parent.get_text(" ", strip=True).split()) if link.parent else headline
                match = _SYMBOL_BRACKET_RE.search(parent_text)
                sym = normalize_symbol(match.group(1)) if match else ""
                if not sym:
                    continue
                items.append(
                    NewsItem(
                        symbol=sym,
                        headline=headline,
                        category="SET Web News",
                        published_at=datetime.combine(target_date, time(9, 0), tzinfo=ICT_TZ).isoformat(),
                        summary_text=headline,
                        source_url=sanitize_http_url(urljoin(self.SET_BASE_URL, href)),
                        pdf_url=None,
                    )
                )
        except ImportError:
            # Lightweight stdlib regex fallback if beautifulsoup4 is not installed
            pattern = re.compile(
                r'<a[^>]+href=["\']([^"\']*newsdetails[^"\']*)["\'][^>]*>(.*?)</a>',
                re.IGNORECASE | re.DOTALL,
            )
            for href, inner in pattern.findall(html_text):
                headline = re.sub(r"<[^>]+>", " ", inner)
                headline = " ".join(headline.split())
                match = _SYMBOL_BRACKET_RE.search(headline)
                sym = normalize_symbol(match.group(1)) if match else ""
                if not sym or not headline:
                    continue
                items.append(
                    NewsItem(
                        symbol=sym,
                        headline=headline,
                        category="SET Web News",
                        published_at=datetime.combine(target_date, time(9, 0), tzinfo=ICT_TZ).isoformat(),
                        summary_text=headline,
                        source_url=sanitize_http_url(urljoin(self.SET_BASE_URL, href)),
                        pdf_url=None,
                    )
                )
        return items


class ThaiStockRssNewsAdapter(NewsSourceAdapter):
    """Fetches public Thai stock news from accessible RSS 2.0 feeds (Mitihoon, HoonSmart, Kaohoon).

    Serves as a reliable primary/fallback source when SET's direct JSON endpoint is gated
    behind WAF (HTTP 403) on cloud CI runners such as GitHub Actions.
    """

    def __init__(
        self,
        rss_urls: list[str] | tuple[str, ...] | None = None,
        lookback_hours: int = 48,
        timeout_seconds: float = 15.0,
        session_http: requests.Session | None = None,
        fallback_adapter: NewsSourceAdapter | None = None,
    ) -> None:
        raw_urls = list(rss_urls) if rss_urls is not None else list(DEFAULT_THAI_STOCK_RSS_URLS)
        self.rss_urls = [u for u in raw_urls if sanitize_http_url(u)]
        self.lookback_hours = max(12, int(lookback_hours))
        self.timeout_seconds = timeout_seconds
        self.http = session_http or requests.Session()
        self.fallback_adapter = fallback_adapter

    def fetch_news(self, session: str, target_date: date) -> list[NewsItem]:
        _, end_dt = session_window_ict(session, target_date)
        now_ict = datetime.now(ICT_TZ)
        # Allow news up to current time on target_date (handles manual workflow_dispatch after 09:00)
        window_end = max(end_dt, now_ict) if target_date == now_ict.date() else end_dt
        window_start = window_end - timedelta(hours=self.lookback_hours)

        results: list[NewsItem] = []
        for url in self.rss_urls:
            try:
                resp = self.http.get(
                    url,
                    headers={
                        **_DEFAULT_HEADERS,
                        "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
                    },
                    timeout=self.timeout_seconds,
                )
                if resp.status_code != 200 or not resp.text:
                    logger.warning("Thai Stock RSS %s returned status=%s", url, resp.status_code)
                    continue
                parsed = self.parse_rss_xml(
                    resp.text,
                    source_label=self._label_from_url(url),
                    window_start=window_start,
                    window_end=window_end,
                )
                logger.info("Thai Stock RSS %s yielded %d stock-tagged items.", url, len(parsed))
                results.extend(parsed)
            except (requests.RequestException, ET.ParseError, ValueError) as exc:
                logger.warning("Thai Stock RSS %s failed: %s", url, exc)

        if not results and self.fallback_adapter is not None:
            logger.warning(
                "Falling back to %s because Thai Stock RSS feeds returned 0 items.",
                type(self.fallback_adapter).__name__,
            )
            return self.fallback_adapter.fetch_news(session=session, target_date=target_date)
        return results

    @staticmethod
    def _label_from_url(url: str) -> str:
        from urllib.parse import urlparse

        host = (urlparse(url).netloc or "RSS").lower()
        if host.startswith("www."):
            host = host[4:]
        return f"Thai Stock RSS ({host})"

    @staticmethod
    def parse_rss_xml(
        xml_text: str,
        source_label: str = "Thai Stock RSS",
        window_start: datetime | None = None,
        window_end: datetime | None = None,
    ) -> list[NewsItem]:
        """Parse RSS 2.0 XML safely into normalized NewsItem objects within the lookback window."""
        root = _safe_parse_xml(xml_text)
        items: list[NewsItem] = []
        for node in root.findall(".//item"):
            title = " ".join((node.findtext("title") or "").split())
            if not title:
                continue

            pub_raw = (node.findtext("pubDate") or "").strip()
            parsed_dt = _parse_iso_or_rfc_datetime(pub_raw)
            if parsed_dt is not None:
                if window_start is not None and parsed_dt < window_start:
                    continue
                if window_end is not None and parsed_dt > window_end + timedelta(hours=2):
                    continue

            categories = [
                (cat.text or "").strip()
                for cat in node.findall("category")
                if cat.text and cat.text.strip()
            ]
            symbols = _extract_thai_stock_symbols(title, categories)
            if not symbols:
                continue

            desc_raw = (node.findtext("description") or title).strip()
            desc_clean = " ".join(re.sub(r"<[^>]+>", " ", desc_raw).split())[:800]
            link = sanitize_http_url((node.findtext("link") or "").strip())
            published_str = parsed_dt.isoformat() if parsed_dt else pub_raw

            # Emit at most 2 symbols per multi-stock headline to keep candidate list focused
            for sym in symbols[:2]:
                items.append(
                    NewsItem(
                        symbol=sym,
                        headline=title,
                        category=source_label,
                        published_at=published_str,
                        summary_text=desc_clean or title,
                        source_url=link,
                        pdf_url=None,
                    )
                )
        return items


class SettradeRssAdapter(NewsSourceAdapter):
    """Optional supplementary adapter for Settrade RSS XML feeds (IAA Consensus / broker research).

    Note: Per research findings, Settrade RSS syndicates broker research only,
    not SET corporate F45/MD&A announcements.
    """

    def __init__(
        self,
        rss_urls: list[str] | None = None,
        timeout_seconds: float = 12.0,
        session_http: requests.Session | None = None,
    ) -> None:
        self.rss_urls = [u for u in (rss_urls or []) if sanitize_http_url(u)]
        self.timeout_seconds = timeout_seconds
        self.http = session_http or requests.Session()

    def fetch_news(self, session: str, target_date: date) -> list[NewsItem]:
        _ = session_window_ict(session, target_date)
        results: list[NewsItem] = []
        for url in self.rss_urls:
            try:
                resp = self.http.get(url, headers=_DEFAULT_HEADERS, timeout=self.timeout_seconds)
                if resp.status_code != 200 or not resp.text:
                    logger.warning("Settrade RSS %s returned status=%s", url, resp.status_code)
                    continue
                results.extend(self.parse_rss_xml(resp.text))
            except (requests.RequestException, ET.ParseError, ValueError) as exc:
                logger.warning("Settrade RSS %s failed: %s", url, exc)
        return results

    @staticmethod
    def parse_rss_xml(xml_text: str) -> list[NewsItem]:
        """Parse RSS 2.0 XML into normalized NewsItem objects."""
        root = _safe_parse_xml(xml_text)
        items: list[NewsItem] = []
        for node in root.findall(".//item"):
            title = (node.findtext("title") or "").strip()
            desc = (node.findtext("description") or title).strip()
            link = (node.findtext("link") or "").strip()
            pub_raw = (node.findtext("pubDate") or "").strip()

            symbols = _extract_thai_stock_symbols(title)
            sym = symbols[0] if symbols else ""
            if not sym or not title:
                continue

            parsed_dt = _parse_iso_or_rfc_datetime(pub_raw)
            items.append(
                NewsItem(
                    symbol=sym,
                    headline=title,
                    category="Settrade Broker Research",
                    published_at=parsed_dt.isoformat() if parsed_dt else pub_raw,
                    summary_text=re.sub(r"<[^>]+>", " ", desc).strip(),
                    source_url=sanitize_http_url(link),
                    pdf_url=None,
                )
            )
        return items
