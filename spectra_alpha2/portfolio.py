"""Portfolio position valuation from confirmed ledger fills and market prices.

Only settled lots with confirmed executed quantity count as holdings. Prices
come from the configured public paper-data feed; a missing or stale price makes
P&L unavailable rather than estimated. No order or ledger mutation happens here.
"""
from __future__ import annotations

import time
from decimal import Decimal, InvalidOperation
from typing import Any

ZERO = Decimal("0")
STALE_SECONDS = 120.0
PRICE_TOLERANCE = Decimal("0.0000000001")


class PortfolioDataError(ValueError):
    """A persisted financial value is invalid; never silently zero it."""


def dec(value: Any) -> Decimal:
    """Best-effort conversion for display/market values only.

    Ledger financial fields use strict_dec() instead; malformed persisted
    records must produce a traceable data-integrity error, not a zero.
    """
    try:
        return Decimal(str(value if value is not None else "0"))
    except (InvalidOperation, ValueError, TypeError):
        return ZERO


def strict_dec(value: Any, field: str, *, lot_id: str = "") -> Decimal:
    """Validate a persisted financial value as an exact, finite Decimal.

    Missing optional values are a legitimate zero; non-empty malformed values
    are a data-integrity error and are never coerced to zero.
    """
    if value is None or value == "":
        return ZERO
    if isinstance(value, bool):
        raise PortfolioDataError("invalid %s for %s: boolean is not a financial value" % (field, lot_id))
    text = value if isinstance(value, str) else str(value)
    try:
        parsed = Decimal(text)
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise PortfolioDataError("invalid %s for %s: %r" % (field, lot_id, text[:80])) from exc
    if not parsed.is_finite():
        raise PortfolioDataError("non-finite %s for %s: %r" % (field, lot_id, text[:80]))
    return parsed


def fmt(value: Decimal | None, places: int = 8) -> str:
    if value is None:
        return "—"
    return f"{value:,.{places}f}"


def pct(value: Decimal | None) -> str:
    if value is None:
        return "—"
    return f"{value * 100:+,.4f}%"


def parse_timestamp(value: Any) -> float | None:
    try:
        stamp = float(value)
        return stamp
    except (TypeError, ValueError, OSError):
        return None


def price_for(tickers: dict[str, dict[str, Any]], pair: str, now: float
              ) -> tuple[Decimal | None, float | None, str]:
    """Return (price, timestamp, availability) for the exact trading pair."""
    ticker = tickers.get(pair)
    if not isinstance(ticker, dict):
        return None, None, "unavailable"
    price = dec(ticker.get("price"))
    if price <= 0:
        return None, None, "unavailable"
    stamp = parse_timestamp(ticker.get("timestamp"))
    if stamp is None or now - stamp > STALE_SECONDS:
        return price, stamp, "stale"
    return price, stamp, "fresh"


