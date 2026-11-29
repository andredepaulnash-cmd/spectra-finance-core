"""Phase29: recovery engine must be wired into the real runtime."""
from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

from spectra_alpha2 import app
from spectra_alpha2.recovery import RecoveryEngine

SAFE_ENV = {
    "SPECTRA_PAPER_ONLY": "true", "SPECTRA_ALLOW_LIVE_EXECUTION": "false",
    "SPECTRA_PAPER_CONNECTORS": "kraken_paper_trade",
    "SPECTRA_PAPER_CONNECTOR": "kraken_paper_trade",
    "SPECTRA_REQUIRE_CORE_RECEIPTS": "true",
    "SPECTRA_DISPATCH_POLICY_VERSION": "spectra-alpha2-v1",
    "SPECTRA_HB_API_USERNAME": "u", "SPECTRA_HB_API_PASSWORD": "p",
    "SPECTRA_HB_API_URL": "http://127.0.0.1:9",
}


def test_build_runtime_wires_approved_recovery_engine(tmp_path):
    env = dict(SAFE_ENV, SPECTRA_DB_PATH=str(tmp_path / "g.sqlite3"))
    with patch.dict(os.environ, env, clear=False):
        config, governor, data_client, execution, supervisor = app.build_runtime()
    assert isinstance(supervisor.recovery_engine, RecoveryEngine)
    assert supervisor.recovery_engine.policy.enabled
    assert supervisor.recovery_engine.policy.ready_for("DCA")
    assert supervisor.recovery_engine.policy.ready_for("VCAP")
    assert [str(s.gross_notional) for s in supervisor.recovery_engine.policy.steps
            if s.stage != "DCA"] == ["120", "180", "240", "300", "360"]


def test_approved_fee_inclusive_ceiling_covers_full_ladder():
    from spectra_alpha2 import policy
    assert policy.MAX_ASSET_GROSS_NOTIONAL == policy.Decimal("1686.72")
    gross = policy.INITIAL_ENTRY_NOTIONAL + policy.Decimal("450") + policy.Decimal("1200")
    assert gross * (policy.Decimal("1") + policy.BUY_FEE_RATE) == policy.MAX_ASSET_GROSS_NOTIONAL
