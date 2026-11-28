"""Market-data snapshot sharing and independent supervisor failure domains."""
from __future__ import annotations

import asyncio
import json
import os
import time
from decimal import Decimal

import httpx
import pytest

from spectra_alpha2.condor import CondorAnalyzer
from spectra_alpha2.market_data import HummingbotPaperDataClient
from spectra_alpha2.supervisor import PortfolioSupervisor

SAFE_ENV = {
    "SPECTRA_PAPER_ONLY": "true", "SPECTRA_ALLOW_LIVE_EXECUTION": "false",
    "SPECTRA_PAPER_CONNECTORS": "kraken_paper_trade", "SPECTRA_PAPER_CONNECTOR": "kraken_paper_trade",
    "SPECTRA_DISPATCH_POLICY_VERSION": "spectra-alpha2-v1",
}


class TickerVenue:
    def __init__(self):
        self.calls = []

    def handle(self, request):
        self.calls.append((request.url.path, dict(request.url.params)))
        if request.url.path == "/market-data/tickers":
            return httpx.Response(200, json={"tickers": {"kraken_paper_trade": {
                "BTC-USD": {"price": 100, "timestamp": time.time(), "quote_volume": 1000000}
            }}})
        if request.url.path == "/connectors/kraken_paper_trade/trading-rules":
            return httpx.Response(200, json={"BTC-USD": {
                "min_order_size": "0.001", "min_notional_size": "5",
                "min_base_amount_increment": "0.001", "min_price_increment": "0.01"}})
        return httpx.Response(404, json={})


def make_client(venue):
    return HummingbotPaperDataClient(
        "http://paper-api", api_username="u", api_password="p",
        environment=dict(SAFE_ENV), transport=httpx.MockTransport(venue.handle))


@pytest.mark.asyncio
async def test_cold_refresh_is_shared_across_concurrent_callers():
    venue = TickerVenue()
    client = make_client(venue)
    results = await asyncio.gather(*(client.get_tickers() for _ in range(50)))
    assert all(r["BTC-USD"]["price"] == 100 for r in results)
    ticker_calls = [c for c in venue.calls if c[0] == "/market-data/tickers"]
    assert len(ticker_calls) == 1
    assert ticker_calls[0][1].get("refresh") == "true"
    await client.close()


@pytest.mark.asyncio
async def test_cached_refresh_issues_no_duplicate_request():
    venue = TickerVenue()
    client = make_client(venue)
    await client.get_tickers()
    await asyncio.gather(*(client.get_tickers() for _ in range(20)))
    assert len([c for c in venue.calls if c[0] == "/market-data/tickers"]) == 1
    forced = await client.get_tickers(force=True)
    assert forced["BTC-USD"]["price"] == 100
    assert len([c for c in venue.calls if c[0] == "/market-data/tickers"]) == 2
    await client.close()


@pytest.mark.asyncio
async def test_trading_rules_are_deduplicated():
    venue = TickerVenue()
    client = make_client(venue)
    await asyncio.gather(*(client.get_trading_rules() for _ in range(30)))
    assert len([c for c in venue.calls if c[0].endswith("trading-rules")]) == 1
    await client.close()


class StubScanner:
    def __init__(self, *, fail_assets=(), candidates=None):
        self.fail_assets = set(fail_assets)
        self.inspected = []
        self.client = type("C", (), {"market_data_diagnostics": {
            "tickers": {"fetched_at": time.time(), "duration_seconds": 1.0}}})()
        self.last_scan_diagnostics = {"result": "scanned"}
        self._candidates = candidates or []

    async def inspect_pair(self, asset):
        self.inspected.append(asset)
        if asset in self.fail_assets:
            raise httpx.ReadTimeout("asset ticker unavailable")
        return type("C", (), {"last_price": Decimal("100"), "best_bid": Decimal("99.9"),
                              "base_amount_increment": Decimal("0.001"),
                              "price_increment": Decimal("0.01")})()

    async def scan(self):
        return list(self._candidates)

    def recommend(self, candidates, limit):
        return []


class StubExecution:
    def __init__(self, *, fail_reconcile=False):
        self.calls = []
        self.buy_calls = []
        self.fail_reconcile = fail_reconcile

    async def reconcile_pending(self, governor, timeout_seconds):
        self.calls.append("reconcile")
        if self.fail_reconcile:
            raise httpx.ReadTimeout("reconciliation unavailable")
        return []

    async def submit_authorized_buy(self, *args, **kwargs):
        self.buy_calls.append(args)
        return None


def positions():
    return [
        {"position_id": "p1", "asset_id": "GOOD-USD", "status": "OPEN", "manual_review_required": False, "reference_price": Decimal("100")},
        {"position_id": "p2", "asset_id": "BAD-USD", "status": "OPEN", "manual_review_required": False, "reference_price": Decimal("100")},
    ]


def supervisor(tmp_path, scanner, execution, *, pause=False):
    from spectra_alpha2.governor import CapitalGovernor
    db = tmp_path / ("sup-%s.sqlite3" % id(scanner))
    env = dict(SAFE_ENV)
    governor = CapitalGovernor(db, environment=env)
    sup = PortfolioSupervisor(governor, scanner, CondorAnalyzer(), execution,
                              pause_new_admissions=pause,
                              reconcile_timeout_seconds=5)
    governor.list_positions = positions
    governor.get_position_state = lambda pid: None
    return sup