def build_rows(lots: list[dict], positions: dict[str, dict], reservations: dict[str, dict],
               tickers: dict[str, dict[str, Any]], *, now: float | None = None,
               stale_seconds: float = STALE_SECONDS) -> list[dict]:
    """Value each confirmed lot. Pending orders are listed but never counted as holdings."""
    now = now or time.time()
    rows: list[dict] = []
    for lot in lots:
        asset = str(lot.get("asset_id") or "unknown")
        lot_id = str(lot.get("lot_id") or "unknown")
        position = positions.get(str(lot.get("position_id") or ""), {})
        reservation = reservations.get(str(lot.get("reservation_id") or ""), {})
        def field(name: str) -> Decimal:
            return strict_dec(lot.get(name), name, lot_id=lot_id)
        filled = field("filled_quantity")
        remaining = field("remaining_quantity")
        held = remaining if remaining > 0 else ZERO
        gross_buy = field("gross_buy_notional")
        buy_fee = field("buy_fee_quote")
        basis = field("remaining_cost_basis_quote")
        if basis <= 0 and held > 0:
            basis = gross_buy + buy_fee  # conservative fee-inclusive fallback
        reserved_exit = field("reserved_exit_quantity")
        sell_fee = field("sell_fee_quote")
        realized = field("realized_pnl_quote")
        gross_sell = field("gross_sell_proceeds")
        status = str(position.get("status") or "UNKNOWN")
        manual_review = bool(position.get("manual_review_required"))
        exception = bool(reservation.get("reconciliation_exception"))
        uncertain = bool(reservation.get("uncertain"))
        state = "open_filled"
        if exception:
            state = "reconciliation_exception"
        elif status == "RESERVED" or filled <= 0:
            state = "reserved"
        elif uncertain:
            state = "uncertain"
        elif held <= 0:
            state = "closed"
        elif reserved_exit > 0:
            state = "pending_exit"

        price, stamp, availability = price_for(tickers, asset, now)
        reference = position.get("reference_price")
        drawdown = None
        if price is not None and reference is not None:
            ref_dec = strict_dec(reference, "reference_price", lot_id=lot_id)
            drawdown = (price / ref_dec - Decimal("1")) if ref_dec > 0 else None
        fresh = held > 0 and availability == "fresh"
        stale = held > 0 and availability == "stale"
        if stale and state in {"open_filled", "pending_exit"}:
            state = "stale_price"
        if uncertain and state not in {"reconciliation_exception"}:
            state = "uncertain"

        # Canonical classification (authoritative for API/dashboard counts).
        if exception:
            classification = "UNKNOWN_PROTECTED"
        elif held > 0 and filled > 0 and status != "RESERVED":
            if reserved_exit > 0:
                classification = "PENDING_EXIT"
            elif state == "uncertain":
                classification = "UNKNOWN_PROTECTED"
            else:
                classification = "CONFIRMED_OPEN_HOLDING"
        elif filled > 0 and held <= 0 and status not in {"RESERVED"}:
            classification = "CLOSED"
        elif status == "RESERVED" or filled <= 0:
            classification = "RESERVED"
        else:
            classification = "UNKNOWN_PROTECTED"

        market_value = held * price if (fresh or stale) and price is not None else None
        net_pnl = market_value - basis if market_value is not None else None
        gross_pnl = (market_value - gross_buy) if market_value is not None else None
        pnl_pct = (net_pnl / basis) if net_pnl is not None and basis > 0 else None
        avg_entry = gross_buy / filled if filled > 0 else None
        fee_inclusive_entry = basis / held if held > 0 else None
        rows.append({
            "asset": asset,
            "position_id": str(lot.get("position_id") or ""),
            "lot_id": str(lot.get("lot_id") or ""),
            # Presentation-only identity of the independent fragment; no money
            # values are changed by exposing it to the desktop view.
            "action_id": str(lot.get("action_id") or "INITIAL"),
            "strategy_origin": str(position.get("strategy_origin") or "—"),
            "position_status": status,
            "state": state,
            "classification": classification,
            "manual_review": manual_review,
            "manual_review_reason": position.get("manual_review_reason"),
            "quantity": fmt(held, 10),
            "filled_quantity": fmt(filled, 10),
            "remaining_quantity": fmt(held, 10),
            "average_entry": fmt(avg_entry, 10),
            "fee_inclusive_entry": fmt(fee_inclusive_entry, 10),
            "market_price": fmt(price, 10) if price is not None else "—",
            "price_timestamp": stamp,
            "price_availability": availability if held > 0 else "not_applicable",
            "cost_basis": fmt(basis, 8),
            "gross_buy_notional": fmt(gross_buy, 8),
            "buy_fee": fmt(buy_fee, 8),
            "reserved_exit_quantity": fmt(reserved_exit, 10),
            "gross_sell_proceeds": fmt(gross_sell, 8),
            "sell_fee": fmt(sell_fee, 8),
            "confirmed_exit_fee": fmt(sell_fee, 8) if sell_fee > 0 else "—",
            "realized_pnl": fmt(realized, 8),
            "market_value": fmt(market_value, 8),
            "unrealized_net": fmt(net_pnl, 8),
            "unrealized_gross": fmt(gross_pnl, 8),
            "pnl_percent": pct(pnl_pct),
            "reference_price": fmt(strict_dec(reference, "reference_price", lot_id=lot_id), 10)
            if reference is not None else "—",
            "drawdown_percent": pct(drawdown),
            "numeric": {
                "drawdown": float(drawdown) if drawdown is not None else None,
                "quantity": float(held), "net": float(net_pnl) if net_pnl is not None else None,
                "gross": float(gross_pnl) if gross_pnl is not None else None,
                "value": float(market_value) if market_value is not None else None,
                "basis": float(basis), "pnl_percent": float(pnl_pct) if pnl_pct is not None else None,
                "price": float(price) if price is not None else None,
            },
            "_net": net_pnl, "_gross": gross_pnl, "_basis": basis,
            "_value": market_value, "_pct": pnl_pct, "_held": held,
            "_realized": realized, "_buy_fee": buy_fee, "_sell_fee": sell_fee,
        })
    rows.sort(key=lambda row: row["asset"])
    return rows


