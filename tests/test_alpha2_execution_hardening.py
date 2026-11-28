"""Fail-closed execution, bounded reconciliation, and new-admission containment."""
from __future__ import annotations

import asyncio
import base64
import os
import uuid
from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest

from spectra_alpha2.config import Alpha2Config
from spectra_alpha2.execution import (
    ExecutionResult,
    ExecutionUncertain,
    HummingbotPaperExecutionClient,
    RECONCILE_MAX_ATTEMPTS,
    RECONCILE_REQUEST_TIMEOUT_SECONDS,
)
from spectra_alpha2.governor import CapitalDenied, CapitalGovernor
from spectra_alpha2.policy import gross_sell_notional_for_net_target
from spectra_alpha2.supervisor import PortfolioSupervisor

SAFE_ENV = {
    "SPECTRA_PAPER_ONLY": "true",
    "SPECTRA_ALLOW_LIVE_EXECUTION": "false",
    "SPECTRA_PAPER_CONNECTORS": "kraken_paper_trade",
    "SPECTRA_PAPER_CONNECTOR": "kraken_paper_trade",
    "SPECTRA_DISPATCH_POLICY_VERSION": "spectra-alpha2-v1",
    "SPECTRA_HB_API_USERNAME": "phase20b-test",
    "SPECTRA_HB_API_PASSWORD": "isolated-test-only",
}
PRIVATE_KEY = base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")
OID = "buy://BTC-USD/hardening-order"
SOID = "sell://BTC-USD/hardening-exit"


class Venue:
    def __init__(self, *, status="FILLED", trades=None, side="BUY", order_type="MARKET"):
        self.status = status
        self.trades = list(trades or [])
        self.side = side
        self.order_type = order_type
        self.fail_paths: set[str] = set()
        self.malformed_paths: set[str] = set()
        self.calls: list[str] = []

    @staticmethod
    def trade(amount="1", price="100", fee="0.4", trade_id="trade-1", order_id=OID, side="BUY"):
        return {"trade_id": trade_id, "order_id": order_id, "trading_pair": "BTC-USD",
                "connector_name": "kraken_paper_trade", "side": side, "trade_type": side,
                "amount": amount, "price": price, "fee_paid": fee, "fee_currency": "USD",
                "timestamp": datetime.now(timezone.utc).isoformat()}

    def order(self, oid):
        return {"order_id": oid, "trading_pair": "BTC-USD", "connector_name": "kraken_paper_trade",
                "account_name": "master_account", "side": self.side, "trade_type": self.side,
                "order_type": self.order_type, "status": self.status, "amount": "0.25",
                "filled_amount": "0.25", "executed_amount_base": "0.25",
                "executed_amount_quote": "25", "average_fill_price": "100", "fee_paid": "0.4",
                "fee_currency": "USD"}

    def handle(self, request):
        path = request.url.path
        self.calls.append(path)
        if path in self.fail_paths:
            raise httpx.TimeoutException("simulated connector timeout")
        if path in self.malformed_paths:
            return httpx.Response(200, json={"unexpected": "shape"})
        if path == "/trading/orders/search":
            oid = OID if self.side == "BUY" else SOID
            return httpx.Response(200, json={"data": [self.order(oid)]})
        if path == "/trading/trades":
            return httpx.Response(200, json={"data": list(self.trades)})
        return httpx.Response(200, json={})


class FakeGovernor:
    def __init__(self, pending=None):
        self.pending = list(pending or [])
        self.calls = []
        self.release_calls = []

    def list_pending_authorizations(self):
        return self.pending

    def settle_fill(self, authorization_id, **kwargs):
        self.calls.append(("settle_fill", authorization_id, kwargs))

    def settle_exit_fill(self, authorization_id, **kwargs):
        self.calls.append(("settle_exit_fill", authorization_id, kwargs))

    def release_unfilled_reservation(self, authorization_id, **kwargs):
        self.release_calls.append(("buy", authorization_id, kwargs))

    def release_exit_authorization(self, authorization_id, **kwargs):
        self.release_calls.append(("exit", authorization_id, kwargs))

    def activate_vcap_shard(self, shard_id):
        return None


