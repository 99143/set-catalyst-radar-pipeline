"""Data models, URL sanitizers, and strict JSON Schema validators for SET Catalyst Radar."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import urlparse

import jsonschema

ALLOWED_SESSIONS: tuple[str, ...] = ("AM", "PM")
ALLOWED_RISKS: tuple[str, ...] = ("LOW", "MEDIUM", "HIGH")
ALLOWED_TAGS: tuple[str, ...] = (
    "งบโตเซอร์ไพรส์",
    "ได้งานใหญ่",
    "Turnaround",
    "M&A/ร่วมทุน",
    "ปันผลพิเศษ",
    "ซื้อหุ้นคืน",
    "ระวังเพิ่มทุน",
    "งบต่ำคาด/ขาดทุน",
    "Sell-on-Fact",
)

_SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,19}$")
_BRIEF_ID_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_(AM|PM)$")
_BRIEF_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def normalize_symbol(raw: str | None) -> str:
    """Normalize and validate a SET/mai ticker symbol (strips optional .BK suffix)."""
    if not raw or not isinstance(raw, str):
        return ""
    cleaned = raw.strip().upper()
    if cleaned.endswith(".BK"):
        cleaned = cleaned[:-3]
    cleaned = re.sub(r"\s+", "", cleaned)
    if not _SYMBOL_RE.match(cleaned):
        return ""
    return cleaned


def sanitize_http_url(url: str | None) -> str | None:
    """Allow only http/https URLs; reject javascript:, data:, file:, or malformed values."""
    if not url or not isinstance(url, str):
        return None
    cleaned = url.strip()
    if not cleaned or any(ord(ch) < 32 for ch in cleaned):
        return None
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    return cleaned


@dataclass(frozen=True)
class NewsItem:
    """Normalized SET/mai news payload (Spec Section 1.1)."""

    symbol: str
    headline: str
    category: str
    published_at: str
    summary_text: str
    source_url: str | None = None
    pdf_url: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class MarketSnapshot:
    """Normalized EOD market price/volume payload (Spec Section 1.1)."""

    symbol: str
    close_price: float | None = None
    pct_change_1d: float | None = None
    pct_change_5d: float | None = None
    volume: int | None = None
    vol_ratio_5d: float | None = None
    market_cap_mb: float | None = None

    def to_feed_dict(self) -> dict[str, float | None]:
        """Return the compact market_snapshot object expected by Section 3.1 latest.json."""
        return {
            "close_price": self.close_price,
            "pct_change_1d": self.pct_change_1d,
            "pct_change_5d": self.pct_change_5d,
            "vol_ratio_5d": self.vol_ratio_5d,
        }

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# Prompt 1 Strict JSON Schema (Spec Section 4.1)
PROMPT_1_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["market_note", "items"],
    "properties": {
        "market_note": {
            "type": "string",
            "description": "สรุปภาพรวมธีมข่าวเด่นในรอบนี้ 1-2 ประโยค",
        },
        "items": {
            "type": "array",
            "maxItems": 10,
            "items": {
                "type": "object",
                "required": [
                    "rank",
                    "symbol",
                    "score",
                    "tags",
                    "headline",
                    "catalyst_bullets",
                    "key_numbers",
                    "sell_on_fact_risk",
                    "sell_on_fact_reason",
                    "red_flags",
                    "source_url",
                ],
                "properties": {
                    "rank": {"type": "integer", "minimum": 1, "maximum": 10},
                    "symbol": {"type": "string"},
                    "score": {"type": "integer", "minimum": 1, "maximum": 5},
                    "tags": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 3,
                        "items": {
                            "type": "string",
                            "enum": list(ALLOWED_TAGS),
                        },
                    },
                    "headline": {
                        "type": "string",
                        "description": "พาดหัวสรุป 1 บรรทัด",
                    },
                    "catalyst_bullets": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 3,
                        "items": {"type": "string"},
                    },
                    "key_numbers": {
                        "type": "object",
                        "required": [
                            "revenue_mb",
                            "revenue_yoy_pct",
                            "revenue_qoq_pct",
                            "net_profit_mb",
                            "net_profit_yoy_pct",
                            "net_profit_qoq_pct",
                            "deal_value_mb",
                        ],
                        "properties": {
                            "revenue_mb": {"type": ["number", "null"]},
                            "revenue_yoy_pct": {"type": ["number", "null"]},
                            "revenue_qoq_pct": {"type": ["number", "null"]},
                            "net_profit_mb": {"type": ["number", "null"]},
                            "net_profit_yoy_pct": {"type": ["number", "null"]},
                            "net_profit_qoq_pct": {"type": ["number", "null"]},
                            "deal_value_mb": {"type": ["number", "null"]},
                        },
                    },
                    "sell_on_fact_risk": {
                        "type": "string",
                        "enum": list(ALLOWED_RISKS),
                    },
                    "sell_on_fact_reason": {"type": "string"},
                    "red_flags": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "source_url": {"type": ["string", "null"]},
                    "pdf_url": {"type": ["string", "null"]},
                },
            },
        },
    },
}


# Static JSON Feed Contract Schema (Spec Section 3.1: latest.json & briefs/YYYY-MM-DD_{AM|PM}.json)
LATEST_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "brief_id",
        "brief_date",
        "session",
        "generated_at",
        "model_used",
        "market_note",
        "items",
    ],
    "properties": {
        "brief_id": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}_(AM|PM)$"},
        "brief_date": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"},
        "session": {"type": "string", "enum": list(ALLOWED_SESSIONS)},
        "generated_at": {"type": "string", "minLength": 10},
        "model_used": {"type": "string", "minLength": 1},
        "market_note": {"type": "string"},
        "items": {
            "type": "array",
            "maxItems": 10,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "rank",
                    "symbol",
                    "score",
                    "tags",
                    "headline",
                    "catalyst_bullets",
                    "key_numbers",
                    "market_snapshot",
                    "sell_on_fact_risk",
                    "sell_on_fact_reason",
                    "red_flags",
                    "source_url",
                    "pdf_url",
                ],
                "properties": {
                    "rank": {"type": "integer", "minimum": 1, "maximum": 10},
                    "symbol": {"type": "string", "minLength": 1, "maxLength": 20},
                    "score": {"type": "integer", "minimum": 1, "maximum": 5},
                    "tags": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 3,
                        "items": {"type": "string", "enum": list(ALLOWED_TAGS)},
                    },
                    "headline": {"type": "string", "minLength": 1},
                    "catalyst_bullets": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 3,
                        "items": {"type": "string", "minLength": 1},
                    },
                    "key_numbers": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": [
                            "revenue_mb",
                            "revenue_yoy_pct",
                            "revenue_qoq_pct",
                            "net_profit_mb",
                            "net_profit_yoy_pct",
                            "net_profit_qoq_pct",
                            "deal_value_mb",
                        ],
                        "properties": {
                            "revenue_mb": {"type": ["number", "null"]},
                            "revenue_yoy_pct": {"type": ["number", "null"]},
                            "revenue_qoq_pct": {"type": ["number", "null"]},
                            "net_profit_mb": {"type": ["number", "null"]},
                            "net_profit_yoy_pct": {"type": ["number", "null"]},
                            "net_profit_qoq_pct": {"type": ["number", "null"]},
                            "deal_value_mb": {"type": ["number", "null"]},
                        },
                    },
                    "market_snapshot": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": [
                            "close_price",
                            "pct_change_1d",
                            "pct_change_5d",
                            "vol_ratio_5d",
                        ],
                        "properties": {
                            "close_price": {"type": ["number", "null"]},
                            "pct_change_1d": {"type": ["number", "null"]},
                            "pct_change_5d": {"type": ["number", "null"]},
                            "vol_ratio_5d": {"type": ["number", "null"]},
                        },
                    },
                    "sell_on_fact_risk": {
                        "type": "string",
                        "enum": list(ALLOWED_RISKS),
                    },
                    "sell_on_fact_reason": {"type": "string"},
                    "red_flags": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "source_url": {"type": ["string", "null"]},
                    "pdf_url": {"type": ["string", "null"]},
                },
            },
        },
    },
}


def validate_brief_payload(payload: dict[str, Any]) -> None:
    """Validate final brief JSON against Section 3.1 contract + security invariants."""
    jsonschema.validate(instance=payload, schema=LATEST_JSON_SCHEMA)

    expected_brief_id = f"{payload['brief_date']}_{payload['session']}"
    if payload["brief_id"] != expected_brief_id:
        raise ValueError(
            f"brief_id mismatch: got {payload['brief_id']!r}, expected {expected_brief_id!r}"
        )

    seen_symbols: set[str] = set()
    seen_ranks: set[int] = set()
    for item in payload["items"]:
        sym = item["symbol"]
        if not normalize_symbol(sym):
            raise ValueError(f"Invalid symbol in brief item: {sym!r}")
        if sym in seen_symbols:
            raise ValueError(f"Duplicate symbol in brief items: {sym!r}")
        seen_symbols.add(sym)

        rank = item["rank"]
        if rank in seen_ranks:
            raise ValueError(f"Duplicate rank in brief items: {rank}")
        seen_ranks.add(rank)

        for url_field in ("source_url", "pdf_url"):
            val = item.get(url_field)
            if val is not None and sanitize_http_url(val) is None:
                raise ValueError(f"Unsafe or invalid {url_field}: {val!r}")
