"""Application assembly for the autonomous paper-only Alpha 2.0 trading loop."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import time
from dataclasses import asdict, is_dataclass

from .shutdown import is_shutdown_requested, request_shutdown, reset_shutdown
from decimal import Decimal

from .condor import CondorAnalyzer
from .config import Alpha2Config
from .execution import HummingbotPaperExecutionClient
from .historical_quarantine import HistoricalReconciliationQuarantine
from .governor import CapitalGovernor
from .kraken_ws import KrakenPublicWS
from .market_data import HummingbotPaperDataClient, ResearchScanner
from .recovery import RecoveryEngine
from .supervisor import PortfolioSupervisor


logging.basicConfig(
    level=os.getenv("SPECTRA_LOG_LEVEL","WARNING").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
LOGGER=logging.getLogger("spectra_alpha2")
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
# Ephemeral in-container status file (not a volume or ledger write). It lets the
# separate `status` process report the last live cycle's stage health.
CYCLE_STATUS_PATH = "/tmp/spectra_alpha2_cycle_status.json"


def _write_cycle_status(report) -> None:
    try:
        temp = CYCLE_STATUS_PATH + ".tmp"
        payload = asdict(report) if is_dataclass(report) else (report if isinstance(report, dict) else {"report": str(report)})
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, default=str)
        os.replace(temp, CYCLE_STATUS_PATH)
    except OSError:
        pass


def _read_cycle_status() -> dict:
    try:
        with open(CYCLE_STATUS_PATH, encoding="utf-8") as handle:
            payload = json.load(handle)
        return payload if isinstance(payload, dict) else {}
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return {}


logging.getLogger("spectra-alpha2").setLevel(logging.WARNING)


async def _run_once() -> int:
    config,governor,data_client,execution,supervisor=build_runtime()
    try:
        report=await supervisor.run_once()
        _write_cycle_status(report)
        print(json.dumps(asdict(report),indent=2,default=str))
        print(json.dumps(governor.snapshot(),indent=2,default=str))
        return 0
    finally:
        await execution.close()
        await data_client.close()


async def _run_forever() -> int:
    config,governor,data_client,execution,supervisor=build_runtime()
    enabled = os.getenv("SPECTRA_AUTONOMOUS_LOOP_ENABLED", "true").strip().lower()
    if enabled not in {"true", "false"}:
        raise RuntimeError("SPECTRA_AUTONOMOUS_LOOP_ENABLED must be true or false")
    LOGGER.info(
        "Spectra Finance Alpha 2.0 paper loop starting; max_positions=%s autonomous=%s",
        config.target_positions,
        enabled == "true",
    )

    shutdown_event = asyncio.Event()
    ws = KrakenPublicWS()

    def _on_ws_tick(snap):
        try:
            data_client.apply_live_ticker(snap.pair, snap.price, snap.bid, snap.ask, snap.timestamp)
        except Exception:
            pass

    ws.add_listener(_on_ws_tick)

    async def _ws_subscription_loop():
        while not shutdown_event.is_set() and not is_shutdown_requested():
            try:
                positions = governor.list_positions()
                pairs = sorted({p["asset_id"] for p in positions} | {p.get("asset_id") for p in governor.list_pending_authorizations() if p.get("asset_id")})
                if pairs:
                    await ws.set_subscriptions(pairs)
                else:
                    await ws.ensure_started()
            except Exception:
                LOGGER.debug("ws subscription refresh failed", exc_info=True)
            try:
                await asyncio.wait_for(shutdown_event.wait(), timeout=15)
            except asyncio.TimeoutError:
                pass

    async def _exit_monitor_loop():
        # Frequent exit/reservation monitor independent of full discovery cycle.
        while not shutdown_event.is_set() and not is_shutdown_requested():
            try:
                await supervisor.run_exit_monitor_once()
            except Exception:
                LOGGER.debug("exit monitor tick failed", exc_info=True)
            try:
                await asyncio.wait_for(shutdown_event.wait(), timeout=5)
            except asyncio.TimeoutError:
                pass

    def _request_shutdown(signum, frame):
        if is_shutdown_requested():
            LOGGER.warning("shutdown already requested; ignoring repeated signal %s", signum)
            return
        request_shutdown()
        LOGGER.warning("shutdown signal received (%s); stopping after current cycle", signum)
        try:
            loop = asyncio.get_event_loop()
            loop.call_soon_threadsafe(shutdown_event.set)
        except RuntimeError:
            pass

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, _request_shutdown)

    if enabled == "false":
        LOGGER.info("Spectra Finance Alpha 2.0 autonomous loop disabled; waiting for shutdown")
        await shutdown_event.wait()
        LOGGER.warning("shutdown complete")
        return 0

    scan_interval = max(1, int(getattr(config, "scan_interval_seconds", 60) or 60))
    while not shutdown_event.is_set() and not is_shutdown_requested():
        try:
            report = await supervisor.run_once()
            _write_cycle_status(report)
            print(json.dumps(asdict(report), indent=2, default=str))
            print(json.dumps(governor.snapshot(), indent=2, default=str))
        except Exception:
            LOGGER.exception("paper loop cycle failed")
        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=scan_interval)
        except asyncio.TimeoutError:
            pass
    LOGGER.warning("shutdown complete")
    return 0


def build_runtime():
    config=Alpha2Config.from_environment()
    environment=dict(os.environ)
    governor=CapitalGovernor(config.database_path,environment=environment,
                             recovery_policy=config.recovery_policy,
                             initial_entry_gross=config.initial_entry_gross)
    data_client=HummingbotPaperDataClient(
        config.hummingbot_api_url,
        api_username=config.hummingbot_api_username,
        api_password=config.hummingbot_api_password,
        environment=environment,
    )
    scanner=ResearchScanner(
        data_client,
        min_quote_volume_24h=config.min_quote_volume_24h,
        entry_quote_assets=config.entry_quote_assets,
        max_spread_fraction=config.max_spread_fraction,
    )
    historical_quarantine=HistoricalReconciliationQuarantine.from_environment(environment)
    execution=HummingbotPaperExecutionClient(
        config.hummingbot_api_url,
        api_username=config.hummingbot_api_username,
        api_password=config.hummingbot_api_password,
        environment=environment,
        historical_quarantine=historical_quarantine,
    )
    recovery_engine=RecoveryEngine(
        governor, execution, policy=config.recovery_policy,
        max_slippage_fraction=config.max_slippage_fraction,
    )
    recovery_dispatch_enabled = str(os.getenv("SPECTRA_RECOVERY_DISPATCH_ENABLED", "true")).strip().lower() != "false"
    supervisor=PortfolioSupervisor(
        governor,scanner,CondorAnalyzer(),execution,
        target_positions=config.target_positions,
        max_new_positions_per_cycle=config.max_new_positions_per_cycle,
        max_slippage_fraction=config.max_slippage_fraction,
        order_timeout_seconds=config.order_timeout_seconds,
        pause_new_admissions=config.pause_new_admissions,
        admission_pause_reason=config.admission_pause_reason,
        reconcile_timeout_seconds=config.reconcile_timeout_seconds,
        recovery_engine=recovery_engine,
        recovery_dispatch_enabled=recovery_dispatch_enabled,
    )
    return config,governor,data_client,execution,supervisor


async def _doctor() -> int:
    config,governor,data_client,execution,supervisor=build_runtime()
    try:
        tickers=await data_client.get_tickers()
        rules=await data_client.get_trading_rules()
        candidates=await supervisor.scanner.scan()
        usd_pair_intersection = sorted(
            (
                pair for pair in set(tickers).intersection(rules)
                if pair.endswith("-USD")
            ),
            key=lambda pair: (pair not in {"BTC-USD", "XBT-USD"}, pair),
        )
        ticker_quote_counts = {}
        for pair in tickers:
            if "-" in pair:
                quote = pair.rsplit("-", 1)[1]
                ticker_quote_counts[quote] = ticker_quote_counts.get(quote, 0) + 1
        preferred_pairs = [
            pair for pair in usd_pair_intersection
            if pair.split("-", 1)[0].upper() in {"BTC", "XBT"}
        ]
        probe_pair = (
            preferred_pairs[0]
            if preferred_pairs
            else (usd_pair_intersection[0] if usd_pair_intersection else None)
        )
        candle_count=0
        candle_error=None
        if probe_pair:
            try:
                candle_count=len(await data_client.get_hourly_candles(probe_pair,max_records=2))
            except Exception as exc:
                candle_error=f"{type(exc).__name__}: {exc}"
        discovery_configured=bool(config.entry_quote_assets and config.min_quote_volume_24h is not None)
        report={
            "paper_only":True,
            "live_execution":False,
            "connector":"kraken_paper_trade",
            "public_candle_connector":"kraken",
            "api_url":config.hummingbot_api_url,
            "ticker_count":len(tickers),
            "trading_rule_count":len(rules),
            "usd_ticker_pair_count":sum(1 for pair in tickers if pair.endswith("-USD")),
            "usd_trading_rule_pair_count":sum(1 for pair in rules if pair.endswith("-USD")),
            "usd_ticker_rule_intersection_count":len(usd_pair_intersection),
            "usd_pair_sample":usd_pair_intersection[:20],
            "ticker_pair_sample":sorted(tickers)[:40],
            "ticker_quote_counts":dict(sorted(ticker_quote_counts.items(), key=lambda item: (-item[1], item[0]))[:20]),
            "public_candle_probe_pair":probe_pair,
            "public_candle_probe_count":candle_count,
            "public_candle_probe_error":candle_error,
            "entry_discovery_configured":discovery_configured,
            "entry_quote_assets":sorted(config.entry_quote_assets),
            "min_quote_volume_24h":str(config.min_quote_volume_24h) if config.min_quote_volume_24h is not None else None,
            "eligible_market_count":len(candidates),
            "scanner_diagnostics":getattr(supervisor.scanner, "last_scan_diagnostics", {}),
            "portfolio":governor.snapshot(),
        }
        print(json.dumps(report,indent=2,default=str))
        return 0 if tickers and rules and usd_pair_intersection and candle_count > 0 and discovery_configured else 2
    finally:
        await execution.close()
        await data_client.close()


def _status() -> int:
    config=Alpha2Config.from_environment()
    governor=CapitalGovernor(config.database_path,environment=dict(os.environ),
                             recovery_policy=config.recovery_policy,
                             initial_entry_gross=config.initial_entry_gross)
    print(json.dumps({
        "paper_only":True,
        "live_execution":False,
        "execution_mode":str(os.getenv("SPECTRA_EXECUTION_MODE", "CONNECTED_PAPER_EXECUTION")).strip().upper(),
        "target_positions":config.target_positions,
        "admission_pause":{
            "paused":config.pause_new_admissions,
            "reason":config.admission_pause_reason,
            "reconciliation_and_exits_continue":True,
        },
        "reconcile_timeout_seconds":config.reconcile_timeout_seconds,
        "recovery":config.recovery_policy.audit(),
        "last_cycle":_read_cycle_status(),
        "historical_quarantine":HistoricalReconciliationQuarantine.from_environment(dict(os.environ)).audit(),
        "positions":governor.list_positions(),
        "pending_authorizations":governor.list_pending_authorizations(),
        "portfolio":governor.snapshot(),
    },indent=2,default=str))
    return 0


def main(argv=None) -> int:
    parser=argparse.ArgumentParser(prog="spectra-alpha2")
    parser.add_argument("command",choices=("run","run-once","status","doctor","dispatch-status","authorize-dispatch","revoke-dispatch"),nargs="?",default="run")
    parser.add_argument("--operator", default="")
    parser.add_argument("--reason", default="")
    parser.add_argument("--confirm-paper-only", action="store_true")
    args=parser.parse_args(argv)
    if args.command=="run": return asyncio.run(_run_forever())
    if args.command=="run-once": return asyncio.run(_run_once())
    if args.command=="doctor": return asyncio.run(_doctor())
    if args.command=="dispatch-status":
        from .dispatch_gate import load_dispatch_authorization
        print(json.dumps(load_dispatch_authorization().as_dict(), indent=2))
        return 0
    if args.command=="authorize-dispatch":
        from .dispatch_gate import write_dispatch_authorization
        if not args.confirm_paper_only:
            raise SystemExit("--confirm-paper-only is required")
        if not args.operator.strip() or not args.reason.strip():
            raise SystemExit("--operator and --reason are required")
        st=write_dispatch_authorization(operator=args.operator.strip(), reason=args.reason.strip(), paper_only_ack=True)
        print(json.dumps(st.as_dict(), indent=2))
        return 0
    if args.command=="revoke-dispatch":
        from .dispatch_gate import revoke_dispatch_authorization
        if not args.operator.strip() or not args.reason.strip():
            raise SystemExit("--operator and --reason are required")
        st=revoke_dispatch_authorization(operator=args.operator.strip(), reason=args.reason.strip())
        print(json.dumps(st.as_dict(), indent=2))
        return 0
    return _status()


if __name__=="__main__":
    raise SystemExit(main())
