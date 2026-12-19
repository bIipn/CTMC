# Perps paper desk: operator guide

The perps desk watches BTC, ETH and SOL perpetual futures around the clock and trades them, long and short,
**on paper only**. Several books trade the same signals in separate simulated accounts, each differing from
`base` in one setting, so a difference in results has one cause. A shadow run follows every setup, taken or
not, so each filter's value can be measured. A backtester replays history through the same code, and the
hourly Telegram desk report (the `checkin` service) shows the results.

Nothing in it can lose real money: it signs, sends or holds no order and reads no wallet or exchange key.
`python -m ctmc perps run` refuses `--live`, and the engine also refuses to start when `CTMC_PERPS_LIVE` is
set. Every fill is a simulation priced from public trades.

The design contract is [PERPS_SPEC.md](PERPS_SPEC.md). This page is how to run it.

## Commands

All commands are `python -m ctmc perps <command>`. Dates are UTC; `--end` is exclusive (the midnight after
the last day), so `--start 2025-01-01 --end 2025-02-01` is January. `--config FILE` (default `config.yaml`)
picks the settings file; `--data-dir DIR` (default `data`) picks where the desk's files live.

| Command | What it does |
|---|---|
| `perps run [--minutes N] [--data-dir DIR] [--no-alerts]` | The 24/7 paper desk. One runner per data directory (`perps-runner.sqlite` lock). `--minutes` stops it after N minutes (a smoke run). Ctrl+C or SIGTERM stops it cleanly. |
| `perps status [--probe] [--timeout S]` | Heartbeat, books, market, feeds, open positions, parity, from the store (read-only). `--probe` asks every configured venue once from this machine. |
| `perps report [--days N]` | Each book's results over the last N days (default 30), R first, plus how the losers ended. |
| `perps download --symbols BTC,ETH,SOL --start D --end D --dest DIR [--warmup-days N]` | Binance USD-M history from data.binance.vision for a backtest, checksum-verified, resumable. |
| `perps backtest --data DIR --start D --end D [--books a,b] [--symbols ...] [--out DIR] [--check] [--force]` | History through the live code; writes `summary.json`, `report.md`, `equity.png`; prints the losers-by-exit table. |
| `perps parity [--days N]` | Replays what the desk stored over the last N days (default 7) and diffs the decisions; writes `data/perps-parity.json` for the desk report. |
| `perps compare --mine FILE [--days N] [--tz ZONE]` | Your own exported trades beside the books, in the terminal only. |

Files under the data directory: `perps.sqlite` (positions, trades, decisions, bars, health),
`perps-intel.sqlite` (news, calendar, Polymarket), `perps-runner.sqlite` (the lock),
`perps-parity.json` (the last parity result).

## Run it locally

```sh
pip install -r requirements.txt
python -m ctmc perps status --probe                 # which venues answer from here
python -m ctmc perps run --minutes 10 --data-dir /tmp/perps-smoke --no-alerts
python -m ctmc perps status --data-dir /tmp/perps-smoke
```

The smoke run seeds history from the venue's REST API, replays the gap since 00:00 UTC yesterday, then
streams live trades. Ten minutes is enough to see the heartbeat, the feeds and the readiness list; it is not
long enough for a trade (the 1w trend alone needs about 105 daily bars, which the seed provides, and the
volume baseline needs 5 days of 5-minute samples per slot, which the seed also provides when the venue
serves them). Telegram alerts need `TELEGRAM_BOT_TOKEN`, `TELEGRAM_OWNER_ID` and `TELEGRAM_CHAT_ID` in the
environment or in `.env`; `--no-alerts` turns them off.

## Run it on the VM

The VM runs the image built by the GitHub Actions workflow. **Deploying new code to the VM is the owner's
step**: Actions tab, *Test, build and deploy to Azure*, **Run workflow**. Nothing in this repository
deploys by itself.

### Before the first start (spec section 9, engine requirements 9, 10 and 16)

