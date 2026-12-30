# Research runs

The sweeps and replays behind the numbers in [setups/README.md](../setups/README.md) run on GitHub.
A push that changes `research/perps-request.json` starts the workflow `perps-research`, and its results
land on the branch `claude/perps-research-results` under `runs/<run id>/`.

## One span of the sweep by hand

When GitHub has no machine free, the same two commands run on any computer with Python 3.12 after
`pip install -r requirements.txt`:

    python -m ctmc perps download --symbols BTC,ETH,SOL --start 2026-06-01 --end 2026-07-01 --dest ~/ctmc-history
    python research/perps_sweep.py --data ~/ctmc-history --spans 2026-06-01:2026-07-01 --symbols BTC,ETH,SOL \
        --candidates research/candidates.yaml --out out

`--end` is the day after the last day. A download that broke off can be run again and picks up where it
stopped. One month of 16 coins takes about an hour for each candidate on one core.

Where data.binance.vision cannot be reached, the same files come from Binance's own bucket:

    export CTMC_HISTORY_BASE=https://s3-ap-northeast-1.amazonaws.com/data.binance.vision/data/futures/um
