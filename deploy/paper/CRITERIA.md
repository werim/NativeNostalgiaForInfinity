# NFI-B60 PAPER run — criteria and kill switch

Label: **unproven edge, 3x leveraged futures, PAPER only** (dry_run true, no exchange
keys, no API server, no published ports, no LIVE, no real funds). A missing or
uncomputable metric is **unknown**, never a pass.

## What runs
- Strategy `NostalgiaForInfinityX8Native` (the repo-root files, same sha256 as the
  B60 backtest copy), config = backtest arm `L-B60`:
  Binance USDT-M futures, isolated, leverage 3.0 (strategy default `futures_mode_leverage`),
  hard stop `native_hard_stop` -0.60 (maintenance margin ratio 0.01), 36 static pairs,
  max_open_trades 6, stake unlimited, tradable_balance_ratio 0.99, 5m, limit orders at
  order-book "other" side.
- Dry-run wallet **980 USDT** = 50,000 TL at USDTTRY 51.02 (Binance spot `api.binance.com`
  ticker, read 2026-12-07 ~12:45 Europe/Istanbul). The model is "50,000 TL deposit";
  1,250 USDT would be about 63,800 TL at that rate, so 980 was used. Change
  `dry_run_wallet` and recreate the DB to use another size.

## Kill switch (the only hard rule)
- `scripts/ddguard.py` stops the container (`docker stop nfi-b60-dryrun`) when the
  drawdown from the running peak of the daily futures wallet curve is **>= DD_LIMIT**
  (`alert.env` or the environment; the example is 0.36, which is 36%).
- **36% was Sencer's choice (t57u, 2026-12-07), made after seeing that the B60 backtest
  max drawdown was 24-36%.** It is therefore a risk limit he accepts, not a
  pre-registered gate; the earlier 20% gate would not have passed. At 980 USDT, 36% is
  about 353 USDT (about 18,000 TL at 51.02).
- Equity = sum of `wallet_history.total_quote` per UTC day (USDT balance net of
  collateral + each position's collateral + PnL; Freqtrade writes it at 00:07 UTC).
  Checked against Freqtrade's own `Wallets.record_wallet_state` in `tests/test_futures.py`.
- Fails closed (and stops the container) on: missing/unreadable DB, a position row
  without `total_quote`, a day without a USDT row, parse error, stale snapshot (>36h,
  after the first snapshot has been seen), deleted/emptied snapshot after
  `.snapshot_seen`.
- The snapshot job (00:15 UTC = 03:15 Istanbul) refuses to snapshot if wallet_history is
  >30h old or incomplete, so a missed 00:07 record becomes a stale-snapshot stop.

## Known limits (stated, not hidden)
- DD is measured on **daily** wallet points. An intraday 3x move between two 00:07 UTC
  records is invisible to the guard. The strategy's own -0.60 stake stop is the
  intraday protection.
- Until the first 00:07 UTC wallet_history row exists (the first one is the night of
  2026-12-07 to 12-08), ddguard uses a fallback equity = wallet + closed PnL + realized PnL
  of open trades; open-trade unrealized PnL is **not** included. That DD line is a
  liveness placeholder, not a drawdown proof.
- Dry-run fills are simulated; backtest costs (0.30%/side incl. slippage penalty) are not
  guaranteed to match them. Funding is simulated by Freqtrade; real order books are not
  tested. Liquidation behaviour in dry-run is unknown.

## Scoring (cumulative from first boot; cost and funding as Freqtrade reports)
1. Net > 0 after fees and funding, in USDT and in TL at that day's USDTTRY.
2. Beats the TL deposit benchmark net of stopaj over the same period (source and method:
   `/workspace/capital-sim/RESULTS.md`).
3. Beats BTC hold, risk-adjusted (Sharpe and Calmar both higher).
4. Max daily-equity drawdown below 36% (the kill switch) and zero liquidations.
5. At least 30 closed trades.
A gate that cannot be computed is unknown. No gate is changed after seeing paper results.

## Cited backtest (not paper results; from the parent hand-off, `/workspace/capital-sim`)
B60 3x, monthly 50,000 TL model, 2026: +23,877 TL, beat the TL deposit in 8 of 11 months,
no liquidation; full-period max drawdown 24-36%. Backtest only; unproven edge.

## Alerts
ntfy.sh topic in the host file `alert.env` (`NTFY_TOPIC`). That file is not committed.
The tracked example leaves the topic empty. Anyone who knows a topic can read it.
Message titles start with `NFIB60`.