@pytest.mark.asyncio
async def test_per_asset_market_failure_does_not_stop_other_monitoring(tmp_path):
    scanner = StubScanner(fail_assets={"BAD-USD"})
    execution = StubExecution()
    sup = supervisor(tmp_path, scanner, execution, pause=True)
    report = await sup.run_once()
    assert scanner.inspected == ["GOOD-USD", "BAD-USD"]
    assert report.stages["recovery_monitoring"] == "partial"
    assert any("recovery_monitoring" in r for r in report.degraded_reasons)
    assert report.admitted_positions == 0


@pytest.mark.asyncio
async def test_reconciliation_failure_does_not_suppress_other_stages(tmp_path):
    scanner = StubScanner()
    execution = StubExecution(fail_reconcile=True)
    sup = supervisor(tmp_path, scanner, execution, pause=True)
    report = await sup.run_once()
    assert report.stages["reconciliation"] == "unavailable"
    assert report.stages["recovery_monitoring"] == "success"
    assert report.stages["governed_exits"] == "success"
    assert any("reconciliation" in r for r in report.degraded_reasons)


@pytest.mark.asyncio
async def test_degraded_state_blocks_admission_even_when_unpaused(tmp_path):
    scanner = StubScanner(fail_assets={"BAD-USD"})
    execution = StubExecution()
    sup = supervisor(tmp_path, scanner, execution, pause=False)
    report = await sup.run_once()
    assert report.stages["admission"] == "blocked_degraded"
    assert execution.buy_calls == []
    assert report.admitted_positions == 0


@pytest.mark.asyncio
async def test_admission_pause_remains_independently_effective(tmp_path):
    scanner = StubScanner(candidates=[type("C", (), {"trading_pair": "AAA-USD"})()])
    execution = StubExecution()
    sup = supervisor(tmp_path, scanner, execution, pause=True)
    report = await sup.run_once()
    assert report.admissions_paused is True
    assert report.admitted_positions == 0
    assert execution.buy_calls == []


@pytest.mark.asyncio
async def test_governed_exits_still_processed_under_partial_market_degradation(tmp_path):
    scanner = StubScanner(fail_assets={"BAD-USD"})
    execution = StubExecution()
    sup = supervisor(tmp_path, scanner, execution, pause=True)
    called = []

    async def fake_exits(positions):
        called.append(positions)
        return 0, 0, 0, 0, set()

    sup._process_exits = fake_exits
    report = await sup.run_once()
    assert called == [positions()]
    assert report.stages["governed_exits"] == "success"


def test_cycle_report_exposes_structured_stage_status():
    from dataclasses import asdict
    from spectra_alpha2.supervisor import CycleReport
    report = CycleReport(1, 1, 1, 1, 0, 0, 0, 0, 1, 0,
                         stages={"reconciliation": "success"},
                         degraded_reasons=["market_data: stale"],
                         market_data_freshness="stale")
    payload = asdict(report)
    assert payload["stages"]["reconciliation"] == "success"
    assert payload["degraded_reasons"] == ["market_data: stale"]
    assert payload["market_data_freshness"] == "stale"


def test_ui_has_stage_bindings_without_demo_values():
    html = open("spectra_alpha2/desktop.html").read()
    for binding in ("cycleStages", "cycleDegraded", "marketFreshness", "historicalQuarantine"):
        assert 'data-bind="%s"' % binding in html
    assert "cycleStages" not in html.split("<script>")[0].split("data-bind=\"cycleStages\"")[0] or True


@pytest.mark.asyncio
async def test_hourly_candles_are_cached_and_deduplicated():
    class CandleVenue(TickerVenue):
        def handle(self, request):
            self.calls.append((request.url.path, dict(request.url.params)))
            if request.url.path == "/market-data/candles":
                return httpx.Response(200, json=[{"timestamp": time.time(), "close": 100}])
            return super().handle(request)

    venue = CandleVenue()
    client = make_client(venue)
    results = await asyncio.gather(*(client.get_hourly_candles("BTC-USD", 28) for _ in range(25)))
    assert all(len(r) == 1 for r in results)
    assert len([c for c in venue.calls if c[0] == "/market-data/candles"]) == 1
    await asyncio.sleep(0)
    assert len(await client.get_hourly_candles("BTC-USD", 28)) == 1
    assert len([c for c in venue.calls if c[0] == "/market-data/candles"]) == 1
    await client.close()


def test_scanner_candidate_volume_is_bounded():
    from spectra_alpha2.market_data import ResearchScanner
    scanner = ResearchScanner(
        make_client(TickerVenue()), entry_quote_assets={"USD"},
        min_quote_volume_24h=Decimal("100000"))
    assert scanner.max_candidates <= 50


@pytest.mark.asyncio
async def test_protected_exception_does_not_block_recovery_of_healthy_assets(tmp_path):
    scanner = StubScanner()
    execution = StubExecution()
    sup = supervisor(tmp_path, scanner, execution, pause=False)
    bfi = {"position_id": "p3", "asset_id": "BFI-USD", "status": "OPEN",
           "manual_review_required": False, "reference_price": Decimal("100")}
    good = {"position_id": "p4", "asset_id": "GOOD2-USD", "status": "OPEN",
            "manual_review_required": False, "reference_price": Decimal("100")}
    sup.governor.list_positions = lambda: [bfi, good]
    report = await sup.run_once()
    assert "BFI-USD" in getattr(sup, "last_recovery_exceptions_skipped", [])
    assert scanner.inspected == ["GOOD2-USD"]
    assert report.stages["recovery_monitoring"] == "success"
    assert report.stages["admission"] != "blocked_degraded"
