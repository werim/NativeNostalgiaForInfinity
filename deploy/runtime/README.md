# B60 runtime

Paper and live share this package. Strategy, preset, pairs, leverage, hard stop, drawdown kill switch, alerts, and the FreqUI toggle are the same in both modes. The generated config differs only by `dry_run` and the exchange key and secret.

The shared base is [`configs/exampleconfig-binance-futures-b60.json`](../../configs/exampleconfig-binance-futures-b60.json). `prepare` copies that file and then sets the mode fields. Switching to live is Sencer's manual step on the host. This package does not start live trading.

## Mode

`MODE` defaults to `paper`.

Paper forces `dry_run` true. It refuses to start when an exchange key or secret is set in the environment, in `secrets.env`, or in the base preset.

Live requires all three of these, or it refuses to start:

- `MODE=live`
- `BINANCE_KEY` and `BINANCE_SECRET` from the environment or from the untracked `secrets.env`
- `LIVE_CONFIRM=I_UNDERSTAND_REAL_FUNDS`

`LIVE_CONFIRM` is an environment variable for that prepare command. It is not read from the secrets file. On the host, Sencer exports it himself, runs prepare, and starts compose. Tests and CI do not do that step.

## Secrets

Copy `secrets.env.example` to `secrets.env` and fill it in on the host. `secrets.env` and `generated/` are gitignored. Prepare writes `generated/config.json` as mode `0600` and does not print the key, the secret, the FreqUI password, or the JWT secret.

FreqUI username, password, and `jwt_secret_key` are read only from `secrets.env`. The environment is refused for those three names so they are not sitting in the process environment of prepare.

## FreqUI

`UI` defaults to `off`. Paper and live stay off together. No API server block is written, and this compose file publishes no host port.

`UI=on` turns the API server on inside the container at port 8080 and writes `generated/docker-compose.ui.yml`. The only host publish is `127.0.0.1:<port>:8080`. `<port>` is `FREQUI_PORT`, default `8080`. A bare `8080:8080` publish and a `0.0.0.0` publish are not produced.

The process listens on `0.0.0.0:8080` inside the container network namespace so Docker can forward the published port. The host bind stays `127.0.0.1`.

CORS is exactly `http://localhost:<port>`.

From the MacBook, tunnel to alphamini and open the UI on the Mac's localhost:

```
ssh -L <port>:127.0.0.1:<port> alphamini
```

Then open `http://localhost:<port>`. With the default port that is `ssh -L 8080:127.0.0.1:8080 alphamini` and `http://localhost:8080`.

Start the UI overlay with the base file:

```
docker compose -f docker-compose.yml -f generated/docker-compose.ui.yml up -d
```

## Kill switch and alerts

`ddguard` is the same service in both modes. It reads Freqtrade `wallet_history`, sums `total_quote` per UTC day, and stops container `nfi-b60` when drawdown from the running peak reaches 36%. A missing database or an empty history waits, because the first daily point does not exist yet. After a point exists, a stale history (older than 36 hours), a null `total_quote`, or a day without a USDT row stops the bot. The strategy does not contain this switch.

The Docker socket mount exists so ddguard can stop `nfi-b60`. It runs as root because the socket is not writable by the freqtrade user. The stop request is `POST /containers/nfi-b60/stop` with an empty body. ddguard does not mount `config.json`.

`generated/config.json` is mode `0600`. Prepare should be run as the same uid the freqtrade container uses (1000 in the image) so the bot can read that file.

Alerts are titled `NFIB60 PAPER` or `NFIB60 LIVE`. A live alert says `LIVE`. It does not use the paper disclaimer `emir verilmedi`. An empty `NTFY_TOPIC` prints the title and does not deliver it.

## Prepare

From this directory, paper (the default):

```
python b60runtime.py prepare
docker compose up -d
```

FreqUI on, still paper unless `MODE=live` is set as well:

```
UI=on python b60runtime.py prepare
docker compose -f docker-compose.yml -f generated/docker-compose.ui.yml up -d
```

Live, run by Sencer on the host after `secrets.env` has the exchange key and secret:

```
MODE=live LIVE_CONFIRM=I_UNDERSTAND_REAL_FUNDS python b60runtime.py prepare
```

He then starts compose himself. Leave `MODE` unset, or set `MODE=paper`, to stay on paper.
