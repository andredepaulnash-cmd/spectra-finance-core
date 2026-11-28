"""Historical discrepancy quarantine and independent admission-pause containment."""
from __future__ import annotations

import asyncio
import base64
import json
import os
from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest

from spectra_alpha2.config import Alpha2Config
from spectra_alpha2.execution import ExecutionUncertain, HummingbotPaperExecutionClient
from spectra_alpha2.historical_quarantine import (
    BASELINE,
    HistoricalReconciliationQuarantine,
)
from spectra_alpha2.supervisor import PortfolioSupervisor

SAFE_ENV = {
    "SPECTRA_PAPER_ONLY": "true", "SPECTRA_ALLOW_LIVE_EXECUTION": "false",
    "SPECTRA_PAPER_CONNECTORS": "kraken_paper_trade", "SPECTRA_PAPER_CONNECTOR": "kraken_paper_trade",
    "SPECTRA_DISPATCH_POLICY_VERSION": "spectra-alpha2-v1",
    "SPECTRA_HB_API_USERNAME": "phase20c", "SPECTRA_HB_API_PASSWORD": "isolated",
    "SPECTRA_DISPATCH_PRIVATE_KEY": base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("="),
}


class Ledger:
    """Field-for-field ledger snapshot used to prove no mutation."""

    def __init__(self):
        self.records = {}
        self.mutations = []

    def snapshot(self):
        return json.dumps(self.records, sort_keys=True, default=str)

    def add(self, authorization_id, **fields):
        self.records[authorization_id] = dict(fields)

    def require_unprotected(self, authorization_id):
        if authorization_id in {r.reservation_id for r in BASELINE}:
            raise AssertionError("protected historical record was mutated: " + authorization_id)
        self.mutations.append(authorization_id)


class FakeGovernor:
    def __init__(self, pending, ledger):
        self.pending = pending
        self.ledger = ledger

    def list_pending_authorizations(self):
        return list(self.pending)

    def settle_fill(self, authorization_id, **kwargs):
        self.ledger.require_unprotected(authorization_id)

    def settle_exit_fill(self, authorization_id, **kwargs):
        self.ledger.require_unprotected(authorization_id)

    def release_unfilled_reservation(self, authorization_id, **kwargs):
        self.ledger.require_unprotected(authorization_id)

    def release_exit_authorization(self, authorization_id, **kwargs):
        self.ledger.require_unprotected(authorization_id)

    def activate_vcap_shard(self, shard_id):
        return None


class MultiVenue:
    def __init__(self):
        self.orders = {}
        self.trades = {}
        self.calls = []
        self.fail_paths = set()
        self.malformed_paths = set()

    def add_order(self, order_id, *, asset="BTC-USD", side="BUY", order_type="MARKET", status="FILLED"):
        self.orders[order_id] = {"order_id": order_id, "trading_pair": asset,
            "connector_name": "kraken_paper_trade", "account_name": "master_account",
            "side": side, "trade_type": side, "order_type": order_type, "status": status,
            "amount": "1", "filled_amount": "1", "average_fill_price": "100",
            "executed_amount_base": "1", "executed_amount_quote": "100",
            "fee_paid": "0.4", "fee_currency": "USD"}

    def add_trade(self, order_id, *, asset="BTC-USD", side="BUY", trade_id="t1", amount="1"):
        self.trades.setdefault(order_id, []).append({
            "trade_id": trade_id, "order_id": order_id, "trading_pair": asset,
            "connector_name": "kraken_paper_trade", "side": side, "trade_type": side,
            "amount": amount, "price": "100", "fee_paid": "0.4", "fee_currency": "USD",
            "timestamp": datetime.now(timezone.utc).isoformat()})

    def handle(self, request):
        path = request.url.path
        self.calls.append(path)
        if path in self.fail_paths:
            raise httpx.TimeoutException("simulated timeout")
        if path in self.malformed_paths:
            return httpx.Response(200, json={"unexpected": []})
        if path == "/trading/orders/search":
            return httpx.Response(200, json={"data": list(self.orders.values())})
        if path == "/trading/trades":
            return httpx.Response(200, json={"data": [t for values in self.trades.values() for t in values]})
        return httpx.Response(200, json={})


def client_for(venue, quarantine):
    return HummingbotPaperExecutionClient(
        "http://paper-api", api_username="phase20c", api_password="isolated",
        environment=dict(SAFE_ENV), transport=httpx.MockTransport(venue.handle),
        poll_interval_seconds=0, timeout_seconds=5, historical_quarantine=quarantine)


def protected_pending():
    pending = []
    for record in BASELINE:
        kind = "EXIT" if record.kind == "EXIT" else "BUY"
        pending.append({"kind": kind, "authorization_id": record.reservation_id,
                        "order_id": record.order_id, "asset_id": record.asset,
                        "position_id": record.position_id, "shard_id": None})
    return pending


