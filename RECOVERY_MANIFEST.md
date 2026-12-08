# Spectra Finance Alpha 2.0 — December 5, 2026 08:33 EST Recovery Checkpoint

This branch is the source-level restore point for the implementation that was
running at the December 5, 2026 checkpoint (2026-12-05T13:38:33Z, reconstructed
realized paper profit $302.4325902637699), proven by Podman event correlation
(container created 2026-12-05T04:24:30Z from the 04:22:33Z build; no recreate
until Dec 6 08:36Z).

## Source of truth

- Recovery image: `e18fb3f4924d4319b68940a592110639a1fc8f0fc6736b6ab090cd68d67ca227`
  (also tagged locally `spectra-core-alpha2:recovery-december-5-0833`)
- Git base: `6b3c1c6bb6555111e739f900c3ffa55bcc6fcdafc` — HEAD alone is NOT the
  checkpoint; 16 tracked files carried uncommitted working variants, restored
  here byte-for-byte from the image.
- Hummingbot API image: `7c79b851650b183dc9fbd740aad9b4694e0648719fc0922c2c51c9b0564155a4`
  (built 2026-12-02, unchanged).

## Checkpoint file hashes (SHA-256, verified from image layers)

```
spectra_alpha2/app.py                20d1320a7e5610b3348e77e139412e36e691d4078e2ba80ae62bb49bc9a17a9e
spectra_alpha2/desktop.html          0f3d9f949fc26d89a6dbf780120c53f121936eac373eb0b7da0201974903f823
spectra_alpha2/desktop.py            221e75aa5661adbc3b5e17839ee5f6d4961dd4d047175bdf05214d107e8cdbf2
spectra_alpha2/desktop_native.py     ed029b984e9c7670af1fafc8fe6a79e72c31e22e79f8d130a957bd35acf4fd62
spectra_alpha2/dispatch_receipt.py   f9d6fc0062cf142b466a1ec6775a7267970b9f4d09fd416f01c59543268db7fd
spectra_alpha2/execution.py          b2056ff14f4bd7d65b2366ef05e6d4ed9f9fb080e9d5b448a31de464dc1bf456
spectra_alpha2/free_model_registry.py 22581a074a2d6dd31f0e1be19d007d352af4e82e589ee3ebdcde8e103051f766
spectra_alpha2/governor.py           c3e6a5a7f14e3baea1483d3f12c24819b7324b6cc6d08baa4eba9cc13c87e416
spectra_alpha2/intelligence.py       36379d8b38213a9db469059d7ec629d7fc65c306909547c017714c5beb08d9b4
spectra_alpha2/kraken_ws.py          d9e8bd88fe30e4d9ff41edc43d93fb0ae10e6a359a495ff67b06c3b3d13eb896
spectra_alpha2/market_data.py        96cd2339062f0cc506fc999fbec8c086deefd35f98e9dc7e875d954eaf747261
spectra_alpha2/model_catalog.py      4fdca1f6385f60e58aa4dcb1b357c6d85a96154f2e82aa52782a63e58f9e0728
spectra_alpha2/policy.py             81fd7085bbbba54755a2746c773200b6be5a3e910a251393afe7d2494c8b3a8e
spectra_alpha2/portfolio.py          6037aa1b266b6a6969c5df0bc0f8a6a95729b70e8125b2f1fd0d12af98e3a1d1
spectra_alpha2/pssm.py               402f1fef92349299086e177a4d3d9ca9de66eb96a41cf08d720a525e2dc1d70b
spectra_alpha2/ranking.py            bad3dc4bca8e29cb6d98bb545a72f0e481fceffd91c14bb70cc0e1f04a731579
spectra_alpha2/recovery.py           30543072b9891c08ac10fab57e2a31ddec6e51b8ced057eb9531b5013dd04b6a
spectra_alpha2/strategy.py           9979b8031b2978b61da22f1eff03a555d39f3a53528a9c5b129590f02205077a
spectra_alpha2/supervisor.py         2e7d3e40d0767121356cb449a61e982d62fc154d4963b4791990ac9f0fbe8ada
```

All other package files are byte-identical to the base commit. Key semantics:
independent lots per step (INITIAL/DCA_1-4/FAT/VCAP levels, never consolidated),
per-lot +1.74% net exit (MARKET SELL, Governor floor), Kraken WebSocket live
tickers, pool_ledger capital accounting, Desktop on 127.0.0.1:8765.

## Runtime composition at restore

- Core image built from this tree; entrypoint `python -m spectra_alpha2`, Cmd `run`.
- Compose: regenerated Dec 5-equivalent candidate with three documented
  adaptations — SELinux `:z` on bind mounts (Enforcing host), retained host
  ports 18085/1885 (18084 collides with Alpha 1 broker), isolated
  `hummingbot_api_fresh` database + staged bots dir for fresh paper account.
- Fresh paper account: $25,000 (INITIAL $6,250 / RECOVERY $18,750), USD-only
  paper balances, empty dispatch receipts, paper-only env
  (`SPECTRA_PAPER_ONLY=true`, `SPECTRA_ALLOW_LIVE_EXECUTION=false`).

## Exclusions

No `.env` files, credentials, databases, container images, or caches are in
this branch. Historical databases and image tarballs are backed up locally
(Desktop/Drive copies), not in git.

## Restore recipe (summary)

1. Checkout this branch; verify the 19 hashes above.
2. Build Core image from this tree; tag prior image for rollback.
3. Fresh Core DB file (governor self-initializes schema + pools).
4. Isolated HB database + staged bots (USD-only conf), recreate HB API container.
5. Recreate Core container; launch native desktop; verify pools zeroed,
   natural cycles, separate DCA lots.
