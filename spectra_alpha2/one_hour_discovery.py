"""Research-only rolling 1-hour top-gainer discovery.

This signal is additive market research. It must NOT reserve capital, create
orders, admit candidates, change position counts, override eligibility, change
entry/exit/DCA/VCAP behavior, or bypass CapitalGovernor. Any future admission
use requires an explicit Architect policy decision.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from .market_data import HummingbotPaperDataClient, PUBLIC_CANDLE_CONNECTOR, ZERO, ONE, _decimal, _safe_float

RESEARCH_ONLY = True
SIGNAL_NAME = "rolling_1h_gainer_research"


@dataclass(frozen=True, slots=True)
class OneHourObservation:
    timestamp: float
    price: Decimal


@dataclass(frozen=True, slots=True)
class OneHourGainerCandidate:
    trading_pair: str
    base_asset: str
    quote_asset: str
    latest_price: Decimal
    price_60m_ago: Decimal
    change_1h_fraction: Decimal
    change_1h_percent: Decimal
    quote_volume_24h: Decimal
    spread_fraction: Decimal | None
    observation_count: int
    observation_coverage_seconds: float
    oldest_observation_ts: float
    newest_observation_ts: float
    data_freshness: str  # fresh|stale|unknown
    eligible: bool
    exclusion_reasons: tuple[str, ...]
    signal: str = SIGNAL_NAME
    research_only: bool = True


@dataclass(slots=True)
class OneHourScanDiagnostics:
    result: str
    scanned_pairs: int = 0
    eligible_count: int = 0
    rejected_count: int = 0
    rejection_counts: dict[str, int] = field(default_factory=dict)
    stale_or_insufficient: int = 0
    generated_at: float = 0.0


def _parse_ts(raw: Any) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    try:
        ts = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if ts != ts or abs(ts) == float("inf"):
        return None
    if ts > 100_000_000_000:
        ts /= 1000
    return ts if ts > 0 else None


def compute_rolling_1h_return(
    observations: list[OneHourObservation],
    *,
    now: float,
    window_seconds: int = 3600,
    min_coverage_seconds: int = 3300,
    max_observation_age_seconds: int = 120,
) -> tuple[Decimal | None, Decimal | None, str, tuple[str, ...]]:
    """Compute genuine rolling 60-min return from timestamped observations.

    Returns (latest_price, reference_price, freshness, reasons_if_invalid).
    Fail-closed on insufficient/stale/malformed/out-of-order evidence.
    """
    reasons: list[str] = []
    if not observations:
        return None, None, "unknown", ("no_observations",)
    # validate and sort
    cleaned: list[OneHourObservation] = []
    last_ts = -1.0
    out_of_order = False
    for obs in observations:
        ts = float(obs.timestamp)
        px = obs.price
        if not isinstance(px, Decimal) or not px.is_finite() or px <= ZERO:
            reasons.append("malformed_price")
            continue
        if ts <= 0 or ts != ts:
            reasons.append("malformed_timestamp")
            continue
        if ts < last_ts:
            out_of_order = True
        last_ts = max(last_ts, ts)
        cleaned.append(obs)
    if out_of_order:
        # deterministic: sort and continue but flag; caller may reject
        cleaned.sort(key=lambda o: o.timestamp)
        reasons.append("out_of_order_observations")
    if not cleaned:
        return None, None, "unknown", tuple(sorted(set(reasons or ["no_valid_observations"])))
    newest = cleaned[-1]
    oldest = cleaned[0]
    age = now - newest.timestamp
    freshness = "fresh" if age <= max_observation_age_seconds else "stale"
    if freshness != "fresh":
        reasons.append("stale_observations")
    coverage = newest.timestamp - oldest.timestamp
    if coverage < min_coverage_seconds:
        reasons.append("insufficient_coverage")
    target = now - window_seconds
    # reference: latest observation at or before target, within tolerance
    ref_candidates = [o for o in cleaned if o.timestamp <= target + 60]
    if not ref_candidates:
        reasons.append("missing_60m_reference")
        return newest.price, None, freshness, tuple(sorted(set(reasons)))
    reference = max(ref_candidates, key=lambda o: o.timestamp)
    # ensure reference is actually near 60m ago, not ancient/too recent
    ref_age = now - reference.timestamp
    if ref_age < window_seconds - 300 or ref_age > window_seconds + 900:
        reasons.append("reference_outside_rolling_window")
    if reference.price <= ZERO:
        reasons.append("invalid_reference_price")
    if reasons:
        return newest.price, reference.price, freshness, tuple(sorted(set(reasons)))
    return newest.price, reference.price, freshness, ()


class OneHourGainerScanner:
    """Research-only scanner for rolling 1-hour gainers."""

    def __init__(
        self,
        client: HummingbotPaperDataClient,
        *,
        entry_quote_assets: set[str] | None = None,
        min_quote_volume_24h: Decimal | None = None,
        max_spread_fraction: Decimal = Decimal("0.01"),
        max_pairs: int = 50,
        observation_window_seconds: int = 3600,
        min_coverage_seconds: int = 3300,
        max_observation_age_seconds: int = 120,
        clock=time.time,
    ) -> None:
        self.client = client
        self.entry_quote_assets = set(entry_quote_assets or set())
        self.min_quote_volume_24h = min_quote_volume_24h
        self.max_spread_fraction = max_spread_fraction
        self.max_pairs = max_pairs
        self.observation_window_seconds = observation_window_seconds
        self.min_coverage_seconds = min_coverage_seconds
        self.max_observation_age_seconds = max_observation_age_seconds
        self.clock = clock
        self.last_diagnostics: dict[str, Any] = {}

    async def _fetch_minute_candles(self, trading_pair: str, max_records: int = 90) -> list[dict[str, Any]]:
        result = await self.client._post(
            "/market-data/candles",
            {
                "connector_name": PUBLIC_CANDLE_CONNECTOR,
                "trading_pair": trading_pair,
                "interval": "1m",
                "max_records": max_records,
            },
            timeout=10,
        )
        if not isinstance(result, list):
            raise RuntimeError("minute candle response is not a list")
        return result

    async def scan(self) -> list[OneHourGainerCandidate]:
        now = float(self.clock())
        if not self.entry_quote_assets or self.min_quote_volume_24h is None:
            self.last_diagnostics = {"result": "not_configured", "signal": SIGNAL_NAME, "research_only": True}
            return []
        try:
            tickers, rules = await asyncio.gather(self.client.get_tickers(), self.client.get_trading_rules())
        except Exception as exc:
            self.last_diagnostics = {"result": "market_data_unavailable", "error": type(exc).__name__, "signal": SIGNAL_NAME, "research_only": True}
            return []
        # preselect by quote/volume/spread from ticker snapshots where possible
        prelim = []
        for pair, ticker in tickers.items():
            if "-" not in pair:
                continue
            base, quote = pair.rsplit("-", 1)
            if quote not in self.entry_quote_assets:
                continue
            if base in {"USDT", "USDC", "DAI", "TUSD", "USDE", "FDUSD"}:
                continue
            qv = _decimal(ticker.get("quote_volume"))
            if qv <= ZERO or qv < self.min_quote_volume_24h:
                continue
            prelim.append((pair, ticker, rules.get(pair) or {}))
        prelim.sort(key=lambda x: _decimal(x[1].get("quote_volume")), reverse=True)
        prelim = prelim[: self.max_pairs]

        sem = asyncio.Semaphore(6)

        async def inspect(pair: str, ticker: dict[str, Any], rule: dict[str, Any]) -> OneHourGainerCandidate | None:
            async with sem:
                base, quote = pair.rsplit("-", 1)
                reasons: list[str] = []
                qv = _decimal(ticker.get("quote_volume"))
                latest = _decimal(ticker.get("price"))
                spread = None
                try:
                    book = await self.client.get_order_book(pair, depth=5)
                    bids = book.get("bids") or []
                    asks = book.get("asks") or []
                    if bids and asks:
                        bid = _decimal(bids[0].get("price"))
                        ask = _decimal(asks[0].get("price"))
                        if bid > ZERO and ask > bid:
                            mid = (bid + ask) / Decimal("2")
                            spread = (ask - bid) / mid
                            if spread > self.max_spread_fraction:
                                reasons.append("spread_above_max")
                        else:
                            reasons.append("invalid_bid_ask")
                    else:
                        reasons.append("empty_order_book")
                except Exception:
                    reasons.append("order_book_unavailable")
                try:
                    candles = await self._fetch_minute_candles(pair, max_records=90)
                except Exception as exc:
                    reasons.append(f"minute_candles_unavailable:{type(exc).__name__}")
                    candles = []
                obs: list[OneHourObservation] = []
                for c in candles:
                    ts = _parse_ts(c.get("timestamp"))
                    px = _decimal(c.get("close"))
                    if ts is None or px <= ZERO:
                        continue
                    obs.append(OneHourObservation(timestamp=ts, price=px))
                # also include current ticker as freshest observation if valid
                tts = _safe_float(ticker.get("timestamp"))
                if tts > 0 and latest > ZERO:
                    obs.append(OneHourObservation(timestamp=tts, price=latest))
                obs.sort(key=lambda o: o.timestamp)
                latest_px, ref_px, freshness, calc_reasons = compute_rolling_1h_return(
                    obs, now=now,
                    window_seconds=self.observation_window_seconds,
                    min_coverage_seconds=self.min_coverage_seconds,
                    max_observation_age_seconds=self.max_observation_age_seconds,
                )
                reasons.extend(calc_reasons)
                if latest_px is None or ref_px is None or ref_px <= ZERO:
                    reasons.append("missing_rolling_1h_return")
                change = ZERO
                if latest_px is not None and ref_px is not None and ref_px > ZERO:
                    change = latest_px / ref_px - ONE
                # quality safeguards - reuse existing validated policy inputs where available
                min_notional = _decimal(rule.get("min_notional_size")) if isinstance(rule, dict) else ZERO
                min_order = _decimal(rule.get("min_order_size")) if isinstance(rule, dict) else ZERO
                if not isinstance(rule, dict) or not rule:
                    reasons.append("missing_trading_rule")
                else:
                    if rule.get("supports_market_orders") is False:
                        reasons.append("unsupported_market_orders")
                    if min_order <= ZERO:
                        reasons.append("invalid_trading_rule")
                    if min_notional > Decimal("30"):
                        reasons.append("min_notional_above_initial_entry")
                if qv < self.min_quote_volume_24h:
                    reasons.append("min_quote_volume")
                # suspicious spike guard (research-only flag, not a policy threshold invention)
                if change > Decimal("2.0"):
                    reasons.append("suspicious_spike")
                eligible = len(set(reasons)) == 0
                uniq = tuple(sorted(set(reasons)))
                coverage = (obs[-1].timestamp - obs[0].timestamp) if obs else 0.0
                return OneHourGainerCandidate(
                    trading_pair=pair, base_asset=base, quote_asset=quote,
                    latest_price=latest_px or latest or ZERO,
                    price_60m_ago=ref_px or ZERO,
                    change_1h_fraction=change,
                    change_1h_percent=change * Decimal("100"),
                    quote_volume_24h=qv,
                    spread_fraction=spread,
                    observation_count=len(obs),
                    observation_coverage_seconds=coverage,
                    oldest_observation_ts=obs[0].timestamp if obs else 0.0,
                    newest_observation_ts=obs[-1].timestamp if obs else 0.0,
                    data_freshness=freshness,
                    eligible=eligible,
                    exclusion_reasons=uniq,
                )

        results = await asyncio.gather(*(inspect(p, t, r) for p, t, r in prelim), return_exceptions=True)
        candidates: list[OneHourGainerCandidate] = []
        rejection_counts: dict[str, int] = {}
        for r in results:
            if isinstance(r, Exception):
                rejection_counts["scanner_error"] = rejection_counts.get("scanner_error", 0) + 1
                continue
            if r is None:
                continue
            candidates.append(r)
            if not r.eligible:
                for reason in r.exclusion_reasons:
                    rejection_counts[reason] = rejection_counts.get(reason, 0) + 1
        candidates.sort(key=lambda c: (c.eligible, c.change_1h_fraction, c.quote_volume_24h, -float(c.spread_fraction or 1)), reverse=True)
        eligible = [c for c in candidates if c.eligible]
        self.last_diagnostics = {
            "result": "scanned",
            "signal": SIGNAL_NAME,
            "research_only": True,
            "scanned_pairs": len(prelim),
            "eligible_count": len(eligible),
            "rejected_count": len(candidates) - len(eligible),
            "rejection_counts": dict(sorted(rejection_counts.items())),
            "generated_at": now,
        }
        return candidates