def make_client(venue, monkeypatch):
    env = dict(SAFE_ENV)
    env["SPECTRA_DISPATCH_PRIVATE_KEY"] = PRIVATE_KEY
    monkeypatch.setenv("SPECTRA_DISPATCH_PRIVATE_KEY", PRIVATE_KEY)
    return HummingbotPaperExecutionClient(
        "http://paper-api", api_username="phase20b-test", api_password="isolated-test-only",
        environment=env, transport=httpx.MockTransport(venue.handle),
        poll_interval_seconds=0, timeout_seconds=5,
    )


def buy_pending():
    return [{"kind": "BUY", "authorization_id": "auth-1", "order_id": OID,
             "asset_id": "BTC-USD", "shard_id": None}]


def exit_pending():
    return [{"kind": "EXIT", "authorization_id": "exit-1", "order_id": SOID,
             "asset_id": "BTC-USD", "shard_id": None}]


@pytest.mark.asyncio
async def test_filled_with_delayed_trade_history_retains_then_settles(monkeypatch):
    venue = Venue(status="FILLED", trades=[])
    client = make_client(venue, monkeypatch)
    governor = FakeGovernor(buy_pending())
    with pytest.raises(ExecutionUncertain, match="no matching trade evidence"):
        await client.reconcile_pending(governor, timeout_seconds=0.01)
    assert governor.release_calls == []
    venue.trades = [Venue.trade()]
    results = await client.reconcile_pending(governor, timeout_seconds=0.01)
    assert results[0].status == "FILLED"
    assert results[0].filled_quantity == Decimal("1")
    assert len(governor.calls) == 1
    await client.close()


@pytest.mark.asyncio
async def test_filled_with_permanently_missing_evidence_never_releases(monkeypatch):
    venue = Venue(status="FILLED", trades=[])
    client = make_client(venue, monkeypatch)
    governor = FakeGovernor(buy_pending())
    for _ in range(2):
        with pytest.raises(ExecutionUncertain):
            await client.reconcile_pending(governor, timeout_seconds=0.01)
    assert governor.release_calls == [] and governor.calls == []
    await client.close()


@pytest.mark.asyncio
async def test_timeout_during_order_retrieval_is_uncertain(monkeypatch):
    venue = Venue(status="FILLED", trades=[Venue.trade()])
    venue.fail_paths.add("/trading/orders/search")
    client = make_client(venue, monkeypatch)
    governor = FakeGovernor(buy_pending())
    with pytest.raises(ExecutionUncertain, match="remains uncertain"):
        await client.reconcile_pending(governor, timeout_seconds=0.01)
    assert venue.calls.count("/trading/orders/search") == RECONCILE_MAX_ATTEMPTS
    assert any(d["kind"] == "connector-request-failed" for d in client.diagnostics)
    assert governor.release_calls == [] and governor.calls == []
    await client.close()


@pytest.mark.asyncio
async def test_timeout_during_trade_retrieval_is_uncertain(monkeypatch):
    venue = Venue(status="FILLED", trades=[Venue.trade()])
    venue.fail_paths.add("/trading/trades")
    client = make_client(venue, monkeypatch)
    governor = FakeGovernor(buy_pending())
    with pytest.raises(ExecutionUncertain, match="remains uncertain"):
        await client.reconcile_pending(governor, timeout_seconds=0.01)
    assert venue.calls.count("/trading/trades") == RECONCILE_MAX_ATTEMPTS
    assert governor.calls == [] and governor.release_calls == []
    await client.close()