def summarize(rows: list[dict]) -> dict:
    """Totals over confirmed holdings only; pending orders are excluded."""
    priced = [r for r in rows if r["_held"] > 0 and r["_net"] is not None
              and r["price_availability"] == "fresh"]
    unpriced = [r for r in rows if r["_held"] > 0 and (r["_net"] is None or r["price_availability"] != "fresh")]
    invested = sum((r["_basis"] for r in rows if r["_held"] > 0), ZERO)
    value = sum((r["_value"] for r in priced), ZERO)
    net = sum((r["_net"] for r in priced), ZERO)
    gross = sum((r["_gross"] for r in priced), ZERO)
    # Aggregate the exact Decimals captured from the ledger. The formatted
    # display strings must never be parsed back as money (they contain commas).
    realized = sum((r["_realized"] for r in rows), ZERO)
    buy_fees = sum((r["_buy_fee"] for r in rows), ZERO)
    sell_fees = sum((r["_sell_fee"] for r in rows), ZERO)
    total_fees = buy_fees + sell_fees
    gains = [r for r in priced if r["_net"] > PRICE_TOLERANCE]
    losses = [r for r in priced if r["_net"] < -PRICE_TOLERANCE]
    breakeven = [r for r in priced if abs(r["_net"]) <= PRICE_TOLERANCE]
    return {
        "invested_cost_basis": fmt(invested, 8),
        "market_value": fmt(value, 8),
        "unrealized_net": fmt(net, 8),
        "unrealized_gross": fmt(gross, 8),
        "unrealized_percent": pct(net / invested if priced and invested > 0 else None),
        "realized": fmt(realized, 8),
        "total_fees": fmt(total_fees, 8),
        "profitable_count": len(gains),
        "losing_count": len(losses),
        "breakeven_count": len(breakeven),
        "unpriced_count": len(unpriced),
        "holding_count": len([r for r in rows if r["_held"] > 0]),
        # Additive presentation metadata: how many holdings have a fresh price.
        "priced_count": len(priced),
        "pending_count": len([r for r in rows if r["state"] in {"reserved", "pending_exit"}]),
        "exception_count": len([r for r in rows if r["state"] == "reconciliation_exception"]),
        "uncertain_count": len([r for r in rows if r["state"] == "uncertain"]),
        "stale_count": len([r for r in rows if r["price_availability"] == "stale"]),
        "indicator": "profit" if net > PRICE_TOLERANCE else ("loss" if net < -PRICE_TOLERANCE else "neutral"),
        "numeric": {"net": float(net), "value": float(value), "invested": float(invested)},
        "_net": net, "_invested": invested, "_value": value,
    }