1. **Probe the venues from the VM** (requirement 9). After a deploy that carries this code:

   ```sh
   cd /opt/ctmc
   docker compose run --rm --no-deps runner python -m ctmc perps status --probe
   ```

   Read the lines: Binance normally answers `HTTP 451` (refused for this region) from a US region, so the
   desk uses Hyperliquid for bars; OKX must connect on `ws.okx.com:443`; Bybit's handshake should connect
   (a 403 whose body names the region turns Bybit off for the run, any other 403 is retried). A liquidation
   stream that connects but sends nothing during the probe is normal in a calm market. A blocked venue stays
   off for the whole run; there is no retry setting.
2. **Check the VM's `config.yaml`** (requirement 16). It ships inside the image; if you override it on the
   VM, make sure the `perps:` section does not set `stale_after_s.liquidations` or `blocked_retry_hours`.
   Both were removed and are refused as unknown settings, and the desk would not start.
   `python -m ctmc perps status` prints the refusal with the setting's name.
3. **Move an old store aside.** If an earlier tester left a `data/perps.sqlite` from another schema
   version, the engine refuses it (`StoreError`, nothing is changed). Rename it before the first start.
4. **Keep `data/` on the VM's local disk.** SQLite's WAL needs shared memory; never Azure Files.
5. Requirement 10 (a day of Binance metrics samples beside `/futures/data/openInterestHist`, to settle when
   an open-interest row becomes known) needs a machine Binance answers, not the VM. Until it is done the
   backtester assumes a row is known 300 s after its stamp.

### Add the perps service

`deploy/docker-compose.perps.example.yml` is a secret-free example of the VM's compose file with a `perps`
service added: `python -m ctmc perps run`, the same image and `./data` volume, `env_file: ctmc.env`,
`restart: unless-stopped`, `stop_signal: SIGINT` with a 45 s grace period, json-file log rotation and
`mem_limit: 350m` (plain `docker compose` honours it; the VM also runs the meme runner and the check-in).
Secrets stay in `ctmc.env` on the VM; the compose file holds none.

```sh
cd /opt/ctmc
# copy the perps service from the example into docker-compose.yml, then:
docker compose up -d perps
docker compose logs -f perps          # "replayed N min after restart (venue hyperliquid, ...)"
docker compose exec perps python -m ctmc perps status
```

**Heads-up about deploys.** The current workflow copies `deploy/docker-compose.yml` from the repository
over `/opt/ctmc/docker-compose.yml` and runs `docker compose up -d --remove-orphans`. A `perps` service
that exists only in the VM's copy is therefore removed by the next **Run workflow**. Before the next
deploy, either add the `perps` service to `deploy/docker-compose.yml` in the repository, or change the
workflow so it stops copying the compose file. Until then, re-add the service after each deploy.

The hourly `checkin` service already sends the desk report; it reads the perps heartbeat, the books and
the parity file and needs no change.

## Backtests (off the VM)

Backtests stream their data, but a year of three symbols with every book takes one and a half to two hours
and about 130-150 MB. They run off the VM: `perps backtest` refuses a machine with less memory than
`backtest.min_mem_gib` (2 GiB) unless `--force`, and then runs at the lowest priority (`nice 19`). Never run
one inside the perps container.

```sh
# 1. download (checksum-verified; run again to resume or retry)
python -m ctmc perps download --symbols BTC,ETH,SOL --start 2024-01-01 --end 2025-01-01 --dest ~/ctmc-history

# 2. backtest, with the losers-by-exit table printed at the end
python -m ctmc perps backtest --data ~/ctmc-history --start 2024-01-01 --end 2025-01-01 \
    --out ~/ctmc-backtests/2024 --check
```

The download covers the replayed days plus their lead-in: 1m bars from two days before the start, 5m to 4h
bars for `backtest.warmup_days` (60) before it, 1d bars for 1700 days (for the 1w and 1M trends) and the
open-interest metrics and funding rates. Files not published yet, and files from before a symbol was
listed, come back as "not published" (HTTP 404); nothing is guessed. Keep the history folder outside the
repository.

