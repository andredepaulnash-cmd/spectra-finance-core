"""Read-only public market data and chart datasets for Spectra Intelligence.

This module is deliberately independent of the trading Core, the Governor and
the paper execution adapter. It only reads Kraken public REST endpoints and
normalises real candles. It never places orders, never holds credentials and
never invents a price, candle, volume or timestamp.

The chart itself is rendered by the desktop frontend from the normalised
dataset returned here. The language model is given a compact factual summary
of that dataset; it is not asked to generate chart graphics.
"""
from __future__ import annotations

import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Callable

KRAKEN_PUBLIC_BASE = "https://api.kraken.com/0/public"
SOURCE_LABEL = "Kraken public OHLC (read-only)"
INTERVAL_MINUTES = (1, 5, 15, 60, 240, 1440, 10080)
INTERVAL_LABELS = {1: "1m", 5: "5m", 15: "15m", 60: "1h", 240: "4h", 1440: "1d", 10080: "1w"}
PERIOD_SECONDS = {"24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}
CHART_TYPES = ("candlestick", "line", "volume", "combo")

# Kraken uses the XBT ticker for Bitcoin. Aliases are display only; every
# resolved pair is validated against Kraken's public AssetPairs endpoint.
BASE_ALIASES = {
    "btc": "XBT", "xbt": "XBT", "bitcoin": "XBT",
    "eth": "ETH", "ethereum": "ETH",
    "sol": "SOL", "solana": "SOL",
    "ada": "ADA", "cardano": "ADA",
    "xrp": "XRP", "ripple": "XRP",
    "dot": "DOT", "polkadot": "DOT",
    "doge": "DOGE", "dogecoin": "DOGE",
    "link": "LINK", "chainlink": "LINK",
    "avax": "AVAX", "avalanche": "AVAX",
    "ltc": "LTC", "litecoin": "LTC",
    "bnb": "BNB", "matic": "MATIC", "arb": "ARB", "opt": "OPT",
}
QUOTE_ALIASES = {"usd": "USD", "usdt": "USDT", "eur": "EUR", "gbp": "GBP"}


class MarketDataError(Exception):
    """A bounded, classified public-data failure. No data is fabricated."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(detail or reason)
        self.reason = reason
        self.detail = detail or reason


@dataclass
class ChartRequest:
    asset: str = "XBT"
    quote: str = "USD"
    interval: int = 60
    period: str = "24h"
    chart_type: str = "candlestick"
    explicit_pair: str | None = None
    notes: list[str] = field(default_factory=list)

    @property
    def requested_pair(self) -> str:
        return self.explicit_pair or f"{self.asset}/{self.quote}"


@dataclass(frozen=True)
class KrakenPair:
    name: str
    altname: str
    wsname: str = ""


def _words(message: str) -> str:
    return " " + re.sub(r"[^a-z0-9/_-]+", " ", (message or "").lower()) + " "


def is_chart_request(message: str) -> bool:
    """Deterministic intent detection. No model call is required to render a chart."""
    text = _words(message)
    if re.search(r"\b(chart|candlestick|candle stick|graph|plot|price history|historical price|"
                 r"price over|price chart|volume chart|show me the price|charted)\b", text):
        return True
    if re.search(r"\b(compare|comparison)\b.*\b(btc|bitcoin|eth|ethereum|sol|solana|xbt|"
                 r"ada|xrp|doge|price|market data)\b", text):
        return True
    return bool(re.search(r"\b(draw|show|display|bring up|pull up)\b.*\b(price|btc|bitcoin|eth|"
                          r"ethereum|sol|market data|candles|ohlc)\b", text))


def parse_chart_request(message: str) -> ChartRequest | None:
    """Extract asset, pair, interval, period and chart type with safe defaults."""
    if not is_chart_request(message):
        return None
    text = _words(message)
    request = ChartRequest()

    # Explicit pair notation is the strongest signal: BTC/USD, BTC-USD, BTCUSD, XBTUSDT.
    explicit = re.search(r"\b([a-z]{3,10})\s*[/_-]\s*(usdt|usd|eur|gbp)\b", text)
    if explicit:
        base, quote = explicit.group(1), explicit.group(2)
        if base in BASE_ALIASES and quote in QUOTE_ALIASES:
            request.asset = BASE_ALIASES[base]
            request.quote = QUOTE_ALIASES[quote]
            request.explicit_pair = f"{request.asset}/{request.quote}"
    else:
        glued = re.search(r"\b(btcusdt|xbtusdt|btcusd|xbtusd|ethusdt|ethusd|solusd)\b", text)
        if glued:
            token = glued.group(1)
            quote = "USDT" if token.endswith("usdt") else "USD"
            base = token[:-4] if quote == "USDT" else token[:-3]
            if base in BASE_ALIASES:
                request.asset = BASE_ALIASES[base]
                request.quote = quote
                request.explicit_pair = f"{request.asset}/{request.quote}"
        else:
            for word, base in BASE_ALIASES.items():
                if re.search(r"\b" + re.escape(word) + r"\b", text):
                    request.asset = base
                    break
            for word, quote in QUOTE_ALIASES.items():
                if re.search(r"\b" + re.escape(word) + r"\b", text):
                    request.quote = quote
                    break

    interval_match = re.search(r"\b(1|5|15|30|60|240|1440|10080)\s*(m|min|minute|h|hour|w|week)s?\b", text)
    if interval_match:
        amount = int(interval_match.group(1))
        unit = interval_match.group(2)[0]
        if unit == "m":
            minutes = amount
        elif unit == "h":
            minutes = amount * 60
        elif unit == "w":
            minutes = amount * 10080
        else:
            minutes = amount * 1440
        if minutes in INTERVAL_MINUTES:
            request.interval = minutes
        else:
            request.interval = min(INTERVAL_MINUTES, key=lambda x: abs(x - minutes))
            request.notes.append(
                f"Requested {amount}{unit} candles are not supported by the public feed; "
                f"using {INTERVAL_LABELS[request.interval]} instead.")
    elif re.search(r"\b(4\s*h|four hour|4 hour)\b", text):
        request.interval = 240
    elif re.search(r"\b(daily|day candles|each day)\b", text):
        request.interval = 1440

    period_match = re.search(r"\b(24|7|30)\s*(h|hours?|d|days?)\b", text)
    if period_match:
        amount = int(period_match.group(1))
        request.period = f"{amount}h" if amount == 24 and period_match.group(2).startswith("h") else f"{amount}d"
    elif re.search(r"\b(week|weekly)\b", text):
        request.period = "7d"
    elif re.search(r"\b(month|monthly)\b", text):
        request.period = "30d"

    if re.search(r"\b(volume|volumes)\b", text) and not re.search(r"\b(price|candle)\b", text):
        request.chart_type = "volume"
    elif re.search(r"\b(line chart|line graph|plot the price)\b", text):
        request.chart_type = "line"
    elif re.search(r"\b(both price and volume|price and volume|combination|combo)\b", text):
        request.chart_type = "combo"
    elif re.search(r"\b(candlestick|candle stick|candles|ohlc)\b", text):
        request.chart_type = "candlestick"
    return request


class KrakenPublicFeed:
    """Small, cached, fail-closed adapter over Kraken public endpoints."""

    def __init__(self, *, opener: Callable | None = None, now: Callable[[], float] = time.time,
                 timeout: float = 12.0) -> None:
        self._opener = opener or urllib.request.urlopen
        self._now = now
        self._timeout = timeout
        self._pairs: dict[str, KrakenPair] = {}
        self._pairs_at = 0.0
        self._cache: dict[tuple, tuple[float, dict]] = {}
        self.cache_ttl = 30.0

    def _request(self, endpoint: str, params: dict[str, str]) -> dict:
        url = f"{KRAKEN_PUBLIC_BASE}/{endpoint}?" + urllib.parse.urlencode(params)
        request = urllib.request.Request(
            url, headers={"User-Agent": "SpectraFinanceAlpha2/2.0 (public market data)"})
        try:
            with self._opener(request, timeout=self._timeout) as response:
                body = json.loads(response.read().decode("utf-8"))
        except socket.timeout:
            raise MarketDataError("timeout", "Kraken public data request timed out.") from None
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                reason = "rate_limited"
            elif 500 <= exc.code < 600:
                reason = "provider_outage"
            else:
                reason = "provider_error"
            raise MarketDataError(reason, f"Kraken public data returned HTTP {exc.code}.") from None
        except (urllib.error.URLError, OSError):
            raise MarketDataError("network_failure", "Kraken public data is unreachable.") from None
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            raise MarketDataError("provider_error", "Kraken public data returned invalid JSON.") from None
        if not isinstance(body, dict):
            raise MarketDataError("provider_error", "Kraken public data returned an unexpected payload.")
        errors = body.get("error") or []
        if errors:
            raise MarketDataError("unsupported_pair" if any("pair" in str(e).lower() for e in errors)
                                  else "provider_error", "; ".join(str(e) for e in errors)[:300])
        result = body.get("result")
        if not isinstance(result, dict):
            raise MarketDataError("provider_error", "Kraken public data returned no result object.")
        return result

    def asset_pairs(self) -> dict[str, KrakenPair]:
        if self._pairs and self._now() - self._pairs_at < 3600:
            return self._pairs
        result = self._request("AssetPairs", {})
        pairs: dict[str, KrakenPair] = {}
        for name, info in result.items():
            if not isinstance(info, dict):
                continue
            pairs[name] = KrakenPair(
                name=name,
                altname=str(info.get("altname") or name),
                wsname=str(info.get("wsname") or ""),
            )
        if not pairs:
            raise MarketDataError("provider_error", "Kraken returned no tradable market pairs.")
        self._pairs = pairs
        self._pairs_at = self._now()
        return pairs

    def resolve_pair(self, asset: str, quote: str) -> KrakenPair | None:
        pairs = self.asset_pairs()
        candidates = [f"{asset}{quote}"]
        if asset == "XBT":
            candidates.append(f"BTC{quote}")
        for candidate in candidates:
            if candidate in pairs:
                return pairs[candidate]
        for pair in pairs.values():
            alt = pair.altname.replace("/", "").upper()
            if alt in candidates:
                return pair
        return None

    def _cached(self, key: tuple, fetch: Callable[[], dict]) -> dict:
        existing = self._cache.get(key)
        if existing and self._now() - existing[0] < self.cache_ttl:
            return existing[1]
        value = fetch()
        self._cache[key] = (self._now(), value)
        return value

    def ohlc(self, pair: KrakenPair, interval: int, period: str) -> dict:
        """Fetch, validate and normalise real candles. Never fill missing candles."""
        key = (pair.name, interval, period)
        return self._cached(key, lambda: self._fetch_ohlc(pair, interval, period))

    def _fetch_ohlc(self, pair: KrakenPair, interval: int, period: str) -> dict:
        result = self._request("OHLC", {"pair": pair.name, "interval": str(interval)})
        rows = result.get(pair.name) or result.get(pair.altname) or []
        if not isinstance(rows, list) or len(rows) < 2:
            raise MarketDataError("insufficient_data", "Kraken returned fewer than two candles.")
        seconds = PERIOD_SECONDS.get(period, PERIOD_SECONDS["24h"])
        now = self._now()
        start = now - seconds
        candles: list[dict] = []
        dropped_invalid = 0
        excluded_incomplete = 0
        for row in rows:
            if not isinstance(row, list) or len(row) < 8:
                dropped_invalid += 1
                continue
            try:
                ts = float(row[0])
                o, h, l, c, vwap, volume, count = (float(x) for x in row[1:8])
            except (TypeError, ValueError):
                dropped_invalid += 1
                continue
            if not (ts > 0 and o > 0 and h > 0 and l > 0 and c > 0
                    and h >= max(o, c) and l <= min(o, c) and volume >= 0):
                dropped_invalid += 1
                continue
            if ts < start or ts > now:
                continue
            # Kraken's final candle is the still-forming current interval. It
            # is excluded so a chart never presents an incomplete bar as final.
            if ts > now - interval * 60:
                excluded_incomplete += 1
                continue
            if candles and ts <= candles[-1]["timestamp"]:
                dropped_invalid += 1
                continue
            candles.append({
                "timestamp": ts, "open": o, "high": h, "low": l, "close": c,
                "vwap": vwap, "volume": volume, "trades": int(count),
            })
        if len(candles) < 2:
            raise MarketDataError(
                "stale_data", "No complete candles in the requested window; the public feed may be stale.")
        ticker = self._ticker(pair)
        closes = [c["close"] for c in candles]
        first, last = closes[0], closes[-1]
        stats = {
            "current_price": ticker.get("last") if ticker else last,
            "period_open": first,
            "period_close": last,
            "change": last - first,
            "change_percent": ((last / first) - 1) * 100 if first else 0.0,
            "period_high": max(c["high"] for c in candles),
            "period_low": min(c["low"] for c in candles),
            "total_volume": sum(c["volume"] for c in candles),
            "average_volume": sum(c["volume"] for c in candles) / len(candles),
            "direction": "up" if last > first else ("down" if last < first else "flat"),
            "notable_move_percent": max(
                abs((c["close"] / c["open"]) - 1) * 100 for c in candles if c["open"]),
        }
        return {
            "pair": pair.name,
            "kraken_pair": pair.name,
            "altname": pair.altname,
            "source": SOURCE_LABEL,
            "interval_minutes": interval,
            "interval_label": INTERVAL_LABELS.get(interval, f"{interval}m"),
            "period": period,
            "fetched_at": now,
            "candle_count": len(candles),
            "dropped_invalid_candles": dropped_invalid,
            "excluded_incomplete_candles": excluded_incomplete,
            "candles": candles,
            "stats": stats,
            "indicators": _indicators(candles),
        }

    def _ticker(self, pair: KrakenPair) -> dict:
        try:
            result = self._cached(("ticker", pair.name),
                                  lambda: self._request("Ticker", {"pair": pair.name}))
        except MarketDataError:
            return {}
        info = result.get(pair.name) or result.get(pair.altname) or {}
        try:
            return {"last": float(info.get("c", [0])[0]),
                    "volume": float(info.get("v", [0])[-1])}
        except (TypeError, ValueError, IndexError):
            return {}


def _indicators(candles: list[dict]) -> dict:
    """Technical values derived strictly from the retrieved closes and volumes."""
    closes = [c["close"] for c in candles]
    volumes = [c["volume"] for c in candles]
    sma = sum(closes[-20:]) / min(20, len(closes)) if closes else None
    ema = None
    if closes:
        period = min(20, len(closes))
        ema = sum(closes[:period]) / period
        for value in closes[period:]:
            ema = (value * 2 / (period + 1)) + (ema * (period - 1) / (period + 1))
    rsi = None
    if len(closes) > 14:
        gains = [max(0.0, closes[i] - closes[i - 1]) for i in range(-14, 0)]
        losses = [max(0.0, closes[i - 1] - closes[i]) for i in range(-14, 0)]
        avg_gain = sum(gains) / 14
        avg_loss = sum(losses) / 14
        if avg_loss:
            rsi = 100 - (100 / (1 + avg_gain / avg_loss))
        elif avg_gain:
            rsi = 100.0
        else:
            rsi = 50.0
    return {
        "sma_20": sma,
        "ema_20": ema,
        "rsi_14": rsi,
        "average_volume_20": sum(volumes[-20:]) / min(20, len(volumes)) if volumes else None,
        "last_close": closes[-1] if closes else None,
        "above_sma_20": (closes[-1] > sma) if (closes and sma is not None) else None,
    }


THE_FEED = KrakenPublicFeed()
MARKET_DATA_STATE: dict = {"available": None, "last_checked_at": 0.0, "last_error": None}


def market_data_availability() -> dict:
    """Runtime evidence only. Unknown until a real public-data request occurs."""
    return {
        "available": MARKET_DATA_STATE["available"],
        "last_checked_at": MARKET_DATA_STATE["last_checked_at"],
        "last_error": MARKET_DATA_STATE["last_error"],
        "source": SOURCE_LABEL,
    }


def build_chart(request: ChartRequest, *, feed: KrakenPublicFeed | None = None) -> dict:
    """Return a chart payload. Data errors are explicit; no dataset is invented."""
    active = feed or THE_FEED
    asset = BASE_ALIASES.get(request.asset.lower(), request.asset)
    quote = QUOTE_ALIASES.get(request.quote.lower(), request.quote)
    pair = active.resolve_pair(asset, quote)
    notes = list(request.notes)
    if pair is None and quote != "USD":
        fallback = active.resolve_pair(asset, "USD")
        if fallback is not None:
            notes.append(
                f"{request.asset}/{request.quote} is not a supported Kraken market; "
                f"showing {fallback.altname} instead.")
            pair = fallback
    if pair is None:
        raise MarketDataError(
            "unsupported_pair",
            f"No supported Kraken market for {request.requested_pair}. "
            f"Try BTC/USD, ETH/USD or SOL/USD.")
    dataset = active.ohlc(pair, request.interval, request.period)
    MARKET_DATA_STATE.update(available=True, last_checked_at=active._now(), last_error=None)
    return {
        "ok": True,
        "type": request.chart_type,
        "requested_pair": request.requested_pair,
        "notes": notes,
        "dataset": dataset,
    }


def chart_error_payload(error: MarketDataError, request: ChartRequest | None = None) -> dict:
    MARKET_DATA_STATE.update(available=False, last_checked_at=time.time(), last_error=error.reason)
    return {
        "ok": False,
        "error": error.reason,
        "detail": error.detail,
        "requested_pair": request.requested_pair if request else None,
        "notes": ["No chart was rendered because verified public data was unavailable."],
    }


def market_summary(dataset: dict) -> str:
    """Deterministic explanation derived only from retrieved candle values."""
    stats = dataset["stats"]
    indicators = dataset.get("indicators") or {}
    start = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(dataset["candles"][0]["timestamp"]))
    end = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(dataset["candles"][-1]["timestamp"]))
    lines = [
        f"{dataset['pair']} · {dataset['interval_label']} candles · {dataset['period']} · "
        f"{dataset['candle_count']} complete candles · source: {dataset['source']} · "
        f"last update {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(dataset['fetched_at']))}.",
        f"Window {start} → {end}. Current price {stats['current_price']:.4f}. "
        f"Period open {stats['period_open']:.4f}, close {stats['period_close']:.4f}; "
        f"change {stats['change_percent']:+.2f}% ({stats['direction']}).",
        f"Period high {stats['period_high']:.4f}, low {stats['period_low']:.4f}. "
        f"Total volume {stats['total_volume']:.2f}; average per candle {stats['average_volume']:.2f}. "
        f"Largest single-candle move {stats['notable_move_percent']:.2f}%.",
    ]
    if indicators.get("rsi_14") is not None:
        lines.append(
            f"Derived indicators (from these candles only): SMA20 {indicators['sma_20']:.4f}, "
            f"EMA20 {indicators['ema_20']:.4f}, RSI14 {indicators['rsi_14']:.1f}, "
            f"close {'above' if indicators['above_sma_20'] else 'below'} SMA20. "
            f"These are observations, not predictions.")
    if dataset.get("excluded_incomplete_candles"):
        lines.append("The still-forming current candle was excluded rather than shown as final.")
    return "\n".join(lines)


def chart_context_message(message: str, chart: dict) -> str:
    """Compact factual context for the model; it must not invent chart graphics."""
    if not chart.get("ok"):
        return (f"The user asked: {message}\nVerified public market data was unavailable "
                f"({chart.get('error')}: {chart.get('detail')}). Explain this honestly. "
                f"Do not claim a chart was displayed and do not invent prices.")
    data = chart["dataset"]
    stats = data["stats"]
    indicators = data.get("indicators") or {}
    notes = "; ".join(chart.get("notes") or [])
    return (
        f"The user asked: {message}\n"
        f"Spectra has ALREADY rendered a {chart['type']} chart inside the conversation from "
        f"verified public data. Do not say charts are unavailable and do not generate SVG/HTML. "
        f"Market: {data['pair']} (requested {chart['requested_pair']}), "
        f"{data['interval_label']} candles, {data['period']}, {data['candle_count']} complete candles, "
        f"source {data['source']}. Notes: {notes or 'none'}.\n"
        f"Observed: price {stats['current_price']:.4f}; period open {stats['period_open']:.4f}; "
        f"close {stats['period_close']:.4f}; change {stats['change_percent']:+.2f}%; "
        f"high {stats['period_high']:.4f}; low {stats['period_low']:.4f}; "
        f"volume {stats['total_volume']:.2f}; direction {stats['direction']}.\n"
        f"Derived: SMA20 {indicators.get('sma_20')}, EMA20 {indicators.get('ema_20')}, "
        f"RSI14 {indicators.get('rsi_14')}. Explain only these facts; no predictions, no "
        f"investment advice, no claim of execution. Keep it concise."
    )
