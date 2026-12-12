"""Observation-only evidence. No trading or wallet dependencies."""
import hashlib
import math
import re
import time

LISTING = re.compile(r"\b(list(?:s|ed|ing)?|launch(?:es)?|trad(?:e|ing)|perpetual|futures|roadmap|deposits?)\b", re.I)
EXCHANGE = re.compile(r"\b(binance|coinbase|kraken|bybit|okx|kucoin|mexc|bitget|gate\.io)\b", re.I)


class Research:
    def __init__(self, store):
        self.db = store.db
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS mentions(
          post TEXT, mint TEXT, author TEXT, ts REAL, digest TEXT, kind TEXT,
          PRIMARY KEY(post,mint));
        CREATE INDEX IF NOT EXISTS mentions_time ON mentions(mint,ts);
        CREATE TABLE IF NOT EXISTS milestones(
          mint TEXT, level INTEGER, ts REAL, cap REAL, PRIMARY KEY(mint,level));
        CREATE TABLE IF NOT EXISTS evidence(
          ts REAL, mint TEXT, lane TEXT, decision TEXT, reason TEXT,
          price REAL, cap REAL, fdv REAL, liquidity REAL, latency REAL);
        CREATE INDEX IF NOT EXISTS evidence_mint ON evidence(mint,ts);
        """)

    def social(self, tweet, mints, official=False):
        text = tweet.text
        digest = hashlib.sha256(re.sub(r"https?://\S+|\s+", "", text.lower()).encode()).hexdigest()
        listing = LISTING.search(text)
        kind = "mention"
        if listing and official:
            kind = "exchange post"
        elif listing and EXCHANGE.search(text):
            kind = "unverified listing"
        for mint in list(mints)[:2] or [""]:
            self.db.execute("INSERT OR IGNORE INTO mentions VALUES(?,?,?,?,?,?)",
                            (tweet.id, mint, tweet.handle, tweet.created_at, digest, kind))
        return kind

    def pulse(self, mint, now):
        n, authors, originals, previous = self.db.execute("""
          SELECT count(CASE WHEN ts>? THEN 1 END),
                 count(DISTINCT CASE WHEN ts>? THEN author END),
                 count(DISTINCT CASE WHEN ts>? THEN digest END),
                 count(CASE WHEN ts<=? THEN 1 END)
          FROM mentions WHERE mint=? AND ts BETWEEN ? AND ?""",
          (now-300,)*4 + (mint, now-600, now)).fetchone()
        return dict(posts=n, authors=authors, duplicates=n-originals, change=n-previous)

    @staticmethod
    def score(snap, pulse):
        """Experimental priority for inspection only. Never a probability or a buy trigger."""
        flow = snap.buys_m5 / max(1, snap.buys_m5 + snap.sells_m5)
        depth = min(1, 20*snap.liquidity_usd / snap.market_cap) if snap.market_cap > 0 else 0
        acceleration = min(1, 6*snap.volume_m5/max(1, snap.volume_h1))
        original = 1 - pulse["duplicates"]/max(1, pulse["posts"])
        social = min(1, pulse["authors"]/5) * original
        return max(0, min(100, round(25*(flow+depth+acceleration+social))))

    def mark(self, mint, cap, liquidity):
        if not (math.isfinite(cap) and cap > 0 and math.isfinite(liquidity) and liquidity >= 1000):
            return
        now = time.time()
        self.db.execute("INSERT OR IGNORE INTO milestones VALUES(?,?,?,?)", (mint, 0, now, cap))
        for level in (1_000_000, 5_000_000, 10_000_000, 25_000_000, 50_000_000, 100_000_000):
            if cap >= level:
                self.db.execute("INSERT OR IGNORE INTO milestones VALUES(?,?,?,?)", (mint, level, now, cap))

    def record(self, candidate):
        v = candidate.gates.values
        self.db.execute("INSERT INTO evidence VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (time.time(), candidate.mint, candidate.lane, candidate.decision, candidate.reason,
                         candidate.price, v.get("mcap"), v.get("fdv"), v.get("liquidity"), candidate.latency_s))
        self.mark(candidate.mint, v.get("mcap") or 0, v.get("liquidity") or 0)

    def explain(self, mint):
        row = self.db.execute("SELECT lane,decision,reason FROM evidence WHERE mint=? ORDER BY ts DESC LIMIT 1",
                              (mint,)).fetchone()
        return " | ".join(str(x) for x in row) if row else "No decision recorded."
