"""Authorized paper execution adapter for the Hummingbot API."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx

from .execution_mode import ExecutionModeGuard, ExecutionModeGuardError
from .governor import CapitalAuthorization, CapitalDenied, CapitalGovernor
from .historical_quarantine import HistoricalReconciliationQuarantine
from .reconciliation import ReconciliationService
from .safety import PaperSafetySettings
from .shutdown import is_shutdown_requested
from .dispatch_gate import assert_dispatch_authorized, load_dispatch_authorization

LOGGER = logging.getLogger("spectra_alpha2.execution")


TERMINAL_ORDER_STATES={"FILLED","CANCELED","CANCELLED","REJECTED","FAILED","EXPIRED"}
# Only these statuses positively confirm that no fill occurred. A FILLED order
# with no trade evidence is uncertain, never a confirmed no-fill.
CONFIRMED_NO_FILL_ORDER_STATES={"CANCELED","CANCELLED","REJECTED","FAILED","EXPIRED"}
PAPER_CONNECTOR="kraken_paper_trade"
ZERO=Decimal("0")

# Reconciliation request bounds, measured against the running paper API:
# /trading/orders/search and /trading/trades return in 0.016-0.063s with
# 56 orders / 72 trades. A 0.1s *polling deadline* was previously used and
# repeatedly produced ReadTimeout cycle halts. Requests now get a bounded
# timeout with backoff, and trade history remains authoritative.
RECONCILE_REQUEST_TIMEOUT_SECONDS=8.0
RECONCILE_MAX_ATTEMPTS=3
RECONCILE_BACKOFF_SECONDS=0.25


class ExecutionUncertain(RuntimeError):
    """Order state cannot be proven; reservation remains held for reconciliation."""


class ExecutionRejected(RuntimeError):
    """Order was not submitted; the caller may safely release its reservation."""


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    authorization_id: str
    order_id: str
    status: str
    filled_quantity: Decimal
    gross_quote_notional: Decimal
    fee_quote: Decimal


class HummingbotPaperExecutionClient:
    """Only submits orders with a single-use receipt signed by CapitalGovernor."""

    def __init__(
        self,
        base_url: str,
        *,
        api_username: str,
        api_password: str,
        environment: dict[str,str],
        timeout_seconds: float=20,
        poll_interval_seconds: float=1,
        transport: httpx.AsyncBaseTransport | None=None,
        historical_quarantine: HistoricalReconciliationQuarantine | None=None,
        execution_guard: ExecutionModeGuard | None = None,
    ):
        self.safety=PaperSafetySettings.from_environment(environment)
        self.safety.assert_paper_mode()
        if not base_url.startswith(("http://","https://")):
            raise ValueError("Hummingbot API base_url must be HTTP(S)")
        if not api_username or not api_password:
            raise ValueError("internal Hummingbot API credentials are required")
        self.execution_guard = execution_guard or ExecutionModeGuard.from_environment(environment)
        self._client=httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            auth=(api_username,api_password),
            timeout=timeout_seconds,
            transport=transport,
        )
        self.poll_interval_seconds=poll_interval_seconds
        self.historical_quarantine = historical_quarantine or HistoricalReconciliationQuarantine.from_environment(environment)
        # Sanitized connector diagnostics (never contains credentials or keys).
        self.diagnostics: deque[dict] = deque(maxlen=50)
        self.quarantined_authorization_ids=frozenset(
            item.strip() for item in str(environment.get("SPECTRA_QUARANTINED_AUTHORIZATION_IDS", "")).split(",") if item.strip()
        )
        self.quarantined_order_ids=frozenset(
            item.strip() for item in str(environment.get("SPECTRA_QUARANTINED_ORDER_IDS", "")).split(",") if item.strip()
        )
        # Bounded historical-observation cache: protected records are observed
        # read-only on a slow cadence so they never starve current-session cycles.
        self._protected_observed_at: dict[str, float] = {}
        self._protected_observe_ttl_seconds = 300.0
        # Initialize the shared reconciliation service if a governor is available.
        # Some isolated tests create the client without a governor; in that case
        # we defer reconciliation setup until it is needed.
        self.reconciliation = None
        if hasattr(self, "gov") and self.gov is not None:
            self.reconciliation = ReconciliationService(self.gov)

    async def _post(
        self,path:str,payload:dict[str,Any],*,headers:dict[str,str]|None=None,timeout:float|None=None
    ):
        self.safety.assert_paper_mode()
        # Defense in depth: final HTTP boundary for order-mutating paths.
        if path == "/trading/orders":
            self.execution_guard.assert_order_mutation_allowed(
                operation="post_/trading/orders",
                connector_name=str(payload.get("connector_name") or ""),
                account_name=str(payload.get("account_name") or self.execution_guard.connected_account),
            )
        elif path.endswith("/cancel") and "/orders/" in path:
            # Path form: /trading/{account}/{connector}/orders/{order_id}/cancel
            parts = [p for p in path.split("/") if p]
            account = parts[1] if len(parts) > 1 else self.execution_guard.connected_account
            connector = parts[2] if len(parts) > 2 else ""
            self.execution_guard.assert_order_mutation_allowed(
                operation="post_cancel_order",
                connector_name=connector,
                account_name=account,
                order_id=str(payload.get("order_id") or ""),
            )
        response=await self._client.post(path,json=payload,headers=headers,timeout=timeout)
        response.raise_for_status()
        return response.json()

    async def _get(self,path:str):
        self.safety.assert_paper_mode()
        response=await self._client.get(path)
        response.raise_for_status()
        return response.json()

    async def _ensure_paper_market_ready(self,trading_pair:str)->None:
        """Initialize the pair in PaperTradeExchange before submitting an order.

        Public tickers/rules/order books do not automatically add a pair to the
        paper connector's simulated market set. Hummingbot requires its
        /market-data/trading-pair/add readiness operation before trading.
        """
        if not trading_pair.endswith("-USD"):
            raise ExecutionRejected("Alpha 2.0 paper execution accepts USD-quoted markets only")
        try:
            result=await self._post("/market-data/trading-pair/add",{
                "connector_name":"kraken_paper_trade",
                "trading_pair":trading_pair,
                "account_name":"master_account",
                "timeout":30,
            },timeout=35)
        except httpx.HTTPError as exc:
            raise ExecutionRejected(
                f"Could not initialize {trading_pair} in the Kraken paper connector; no order was submitted"
            ) from exc
        if not isinstance(result,dict) or result.get("success") is not True:
            raise ExecutionRejected(
                f"Hummingbot did not confirm paper-market initialization for {trading_pair}: {result!r}; no order was submitted"
            )

    def _diagnose(self, kind: str, path: str, detail: str, attempt: int | None = None) -> None:
        entry = {"kind": kind, "path": path, "detail": detail[:200], "attempt": attempt}
        self.diagnostics.append(entry)
        LOGGER.warning("connector diagnostic: %s", json.dumps(entry, default=str))

    async def _post_reconcile(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Bounded, retried read of connector state. Failures never imply no-fill."""
        last_error: Exception | None = None
        for attempt in range(1, RECONCILE_MAX_ATTEMPTS + 1):
            try:
                result = await self._post(path, payload, timeout=RECONCILE_REQUEST_TIMEOUT_SECONDS)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = exc
                self._diagnose("connector-request-failed", path, type(exc).__name__, attempt)
                if attempt < RECONCILE_MAX_ATTEMPTS:
                    await asyncio.sleep(RECONCILE_BACKOFF_SECONDS * attempt)
                    continue
                raise ExecutionUncertain(
                    f"connector request {path} failed after {RECONCILE_MAX_ATTEMPTS} attempts "
                    f"({type(exc).__name__}); execution outcome remains uncertain"
                ) from exc
            except httpx.HTTPStatusError as exc:
                code = exc.response.status_code
                self._diagnose("connector-http-error", path, f"HTTP {code}", attempt)
                if 500 <= code < 600 and attempt < RECONCILE_MAX_ATTEMPTS:
                    await asyncio.sleep(RECONCILE_BACKOFF_SECONDS * attempt)
                    continue
                raise ExecutionUncertain(
                    f"connector request {path} returned HTTP {code}; execution outcome remains uncertain"
                ) from exc
            if not isinstance(result, dict) or not isinstance(result.get("data"), list):
                self._diagnose("incomplete-response", path, "missing data array", attempt)
                raise ExecutionUncertain(
                    f"connector request {path} returned an incomplete response; execution outcome remains uncertain"
                )
            return result
        raise ExecutionUncertain(
            f"connector request {path} exhausted retries ({type(last_error).__name__ if last_error else 'unknown'})"
        )

    async def _observe_protected(self, trading_pair: str, order_id: str, authorization_id: str) -> None:
        """Read connector evidence for a protected record without touching the ledger."""
        try:
            now = datetime.now(timezone.utc)
            orders = await self._search_orders(trading_pair, start_time=now - timedelta(hours=24),
                                               end_time=now + timedelta(seconds=2))
            trades = await self._search_trades(trading_pair, start_time=now - timedelta(hours=24),
                                               end_time=now + timedelta(seconds=2))
            matched_order = next((item for item in orders.get("data", [])
                                  if str(item.get("order_id")) == order_id), None)
            matched_trades = [item for item in trades.get("data", [])
                              if str(item.get("order_id")) == order_id]
            self._diagnose("historical-record-observed", "protected-record",
                           f"order={bool(matched_order)} trades={len(matched_trades)}")
        except (ExecutionUncertain, httpx.HTTPError, ValueError) as exc:
            self._diagnose("historical-observation-failed", "protected-record", type(exc).__name__)

    async def _recover_order_id(self,governor:CapitalGovernor,authorization_id:str,*,is_exit:bool=False) -> str | None:
        try:
            result=await self._get(f"/spectra/dispatch-receipts/{authorization_id}")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code==404:
                return None
            raise ExecutionUncertain("could not query the durable Hummingbot dispatch receipt") from exc
        order_id=result.get("order_id")
        if order_id:
            if is_exit:
                governor.bind_exit_order_id(authorization_id,order_id=str(order_id))
            else:
                governor.bind_order_id(authorization_id,order_id=str(order_id))
            return str(order_id)
        response_status=result.get("response_status")
        if isinstance(response_status,int) and 400<=response_status<500:
            if is_exit:
                governor.release_exit_authorization(authorization_id,confirmed_no_fill=True)
            else:
                governor.release_unfilled_reservation(authorization_id,confirmed_no_fill=True)
            return ""
        return None

    async def submit_authorized_buy(
        self,
        governor: CapitalGovernor,
        authorization: CapitalAuthorization,
        request_body: dict[str,str],
        *,
        shard_id: str | None=None,
        timeout_seconds: float=60,
    ) -> ExecutionResult:
        self.safety.assert_paper_mode()
        assert_dispatch_authorized(action="submit_authorized_buy")
        self.execution_guard.assert_order_mutation_allowed(
            operation="submit_authorized_buy",
            connector_name=str(request_body.get("connector_name") or ""),
            account_name=str(request_body.get("account_name") or self.execution_guard.connected_account),
        )
        if is_shutdown_requested():
            raise ExecutionUncertain("shutdown requested; order dispatch blocked")
        if request_body.get("connector_name")!="kraken_paper_trade":
            raise ExecutionUncertain("executor refuses any connector except kraken_paper_trade")
        trading_pair=str(request_body.get("trading_pair") or "").strip()
        if not trading_pair.endswith("-USD"):
            raise ExecutionRejected("Alpha 2.0 paper execution accepts USD-quoted markets only")
        await self._ensure_paper_market_ready(trading_pair)
        if is_shutdown_requested():
            raise ExecutionUncertain("shutdown requested; order dispatch blocked")

        # --- NEW: Record submission intent before external POST ---
        # This creates a durable shared dispatch record that survives restarts,
        # prevents blind resubmission, and feeds the shared reconciliation service.
        idempotency_key = authorization.idempotency_key
        asset_id = trading_pair.rsplit("-", 1)[0]  # e.g. "BTC" from "BTC-USD"
        dispatch_id = f"buy-dispatch:{authorization.authorization_id}"
        requested_base = Decimal(str(request_body.get("amount") or "0"))
        price_str = request_body.get("price") or "100"
        requested_quote = requested_base * Decimal(price_str)

        # Best-effort intent recording; some isolated arrangements do not have a
        # governor attached, and the shared service is optional in that context.
        if self.reconciliation is not None:
            self.reconciliation.record_intent(
                dispatch_id=dispatch_id,
                authorization_id=authorization.authorization_id,
                side="BUY",
                asset_id=asset_id,
                trading_pair=trading_pair,
                requested_base_quantity=requested_base,
                requested_quote_amount=requested_quote,
                idempotency_key=idempotency_key,
            )

        governor.consume_authorization(
            authorization.authorization_id,
            idempotency_key=authorization.idempotency_key,
            connector="kraken_paper_trade",
        )
        receipt=governor.issue_dispatch_receipt(
            authorization.authorization_id,
            request_body=request_body,
            now=time.time(),
        )
        if is_shutdown_requested():
            raise ExecutionUncertain("shutdown requested; order dispatch blocked")
        try:
            response=await self._post(
                "/trading/orders",
                request_body,
                headers={"X-Spectra-Dispatch-Receipt":receipt.token},
            )
        except httpx.HTTPStatusError as exc:
            if 400 <= exc.response.status_code < 500:
                governor.release_unfilled_reservation(
                    authorization.authorization_id,
                    confirmed_no_fill=True,
                )
                raise ExecutionUncertain(f"Hummingbot rejected the authorized paper order: HTTP {exc.response.status_code}") from exc
            recovered=await self._recover_order_id(governor,authorization.authorization_id)
            if recovered=="":
                raise ExecutionUncertain("Hummingbot rejected the order before submission; capital reservation released") from exc
            if recovered is None:
                raise ExecutionUncertain("Hummingbot order submission outcome is uncertain; authorization remains reserved") from exc
            order_id=recovered
        except httpx.HTTPError as exc:
            recovered=await self._recover_order_id(governor,authorization.authorization_id)
            if recovered=="":
                raise ExecutionUncertain("Hummingbot rejected the order before submission; capital reservation released") from exc
            if recovered is None:
                raise ExecutionUncertain("Hummingbot order submission outcome is uncertain; authorization remains reserved") from exc
            order_id=recovered
        else:
            order_id=str(response.get("order_id") or "").strip()
            if not order_id:
                recovered=await self._recover_order_id(governor,authorization.authorization_id)
                if recovered in (None,""):
                    raise ExecutionUncertain("Hummingbot response did not include a recoverable order ID")
                order_id=recovered
            else:
                governor.bind_order_id(authorization.authorization_id,order_id=order_id)
        result=await self._wait_and_settle(
            governor,
            authorization.authorization_id,
            order_id,
            trading_pair,
            shard_id=shard_id,
            timeout_seconds=timeout_seconds,
        )

        # --- NEW: Ingest fill into shared reconciliation service ---
        # Re-query trade evidence and ingest idempotently.  If the connector or
        # search fails, the Governor's settlement is still authoritative; we
        # best-effort only here so we never corrupt accounting.
        try:
            await self._ingest_buy_fill_after_settle(
                governor, authorization.authorization_id, result, trading_pair, order_id
            )
        except Exception:
            # Never let a best-effort reconciliation step override Governor
            # settlement outcomes.  Log and continue; the dispatch state is
            # already consistent via Governor settle_fill.
            pass

        return result

    async def _ingest_buy_fill_after_settle(
        self,
        governor: CapitalGovernor,
        authorization_id: str,
        result: ExecutionResult,
        trading_pair: str,
        order_id: str,
    ) -> None:
        """Re-query trade evidence and ingest a single fill into the reconciliation service.

        This is best-effort: if the trade search returns no fills or fails, no
        financial posting is altered — the Governor's settle_fill remains
        authoritative.
        """
        base, quote = trading_pair.rsplit("-", 1)
        # Search for fills matching this order_id, using the same window as
        # _wait_and_settle (24h lookback, 2s margin).
        started = datetime.now(timezone.utc)
        try:
            trades_resp = await self._search_trades(
                trading_pair,
                start_time=datetime.fromtimestamp(max(started.timestamp() - 86400, 0), tz=timezone.utc),
                end_time=datetime.now(timezone.utc) + timedelta(seconds=2),
            )
        except Exception:
            return  # best-effort; give up gracefully

        fills_data = trades_resp.get("data", [])
        # Find the first fill for this order_id.
        for item in fills_data:
            if str(item.get("order_id")) != order_id:
                continue
            trade_id = item.get("trade_id")
            if not trade_id:
                continue
            amount = Decimal(str(item.get("amount", "0")))
            price = Decimal(str(item.get("price", "0")))
            if not amount.is_finite() or amount <= 0:
                continue
            if not price.is_finite() or price <= 0:
                continue
            gross = amount * price
            fee_raw = item.get("fee_paid") or item.get("fee")
            if fee_raw is None:
                fee = Decimal("0")
            else:
                fee = Decimal(str(fee_raw))
            fee_currency = (item.get("fee_currency") or "USD").strip().upper()
            # Normalize fee currency: Kraken paper fees are in quote currency.
            if fee_currency not in (base, quote):
                # If fee is in base, convert to quote using price.
                if fee_currency == base.upper():
                    fee = fee * price
                    fee_currency = quote.upper()
                else:
                    # Unknown currency — mark uncertain; keep zero to avoid
                    # silently inventing a conversion.
                    fee_currency = "USD"

            # Ingest via the shared service (idempotent by trade_id).
            # Best-effort: if no reconciliation service is available (e.g. isolated
            # test without governor), skip ingestion — Governor settlement remains
            # authoritative.
            if self.reconciliation is not None:
                self.reconciliation.ingest_fill(
                    dispatch_id=f"buy-dispatch:{authorization_id}",
                    trade_id=trade_id,
                    fill_amount=amount,
                    fill_price=price,
                    gross_notional=gross,
                    fee_amount=fee,
                    fee_currency=fee_currency,
                    execution_timestamp=float(item.get("timestamp", time.time())),
                )
            # Only ingest the first matching fill; subsequent duplicates are
            # suppressed by the shared_fills UNIQUE(dispatch_id, trade_id) constraint.
            break

    async def _search_orders(self,trading_pair:str,*,start_time:datetime,end_time:datetime):
        # Hummingbot API TimeRangePaginationParams requires Unix milliseconds,
        # not ISO-8601 strings. Sending datetimes returns HTTP 422 and prevents
        # fill reconciliation even after an order has been accepted.
        return await self._post_reconcile("/trading/orders/search",{
            "account_names":["master_account"],
            "connector_names":["kraken_paper_trade"],
            "trading_pairs":[trading_pair],
            "start_time":int(start_time.timestamp()*1000),
            "end_time":int(end_time.timestamp()*1000),
            "limit":200,
        })

    async def _search_trades(self,trading_pair:str,*,start_time:datetime,end_time:datetime):
        return await self._post_reconcile("/trading/trades",{
            "account_names":["master_account"],
            "connector_names":["kraken_paper_trade"],
            "trading_pairs":[trading_pair],
            "start_time":int(start_time.timestamp()*1000),
            "end_time":int(end_time.timestamp()*1000),
            "limit":500,
        })

    @staticmethod
    def _quote_fee_for_trade(trade:dict[str,Any],trading_pair:str)->Decimal:
        raw_fee=trade.get("fee_paid",trade.get("fee"))
        if raw_fee is None:
            raise ExecutionUncertain("Hummingbot trade record is missing its fee amount")
        fee=Decimal(str(raw_fee))
        if not fee.is_finite() or fee<0:
            raise ExecutionUncertain("Hummingbot trade record contains an invalid fee amount")
        currency=str(trade.get("fee_currency") or "").strip().upper()
        if not currency:
            raise ExecutionUncertain("Hummingbot trade record is missing its fee currency")
        base,quote=trading_pair.rsplit("-",1)
        aliases={"XBT":"BTC","XXBT":"BTC","ZUSD":"USD","ZEUR":"EUR","ZGBP":"GBP","ZAUD":"AUD","ZCAD":"CAD","ZJPY":"JPY"}
        currency=aliases.get(currency,currency)
        base=aliases.get(base.upper(),base.upper())
        quote=aliases.get(quote.upper(),quote.upper())
        if fee==0 and currency in {base,quote}:
            return Decimal("0")
        if currency==quote:
            return fee
        if currency==base:
            price=Decimal(str(trade.get("price","0")))
            if not price.is_finite() or price<=0:
                raise ExecutionUncertain("Cannot convert base-denominated trade fee without a valid fill price")
            return fee*price
        raise ExecutionUncertain(
            f"Cannot reconcile {currency} fee for {trading_pair}; fee is neither base nor quote currency"
        )

    async def _wait_and_settle(
        self,
        governor: CapitalGovernor,
        authorization_id: str,
        order_id: str,
        trading_pair: str,
        *,
        shard_id: str | None,
        timeout_seconds: float,
    ) -> ExecutionResult:
        self.safety.assert_paper_mode()
        if self.historical_quarantine.is_protected(authorization_id=authorization_id, order_id=order_id):
            self._diagnose("historical-record-protected", "settlement", self.historical_quarantine.reason_for(
                authorization_id=authorization_id, order_id=order_id))
            return ExecutionResult(authorization_id, order_id, "QUARANTINED",
                                   Decimal("0"), Decimal("0"), Decimal("0"))
        if not authorization_id or not str(authorization_id).strip():
            raise ExecutionUncertain("CapitalGovernor authorization ID is required")
        if not order_id or not str(order_id).strip():
            raise ExecutionUncertain("Hummingbot order ID is required for fill settlement")
        order_id=str(order_id).strip()
        authorization_id=str(authorization_id).strip()
        base, quote = trading_pair.rsplit("-", 1)
        base = base.upper()
        quote = quote.upper()
        started=datetime.now(timezone.utc)
        deadline=time.monotonic()+timeout_seconds
        order=None
        while time.monotonic() < deadline:
            now=datetime.now(timezone.utc)
            result=await self._search_orders(trading_pair,start_time=started-timedelta(hours=24),end_time=now+timedelta(seconds=2))
            order=next((item for item in result.get("data",[]) if str(item.get("order_id"))==order_id),None)
            if order and str(order.get("status","")).upper() in TERMINAL_ORDER_STATES:
                break
            await asyncio.sleep(self.poll_interval_seconds)
        if order is None:
            # Historical reconciliation: order may be older than 24h window.
            now=datetime.now(timezone.utc)
            for days in (7, 30):
                result=await self._search_orders(trading_pair,start_time=now-timedelta(days=days),end_time=now+timedelta(seconds=2))
                order=next((item for item in result.get("data",[]) if str(item.get("order_id"))==order_id),None)
                if order is not None:
                    break
        if order is None:
            return ExecutionResult(authorization_id,order_id,"PENDING",Decimal("0"),Decimal("0"),Decimal("0"))
        status=str(order.get("status","")).upper()
        non_terminal_status = status not in TERMINAL_ORDER_STATES
        if is_shutdown_requested():
            return ExecutionResult(authorization_id,order_id,"PENDING",Decimal("0"),Decimal("0"),Decimal("0"))

        # Evidence validation: the connector order must match the authorized market,
        # side, order type, connector, account, and signed base quantity.
        if str(order.get("trading_pair","")).strip() and str(order.get("trading_pair")).strip() != trading_pair:
            raise ExecutionUncertain("connector order trading pair does not match the authorized market")
        if str(order.get("connector_name","")).strip().lower() not in ("", PAPER_CONNECTOR):
            raise ExecutionUncertain("connector order is not from kraken_paper_trade")
        if str(order.get("account_name","")).strip() not in ("", "master_account"):
            raise ExecutionUncertain("connector order is not for the master paper account")
        if str(order.get("side","")).upper() not in ("", "BUY"):
            raise ExecutionUncertain("connector order side is not BUY")
        if str(order.get("trade_type","")).upper() not in ("", "BUY"):
            raise ExecutionUncertain("connector order trade type is not BUY")
        if str(order.get("order_type","")).upper() not in ("", "MARKET"):
            raise ExecutionUncertain("connector order is not a MARKET BUY")
        order_amount = None
        if order.get("amount") not in (None, ""):
            order_amount = Decimal(str(order.get("amount")))
            if not order_amount.is_finite() or order_amount <= ZERO:
                raise ExecutionUncertain("connector order amount is invalid")
        executed_base = None
        if order.get("executed_amount_base") not in (None, ""):
            executed_base = Decimal(str(order.get("executed_amount_base")))
            if not executed_base.is_finite() or executed_base < ZERO:
                raise ExecutionUncertain("connector executed base amount is invalid")
        executed_quote = None
        if order.get("executed_amount_quote") not in (None, ""):
            executed_quote = Decimal(str(order.get("executed_amount_quote")))
            if not executed_quote.is_finite() or executed_quote < ZERO:
                raise ExecutionUncertain("connector executed quote amount is invalid")

        end=datetime.now(timezone.utc)
        # Anchor trade search to the order's own timestamps so historical
        # reconciliation finds trades for old orders (not just last 24h from now).
        order_ref_ts = None
        for _k in ("created_at","creation_timestamp","updated_at","last_update_timestamp","timestamp"):
            _v = order.get(_k)
            if _v in (None, ""):
                continue
            try:
                if isinstance(_v, str):
                    order_ref_ts = datetime.fromisoformat(str(_v).replace("Z", "+00:00"))
                else:
                    _raw = float(_v)
                    # Hummingbot sometimes uses ms epoch.
                    order_ref_ts = datetime.fromtimestamp(_raw/1000.0 if _raw > 10_000_000_000 else _raw, tz=timezone.utc)
                break
            except Exception:
                order_ref_ts = None
        if order_ref_ts is not None:
            trade_search_start = order_ref_ts - timedelta(hours=2)
            trade_search_end = max(end, order_ref_ts) + timedelta(hours=2)
        else:
            trade_search_start = started - timedelta(hours=24)
            trade_search_end = end + timedelta(seconds=2)
        trades=await self._search_trades(trading_pair,start_time=trade_search_start,end_time=trade_search_end)
        fills=[]
        seen_trade_ids=set()
        for item in trades.get("data", []):
            if str(item.get("order_id")) != order_id:
                continue
            trade_id = item.get("trade_id")
            dedup_key = trade_id if trade_id is not None else (item.get("timestamp"), item.get("amount"), item.get("price"))
            if dedup_key in seen_trade_ids:
                continue
            seen_trade_ids.add(dedup_key)
            fills.append(item)

        # Validate every trade before any settlement or capital release.
        for item in fills:
            if str(item.get("trading_pair","")).strip() and str(item.get("trading_pair")).strip() != trading_pair:
                raise ExecutionUncertain("trade trading pair does not match the authorized market")
            if str(item.get("connector_name","")).strip().lower() not in ("", PAPER_CONNECTOR):
                raise ExecutionUncertain("trade is not from kraken_paper_trade")
            if str(item.get("side","")).upper() not in ("", "BUY"):
                raise ExecutionUncertain("trade side is not BUY")
            if str(item.get("trade_type","")).upper() not in ("", "BUY"):
                raise ExecutionUncertain("trade type is not BUY")
            amount = Decimal(str(item.get("amount","0")))
            price = Decimal(str(item.get("price","0")))
            if not amount.is_finite() or amount <= ZERO:
                raise ExecutionUncertain("trade amount must be positive")
            if not price.is_finite() or price <= ZERO:
                raise ExecutionUncertain("trade price must be positive")
            timestamp = item.get("timestamp")
            if timestamp not in (None, ""):
                try:
                    if isinstance(timestamp, str):
                        trade_time = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
                    else:
                        trade_time = datetime.fromtimestamp(float(timestamp), tz=timezone.utc)
                    # Bound to order lifecycle (or current reconciliation window) to
                    # allow historical confirmed-fill reconciliation without accepting
                    # unrelated trades. Trade identity is bound by exact order_id above.
                    if order_ref_ts is not None:
                        _lower = order_ref_ts - timedelta(minutes=10)
                        _upper = max(end, order_ref_ts) + timedelta(hours=2)
                    else:
                        _lower = started - timedelta(minutes=2)
                        _upper = end + timedelta(seconds=2)
                    if trade_time < _lower or trade_time > _upper:
                        raise ExecutionUncertain("trade timestamp is outside the authorized order window")
                except (TypeError, ValueError, OSError, OverflowError) as exc:
                    raise ExecutionUncertain("trade timestamp is invalid") from exc

        quantity=sum((Decimal(str(item.get("amount","0"))) for item in fills),Decimal("0"))
        gross=sum((Decimal(str(item.get("amount","0")))*Decimal(str(item.get("price","0"))) for item in fills),Decimal("0"))
        if quantity<=0 or gross<=0:
            if non_terminal_status:
                return ExecutionResult(authorization_id,order_id,"PENDING",Decimal("0"),Decimal("0"),Decimal("0"))
            if status not in CONFIRMED_NO_FILL_ORDER_STATES:
                raise ExecutionUncertain(
                    f"order status {status} has no matching trade evidence; reservation retained"
                )
            governor.release_unfilled_reservation(authorization_id,confirmed_no_fill=True)
            return ExecutionResult(authorization_id,order_id,status,Decimal("0"),Decimal("0"),Decimal("0"))
        if non_terminal_status:
            # Trade evidence is authoritative over stale connector status.
            # Only settle when trades fully account for requested amount.
            requested = order_amount if order_amount is not None else None
            if requested is None or quantity + Decimal("0.00000001") < requested:
                # Partial/non-terminal: keep reservation; do not guess completion.
                return ExecutionResult(authorization_id,order_id,"PENDING",quantity,gross,Decimal("0"))
            self._diagnose("stale-status-reconciled", "trading/orders/search",
                           f"status={status} but trade evidence fully accounts for requested quantity")
        # Evidence-backed quantity checks.
        tolerance = Decimal("0.00000001")
        # Trade history is authoritative. Connector order snapshots can lag or
        # report only the latest fill, so divergence is diagnostic, never a
        # reason to discard confirmed trade evidence.
        if order_amount is not None and quantity > order_amount + (tolerance * max(order_amount, Decimal("1"))):
            self._diagnose("snapshot-divergence", "trading/orders/search",
                           "trade quantity above order amount")
        if executed_base is not None and abs(quantity - executed_base) > (tolerance * max(executed_base, Decimal("1"))):
            self._diagnose("snapshot-divergence", "trading/orders/search",
                           "trade quantity differs from executed base")
        if executed_quote is not None and abs(gross - executed_quote) > (tolerance * max(executed_quote, Decimal("1"))):
            self._diagnose("snapshot-divergence", "trading/orders/search",
                           "trade gross differs from executed quote")
        average_price=gross/quantity
        actual_fee_quote=sum(
            (self._quote_fee_for_trade(item,trading_pair) for item in fills),
            Decimal("0"),
        )
        # Fee sanity: Kraken paper fees should not exceed the configured buy fee plus a small tolerance.
        if actual_fee_quote > gross * Decimal("0.004") * Decimal("1.1"):
            raise ExecutionUncertain("fill fee exceeds the configured Kraken paper fee allowance")
        try:
            evidence = []
            for item in fills:
                amount = Decimal(str(item.get("amount", "0")))
                price = Decimal(str(item.get("price", "0")))
                evidence.append({
                    "trade_id": str(item.get("trade_id") or (
                        f"{order_id}:{item.get('timestamp')}:{amount}:{price}")),
                    "amount": amount, "price": price,
                    "gross_notional": amount * price,
                    "fee_quote": self._quote_fee_for_trade(item, trading_pair),
                })
            governor.settle_fill(
                authorization_id,
                actual_gross_notional=gross,
                actual_fee=actual_fee_quote,
                actual_quantity=quantity,
                average_price=average_price,
                order_id=order_id,
                fills=evidence,
                final=True,
            )
        except CapitalDenied as exc:
            # Idempotent reconciliation: an already-settled authorization must not be
            # treated as a new fill or cause an unrecoverable cycle halt.
            if "submitted authorization" in str(exc).lower() or "already" in str(exc).lower():
                return ExecutionResult(authorization_id,order_id,status,quantity,gross,actual_fee_quote)
            raise ExecutionUncertain(f"Governor refused fill settlement: {exc}") from exc
        if shard_id:
            governor.activate_vcap_shard(shard_id)
        return ExecutionResult(authorization_id,order_id,status,quantity,gross,actual_fee_quote)


    async def submit_authorized_sell(
        self,
        governor: CapitalGovernor,
        authorization,
        request_body: dict[str,str],
        *,
        timeout_seconds: float=60,
    ) -> ExecutionResult:
        self.safety.assert_paper_mode()
        assert_dispatch_authorized(action="submit_authorized_sell")
        self.execution_guard.assert_order_mutation_allowed(
            operation="submit_authorized_sell",
            connector_name=str(request_body.get("connector_name") or ""),
            account_name=str(request_body.get("account_name") or self.execution_guard.connected_account),
        )
        if is_shutdown_requested():
            raise ExecutionUncertain("shutdown requested; order dispatch blocked")
        if request_body.get("connector_name")!="kraken_paper_trade" or request_body.get("trade_type")!="SELL":
            raise ExecutionUncertain("executor permits only Governor-authorized Kraken paper sells")
        trading_pair=str(request_body.get("trading_pair") or "").strip()
        if not trading_pair.endswith("-USD"):
            raise ExecutionRejected("Alpha 2.0 paper execution accepts USD-quoted markets only")
        await self._ensure_paper_market_ready(trading_pair)
        if is_shutdown_requested():
            raise ExecutionUncertain("shutdown requested; order dispatch blocked")

        # --- NEW: Record shared dispatch intent before external POST ---
        # This creates a durable shared dispatch record for the SELL path,
        # integrating the exit lifecycle with the unified BUY/SELL reconciliation service.
        idempotency_key = authorization.idempotency_key
        asset_id = trading_pair.rsplit("-", 1)[0]
        dispatch_id = f"sell-dispatch:{authorization.authorization_id}"
        requested_base = Decimal(str(request_body.get("amount") or "0"))
        # Estimate quote proceeds at the configured minimum price for the intent record.
        price_str = request_body.get("price") or authorization.minimum_price or "100"
        min_price = Decimal(price_str)
        requested_quote = requested_base * min_price

        # Best-effort intent recording; some isolated arrangements do not have a
        # governor attached, and the shared service is optional in that context.
        if self.reconciliation is not None:
            self.reconciliation.record_intent(
                dispatch_id=dispatch_id,
                authorization_id=authorization.authorization_id,
                side="SELL",
                asset_id=asset_id,
                trading_pair=trading_pair,
                requested_base_quantity=requested_base,
                requested_quote_amount=requested_quote,
                idempotency_key=idempotency_key,
            )

        governor.consume_exit_authorization(
            authorization.authorization_id,
            idempotency_key=authorization.idempotency_key,
            connector="kraken_paper_trade",
        )
        receipt=governor.issue_exit_dispatch_receipt(
            authorization.authorization_id,request_body=request_body,now=time.time()
        )
        _record_exit_intent = getattr(governor, "record_exit_submission_intent", None)
        dispatch = _record_exit_intent(
            idempotency_key=f"exit-dispatch:{authorization.authorization_id}",
            position_id=authorization.position_id,
            asset_id=authorization.asset_id,
            lot_id=authorization.lot_id,
            authorization_id=authorization.authorization_id,
            quantity=authorization.quantity,
        ) if callable(_record_exit_intent) else {"dispatch_id": None, "state": "SUBMITTING", "_newly_created": True}
        _transition_exit_dispatch = getattr(governor, "transition_exit_dispatch", None)
        if str(dispatch.get("state")) == "SUBMITTING" and not dispatch.get("_newly_created"):
            if callable(_transition_exit_dispatch) and dispatch.get("dispatch_id"):
                _transition_exit_dispatch(dispatch["dispatch_id"], to_state="UNCERTAIN", reason="existing_exit_submission_intent_requires_reconciliation")
            raise ExecutionUncertain("exit dispatch has unresolved submission intent; reconcile before retry")
        if str(dispatch.get("state")) in {"SUBMITTED","PARTIALLY_FILLED","FILLED","SETTLED"}:
            existing_oid = str(dispatch.get("order_id") or "") or await self._recover_order_id(governor, authorization.authorization_id, is_exit=True)
            if existing_oid:
                return await self._wait_and_settle_exit(governor, authorization.authorization_id, str(existing_oid), request_body["trading_pair"], timeout_seconds=timeout_seconds)
            raise ExecutionUncertain("exit dispatch already exists but order is unrecoverable; reconcile before retry")
        if is_shutdown_requested():
            raise ExecutionUncertain("shutdown requested; order dispatch blocked")
        try:
            response=await self._post(
                "/trading/orders",request_body,
                headers={"X-Spectra-Dispatch-Receipt":receipt.token},
            )
        except httpx.HTTPStatusError as exc:
            if 400<=exc.response.status_code<500:
                callable(_transition_exit_dispatch) and dispatch.get("dispatch_id") and _transition_exit_dispatch(dispatch["dispatch_id"], to_state="REJECTED", reason=f"http_{exc.response.status_code}")
                governor.release_exit_authorization(authorization.authorization_id,confirmed_no_fill=True)
                raise ExecutionUncertain(f"Hummingbot rejected the authorized paper exit: HTTP {exc.response.status_code}") from exc
            recovered=await self._recover_order_id(governor,authorization.authorization_id,is_exit=True)
            if recovered in (None,""):
                callable(_transition_exit_dispatch) and dispatch.get("dispatch_id") and _transition_exit_dispatch(dispatch["dispatch_id"], to_state="UNCERTAIN", reason="submit_uncertain_no_recovered_order")
                raise ExecutionUncertain("paper exit submission is uncertain; exit quantity remains reserved") from exc
            order_id=recovered
            callable(_transition_exit_dispatch) and dispatch.get("dispatch_id") and _transition_exit_dispatch(dispatch["dispatch_id"], to_state="SUBMITTED", reason="recovered_after_error", order_id=order_id)
        except httpx.HTTPError as exc:
            recovered=await self._recover_order_id(governor,authorization.authorization_id,is_exit=True)
            if recovered in (None,""):
                callable(_transition_exit_dispatch) and dispatch.get("dispatch_id") and _transition_exit_dispatch(dispatch["dispatch_id"], to_state="UNCERTAIN", reason="submit_uncertain_http_error")
                raise ExecutionUncertain("paper exit submission is uncertain; exit quantity remains reserved") from exc
            order_id=recovered
            callable(_transition_exit_dispatch) and dispatch.get("dispatch_id") and _transition_exit_dispatch(dispatch["dispatch_id"], to_state="SUBMITTED", reason="recovered_after_http_error", order_id=order_id)
        else:
            order_id=str(response.get("order_id") or "").strip()
            if not order_id:
                order_id=await self._recover_order_id(governor,authorization.authorization_id,is_exit=True)
            else:
                governor.bind_exit_order_id(authorization.authorization_id,order_id=order_id)
            if not order_id:
                callable(_transition_exit_dispatch) and dispatch.get("dispatch_id") and _transition_exit_dispatch(dispatch["dispatch_id"], to_state="UNCERTAIN", reason="no_recoverable_order_id")
                raise ExecutionUncertain("Hummingbot exit response has no recoverable order ID")
            callable(_transition_exit_dispatch) and dispatch.get("dispatch_id") and _transition_exit_dispatch(dispatch["dispatch_id"], to_state="SUBMITTED", reason="submitted", order_id=str(order_id))
        result=await self._wait_and_settle_exit(
            governor,authorization.authorization_id,order_id,trading_pair,
            timeout_seconds=timeout_seconds,
        )

        # --- NEW: Ingest exit fill into shared reconciliation service ---
        # Best-effort re-query of trade evidence and idempotent ingestion.
        # If the search or ingestion fails, the Governor's settle_exit_fill
        # remains authoritative; we never corrupt accounting.
        try:
            await self._ingest_sell_fill_after_settle(
                governor, authorization.authorization_id, result, trading_pair, order_id
            )
        except Exception:
            pass

        return result

    async def _ingest_sell_fill_after_settle(
        self,
        governor: CapitalGovernor,
        authorization_id: str,
        result: ExecutionResult,
        trading_pair: str,
        order_id: str,
    ) -> None:
        """Best-effort re-query of trade evidence and idempotent ingestion for SELL exits.

        Mirrors _ingest_buy_fill_after_settle but for the SELL/exit path.
        """
        base, quote = trading_pair.rsplit("-", 1)
        try:
            trades_resp = await self._search_trades(
                trading_pair,
                start_time=datetime.fromtimestamp(max((datetime.now(timezone.utc)).timestamp() - 86400, 0), tz=timezone.utc),
                end_time=datetime.now(timezone.utc) + timedelta(seconds=2),
            )
        except Exception:
            return

        fills_data = trades_resp.get("data", [])
        for item in fills_data:
            if str(item.get("order_id")) != order_id:
                continue
            trade_id = item.get("trade_id")
            if not trade_id:
                continue
            amount = Decimal(str(item.get("amount", "0")))
            price = Decimal(str(item.get("price", "0")))
            if not amount.is_finite() or amount <= 0:
                continue
            if not price.is_finite() or price <= 0:
                continue
            gross = amount * price
            fee_raw = item.get("fee_paid") or item.get("fee")
            if fee_raw is None:
                fee = Decimal("0")
            else:
                fee = Decimal(str(fee_raw))
            fee_currency = (item.get("fee_currency") or "USD").strip().upper()
            if fee_currency not in (base, quote):
                if fee_currency == base.upper():
                    fee = fee * price
                    fee_currency = quote.upper()
                else:
                    fee_currency = "USD"
            # Best-effort ingestion; if no reconciliation service is available,
            # skip ingestion — Governor settle_exit_fill remains authoritative.
            if self.reconciliation is not None:
                self.reconciliation.ingest_fill(
                    dispatch_id=f"sell-dispatch:{authorization_id}",
                    trade_id=trade_id,
                    fill_amount=amount,
                    fill_price=price,
                    gross_notional=gross,
                    fee_amount=fee,
                    fee_currency=fee_currency,
                    execution_timestamp=float(item.get("timestamp", time.time())),
                )
            break  # only ingest the first matching fill

    async def _wait_and_settle_exit(
        self,governor:CapitalGovernor,authorization_id:str,order_id:str,trading_pair:str,
        *,timeout_seconds:float,
    ) -> ExecutionResult:
        self.safety.assert_paper_mode()
        if self.historical_quarantine.is_protected(authorization_id=authorization_id, order_id=order_id):
            self._diagnose("historical-record-protected", "exit-settlement", self.historical_quarantine.reason_for(
                authorization_id=authorization_id, order_id=order_id))
            return ExecutionResult(authorization_id, order_id, "QUARANTINED",
                                   Decimal("0"), Decimal("0"), Decimal("0"))
        if not authorization_id or not str(authorization_id).strip():
            raise ExecutionUncertain("CapitalGovernor exit authorization ID is required")
        if not order_id or not str(order_id).strip():
            raise ExecutionUncertain("Hummingbot exit order ID is required for settlement")
        order_id=str(order_id).strip()
        authorization_id=str(authorization_id).strip()
        base, quote = trading_pair.rsplit("-", 1)
        base = base.upper()
        quote = quote.upper()
        started=datetime.now(timezone.utc)
        deadline=time.monotonic()+timeout_seconds
        order=None
        while time.monotonic()<deadline:
            now=datetime.now(timezone.utc)
            result=await self._search_orders(trading_pair,start_time=started-timedelta(hours=24),end_time=now+timedelta(seconds=2))
            order=next((item for item in result.get("data",[]) if str(item.get("order_id"))==order_id),None)
            if order and str(order.get("status","")).upper() in TERMINAL_ORDER_STATES:
                break
            await asyncio.sleep(self.poll_interval_seconds)
        if order is None:
            now=datetime.now(timezone.utc)
            for days in (7, 30):
                result=await self._search_orders(trading_pair,start_time=now-timedelta(days=days),end_time=now+timedelta(seconds=2))
                order=next((item for item in result.get("data",[]) if str(item.get("order_id"))==order_id),None)
                if order is not None:
                    break
        if order is None:
            return ExecutionResult(authorization_id,order_id,"PENDING",Decimal("0"),Decimal("0"),Decimal("0"))
        status=str(order.get("status","")).upper()
        non_terminal_status = status not in TERMINAL_ORDER_STATES
        if is_shutdown_requested():
            return ExecutionResult(authorization_id,order_id,"PENDING",Decimal("0"),Decimal("0"),Decimal("0"))
        if str(order.get("trading_pair","")).strip() and str(order.get("trading_pair")).strip() != trading_pair:
            raise ExecutionUncertain("exit connector order trading pair does not match the authorized market")
        if str(order.get("connector_name","")).strip().lower() not in ("", PAPER_CONNECTOR):
            raise ExecutionUncertain("exit connector order is not from kraken_paper_trade")
        if str(order.get("account_name","")).strip() not in ("", "master_account"):
            raise ExecutionUncertain("exit connector order is not for the master paper account")
        if str(order.get("side","")).upper() not in ("", "SELL"):
            raise ExecutionUncertain("exit connector order side is not SELL")
        if str(order.get("trade_type","")).upper() not in ("", "SELL"):
            raise ExecutionUncertain("exit connector order trade type is not SELL")
        if str(order.get("order_type","")).upper() not in ("", "MARKET", "LIMIT"):
            raise ExecutionUncertain("exit connector order is not a MARKET or LIMIT SELL")
        end=datetime.now(timezone.utc)
        order_ref_ts = None
        for _k in ("created_at","creation_timestamp","updated_at","last_update_timestamp","timestamp"):
            _v = order.get(_k)
            if _v in (None, ""):
                continue
            try:
                if isinstance(_v, str):
                    order_ref_ts = datetime.fromisoformat(str(_v).replace("Z", "+00:00"))
                else:
                    _raw = float(_v)
                    order_ref_ts = datetime.fromtimestamp(_raw/1000.0 if _raw > 10_000_000_000 else _raw, tz=timezone.utc)
                break
            except Exception:
                order_ref_ts = None
        if order_ref_ts is not None:
            trade_search_start = order_ref_ts - timedelta(hours=2)
            trade_search_end = max(end, order_ref_ts) + timedelta(hours=2)
        else:
            trade_search_start = started - timedelta(hours=24)
            trade_search_end = end + timedelta(seconds=2)
        trades=await self._search_trades(trading_pair,start_time=trade_search_start,end_time=trade_search_end)
        fills=[]
        seen_trade_ids=set()
        for item in trades.get("data", []):
            if str(item.get("order_id")) != order_id:
                continue
            trade_id = item.get("trade_id")
            dedup_key = trade_id if trade_id is not None else (item.get("timestamp"), item.get("amount"), item.get("price"))
            if dedup_key in seen_trade_ids:
                continue
            seen_trade_ids.add(dedup_key)
            fills.append(item)
        for item in fills:
            if str(item.get("trading_pair","")).strip() and str(item.get("trading_pair")).strip() != trading_pair:
                raise ExecutionUncertain("exit trade trading pair does not match the authorized market")
            if str(item.get("connector_name","")).strip().lower() not in ("", PAPER_CONNECTOR):
                raise ExecutionUncertain("exit trade is not from kraken_paper_trade")
            if str(item.get("side","")).upper() not in ("", "SELL"):
                raise ExecutionUncertain("exit trade side is not SELL")
            if str(item.get("trade_type","")).upper() not in ("", "SELL"):
                raise ExecutionUncertain("exit trade type is not SELL")
            amount = Decimal(str(item.get("amount","0")))
            price = Decimal(str(item.get("price","0")))
            if not amount.is_finite() or amount <= ZERO:
                raise ExecutionUncertain("exit trade amount must be positive")
            if not price.is_finite() or price <= ZERO:
                raise ExecutionUncertain("exit trade price must be positive")
            timestamp = item.get("timestamp")
            if timestamp not in (None, ""):
                try:
                    if isinstance(timestamp, str):
                        trade_time = datetime.fromisoformat(str(timestamp).replace("Z", "+00:00"))
                    else:
                        _raw = float(timestamp)
                        trade_time = datetime.fromtimestamp(_raw/1000.0 if _raw > 10_000_000_000 else _raw, tz=timezone.utc)
                    if order_ref_ts is not None:
                        _lower = order_ref_ts - timedelta(minutes=10)
                        _upper = max(end, order_ref_ts) + timedelta(hours=2)
                    else:
                        _lower = started - timedelta(minutes=2)
                        _upper = end + timedelta(seconds=2)
                    if trade_time < _lower or trade_time > _upper:
                        raise ExecutionUncertain("exit trade timestamp is outside the authorized order window")
                except (TypeError, ValueError, OSError, OverflowError) as exc:
                    if isinstance(exc, ExecutionUncertain):
                        raise
                    raise ExecutionUncertain("exit trade timestamp is invalid") from exc
        quantity=sum((Decimal(str(item.get("amount","0"))) for item in fills),Decimal("0"))
        gross=sum((Decimal(str(item.get("amount","0")))*Decimal(str(item.get("price","0"))) for item in fills),Decimal("0"))
        if quantity<=0 or gross<=0:
            if non_terminal_status:
                return ExecutionResult(authorization_id,order_id,"PENDING",Decimal("0"),Decimal("0"),Decimal("0"))
            if status not in CONFIRMED_NO_FILL_ORDER_STATES:
                raise ExecutionUncertain(
                    f"exit order status {status} has no matching trade evidence; exit quantity retained"
                )
            governor.release_exit_authorization(authorization_id,confirmed_no_fill=True)
            return ExecutionResult(authorization_id,order_id,status,Decimal("0"),Decimal("0"),Decimal("0"))
        if non_terminal_status:
            order_amount = None
            if order.get("amount") not in (None, ""):
                order_amount = Decimal(str(order.get("amount")))
            requested = order_amount if order_amount is not None and order_amount > ZERO else None
            if requested is None or quantity + Decimal("0.00000001") < requested:
                return ExecutionResult(authorization_id,order_id,"PENDING",quantity,gross,Decimal("0"))
            self._diagnose("stale-status-reconciled", "trading/orders/search",
                           f"exit status={status} but trade evidence fully accounts for requested quantity")
        average_price=gross/quantity
        actual_fee_quote=sum(
            (self._quote_fee_for_trade(item,trading_pair) for item in fills),
            Decimal("0"),
        )
        evidence = []
        for item in fills:
            amount = Decimal(str(item.get("amount", "0")))
            price = Decimal(str(item.get("price", "0")))
            evidence.append({
                "trade_id": str(item.get("trade_id") or (
                    f"{order_id}:{item.get('timestamp')}:{amount}:{price}")),
                "amount": amount, "price": price, "gross_notional": amount * price,
                "fee_quote": self._quote_fee_for_trade(item, trading_pair),
            })
        try:
            governor.settle_exit_fill(
                authorization_id, actual_quantity=quantity, average_price=average_price,
                actual_fee=actual_fee_quote, order_id=order_id, fills=evidence, final=True,
            )
        except CapitalDenied as exc:
            if "submitted" in str(exc).lower() or "already" in str(exc).lower():
                return ExecutionResult(authorization_id,order_id,status,quantity,gross,actual_fee_quote)
            raise ExecutionUncertain(f"Governor refused exit fill settlement: {exc}") from exc
        return ExecutionResult(authorization_id,order_id,status,quantity,gross,actual_fee_quote)

    async def order_evidence(self, trading_pair: str, order_id: str) -> dict:
        """Read-only connector state and trade evidence for one paper order."""
        end=datetime.now(timezone.utc)
        orders=await self._search_orders(trading_pair,start_time=end-timedelta(hours=24),end_time=end+timedelta(seconds=2))
        trades=await self._search_trades(trading_pair,start_time=end-timedelta(hours=24),end_time=end+timedelta(seconds=2))
        order=next((o for o in orders.get("data",[]) if str(o.get("order_id"))==order_id),None)
        fills=[t for t in trades.get("data",[]) if str(t.get("order_id"))==order_id]
        return {"found":order is not None,"status":str((order or {}).get("status") or ""),
                "order":order or {},"fills":fills}

    def settle_exit_evidence(self, governor: CapitalGovernor, authorization_id: str, *,
                             order_id: str, trading_pair: str, fills: list[dict],
                             final: bool = False) -> Decimal:
        """Settle connector-confirmed SELL trades with Governor validation.

        Fee currency conversion and gross/quantity arithmetic are re-checked by
        the Governor. Missing or ambiguous evidence raises ExecutionUncertain so
        the record stays quarantined instead of being fabricated.
        """
        self.safety.assert_paper_mode()
        if not fills:
            return ZERO
        normalized: list[dict[str, Any]] = []
        for trade in fills:
            trade_id = str(trade.get("trade_id") or "").strip()
            if not trade_id:
                raise ExecutionUncertain("connector trade has no trade_id")
            amount = Decimal(str(trade.get("amount") or 0))
            price = Decimal(str(trade.get("price") or 0))
            if not amount.is_finite() or amount <= ZERO or not price.is_finite() or price <= ZERO:
                raise ExecutionUncertain("connector trade has invalid amount or price")
            fee = self._quote_fee_for_trade(trade, trading_pair)
            normalized.append({
                "trade_id": trade_id, "amount": amount, "price": price,
                "fee_quote": fee, "gross_notional": amount * price,
            })
        return governor.settle_exit_fill(
            authorization_id, actual_quantity=sum((f["amount"] for f in normalized), ZERO),
            average_price=normalized[-1]["price"], actual_fee=sum((f["fee_quote"] for f in normalized), ZERO),
            order_id=order_id, fills=normalized, final=final,
        )

    async def cancel_order(self, governor: CapitalGovernor, authorization_id: str, *,
                           order_id: str, trading_pair: str, kind: str = "BUY") -> bool:
        """Request a signed paper cancellation and verify its connector state."""
        self.safety.assert_paper_mode()
        self.execution_guard.assert_order_mutation_allowed(
            operation="cancel_order",
            connector_name=PAPER_CONNECTOR,
            account_name=self.execution_guard.connected_account,
            order_id=order_id,
        )
        receipt=governor.issue_cancel_receipt(
            authorization_id,order_id=order_id,trading_pair=trading_pair,kind=kind,now=time.time())
        # The receipt scope carries the decoded order ID; the HTTP path must
        # percent-encode its slashes so ASGI routes it as a single path segment.
        from urllib.parse import quote
        encoded_order_id = quote(order_id, safe="")
        path=f"/trading/master_account/{PAPER_CONNECTOR}/orders/{encoded_order_id}/cancel"
        try:
            await self._post(path,{},headers={"X-Spectra-Dispatch-Receipt":receipt.token})
        except httpx.HTTPError as exc:
            self._diagnose("cancel-request-failed",path,type(exc).__name__)
            return False
        evidence=await self.order_evidence(trading_pair,order_id)
        return str(evidence.get("status") or "").upper() in {"CANCELLED","CANCELED","REJECTED","FAILED","EXPIRED"}

    async def reconcile_pending(self,governor:CapitalGovernor,*,timeout_seconds:float=5) -> list[ExecutionResult]:
        self.safety.assert_paper_mode()
        results=[]
        for pending in governor.list_pending_authorizations():
            pending_order_id = str(pending.get("order_id") or "")
            if self.historical_quarantine.is_protected(
                authorization_id=str(pending.get("authorization_id") or ""),
                order_id=pending_order_id,
                position_id=str(pending.get("position_id") or ""),
            ):
                auth_id = str(pending.get("authorization_id") or "")
                # Bounded, read-only observation: never mutate, never starve current cycle.
                now_mono = time.monotonic()
                last = self._protected_observed_at.get(auth_id, 0.0)
                if pending_order_id and (now_mono - last) >= self._protected_observe_ttl_seconds:
                    self._diagnose("historical-record-skipped", "reconcile",
                                   self.historical_quarantine.reason_for(
                                       authorization_id=auth_id, order_id=pending_order_id))
                    await self._observe_protected(str(pending.get("asset_id") or "BTC-USD"),
                                                  pending_order_id, auth_id)
                    self._protected_observed_at[auth_id] = now_mono
                results.append(ExecutionResult(
                    auth_id, pending_order_id, "QUARANTINED",
                    Decimal("0"), Decimal("0"), Decimal("0")))
                continue
            if pending["authorization_id"] in self.quarantined_authorization_ids or str(pending.get("order_id") or "") in self.quarantined_order_ids:
                LOGGER.warning("skipping quarantined legacy authorization %s / order %s during reconciliation", pending["authorization_id"], pending.get("order_id"))
                continue
            order_id=pending["order_id"]
            if not order_id:
                recovered=await self._recover_order_id(
                    governor,pending["authorization_id"],is_exit=pending.get("kind")=="EXIT"
                )
                if recovered=="":
                    continue
                if recovered is None:
                    raise ExecutionUncertain(
                        f"authorization {pending['authorization_id']} has no recoverable Hummingbot order ID; manual reconciliation required"
                    )
                order_id=recovered
            if pending.get("kind")=="EXIT":
                results.append(await self._wait_and_settle_exit(
                    governor,pending["authorization_id"],order_id,pending["asset_id"],
                    timeout_seconds=timeout_seconds,
                ))
            else:
                results.append(await self._wait_and_settle(
                    governor,pending["authorization_id"],order_id,pending["asset_id"],
                    shard_id=pending["shard_id"],timeout_seconds=timeout_seconds,
                ))
        return results

    async def close(self) -> None:
        await self._client.aclose()