@pytest.mark.asyncio
async def test_startup_paused_with_all_historical_records_protected(tmp_path, monkeypatch):
    for k, v in SAFE_ENV.items():
        monkeypatch.setenv(k, v)
    config = Alpha2Config.from_environment(dict(SAFE_ENV))
    assert config.pause_new_admissions is True
    quarantine = HistoricalReconciliationQuarantine.from_environment(dict(SAFE_ENV))
    assert quarantine.audit()["protected_count"] == 17
    ledger = Ledger()
    for item in protected_pending():
        ledger.add(item["authorization_id"], status="SUBMITTED", order_id=item["order_id"])
    calls = []

    class Execution:
        async def reconcile_pending(self, governor, timeout_seconds):
            calls.append(("reconcile", timeout_seconds))
            return []
        async def submit_authorized_buy(self, *a, **k):
            raise AssertionError("new buy submitted while paused")

    class Scanner:
        async def scan(self):
            return []

    class Condor:
        def recommend(self, candidates, limit):
            return []

    from spectra_alpha2.governor import CapitalGovernor
    db = tmp_path / "startup.sqlite3"
    governor = CapitalGovernor(db, environment=dict(SAFE_ENV))
    supervisor = PortfolioSupervisor(governor, Scanner(), Condor(), Execution(),
                                     pause_new_admissions=True,
                                     admission_pause_reason="test containment")
    report = await supervisor.run_once()
    assert report.admissions_paused is True
    assert calls and calls[0][0] == "reconcile"
    assert report.admitted_positions == 0


@pytest.mark.asyncio
async def test_repeated_cycles_leave_protected_ledger_unchanged():
    quarantine = HistoricalReconciliationQuarantine()
    venue = MultiVenue()
    for item in protected_pending():
        venue.add_order(item["order_id"], asset=item["asset_id"],
                        side="SELL" if item["kind"] == "EXIT" else "BUY",
                        order_type="LIMIT" if item["kind"] == "EXIT" else "MARKET")
        if item["kind"] == "EXIT":
            venue.add_trade(item["order_id"], asset=item["asset_id"], side="SELL")
        else:
            venue.add_trade(item["order_id"], asset=item["asset_id"], side="BUY")
    ledger = Ledger()
    for item in protected_pending():
        ledger.add(item["authorization_id"], status="SUBMITTED", order_id=item["order_id"])
    governor = FakeGovernor(protected_pending(), ledger)
    client = client_for(venue, quarantine)
    before = ledger.snapshot()
    for _ in range(3):
        results = await client.reconcile_pending(governor, timeout_seconds=0.01)
        assert len(results) == len(BASELINE)
        assert all(r.status == "QUARANTINED" for r in results)
    assert ledger.snapshot() == before
    assert ledger.mutations == []
    await client.close()


@pytest.mark.asyncio
async def test_connector_evidence_remains_observable_for_protected_records():
    quarantine = HistoricalReconciliationQuarantine()
    venue = MultiVenue()
    item = protected_pending()[0]
    venue.add_order(item["order_id"], asset=item["asset_id"])
    venue.add_trade(item["order_id"], asset=item["asset_id"])
    ledger = Ledger()
    governor = FakeGovernor([item], ledger)
    client = client_for(venue, quarantine)
    await client.reconcile_pending(governor, timeout_seconds=0.01)
    assert "/trading/orders/search" in venue.calls
    assert "/trading/trades" in venue.calls
    assert any(d["kind"] == "historical-record-observed" for d in client.diagnostics)
    assert ledger.mutations == []
    await client.close()


@pytest.mark.asyncio
async def test_new_post_deployment_buy_settles_normally():
    quarantine = HistoricalReconciliationQuarantine()
    venue = MultiVenue()
    venue.add_order("buy://BTC-USD/new")
    venue.add_trade("buy://BTC-USD/new")
    ledger = Ledger()
    pending = [{"kind": "BUY", "authorization_id": "new-buy-auth", "order_id": "buy://BTC-USD/new",
                "asset_id": "BTC-USD", "position_id": "new-position", "shard_id": None}]
    governor = FakeGovernor(pending, ledger)
    client = client_for(venue, quarantine)
    results = await client.reconcile_pending(governor, timeout_seconds=0.01)
    assert results[0].status == "FILLED"
    assert ledger.mutations == ["new-buy-auth"]
    await client.close()


@pytest.mark.asyncio
async def test_new_post_deployment_sell_settles_normally():
    quarantine = HistoricalReconciliationQuarantine()
    venue = MultiVenue()
    venue.add_order("sell://BTC-USD/new", side="SELL", order_type="LIMIT")
    venue.add_trade("sell://BTC-USD/new", side="SELL")
    ledger = Ledger()
    pending = [{"kind": "EXIT", "authorization_id": "new-exit-auth", "order_id": "sell://BTC-USD/new",
                "asset_id": "BTC-USD", "position_id": "new-position", "shard_id": None}]
    governor = FakeGovernor(pending, ledger)
    client = client_for(venue, quarantine)
    results = await client.reconcile_pending(governor, timeout_seconds=0.01)
    assert results[0].status == "FILLED"
    assert ledger.mutations == ["new-exit-auth"]
    await client.close()


