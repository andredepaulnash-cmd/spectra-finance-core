"""Tests for the fail-closed shutdown gate."""
from __future__ import annotations

import pytest

from spectra_alpha2 import shutdown


def test_shutdown_gate_default_false():
    shutdown.reset_shutdown()
    assert not shutdown.is_shutdown_requested()


def test_shutdown_gate_request():
    shutdown.reset_shutdown()
    shutdown.request_shutdown()
    assert shutdown.is_shutdown_requested()


def test_shutdown_gate_idempotent():
    shutdown.reset_shutdown()
    shutdown.request_shutdown()
    shutdown.request_shutdown()
    assert shutdown.is_shutdown_requested()


def test_shutdown_gate_reset():
    shutdown.reset_shutdown()
    shutdown.request_shutdown()
    assert shutdown.is_shutdown_requested()
    shutdown.reset_shutdown()
    assert not shutdown.is_shutdown_requested()


def test_governor_blocks_reservation_after_shutdown():
    import os
    from decimal import Decimal
    from spectra_alpha2.governor import CapitalGovernor
    from spectra_alpha2.policy import INITIAL_ENTRY_NOTIONAL

    env = {
        "SPECTRA_PAPER_ONLY": "true",
        "SPECTRA_ALLOW_LIVE_EXECUTION": "false",
        "SPECTRA_PAPER_CONNECTOR": "kraken_paper_trade",
        "SPECTRA_PAPER_CONNECTORS": "kraken_paper_trade",
        "SPECTRA_HB_API_USERNAME": "test",
        "SPECTRA_HB_API_PASSWORD": "test",
    }
    gov = CapitalGovernor(":memory:", environment=env)
    shutdown.reset_shutdown()
    shutdown.request_shutdown()
    from spectra_alpha2.governor import CapitalDenied
    with pytest.raises(CapitalDenied, match="shutdown requested"):
        gov.reserve_initial_position(
            position_id="test-pos",
            asset_id="BTC-USD",
            reference_price=Decimal("100"),
            idempotency_key="test-idem",
            strategy_origin="TOP_GAINER",
        )
    shutdown.reset_shutdown()


def test_execution_blocks_dispatch_after_shutdown():
    import os
    from spectra_alpha2.execution import HummingbotPaperExecutionClient, ExecutionUncertain
    from spectra_alpha2.governor import CapitalAuthorization, CapitalPool
    from decimal import Decimal

    env = {
        "SPECTRA_PAPER_ONLY": "true",
        "SPECTRA_ALLOW_LIVE_EXECUTION": "false",
        "SPECTRA_PAPER_CONNECTOR": "kraken_paper_trade",
        "SPECTRA_PAPER_CONNECTORS": "kraken_paper_trade",
    }
    client = HummingbotPaperExecutionClient(
        "http://localhost:8000",
        api_username="test",
        api_password="test",
        environment=env,
    )
    auth = CapitalAuthorization(
        authorization_id="auth-1",
        idempotency_key="idem-1",
        position_id="pos-1",
        asset_id="BTC-USD",
        action_id="INITIAL",
        pool=CapitalPool.INITIAL,
        gross_notional=Decimal("20"),
        fee_reserve=Decimal("0.08"),
    )
    body = {
        "account_name": "master_account",
        "connector_name": "kraken_paper_trade",
        "trading_pair": "BTC-USD",
        "trade_type": "BUY",
        "strategy_origin": "TOP_GAINER",
        "amount": "0.2",
        "order_type": "MARKET",
        "max_execution_price": "100",
        "position_action": "OPEN",
    }
    shutdown.reset_shutdown()
    shutdown.request_shutdown()
    with pytest.raises(ExecutionUncertain, match="shutdown requested"):
        import asyncio
        asyncio.run(client.submit_authorized_buy(None, auth, body, timeout_seconds=1))
    shutdown.reset_shutdown()