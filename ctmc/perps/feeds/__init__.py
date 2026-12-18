"""Market-data sources for the perps paper desk (public data only: no keys, no orders).

base.py holds the Source protocol, errors and field validation shared by the venue modules;
hub.py chooses the bar venue, runs the streams and polls, and backfills gaps (docs/PERPS_SPEC.md 6.14).
"""
from __future__ import annotations

from ctmc.perps.feeds.base import (KINDS, Blocked, Connect, FeedError, RateLimited, Source, WS,
                                   classify_http)

__all__ = ["KINDS", "Blocked", "Connect", "FeedError", "RateLimited", "Source", "WS", "classify_http"]
