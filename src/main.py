"""CLI runner for SET Catalyst Radar automated 2x/day batch pipeline."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from src.adapters.market_price import FixturePriceAdapter, MarketPriceAdapter, YFinancePriceAdapter
from src.adapters.news_source import (
    FixtureNewsAdapter,
    NewsSourceAdapter,
    SetNewsAdapter,
    SettradeRssAdapter,
    ThaiStockRssNewsAdapter,
)
from src.models import ALLOWED_SESSIONS, validate_brief_payload
from src.prefilter import prefilter_and_dedupe
from src.scorer.gemini_scorer import DryRunScorer, GeminiScorer

logger = logging.getLogger(__name__)
ICT_TZ = timezone(timedelta(hours=7))
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _load_dotenv_if_available() -> None:
    try:
        from dotenv import load_dotenv  # type: ignore[import-untyped]

        load_dotenv()
    except ImportError:
        pass


def _resolve_safe_output_dir(raw_output_dir: str, base_dir: Path | None = None) -> Path:
    """Resolve output directory safely while rejecting parent-traversal patterns."""
    if ".." in Path(raw_output_dir).parts:
        raise ValueError(f"Unsafe output directory (path traversal blocked): {raw_output_dir!r}")
    root = (base_dir or Path.cwd()).resolve()
    target = (root / raw_output_dir).resolve() if not Path(raw_output_dir).is_absolute() else Path(raw_output_dir).resolve()
    return target


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(serialized)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.remove(tmp_name)
        raise


def run_pipeline(
    session: str,
    target_date: date,
    output_dir: Path,
    dry_run: bool = False,
    max_items: int = 10,
    include_settrade_rss: bool = False,
    fallback_to_fixture: bool = False,
    news_adapter: NewsSourceAdapter | None = None,
    price_adapter: MarketPriceAdapter | None = None,
) -> dict[str, Any]:
    """Execute full B1->B2->B3->B4->C1 pipeline and write latest.json + briefs archive."""
    if session not in ALLOWED_SESSIONS:
        raise ValueError(f"Invalid session {session!r}; expected 'AM' or 'PM'.")

    clamped_max = max(1, min(10, int(max_items)))
    brief_date_str = target_date.isoformat()

    # Stage B1: Select pluggable adapters
    if news_adapter is None:
        if dry_run:
            news_adapter = FixtureNewsAdapter()
        else:
            fixture_fallback = FixtureNewsAdapter() if fallback_to_fixture else None
            rss_env = os.environ.get("THAI_NEWS_RSS_URLS", "").strip()
            custom_rss_urls = [u.strip() for u in rss_env.split(",") if u.strip()] if rss_env else None
            lookback_hours = int(os.environ.get("NEWS_LOOKBACK_HOURS", "48"))
            rss_fallback = ThaiStockRssNewsAdapter(
                rss_urls=custom_rss_urls,
                lookback_hours=lookback_hours,
                fallback_adapter=fixture_fallback,
            )
            news_adapter = SetNewsAdapter(fallback_adapter=rss_fallback)

    if price_adapter is None:
        if dry_run:
            price_adapter = FixturePriceAdapter()
        else:
            sleep_sec = float(os.environ.get("YFINANCE_SLEEP_SECONDS", "0.75"))
            price_adapter = YFinancePriceAdapter(sleep_seconds=sleep_sec)

    raw_news = news_adapter.fetch_news(session=session, target_date=target_date)

    if include_settrade_rss and not dry_run:
        rss_env = os.environ.get("SETTRADE_RSS_URLS", "")
        rss_urls = [u.strip() for u in rss_env.split(",") if u.strip()]
        if rss_urls:
            raw_news.extend(SettradeRssAdapter(rss_urls=rss_urls).fetch_news(session=session, target_date=target_date))

    # Stage B2: Pre-filter & deduplicate
    candidates = prefilter_and_dedupe(raw_news, max_candidates=40)
    candidate_symbols = list(dict.fromkeys(item.symbol for item in candidates))
    logger.info("Stage B2 complete: %d raw -> %d candidates (%d symbols).", len(raw_news), len(candidates), len(candidate_symbols))

    # Fetch EOD snapshots for candidate symbols
    snapshots = price_adapter.fetch_snapshots(candidate_symbols) if candidate_symbols else {}

    # Stage B3: Score with Gemini API or Dry-Run Scorer
    if dry_run:
        scorer: DryRunScorer | GeminiScorer = DryRunScorer()
    else:
        scorer = GeminiScorer()

    brief = scorer.score(
        session=session,
        brief_date=brief_date_str,
        news_items=candidates,
        snapshots=snapshots,
        max_items=clamped_max,
    )

    # Stage B4: Strict Section 3.1 JSON Schema validation
    validate_brief_payload(brief)

    # Stage C1: Publish static JSON files for GitHub Pages
    output_dir.mkdir(parents=True, exist_ok=True)
    nojekyll = output_dir / ".nojekyll"
    if not nojekyll.exists():
        nojekyll.write_text("", encoding="utf-8")

    latest_path = output_dir / "latest.json"
    brief_path = output_dir / "briefs" / f"{brief_date_str}_{session}.json"
    _atomic_write_json(latest_path, brief)
    _atomic_write_json(brief_path, brief)
    logger.info("Published %s and %s (%d items).", latest_path, brief_path, len(brief["items"]))
    return brief


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="SET Catalyst Radar (Personal) — Automated 2x/day SET News + EOD Price Pipeline"
    )
    parser.add_argument(
        "--session",
        required=True,
        choices=list(ALLOWED_SESSIONS),
        help="Radar session: AM (09:00 ICT) or PM (17:30 ICT).",
    )
    parser.add_argument(
        "--date",
        default=None,
        help="Brief date in YYYY-MM-DD (defaults to current ICT date).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run end-to-end offline using fixture data and local rule scorer (no API key required).",
    )
    parser.add_argument(
        "--output-dir",
        default="docs",
        help="Output directory for latest.json and briefs/ (default: docs).",
    )
    parser.add_argument(
        "--max-items",
        type=int,
        default=10,
        help="Maximum ranked catalyst items to output (1-10, default: 10).",
    )
    parser.add_argument(
        "--include-settrade-rss",
        action="store_true",
        help="Also fetch optional Settrade RSS feeds configured in SETTRADE_RSS_URLS.",
    )
    parser.add_argument(
        "--fallback-to-fixture",
        action="store_true",
        help="If live SET news endpoint is blocked/unavailable, fall back to sample fixture data.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    _load_dotenv_if_available()
    args = parse_args(argv)

    if args.date:
        if not _DATE_RE.match(args.date):
            raise ValueError(f"Invalid --date format: {args.date!r}. Expected YYYY-MM-DD.")
        target_date = date.fromisoformat(args.date)
    else:
        target_date = datetime.now(ICT_TZ).date()

    output_dir = _resolve_safe_output_dir(args.output_dir)
    brief = run_pipeline(
        session=args.session,
        target_date=target_date,
        output_dir=output_dir,
        dry_run=args.dry_run,
        max_items=args.max_items,
        include_settrade_rss=args.include_settrade_rss,
        fallback_to_fixture=args.fallback_to_fixture,
    )
    print(
        f"OK: Generated {brief['brief_id']} ({len(brief['items'])} items) "
        f"using {brief['model_used']} -> {output_dir / 'latest.json'}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