The report folder defaults to `data/private/backtest-START-END` (git-ignored). `report.md` gives each book
R first with its interval, dollars, the verdict, whether the edge is at least twice the costs, the result at
1.5x and 2x slippage, and "How the losers ended": per book and per symbol, losers that hit a stop
(initial, breakeven, trail or trend flip), that were liquidated, and that closed another way. `--books
base,loose` shortens a run; `--check` asserts at every decision that nothing from after its time was read.

Results are evidence about Binance, not Hyperliquid paper, until a few months of live data exist (spec
section 7); keep the latest six months out of any tuning.

## Parity

`perps parity --days 7` copies `data/perps.sqlite` read-only, replays the stored 1m bars, ctx samples and
funding through the backtester and compares its decisions with the live journal. It writes
`data/perps-parity.json`, which the desk report shows. Until the store holds enough history to seed every
timeframe it answers `insufficient_seeds` with what is missing, never a misleading agreement rate. On the
VM: `docker compose exec perps python -m ctmc perps parity`.

## Compare your own trades

`perps compare --mine ~/exports/trades.csv --days 30` reads a CSV export from an exchange in place and
prints, for you and for each book: trades, win rate, average win and loss, profit factor, average hold,
losses split into stop-outs and liquidations (when the export has a close type or reason column) and P&L by
Pacific hour. Columns are matched case-insensitively with common aliases (open/close time, symbol, side,
entry, exit, size or notional, leverage, realized PnL, fees, close type). Times without a zone are read as
UTC unless `--tz` says otherwise. Your P&L is the export's realized PnL as written (exchanges differ on
whether fees are already off); the books' is after fees, slippage and funding.

The file is only read: it is never copied into the database, the repository or a log. A path inside the
repository is refused unless it is under `data/private/` (git-ignored).

## Reading the desk report and `perps status`

- **Heartbeat**: fresh when the engine wrote its health within 45 s and says `paper: true`. STALE means
  the service is stopped, crashed or still seeding. `disabled` means `perps.enabled: false`: the service
  idles and beats instead of exiting, so it does not restart in a loop.
- **Books**: equity, open positions and risk, today's net, trades, and the risk gate's pause line (daily
  loss, losing streak, cooldown).
- **Market**: price, 1h and 24h change, funding per 8 h, regime, and `waits for:` the readiness items a
  symbol still lacks (for example `1w trend 98/105 bars`). A symbol that waits takes no entries.
- **Feeds**: one row per source, kind and symbol with its age and the reason a row is not ok.
- **Results**: a book is judged only with at least 100 positions and 30 losses; below that every report
  says "too early to tell" and ranks nothing.

## Troubleshooting

- **"blocked in this region (HTTP 451)"** or a 403 naming a region: that venue is off for this run, by
  design. Bars come from the next venue in `sources.bars` (Hyperliquid); liquidations from the streams that
  connect. Nothing to fix unless no bar venue answers: then the desk beats and retries every 30 s.
- **Rate limits** (HTTP 429, 418, Binance's WAF 403) show under "Rate limits seen" and in the feed rows.
  The hub waits them out by itself; repeated ones mean something polls too often. Do not restart in a loop:
  each restart re-seeds from REST.
- **`StoreError`**: the database file belongs to another schema version or holds tables this code did not
  create. The engine stops with that message and changes nothing. Move the file aside and start again (the
  books then start fresh), or restore the right backup.
- **"another perps runner holds ..."**: a second `perps run` on the same data directory. Only one may run;
  stop the other (`docker compose ps`).
- **Restarts** are safe: positions stay open and saved, waiting orders are dropped (journaled), and the
  next start replays the downtime minute by minute, worst case, before using new prices. A downtime longer
  than the venue's REST reach closes the affected positions `risk_off` (`gap_unreplayable`).
- **No Telegram alerts**: alerts need `alerts.enabled`, all three `TELEGRAM_*` settings in `ctmc.env`, and
  the chat must be the owner's private chat. The perps engine never polls Telegram (the meme runner owns
  that); it only sends.
- **Memory**: the engine aims for about 150 MB; the compose cap is 350 MB. `perps status` shows RSS and CPU.
