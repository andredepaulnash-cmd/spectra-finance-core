"""Explicit, auditable quarantine for the 16 known historical discrepancies.

Ordinary startup reconciliation must never mutate these records. Protection is
keyed to stable reservation/order/position identities, never to a broad rule,
and never expires. Removing it requires a deliberate operator-supplied list.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable


@dataclass(frozen=True, slots=True)
class ProtectedRecord:
    asset: str
    reservation_id: str
    order_id: str
    position_id: str
    kind: str
    reason: str


BASELINE: tuple[ProtectedRecord, ...] = (
    ProtectedRecord("PAXG-USD", "7f312135-8288-49b3-919a-d30a445e9b81",
                    "buy://PAXG-USD/c39560c518f168a99146b5a9a6",
                    "957b034c-9adb-4b71-b46a-2da4a3f6a710", "BUY",
                    "FILLED order released as confirmed_no_fill; CANCELLED position with zero lot"),
    ProtectedRecord("PAXG-USD", "d21bbc5d-144d-4564-b0c6-250b095ae4d7",
                    "buy://PAXG-USD/f491d691e1e87c3850e2bb88b1",
                    "1d53dc50-cd9b-4873-ad13-2c2412c01f4b", "BUY",
                    "PARTIALLY_FILLED with trade evidence and no ledger settlement"),
    ProtectedRecord("HYPE-USD", "8d4ffbe1-4c69-4520-83f1-53d16f36b10f",
                    "buy://HYPE-USD/d53ae0e4c69c0fd94647900bfe",
                    "d30c552d-4e6b-49d5-9071-b15f3967c00d", "BUY",
                    "Architect-configured legacy quarantine; filled but unsettled"),
    ProtectedRecord("SKY-USD", "6df6447e-b2e1-4bef-9ed6-628f4c6c5e3f",
                    "buy://SKY-USD/b4f5cc9171951fc79ca50553d5",
                    "8b048d4a-fdd2-4a4e-b73f-ffcf31f51537", "BUY",
                    "partially filled with trade evidence, no ledger settlement"),
    ProtectedRecord("CFG-USD", "a02f6f6c-dac3-43c5-be37-3c49a1e11ab0",
                    "buy://CFG-USD/87270d19877f269f98e44604ff",
                    "6d5c5a64-c347-427a-9dfe-d6a0d837471c", "BUY",
                    "multiple fills with trade evidence, no ledger settlement"),
    ProtectedRecord("LTC-USD", "7cb2b21b-afb5-41ac-9d83-9f81dfd2d2e0",
                    "buy://LTC-USD/52ba19aa34e60508c2f2fbaa22",
                    "75cb0c7a-9059-4756-9965-42b6a0625f81", "BUY",
                    "partially filled, reservation still SUBMITTED"),
    ProtectedRecord("USDG-USD", "bca7534d-d83a-41ac-b66a-8d60f4c51acb",
                    "buy://USDG-USD/5ab85c863915c13f47979ff82f",
                    "4cd3b6c4-6caf-40ee-817f-9fc320acd2ad", "BUY",
                    "filled with trade evidence, no ledger settlement"),
    ProtectedRecord("ASTER-USD", "de09051d-7a6b-4317-9ec4-dbd3d4995b1e",
                    "buy://ASTER-USD/db1958381b5a1ccc56fb37d6af",
                    "45e36373-94cf-4f20-9340-cf0eafd49787", "BUY",
                    "filled with trade evidence, no ledger settlement"),
    ProtectedRecord("AUD-USD", "e1323e38-cf19-4cc5-a412-20a58c6601aa",
                    "buy://AUD-USD/19e22efaf8ae3322a3afb29963",
                    "9dfc13bb-20b6-40d5-8060-c08d1621eca8", "BUY",
                    "multiple fills with trade evidence, no ledger settlement"),
    ProtectedRecord("AAVE-USD", "ab73eee1-9378-45e4-bb79-568f93571f14",
                    "buy://AAVE-USD/68f81e60e13514ab65a9e578a5",
                    "17f47c5f-bc01-4dbc-a0d7-b337a27131b9", "BUY",
                    "multiple fills with trade evidence, no ledger settlement"),
    ProtectedRecord("LINK-USD", "228e5e3a-bc55-483d-b4d6-b8bce552083a",
                    "buy://LINK-USD/05301a4c65bd032b005dc2cb2c",
                    "8bf42df8-3607-4574-a775-1f585a8ed893", "BUY",
                    "multiple fills with trade evidence, no ledger settlement"),
    ProtectedRecord("GBP-USD", "7f50d39a-d6ae-43a6-930d-b46296381c64",
                    "buy://GBP-USD/706891f20da3e0d71bc1d7f107",
                    "337d9276-0a95-4349-b95d-d705628b5764", "BUY",
                    "multiple fills with trade evidence, no ledger settlement"),
    ProtectedRecord("TRX-USD", "40ab1acf-12f8-4214-a545-4e16bc8f8b0e",
                    "buy://TRX-USD/a00560da99c3a8e7c59ccddda7",
                    "86af2475-6c4b-4837-9d86-a4aa1f6ebeab", "BUY",
                    "multiple fills with trade evidence, no ledger settlement"),
    ProtectedRecord("BFI-USD", "c63c42f8-430c-499a-9333-e173e8a52d14",
                    "buy://BFI-USD/d58834017edb8add3c12b91956",
                    "74d6b3ee-675f-4311-b635-0f56f82c9368", "BUY",
                    "settled only 6 of 7 confirmed fills; 146.74599 BFI unaccounted"),
    ProtectedRecord("PIEVERSE-USD", "180298d6-c294-4f60-bbfb-c88655e640b9",
                    "sell://PIEVERSE-USD/2ee0c9d66108758f341cf11aeb",
                    "87743c65-9e75-439b-b329-3c67b4b9bbc0", "EXIT",
                    "full sell trade evidence, exit authorization still SUBMITTED"),
    ProtectedRecord("CC-USD", "7be25903-4f2d-402a-a607-dd136f892dcb",
                    "sell://CC-USD/81a1683350e683ac59f6feee12",
                    "0f997c12-c2bf-4229-875b-f5820ea224e0", "EXIT",
                    "full sell trade evidence, exit authorization still SUBMITTED"),
    ProtectedRecord("PORTAL-USD", "aca0f532-a467-4f19-bbee-62513966fb03",
                    "buy://PORTAL-USD/dc00fc34a9bca79f1935de0dc6",
                    "2e77823b-a423-4e25-a9cc-bfa21b14bb1b", "MANUAL_REVIEW",
                    "VCAP outer-boundary manual review; no automatic recovery or exit mutation"),
)


class HistoricalReconciliationQuarantine:
    """Immutable-at-runtime protection set, auditable and never auto-expiring."""

    def __init__(self, records: Iterable[ProtectedRecord] = BASELINE,
                 *, removed: Iterable[str] = (),
                 additional: Iterable[ProtectedRecord] = (),
                 source: str = "baseline"):
        removed_ids = frozenset(str(item) for item in removed if str(item))
        active = [record for record in list(records) + list(additional)
                  if record.reservation_id not in removed_ids
                  and record.order_id not in removed_ids
                  and record.position_id not in removed_ids]
        self.records = tuple(active)
        self.removed_ids = removed_ids
        self.source = source
        self.protected_ids = frozenset(
            value for record in active
            for value in (record.reservation_id, record.order_id, record.position_id)
        )

    @classmethod
    def from_environment(cls, env: dict[str, str] | None = None) -> "HistoricalReconciliationQuarantine":
        env = os.environ if env is None else env
        removed = [item.strip() for item in
                   str(env.get("SPECTRA_HISTORICAL_QUARANTINE_REMOVED_IDS", "")).split(",")
                   if item.strip()]
        path = str(env.get("SPECTRA_HISTORICAL_QUARANTINE_FILE", "")).strip()
        additional: list[ProtectedRecord] = []
        if path:
            try:
                data: dict[str, Any] = json.loads(Path(path).read_text(encoding="utf-8"))
                removed.extend(str(item) for item in data.get("removed", []) if str(item))
                for item in data.get("additional", []):
                    additional.append(ProtectedRecord(
                        asset=str(item.get("asset", "")),
                        reservation_id=str(item.get("reservation_id", "")),
                        order_id=str(item.get("order_id", "")),
                        position_id=str(item.get("position_id", "")),
                        kind=str(item.get("kind", "BUY")),
                        reason=str(item.get("reason", "operator-added protection"))[:300],
                    ))
            except (OSError, json.JSONDecodeError, TypeError, AttributeError):
                # A malformed operator file must not relax protection.
                pass
        return cls(BASELINE, removed=removed, additional=additional,
                   source=path or "baseline-embedded")

    def is_protected(self, *, authorization_id: str | None = None,
                     order_id: str | None = None,
                     position_id: str | None = None) -> bool:
        for value in (authorization_id, order_id, position_id):
            if value and str(value) in self.protected_ids:
                return True
        return False

    def reason_for(self, *, authorization_id: str | None = None,
                   order_id: str | None = None) -> str:
        for value in (authorization_id, order_id):
            if not value:
                continue
            for record in self.records:
                if str(value) in (record.reservation_id, record.order_id, record.position_id):
                    return record.reason
        return "protected historical record"

    def audit(self) -> dict:
        return {
            "enabled": True,
            "source": self.source,
            "protected_count": len(self.records),
            "kinds": sorted({record.kind for record in self.records}),
            "records": [{
                "asset": record.asset, "reservation_id": record.reservation_id,
                "order_id": record.order_id, "position_id": record.position_id,
                "kind": record.kind, "reason": record.reason,
            } for record in self.records],
            "removed_ids": sorted(self.removed_ids),
            "removal_requires_explicit_operator_action": True,
            "auto_expiry": False,
            "observes_connector_evidence_without_mutation": True,
        }
