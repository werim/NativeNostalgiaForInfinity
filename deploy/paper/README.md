# NFI-B60 paper

Paper-only deploy for `NostalgiaForInfinityX8Native` on Binance USDT-M isolated futures. `dry_run` is true. There is no API server and no published port. Do not use this directory for live trading.

Strategies are the copies in the repo root (`NostalgiaForInfinityX8.py` and `NostalgiaForInfinityX8Native.py`). Compose mounts them. They are the same bytes as the B60 package checksums.

The drawdown limit and the ntfy topic are not hardcoded into the bot config. Copy `alert.env.example` to `alert.env` on the host:

- `DD_LIMIT=0.36` is the paper kill-switch (36%). Change that number to use another limit.
- `NTFY_TOPIC` is empty here. Set it only in `alert.env`. Anyone who knows a topic can read it. Do not commit `alert.env`.

From this directory, on the host (docker-compose 1.29):

```
cp alert.env.example alert.env
./scripts/commands.sh up
./scripts/install_launchd.sh
./scripts/first_boot_evidence.sh
```

`commands.sh up` refuses to start when `dry_run` is not true or an exchange key or secret is set. The container entrypoint checks the same thing. Stop with `docker stop nfi-b60-dryrun`. Do not run `down -v` without archiving `user_data/alerts`.

See `CRITERIA.md` for the kill switch and the backtest label (unproven edge, 3x futures, paper only).
