"""Tests for dispatch receipt 30-second TTL enforcement."""
from __future__ import annotations

import base64
import time
from decimal import Decimal

import pytest

from spectra_alpha2.dispatch_receipt import _issue_executor_dispatch_receipt


def setup_signing(monkeypatch):
    raw = bytes(range(32))
    monkeypatch.setenv("SPECTRA_PAPER_ONLY", "true")
    monkeypatch.setenv("SPECTRA_ALLOW_LIVE_EXECUTION", "false")
    monkeypatch.setenv("SPECTRA_PAPER_CONNECTOR", "kraken_paper_trade")
    monkeypatch.setenv("SPECTRA_PAPER_CONNECTORS", "kraken_paper_trade")
    monkeypatch.setenv("SPECTRA_DISPATCH_POLICY_VERSION", "spectra-alpha2-v1")
    monkeypatch.setenv("SPECTRA_DISPATCH_PRIVATE_KEY", base64.urlsafe_b64encode(raw).decode().rstrip("="))
    return raw


def _make_key():
    return base64.urlsafe_b64encode(bytes(range(32))).decode("ascii").rstrip("=")


def test_receipt_ttl_max_30(monkeypatch):
    """Receipt TTL must not exceed 30 seconds."""
    setup_signing(monkeypatch)
    with pytest.raises(ValueError, match="between 1 and 30"):
        _issue_executor_dispatch_receipt(
            request_body={
                "account_name": "master_account",
                "connector_name": "kraken_paper_trade",
                "trading_pair": "BTC-USD",
                "trade_type": "BUY",
                "amount": "0.2",
                "order_type": "MARKET",
                "max_execution_price": "100",
                "position_action": "OPEN",
            },
            proposal_id="test-proposal",
            intent="ENTRY",
            amount_quote=Decimal("20"),
            now=time.time(),
            ttl_seconds=31,
            policy_version="spectra-alpha2-v1",
        )


def test_receipt_ttl_30_accepted(monkeypatch):
    """Receipt TTL of 30 seconds is accepted."""
    setup_signing(monkeypatch)
    receipt = _issue_executor_dispatch_receipt(
        request_body={
            "account_name": "master_account",
            "connector_name": "kraken_paper_trade",
            "trading_pair": "BTC-USD",
            "trade_type": "BUY",
            "amount": "0.2",
            "order_type": "MARKET",
            "max_execution_price": "100",
            "position_action": "OPEN",
        },
        proposal_id="test-proposal",
        intent="ENTRY",
        amount_quote=Decimal("20"),
        now=time.time(),
        ttl_seconds=30,
        policy_version="spectra-alpha2-v1",
    )
    assert receipt is not None
    assert receipt.expires_at > time.time()
    assert receipt.expires_at - time.time() <= 31


def test_receipt_ttl_60_rejected(monkeypatch):
    """Receipt TTL of 60 seconds must be rejected (policy is 30s)."""
    setup_signing(monkeypatch)
    with pytest.raises(ValueError, match="between 1 and 30"):
        _issue_executor_dispatch_receipt(
            request_body={
                "account_name": "master_account",
                "connector_name": "kraken_paper_trade",
                "trading_pair": "BTC-USD",
                "trade_type": "BUY",
                "amount": "0.2",
                "order_type": "MARKET",
                "max_execution_price": "100",
                "position_action": "OPEN",
            },
            proposal_id="test-proposal",
            intent="ENTRY",
            amount_quote=Decimal("20"),
            now=time.time(),
            ttl_seconds=60,
            policy_version="spectra-alpha2-v1",
        )