@pytest.mark.asyncio
async def test_empty_successful_trade_history_distinguishes_canceled_from_filled(monkeypatch):
    client = make_client(Venue(status="FILLED", trades=[]), monkeypatch)
    gov = FakeGovernor(buy_pending())
    with pytest.raises(ExecutionUncertain):
        await client.reconcile_pending(gov, timeout_seconds=0.01)
    await client.close()

    canceled = Venue(status="CANCELED", trades=[])
    client2 = make_client(canceled, monkeypatch)
    gov2 = FakeGovernor(buy_pending())
    results = await client2.reconcile_pending(gov2, timeout_seconds=0.01)
    assert results[0].status == "CANCELED"
    assert gov2.release_calls and gov2.release_calls[0][2]["confirmed_no_fill"] is True
    assert gov2.calls == []
    await client2.close()


@pytest.mark.asyncio
async def test_partial_fill_then_additional_fills_aggregate(monkeypatch):
    first = Venue.trade(amount="0.4", price="100", fee="0.16", trade_id="t1")
    venue = Venue(status="FILLED", trades=[first])
    client = make_client(venue, monkeypatch)
    governor = FakeGovernor(buy_pending())
    first_result = await client.reconcile_pending(governor, timeout_seconds=0.01)
    assert first_result[0].filled_quantity == Decimal("0.4")
    venue.trades.append(Venue.trade(amount="0.6", price="100", fee="0.24", trade_id="t2"))
    second_result = await client.reconcile_pending(governor, timeout_seconds=0.01)
    assert second_result[0].filled_quantity == Decimal("1")
    assert second_result[0].gross_quote_notional == Decimal("100")
    assert second_result[0].fee_quote == Decimal("0.4")
    await client.close()


@pytest.mark.asyncio
async def test_multiple_fills_across_polling_cycles(monkeypatch):
    venue = Venue(status="FILLED", trades=[
        Venue.trade(amount="0.3", price="99", fee="0.1188", trade_id="a"),
        Venue.trade(amount="0.3", price="100", fee="0.12", trade_id="b"),
        Venue.trade(amount="0.4", price="101", fee="0.1616", trade_id="c"),
    ])
    client = make_client(venue, monkeypatch)
    governor = FakeGovernor(buy_pending())
    results = await client.reconcile_pending(governor, timeout_seconds=0.01)
    assert results[0].filled_quantity == Decimal("1")
    assert results[0].gross_quote_notional == Decimal("100.1")
    assert results[0].fee_quote == Decimal("0.4004")
    await client.close()


@pytest.mark.asyncio
async def test_duplicate_trade_records_are_deduplicated(monkeypatch):
    trade = Venue.trade(amount="0.5", fee="0.2")
    venue = Venue(status="FILLED", trades=[trade, dict(trade), dict(trade)])
    client = make_client(venue, monkeypatch)
    governor = FakeGovernor(buy_pending())
    results = await client.reconcile_pending(governor, timeout_seconds=0.01)
    assert results[0].filled_quantity == Decimal("0.5")
    await client.close()


@pytest.mark.asyncio
async def test_connector_snapshot_divergence_does_not_discard_trade_evidence(monkeypatch):
    venue = Venue(status="FILLED", trades=[Venue.trade(amount="1", fee="0.4")])
    client = make_client(venue, monkeypatch)
    governor = FakeGovernor(buy_pending())
    results = await client.reconcile_pending(governor, timeout_seconds=0.01)
    assert results[0].filled_quantity == Decimal("1")
    assert any(d["kind"] == "snapshot-divergence" for d in client.diagnostics)
    await client.close()


@pytest.mark.asyncio
async def test_buy_settlement_after_delayed_evidence(monkeypatch):
    await test_filled_with_delayed_trade_history_retains_then_settles(monkeypatch)


@pytest.mark.asyncio
async def test_sell_settlement_after_delayed_evidence(monkeypatch):
    venue = Venue(status="FILLED", trades=[], side="SELL", order_type="LIMIT")
    venue.trades = []
    client = make_client(venue, monkeypatch)
    governor = FakeGovernor(exit_pending())
    with pytest.raises(ExecutionUncertain, match="exit order status"):
        await client.reconcile_pending(governor, timeout_seconds=0.01)
    assert governor.release_calls == []
    venue.trades = [Venue.trade(order_id=SOID, side="SELL", fee="0.4")]
    results = await client.reconcile_pending(governor, timeout_seconds=0.01)
    assert results[0].status == "FILLED"
    assert governor.calls[0][0] == "settle_exit_fill"
    assert governor.calls[0][2]["actual_quantity"] == Decimal("1")
    await client.close()


