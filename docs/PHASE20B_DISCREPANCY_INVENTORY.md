# Phase 20B — Execution discrepancy inventory

Read-only baseline from Phase 20A. No record below has been modified or reconciled.

| # | Record | Reservation | Connector trade evidence | Spectra state | Qty difference | Basis difference | Fee difference | Proposed treatment | Required correction evidence |
|---|---|---|---|---|---:|---:|---:|---|---|
| 1 | PAXG released fill | `7f312135-8288-49b3-919a-d30a445e9b81` | 1 trades · 0.00778 · gross 28.353587599999997 · fee 0.1134143504 | RELEASED · pos CANCELLED · lot AVAILABLE | 0.00778 | 28.467001950399997 | 0.1134143504 | Manual Architect-directed accounting correction; do not auto-reconcile. | Full connector order + trade payload, timestamp window, receipt/order binding, and signed approval. |
| 2 | PAXG second partial | `d21bbc5d-144d-4564-b0c6-250b095ae4d7` | 2 trades · 0.0077841 · gross 28.359784101000002 · fee 0.11343913640400002 | SUBMITTED · pos RESERVED · lot RESERVED | 0.0077841 | 28.47322323740400202 | 0.11343913640400002 | Retain reservation; deliberate reconciliation after evidence review. | Full connector order + trade payload, timestamp window, receipt/order binding, and signed approval. |
| 3 | HYPE quarantined | `8d4ffbe1-4c69-4520-83f1-53d16f36b10f` | 1 trades · 0.3145643 · gross 19.97483305 · fee 0.0798993322 | SUBMITTED · pos RESERVED · lot RESERVED | 0.3145643 | 20.0547323822 | 0.0798993322 | Retain reservation; deliberate reconciliation after evidence review. | Full connector order + trade payload, timestamp window, receipt/order binding, and signed approval. |
| 4 | SKY | `6df6447e-b2e1-4bef-9ed6-628f4c6c5e3f` | 1 trades · 550.08685 · gross 28.307469301 · fee 0.113229877204 | SUBMITTED · pos RESERVED · lot RESERVED | 550.08685 | 28.420699178204 | 0.113229877204 | Retain reservation; deliberate reconciliation after evidence review. | Full connector order + trade payload, timestamp window, receipt/order binding, and signed approval. |
| 5 | CFG | `a02f6f6c-dac3-43c5-be37-3c49a1e11ab0` | 2 trades · 488.8507718 · gross 28.49499999594 · fee 0.11397999998376 | SUBMITTED · pos RESERVED · lot RESERVED | 488.8507718 | 28.60897999592376 | 0.11397999998376 | Retain reservation; deliberate reconciliation after evidence review. | Full connector order + trade payload, timestamp window, receipt/order binding, and signed approval. |
| 6 | LTC | `7cb2b21b-afb5-41ac-9d83-9f81dfd2d2e0` | 1 trades · 0.6456728 · gross 28.338579192 · fee 0.11335431676800001 | SUBMITTED · pos RESERVED · lot RESERVED | 0.6456728 | 28.45193350876800001 | 0.11335431676800001 | Retain reservation; deliberate reconciliation after evidence review. | Full connector order + trade payload, timestamp window, receipt/order binding, and signed approval. |
| 7 | USDG | `bca7534d-d83a-41ac-b66a-8d60f4c51acb` | 1 trades · 28.3582 · gross 28.3582 · fee 0.1134328 | SUBMITTED · pos RESERVED · lot RESERVED | 28.3582 | 28.4716328 | 0.1134328 | Retain reservation; deliberate reconciliation after evidence review. | Full connector order + trade payload, timestamp window, receipt/order binding, and signed approval. |
| 8 | ASTER | `de09051d-7a6b-4317-9ec4-dbd3d4995b1e` | 1 trades · 56.88622 · gross 28.358918394400003 · fee 0.11343567357760001 | SUBMITTED · pos RESERVED · lot RESERVED | 56.88622 | 28.47235406797760301 | 0.11343567357760001 | Retain reservation; deliberate reconciliation after evidence review. | Full connector order + trade payload, timestamp window, receipt/order binding, and signed approval. |
| 9 | AUD | `e1323e38-cf19-4cc5-a412-20a58c6601aa` | 2 trades · 42.6800047 · gross 28.351500215263798 · fee 0.11340600086105518 | SUBMITTED · pos RESERVED · lot RESERVED | 42.6800047 | 28.46490621612485318 | 0.11340600086105518 | Retain reservation; deliberate reconciliation after evidence review. | Full connector order + trade payload, timestamp window, receipt/order binding, and signed approval. |
| 10 | AAVE | `ab73eee1-9378-45e4-bb79-568f93571f14` | 2 trades · 0.30556440000000007 · gross 28.410777912000004 · fee 0.11364311164800002 | SUBMITTED · pos RESERVED · lot RESERVED | 0.30556440000000007 | 28.52442102364800402 | 0.11364311164800002 | Retain reservation; deliberate reconciliation after evidence review. | Full connector order + trade payload, timestamp window, receipt/order binding, and signed approval. |
| 11 | LINK | `228e5e3a-bc55-483d-b4d6-b8bce552083a` | 3 trades · 3.098877 · gross 28.395180703940003 · fee 0.11358072281576001 | SUBMITTED · pos RESERVED · lot RESERVED | 3.098877 | 28.50876142675576301 | 0.11358072281576001 | Retain reservation; deliberate reconciliation after evidence review. | Full connector order + trade payload, timestamp window, receipt/order binding, and signed approval. |
| 12 | GBP | `7f50d39a-d6ae-43a6-930d-b46296381c64` | 2 trades · 21.6631194 · gross 28.357048932284098 · fee 0.11342819572913639 | SUBMITTED · pos RESERVED · lot RESERVED | 21.6631194 | 28.47047712801323439 | 0.11342819572913639 | Retain reservation; deliberate reconciliation after evidence review. | Full connector order + trade payload, timestamp window, receipt/order binding, and signed approval. |
| 13 | TRX | `40ab1acf-12f8-4214-a545-4e16bc8f8b0e` | 2 trades · 94.3852374 · gross 28.34356668018499 · fee 0.11337426672073996 | SUBMITTED · pos RESERVED · lot RESERVED | 94.3852374 | 28.45694094690572996 | 0.11337426672073996 | Retain reservation; deliberate reconciliation after evidence review. | Full connector order + trade payload, timestamp window, receipt/order binding, and signed approval. |
| 14 | BFI missing fill | `c63c42f8-430c-499a-9333-e173e8a52d14` | 7 trades · 1016.36888 · gross 29.59599543403 · fee 0.11838398173612 | SETTLED · pos OPEN · lot ACTIVE | 146.74599 | 4.346322731820000001 | 0.017316026820000001 | Settlement gap: record the missing fill only after explicit approval. | Missing trade record and proof it was not included in the settled aggregate. |

