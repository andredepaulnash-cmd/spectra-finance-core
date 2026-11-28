"""Versioned strategy policy, capital scheduling, and deterministic simulation."""
from __future__ import annotations

from decimal import Decimal

from spectra_alpha2.config import Alpha2Config
from spectra_alpha2.governor import CapitalGovernor
from spectra_alpha2.recovery import (
    CANDIDATE_VCAP_SCHEDULES,
    STRATEGY_VERSION,
    RecoveryPolicy,
    default_steps,
)
from spectra_alpha2.simulation import (
    CapitalDemand,
    compare_vcap_schedules,
    initial_size_comparison,
    schedule_capital,
    simulate_mixed_portfolio,
)

SAFE_ENV = {
    "SPECTRA_PAPER_ONLY": "true", "SPECTRA_ALLOW_LIVE_EXECUTION": "false",
    "SPECTRA_PAPER_CONNECTORS": "kraken_paper_trade", "SPECTRA_PAPER_CONNECTOR": "kraken_paper_trade",
    "SPECTRA_HB_API_USERNAME": "u", "SPECTRA_HB_API_PASSWORD": "p",
}


def test_versioned_policy_is_configurable_without_code_change():
    p30 = RecoveryPolicy.from_environment(dict(SAFE_ENV))
    assert p30.version == STRATEGY_VERSION
    assert p30.initial_entry_gross == Decimal("30")
    assert [s.gross_notional for s in p30.steps[:4]] == [Decimal(x) for x in ("30", "60", "120", "240")]
    p50 = RecoveryPolicy.from_environment({**SAFE_ENV, "SPECTRA_INITIAL_ENTRY_GROSS": "50"})
    assert [s.gross_notional for s in p50.steps[:4]] == [Decimal(x) for x in ("50", "100", "200", "400")]
    cfg = Alpha2Config.from_environment({**SAFE_ENV, "SPECTRA_INITIAL_ENTRY_GROSS": "40"})
    assert cfg.initial_entry_gross == Decimal("40")
    gov = CapitalGovernor(":memory:", environment=dict(SAFE_ENV), initial_entry_gross=Decimal("40"))
    assert gov.initial_entry_gross == Decimal("40")


def test_initial_size_comparison_covers_all_three_sizes():
    rows = {row["initial_gross"]: row for row in initial_size_comparison()}
    assert set(rows) == {"30", "40", "50"}
    assert rows["30"]["dca_steps"] == ["30", "60", "120", "240"]
    assert rows["50"]["combined_gross_before_vcap"] == "800"
    assert int(rows["50"]["positions_fundable_by_initial_pool"]) < int(rows["30"]["positions_fundable_by_initial_pool"])


def test_capital_scheduler_prioritizes_and_never_overcommits():
    demands = [
        CapitalDemand("exit-proceeds", "AAA-USD", "INITIAL", Decimal("10"), 0, "ROTATION"),
        CapitalDemand("dca-1", "AAA-USD", "INITIAL", Decimal("30"), 1, "DCA"),
        CapitalDemand("vcap-1", "BBB-USD", "RECOVERY", Decimal("80"), 1, "VCAP"),
        CapitalDemand("entry", "CCC-USD", "INITIAL", Decimal("5000"), 9, "ENTRY"),
    ]
    result = schedule_capital(demands, initial_available=Decimal("100"),
                              recovery_available=Decimal("50"))
    assert [d.demand_id for d in result.approved] == ["exit-proceeds", "dca-1"]
    assert result.initial_spent <= Decimal("100")
    assert result.recovery_spent == Decimal("0")
    assert any("pool exhausted" in reason for _, reason in result.rejected)


def test_candidate_schedules_are_unapproved_and_capital_safe():
    assert set(CANDIDATE_VCAP_SCHEDULES) >= {"conservative_400", "proposed_920", "aggressive_1200"}
    policy = RecoveryPolicy(enabled=False, steps=default_steps())
    comparison = compare_vcap_schedules(policy)
    assert comparison["recommended_candidate"] in CANDIDATE_VCAP_SCHEDULES
    assert "unapproved" in comparison["approval_status"]
    for metrics in comparison["results"].values():
        assert metrics["capital_safe"] is True
        assert Decimal(metrics["total_capital_used"]) <= Decimal("25000")
    baseline = simulate_mixed_portfolio(policy)
    assert baseline["capital_safe"] is True
    assert Decimal(baseline["realized_pnl"]) > Decimal("0")


def test_strategy_lab_is_display_only():
    html = open("spectra_alpha2/desktop.html").read()
    for binding in ("labSize", "labSchedule", "labRun", "labResult", "labStages", "labSuccess"):
        assert 'data-bind="%s"' % binding in html
    assert "No production policy is changed" in html
    assert "SCENARIO (not production)" in html