@pytest.mark.asyncio
async def test_real_governor_exit_proceeds_and_recovered_capital(tmp_path, monkeypatch):
    for k, v in SAFE_ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("SPECTRA_DB_PATH", str(tmp_path / "accounting.sqlite3"))
    governor = CapitalGovernor(tmp_path / "accounting.sqlite3", environment=dict(SAFE_ENV))
    pid = str(uuid.uuid4())
    authorization = governor.reserve_initial_position(
        position_id=pid, asset_id="BTC-USD", reference_price=Decimal("100"),
        idempotency_key="hardening-buy", strategy_origin="TOP_GAINER")
    governor.consume_authorization(authorization.authorization_id,
                                   idempotency_key="hardening-buy",
                                   connector="kraken_paper_trade")
    governor.bind_order_id(authorization.authorization_id, order_id=OID)
    governor.settle_fill(authorization.authorization_id, actual_gross_notional=Decimal("30"),
                         actual_fee=Decimal("0.12"), actual_quantity=Decimal("0.3"),
                         average_price=Decimal("100"), order_id=OID)
    state = governor.get_position_state(pid)
    lot_id = state["active_lots"][0]["lot_id"]
    required_gross = gross_sell_notional_for_net_target(Decimal("30.12"))
    target_price = required_gross / Decimal("0.3")
    exit_fee = required_gross * Decimal("0.004")
    exit_auth = governor.authorize_exit(lot_id, quantity=Decimal("0.3"),
                                        limit_price=target_price,
                                        idempotency_key="hardening-exit")
    governor.consume_exit_authorization(exit_auth.authorization_id,
                                        idempotency_key="hardening-exit",
                                        connector="kraken_paper_trade")
    governor.bind_exit_order_id(exit_auth.authorization_id, order_id=SOID)
    governor.settle_exit_fill(exit_auth.authorization_id, actual_quantity=Decimal("0.3"),
                              average_price=target_price, actual_fee=exit_fee,
                              order_id=SOID)
    governor.close_position(pid, confirmed_all_exits_reconciled=True)
    snapshot = governor.snapshot()
    tolerance = Decimal("0.00000000000000000001")
    assert abs(Decimal(snapshot["pools"]["INITIAL"]["recovered"]) - (required_gross - exit_fee)) < tolerance
    assert abs(Decimal(snapshot["realized_pnl_quote"]) - ((required_gross - exit_fee) - Decimal("30.12"))) < tolerance
    assert snapshot["open_positions"] == 0


@pytest.mark.asyncio
async def test_paused_admissions_still_reconcile_and_scan(tmp_path, monkeypatch):
    governor, supervisor, exec_stub, scanner = _runtime(tmp_path, monkeypatch, pause=True)
    report = await supervisor.run_once()
    assert report.admissions_paused is True
    assert report.admitted_positions == 0
    assert exec_stub.calls[0][0] == "reconcile"
    assert scanner.calls == 1
    assert exec_stub.buy_calls == []
    assert governor.list_positions() == []


@pytest.mark.asyncio
async def test_paused_admissions_still_process_governed_exits(tmp_path, monkeypatch):
    governor, supervisor, exec_stub, scanner = _runtime(tmp_path, monkeypatch, pause=True)
    calls = []

    async def fake_exits(positions):
        calls.append(positions)
        return 0, 0, 0, 0, set()

    supervisor._process_exits = fake_exits
    report = await supervisor.run_once()
    assert calls == [[]]
    assert report.admissions_paused is True
    assert supervisor.admission_status()["exit_processing_continues"] is True


@pytest.mark.asyncio
async def test_no_buy_submission_while_paused(tmp_path, monkeypatch):
    governor, supervisor, exec_stub, scanner = _runtime(tmp_path, monkeypatch, pause=True)
    await supervisor.run_once()
    assert exec_stub.buy_calls == []
    assert exec_stub.cancel_calls == []


