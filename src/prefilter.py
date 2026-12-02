"""Rule-based pre-filtering and deduplication for SET news items (Spec Section 1, Stage B2)."""

from __future__ import annotations

import re
from typing import Iterable

from src.models import NewsItem, normalize_symbol

# Routine administrative filings that rarely move prices on their own
_NOISE_HEADLINE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"รายงานผลการขายหลักทรัพย์.*(ESOP|ใบสำคัญแสดงสิทธิรายเดือน)", re.IGNORECASE),
    re.compile(r"แจ้งวันหยุดทำการประจำปี", re.IGNORECASE),
    re.compile(r"แจ้งการเผยแพร่หนังสือเชิญประชุมผู้ถือหุ้น", re.IGNORECASE),
    re.compile(r"แบบรายงานการเปลี่ยนแปลงชื่อผู้ควบคุมดูแล", re.IGNORECASE),
    re.compile(r"แจ้งเปลี่ยนแปลงที่ตั้งสำนักงานใหญ่", re.IGNORECASE),
    re.compile(r"Notification of the Company'?s Holidays", re.IGNORECASE),
    re.compile(r"Dissemination of the Invitation to the (Annual|Extraordinary) General Meeting", re.IGNORECASE),
)

# High-priority catalyst keywords (earnings, deals, dividends, dilution warnings)
_HIGH_SIGNAL_KEYWORDS: tuple[str, ...] = (
    "สรุปผลการดำเนินงาน",
    "F45",
    "คำอธิบายและวิเคราะห์ของฝ่ายจัดการ",
    "MD&A",
    "กำไร",
    "ขาดทุน",
    "ชนะการประมูล",
    "ลงนามสัญญา",
    "รับงาน",
    "Backlog",
    "ร่วมทุน",
    "เข้าซื้อกิจการ",
    "M&A",
    "ปันผล",
    "ซื้อหุ้นคืน",
    "เพิ่มทุน",
    "RO",
    "PP",
    "Warrant",
    "Turnaround",
    "Earnings",
    "Dividend",
    "Capital Increase",
)


def is_noise_item(item: NewsItem) -> bool:
    """Return True when a headline matches low-signal routine filings."""
    text = f"{item.headline} {item.category}".strip()
    if any(kw.lower() in text.lower() for kw in _HIGH_SIGNAL_KEYWORDS):
        return False
    return any(pattern.search(text) for pattern in _NOISE_HEADLINE_PATTERNS)


def _priority_score(item: NewsItem) -> int:
    text = f"{item.headline} {item.summary_text}".lower()
    score = 0
    for kw in _HIGH_SIGNAL_KEYWORDS:
        if kw.lower() in text:
            score += 2
    if item.pdf_url:
        score += 1
    return score


def prefilter_and_dedupe(
    items: Iterable[NewsItem],
    max_candidates: int = 40,
) -> list[NewsItem]:
    """Filter out routine noise, deduplicate by (symbol, normalized headline), and cap count."""
    seen_keys: set[tuple[str, str]] = set()
    kept: list[NewsItem] = []

    for item in items:
        sym = normalize_symbol(item.symbol)
        if not sym:
            continue
        if is_noise_item(item):
            continue

        norm_headline = re.sub(r"\s+", " ", item.headline.strip().lower())
        dedupe_key = (sym, norm_headline)
        if dedupe_key in seen_keys:
            continue
        seen_keys.add(dedupe_key)

        kept.append(
            NewsItem(
                symbol=sym,
                headline=item.headline.strip(),
                category=item.category.strip() or "News",
                published_at=item.published_at.strip(),
                summary_text=item.summary_text.strip(),
                source_url=item.source_url,
                pdf_url=item.pdf_url,
            )
        )

    # Sort highest-signal items first so Gemini prompt stays concise and focused
    kept.sort(key=lambda x: (_priority_score(x), x.published_at), reverse=True)
    return kept[:max_candidates]
