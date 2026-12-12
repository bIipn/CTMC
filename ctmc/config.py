"""Load config.yaml into a plain nested dict with attribute access.

The file is laid over DEFAULTS, so a config.yaml written before a key existed still loads and
gets that key's default. DEFAULTS holds only the keys added with the vault, the lanes and the
candidate journal; every older key lives in config.yaml alone.
"""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import yaml

# Defaults for keys an older config.yaml does not have. The shipped config.yaml carries the same
# values (a test compares the two), so there is one source of truth.
_DISCOVERY = {"mode": "shadow", "discovery": True, "force_live": False,
              "risk_per_trade_pct": 2, "max_position_pct": 4, "max_buys_per_day": 2}
DEFAULTS: dict = {
    "bankroll": {
        "max_position_pct": 15,          # hard cap on money at risk in one coin, % of the tradable bankroll
        "max_position_usd": 0,           # absolute cap per coin in dollars; 0 = off
        "min_order_usd": 5,              # smaller orders are not placed
    },
    "vault": {"enabled": True, "sweep_pct": 50, "min_sweep_usd": 10, "release_delay_hours": 72},
    "lanes": {
        "discovery_slots": 1,
        "reserved_for_celebrity": 1,
        "shadow_vet_spacing_s": 30,
        "shadow_quiet_after_tweet_s": 20,
        "shadow_max_wait_s": 600,
        "shadow_queue": 100,
        "backoff_seconds": 60,
        "budget": {"jupiter_keyed": 48, "jupiter_keyless": 24, "dexscreener": 240, "rugcheck": 10},
        "promotion": {"min_entries": 100, "min_days": 45},
        "migration": dict(_DISCOVERY),
        "manual": {"mode": "live"},
        "celebrity": {"mode": "live"},
        "caller": {"mode": "live"},
        "narrative": {"mode": "live"},
        "wallet": {"mode": "live"},
        "dip": {"mode": "live"},
        "other": {"mode": "shadow", "discovery": True},
        "cluster": dict(_DISCOVERY),
        "trend": dict(_DISCOVERY, poll_seconds=300, once_per_hours=24, max_mcap_usd=1_000_000_000,
                      blocklist=[], tags={"new_max_hours": 48, "revival_min_days": 30}),
    },
    "journal": {
        "enabled": True,
        "population_window_days": 30,
        "dedupe_minutes": 60,
        "max_new_per_day": 1500,
        "follow_days": 30,
        "tiers": [[30, 30], [120, 60], [1440, 300], [10080, 1800], [43200, 14400]],   # [age minutes up to, seconds]
        "max_calls_per_min": 20,
        "min_liquidity_usd": 1000,
        "dead_checks": 3,
        "dead_drop_pct": 98,
        "path_min_move_pct": 5,
        "path_max_points": 300,
        "path_keep_days": 45,
    },
    "safety": {"lp_min_pool_usd": 5000},
    "hackguard": {
        "first_post_episode_hours": 24,
        "episode_block_hours": 6,
        "third_party_block_hours": 2,
        "report_window_chars": 80,
        "alert_sources": ["SolanaFloor", "lookonchain"],
        "caution_max_pct": 3.5,
        "burst_limits": {"person": 1, "platform": 1},
    },
    "notify": {"shadow_digest": True},
}

LEGACY_CLUSTER_NOTE = ("config: kol.allow_cluster_entries_without_celebrity is now read as the `cluster` lane set to "
                       "trade on paper (lanes.cluster: mode live, force_live true). On paper it trades at the small "
                       "discovery size; with real money it only records. Add a lanes.cluster section to choose yourself.")


class Cfg(dict):
    """dict that also allows cfg.section.key access."""

    def __getattr__(self, name: str) -> Any:
        try:
            value = self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc
        return Cfg(value) if isinstance(value, dict) else value


def merge(base: dict, over: dict) -> dict:
    """A new dict: `over` laid over `base`, section by section. Lists and plain values replace.

    Neither input is changed and nothing is shared with them. An empty section in `over`
    (a heading with nothing under it) keeps the base section.
    """
    out = copy.deepcopy(base)
    for key, value in (over or {}).items():
        if isinstance(out.get(key), dict) and isinstance(value, dict):
            out[key] = merge(out[key], value)
        elif not (isinstance(out.get(key), dict) and value is None):
            out[key] = copy.deepcopy(value)
    return out


def load(path: str | Path = "config.yaml") -> Cfg:
    with open(path, encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    cfg = merge(DEFAULTS, raw)
    # An older file could switch the proven-wallet lane on with one flag. Keep that wish, at the
    # lane's own small size, unless the file already has a lanes.cluster section (then it wins).
    if (raw.get("kol") or {}).get("allow_cluster_entries_without_celebrity") \
            and "cluster" not in (raw.get("lanes") or {}):
        cfg["lanes"]["cluster"].update(mode="live", force_live=True)
        print(LEGACY_CLUSTER_NOTE)
    celebs = cfg.get("celebrities")
    if isinstance(celebs, str):                       # a separate file of watched accounts
        with open(Path(path).parent / celebs, encoding="utf-8") as fh:
            cfg["celebrities"] = yaml.safe_load(fh) or []
    return Cfg(cfg)


def paper_config(cfg: Cfg) -> Cfg:
    """Apply conservative ceilings even to older configs without paper_limits."""
    import math
    out = copy.deepcopy(cfg)
    b = out["bankroll"]
    for key, limit in dict(max_position_pct=2, max_committed_pct=8,
                           daily_loss_limit_pct=3, max_open_positions=4).items():
        values = [out.get("paper_limits", {}).get(key, limit), b.get(key, limit), limit]
        if not all(type(x) in (int, float) and math.isfinite(x) and x > 0 for x in values):
            raise ValueError(f"invalid paper risk limit {key}")
        b[key] = min(values)
    b["risk_per_trade_pct"] = min(b["risk_per_trade_pct"], b["max_position_pct"])
    out["safety"]["strict_reports"] = True
    out["clusters"]["enabled"] = True
    out["checks"].update(round_trip=True, strict_orders=True)
    out["notify"]["private_only"] = True
    out["mode"] = "paper"
    return out