@pytest.mark.asyncio
async def test_pause_causes_no_automatic_cancellation_or_release(tmp_path, monkeypatch):
    governor, supervisor, exec_stub, scanner = _runtime(tmp_path, monkeypatch, pause=True)
    await supervisor.run_once()
    assert exec_stub.cancel_calls == []
    assert Decimal(governor.snapshot()["pools"]["INITIAL"]["reserved"]) == Decimal("0")
    assert supervisor.admission_status()["reconciliation_continues"] is True


@pytest.mark.asyncio
async def test_restart_recovery_is_idempotent_without_duplicate_settlement(monkeypatch):
    venue = Venue(status="FILLED", trades=[Venue.trade()])
    client = make_client(venue, monkeypatch)
    governor = FakeGovernor(buy_pending())

    class IdempotentGovernor(FakeGovernor):
        def settle_fill(self, authorization_id, **kwargs):
            if self.calls:
                raise CapitalDenied("authorization already settled")
            super().settle_fill(authorization_id, **kwargs)

    idempotent = IdempotentGovernor(buy_pending())
    first = await client.reconcile_pending(idempotent, timeout_seconds=0.01)
    second = await client.reconcile_pending(idempotent, timeout_seconds=0.01)
    assert first[0].status == second[0].status == "FILLED"
    assert len(idempotent.calls) == 1
    assert idempotent.release_calls == []
    await client.close()


def test_config_pause_default_is_fail_closed(monkeypatch):
    env = dict(SAFE_ENV)
    config = Alpha2Config.from_environment(env)
    assert config.pause_new_admissions is True
    assert "containment" in config.admission_pause_reason
    env["SPECTRA_PAUSE_NEW_ADMISSIONS"] = "false"
    assert Alpha2Config.from_environment(env).pause_new_admissions is False
    env["SPECTRA_PAUSE_NEW_ADMISSIONS"] = "yes"
    assert Alpha2Config.from_environment(env).pause_new_admissions is True
    env["SPECTRA_PAUSE_NEW_ADMISSIONS"] = "false"
    env["SPECTRA_RECONCILE_TIMEOUT_SECONDS"] = "5"
    assert Alpha2Config.from_environment(env).reconcile_timeout_seconds == 5
    env["SPECTRA_RECONCILE_TIMEOUT_SECONDS"] = "0.1"
    with pytest.raises(ValueError):
        Alpha2Config.from_environment(env)


def test_reconcile_constants_are_bounded():
    assert RECONCILE_REQUEST_TIMEOUT_SECONDS >= 5
    assert 1 <= RECONCILE_MAX_ATTEMPTS <= 5


def _runtime(tmp_path, monkeypatch, *, pause):
    for k, v in SAFE_ENV.items():
        monkeypatch.setenv(k, v)
    db = tmp_path / "pause.sqlite3"
    monkeypatch.setenv("SPECTRA_DB_PATH", str(db))
    governor = CapitalGovernor(db, environment=dict(SAFE_ENV))

    class Scanner:
        def __init__(self):
            self.calls = 0
        async def scan(self):
            self.calls += 1
            return []

    class Condor:
        def recommend(self, candidates, limit):
            return []

    class Execution:
        def __init__(self):
            self.calls = []
            self.buy_calls = []
            self.cancel_calls = []
        async def reconcile_pending(self, governor, timeout_seconds):
            self.calls.append(("reconcile", timeout_seconds))
            return []
        async def submit_authorized_buy(self, *args, **kwargs):
            self.buy_calls.append(args)
            return ExecutionResult("a", "o", "FILLED", Decimal("1"), Decimal("100"), Decimal("0.4"))

    scanner, execution = Scanner(), Execution()
    supervisor = PortfolioSupervisor(
        governor, scanner, Condor(), execution,
        pause_new_admissions=pause, admission_pause_reason="test containment",
        reconcile_timeout_seconds=5,
    )
    return governor, supervisor, execution, scanner