@pytest.mark.asyncio
async def test_duplicate_evidence_cannot_duplicate_settlement():
    quarantine = HistoricalReconciliationQuarantine()
    venue = MultiVenue()
    venue.add_order("buy://BTC-USD/new")
    venue.add_trade("buy://BTC-USD/new", trade_id="same")
    venue.add_trade("buy://BTC-USD/new", trade_id="same")
    ledger = Ledger()
    pending = [{"kind": "BUY", "authorization_id": "new-buy-auth", "order_id": "buy://BTC-USD/new",
                "asset_id": "BTC-USD", "position_id": "new-position", "shard_id": None}]
    governor = FakeGovernor(pending, ledger)
    client = client_for(venue, quarantine)
    results = await client.reconcile_pending(governor, timeout_seconds=0.01)
    assert results[0].filled_quantity == Decimal("1")
    assert ledger.mutations == ["new-buy-auth"]
    await client.close()


@pytest.mark.asyncio
async def test_timeout_incomplete_and_missing_evidence_stay_fail_closed():
    quarantine = HistoricalReconciliationQuarantine()
    for mode in ("timeout", "incomplete", "missing"):
        venue = MultiVenue()
        venue.add_order("buy://BTC-USD/" + mode)
        if mode == "timeout":
            venue.fail_paths.add("/trading/trades")
        elif mode == "incomplete":
            venue.malformed_paths.add("/trading/trades")
        ledger = Ledger()
        pending = [{"kind": "BUY", "authorization_id": "auth-" + mode,
                    "order_id": "buy://BTC-USD/" + mode, "asset_id": "BTC-USD",
                    "position_id": "pos-" + mode, "shard_id": None}]
        client = client_for(venue, quarantine)
        with pytest.raises(ExecutionUncertain):
            await client.reconcile_pending(FakeGovernor(pending, ledger), timeout_seconds=0.01)
        assert ledger.mutations == []
        await client.close()


@pytest.mark.asyncio
async def test_hype_and_portal_protection_cannot_be_bypassed():
    quarantine = HistoricalReconciliationQuarantine()
    venue = MultiVenue()
    targets = [r for r in BASELINE if r.asset in {"HYPE-USD", "PORTAL-USD"}]
    pending = []
    for record in targets:
        venue.add_order(record.order_id, asset=record.asset)
        venue.add_trade(record.order_id, asset=record.asset)
        pending.append({"kind": "BUY", "authorization_id": record.reservation_id,
                        "order_id": record.order_id, "asset_id": record.asset,
                        "position_id": record.position_id, "shard_id": None})
    ledger = Ledger()
    for item in pending:
        ledger.add(item["authorization_id"], status="SUBMITTED")
    before = ledger.snapshot()
    client = client_for(venue, quarantine)
    results = await client.reconcile_pending(FakeGovernor(pending, ledger), timeout_seconds=0.01)
    assert all(r.status == "QUARANTINED" for r in results)
    assert ledger.snapshot() == before
    await client.close()


def test_explicit_removal_is_audited_and_never_automatic():
    baseline = HistoricalReconciliationQuarantine()
    assert baseline.is_protected(authorization_id=BASELINE[0].reservation_id)
    target = BASELINE[0].reservation_id
    removed = HistoricalReconciliationQuarantine(removed=[target])
    assert not removed.is_protected(authorization_id=target)
    audit = removed.audit()
    assert target in audit["removed_ids"]
    assert audit["removal_requires_explicit_operator_action"] is True
    assert audit["auto_expiry"] is False
    assert HistoricalReconciliationQuarantine().is_protected(authorization_id=target)


@pytest.mark.asyncio
async def test_pause_and_quarantine_are_independent():
    quarantine = HistoricalReconciliationQuarantine()
    venue = MultiVenue()
    venue.add_order("buy://BTC-USD/new")
    venue.add_trade("buy://BTC-USD/new")
    ledger = Ledger()
    pending = [{"kind": "BUY", "authorization_id": "new-buy-auth", "order_id": "buy://BTC-USD/new",
                "asset_id": "BTC-USD", "position_id": "new-position", "shard_id": None}]
    client = client_for(venue, quarantine)
    results = await client.reconcile_pending(FakeGovernor(pending, ledger), timeout_seconds=0.01)
    assert results[0].status == "FILLED"
    assert ledger.mutations == ["new-buy-auth"]
    config = Alpha2Config.from_environment(dict(SAFE_ENV))
    assert config.pause_new_admissions is True
    await client.close()