## Exit-side discrepancies

| Record | Authorization | Connector trade evidence | Spectra state | Proceeds unrecorded | Proposed treatment |
|---|---|---|---|---:|---|
| PIEVERSE unsettled exit | `180298d6-c294-4f60-bbfb-c88655e640b9` | 7.64402 @ 3.7917, gross 28.983830634, fee 0.072459576585 | `SUBMITTED`, lot exit reserved | 28.983830634 | Manual review; no automatic settlement |
| CC unsettled exit | `7be25903-4f2d-402a-a607-dd136f892dcb` | 384.56348 @ 0.07556, gross 29.0576165488, fee 0.072644041372 | `SUBMITTED`, lot exit reserved | 29.0576165488 | Manual review; no automatic settlement |

## Independently recalculated totals (no overlap)

- 12 SUBMITTED buy reservations with trade evidence: **332.050858478 USD gross**, fees 1.32820343391205160 USD. Includes HYPE (quarantined) and the second PAXG partial; excludes the released PAXG fill.
- PAXG released fill (`7f312135-…`): **28.3535876 USD gross**, fee 0.1134143504 USD — separate from the 12 above.
- BFI missing seventh fill: **4.329006705 USD gross**, **0.01731602682 USD fee**, **146.74599 BFI**; already-settled BFI gross 25.26698872903 is not double-counted.
- Two unsettled exits: **58.0414471828 USD proceeds**, fees 0.145103617957 USD.
- **Total unaccounted gross notional: 422.7748999658 USD.**
- PAXG total connector fills: 0.00778 + 0.0077841 = **0.0155641 PAXG**, gross **56.7133717 USD**.

Phase 20A had listed these under one combined summary; this inventory separates the released PAXG fill, the second PAXG SUBMITTED fill, HYPE quarantine, the BFI settlement shortfall, and the two exit-side gaps so no value is counted twice.
