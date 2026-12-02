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
    ) -> list[NewsItem]:
        records = payload.get("newsInfoList", []) if isinstance(payload, dict) else []
        if not isinstance(records, list):
            return []

        items: list[NewsItem] = []
        for row in records:
            if not isinstance(row, dict):
                continue
            sym = normalize_symbol(row.get("symbol"))
            headline = str(row.get("headline") or "").strip()
            if not sym or not headline:
                continue

            raw_dt = str(row.get("datetime") or row.get("publishedAt") or "").strip()
            parsed_dt = _parse_iso_or_rfc_datetime(raw_dt)
            if parsed_dt is not None and not (start_dt <= parsed_dt <= end_dt):
                continue

            raw_url = row.get("url") or row.get("newsUrl")
            full_url = urljoin(self.SET_BASE_URL, str(raw_url)) if raw_url else None
            raw_pdf = row.get("pdfUrl") or row.get("attachmentUrl")
            full_pdf = urljoin(self.SET_BASE_URL, str(raw_pdf)) if raw_pdf else None

            category = str(row.get("source") or row.get("newsType") or "SET Announcement").strip()
            summary = str(row.get("summary") or headline).strip()

            items.append(
                NewsItem(
                    symbol=sym,
                    headline=headline,
                    category=category,
                    published_at=parsed_dt.isoformat() if parsed_dt else raw_dt or end_dt.isoformat(),
                    summary_text=summary,
                    source_url=sanitize_http_url(full_url),
                    pdf_url=sanitize_http_url(full_pdf),
                )
            )
        return items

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
            except (requests.RequestException, ET.ParseError) as exc:
                logger.warning("Settrade RSS %s failed: %s", url, exc)
        return results

    @staticmethod
    def parse_rss_xml(xml_text: str) -> list[NewsItem]:
        """Parse RSS 2.0 XML into normalized NewsItem objects."""
        root = ET.fromstring(xml_text)
        items: list[NewsItem] = []
        for node in root.findall(".//item"):
            title = (node.findtext("title") or "").strip()
            desc = (node.findtext("description") or title).strip()
            link = (node.findtext("link") or "").strip()
            pub_raw = (node.findtext("pubDate") or "").strip()

            match = _SYMBOL_BRACKET_RE.search(title)
            sym = normalize_symbol(match.group(1)) if match else ""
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
