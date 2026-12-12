"""Live-shape tests — no network. The parsers run on real API responses saved under
tests/fixtures/ (public third-party coin data), plus small hand-written reports in the same shape."""
import asyncio
import copy
import json
from pathlib import Path

import httpx
import pytest

from ctmc import config, constants
from ctmc.data.market import Market
from ctmc.feeds.twitter import extract_coins
from ctmc.kol import discover, scorer, tracker
from ctmc.models import Position, Verdict
from ctmc.safety.checker import (SAFETY_CODES, SafetyChecker, dev_pct, insider_pct, known_pool_owners,
                                 lp_lock, people_holders, pool_depth_usd)

ROOT = Path(__file__).parents[1]
CFG = config.load(ROOT / "config.yaml")
YOUNG_CODES = ["safety.score", "safety.danger", "safety.no_market", "safety.holders"]
FACT_KEYS = {"lp_locked_pct", "lp_depth_usd", "top10_pct", "single_pct", "dev_pct", "insider_pct", "holders", "score"}


def load(name):
    return json.loads((ROOT / "tests" / "fixtures" / name).read_text(encoding="utf-8"))


def wif():
    return load("rugcheck_report_mature_WIF.trimmed.json")


def young():
    return load("rugcheck_report_young_pumpswap.json")


def run(coro):
    return asyncio.run(coro)


def client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def checker(**rules):
    return SafetyChecker(dict(CFG["safety"], **rules))


def pool(pubkey, *, base="COIN", quote=constants.WSOL, base_usd=50_000, quote_usd=50_000, locked=100, kind="raydium"):
    """One market in the live rugcheck shape (dict-valued accounts, USD depth per side)."""
    return {"pubkey": pubkey, "marketType": kind,
            "liquidityAAccount": {"owner": pubkey}, "liquidityBAccount": {"owner": pubkey},
            "lp": {"baseMint": base, "quoteMint": quote, "baseUSD": base_usd, "quoteUSD": quote_usd, "lpLockedPct": locked}}


def report(**over):
    """A clean hand-written coin in the live shape; every test bends one thing."""
    rep = {"mint": "COIN", "creator": "DEV", "creatorBalance": 0, "score": 1, "score_normalised": 1,
           "token": {"supply": 1_000_000, "mintAuthority": None, "freezeAuthority": None},
           "totalHolders": 5000, "risks": [], "markets": [pool("POOL")],
           "knownAccounts": {"POOL": {"name": "Some AMM", "type": "AMM"}},
           "topHolders": [{"owner": "POOL", "pct": 40, "insider": False}]
                         + [{"owner": f"w{i}", "pct": 2, "insider": False} for i in range(10)]}
    rep.update(over)
    return rep


# ── rugcheck: the real reports ───────────────────────────────
def test_real_reports_do_not_raise():
    for rep in (wif(), young()):
        v = checker().evaluate_solana(rep)                    # used to die with TypeError: unhashable dict
        assert isinstance(v, Verdict) and not v.ok and v.reasons
        owners = known_pool_owners(rep)
        assert all(isinstance(o, str) for o in owners)
        for m in rep["markets"]:
            assert isinstance(m["liquidityAAccount"], dict)   # the live shape
            assert {m["pubkey"], m["liquidityAAccount"]["owner"], m["liquidityBAccount"]["owner"]} <= owners
    # a hand-written report may still carry the account as a plain string
    mixed = {"markets": [{"pubkey": "POOL", "liquidityAAccount": "ACC_A", "liquidityBAccount": {"owner": "ACC_B"}}]}
    assert known_pool_owners(mixed) == {"POOL", "ACC_A", "ACC_B"}
    # the young coin's 98.8% "holder" is the pool itself: it is not a person
    rep = young()
    assert rep["topHolders"][0]["pct"] > 98 and rep["topHolders"][0]["owner"] == rep["markets"][0]["pubkey"]
    assert max(h["pct"] for h in people_holders(rep)) < 1
    assert "safety.single_holder" not in checker().evaluate_solana(rep).codes
    # WIF: the main pool's vault authority sits in the top-20 list and is excluded as well
    rep = wif()
    vault_owner = rep["markets"][0]["liquidityAAccount"]["owner"]
    assert vault_owner in {h["owner"] for h in rep["topHolders"]}
    assert vault_owner not in {h["owner"] for h in people_holders(rep)}


def test_score_uses_raw_score():
    rep = young()
    assert (rep["score"], rep["score_normalised"]) == (2916, 33)
    v = checker().evaluate_solana(rep)
    assert "safety.score" in v.codes and "rugcheck risk score 2916 > 1000" in v.reasons
    assert v.score == 2916 and v.facts["score"] == 2916
    assert "safety.score" not in checker().evaluate_solana(wif()).codes          # raw score 1
    # only the normalised score present (older, hand-written reports): it is used instead
    assert checker().evaluate_solana(report(score=None, score_normalised=1500)).codes == ["safety.score"]
    rep = report(score_normalised=1500)
    del rep["score"]
    v = checker().evaluate_solana(rep)
    assert v.codes == ["safety.score"] and v.score == 1500
    # the raw score wins even when the normalised one is the larger number
    assert checker().evaluate_solana(report(score=10, score_normalised=5000)).ok


def test_lp_lock_reads_deepest_pool():
    rep = wif()
    mint = rep["mint"]
    main = next(m for m in rep["markets"] if m["marketType"] == "raydium")
    pct, info = lp_lock(rep, mint, [], 5000)
    assert pct == pytest.approx(99.73) and info["pool"] == main["pubkey"]
    assert info["depth_usd"] == pytest.approx(2 * main["lp"]["quoteUSD"])
    v = checker().evaluate_solana(rep)
    assert "safety.lp_locked" not in v.codes and "safety.no_market" not in v.codes
    assert v.facts["lp_locked_pct"] == pytest.approx(99.73) and v.facts["lp_depth_usd"] == pytest.approx(info["depth_usd"])
    # the Orca pool pairs WIF with a junk token "worth" millions: that is not depth, and its 0% lock is not read
    junk = next(m for m in rep["markets"] if m["marketType"] == "orca")
    assert junk["lp"]["baseUSD"] > 5_000_000 and junk["lp"]["lpLockedPct"] == 0
    assert pool_depth_usd(junk, mint) is None
    # a 100%-locked $84 pool beside an unlocked deep pool: the deep pool decides
    rep = report(markets=[pool("DUST", quote_usd=42, locked=100), pool("DEEP", quote_usd=400_000, locked=0)])
    pct, info = lp_lock(rep, "COIN", [], 5000)
    assert (pct, info["pool"], info["depth_usd"]) == (0, "DEEP", 800_000)
    v = checker().evaluate_solana(rep)
    assert v.codes == ["safety.lp_locked"] and v.reasons == ["only 0% of LP locked/burned"]
    # and the other way round: the deep pool is locked, the unlocked dust pool does not matter
    rep = report(markets=[pool("DUST", quote_usd=42, locked=0), pool("DEEP", quote_usd=400_000, locked=100)])
    assert checker().evaluate_solana(rep).ok


def test_lp_lock_orientation_by_mint():
    flipped = pool("P", base=constants.WSOL, quote="COIN", base_usd=30_000, quote_usd=1)   # the coin is the QUOTE side
    assert pool_depth_usd(flipped, "COIN") == 60_000
    normal = pool("P", quote=constants.USDC, base_usd=1, quote_usd=7_000)
    assert pool_depth_usd(normal, "COIN") == 14_000
    assert pool_depth_usd(normal, "OTHER") is None                                # the pool does not hold that coin
    assert pool_depth_usd(pool("P", quote="JUNK", quote_usd=9_000_000), "COIN") is None   # not paired with real money
    assert pool_depth_usd({"lp": {"baseMint": "COIN", "quoteMint": constants.WSOL}}, "COIN") is None   # no USD figure
    # real data: one WIF pool lists SOL as the base
    rep = wif()
    cpmm = next(m for m in rep["markets"] if m["marketType"] == "raydium_cpmm")
    assert cpmm["lp"]["quoteMint"] == rep["mint"] and cpmm["lp"]["baseMint"] == constants.WSOL
    assert pool_depth_usd(cpmm, rep["mint"]) == pytest.approx(2 * cpmm["lp"]["baseUSD"])
    # the deep pool is found whichever side the coin sits on
    rep = report(markets=[pool("A", quote_usd=3_000, locked=100),
                          pool("B", base=constants.WSOL, quote="COIN", base_usd=90_000, quote_usd=5, locked=10)])
    pct, info = lp_lock(rep, "COIN", [], 5000)
    assert (pct, info["pool"], info["depth_usd"]) == (10, "B", 180_000)


def test_no_deep_pool_rejects():
    v = checker().evaluate_solana(young())                    # "100% locked" on a pool with $84 of SOL
    assert "safety.no_market" in v.codes and "safety.lp_locked" not in v.codes
    assert v.facts["lp_locked_pct"] is None and v.facts["lp_depth_usd"] is None
    assert any("no pool with at least $5,000 of real liquidity" in r for r in v.reasons)
    # an exempt market type (bonding curve) is the one case without a deep pool that is not a rejection
    v = checker().evaluate_solana(young(), {"lp_exempt_market_types": ["pump_fun_amm"]})
    assert "safety.no_market" not in v.codes and "safety.lp_locked" not in v.codes
    # the floor is safety.lp_min_pool_usd (default 5000)
    rep = report(markets=[pool("P", quote_usd=2_000)])        # $4,000 deep
    assert checker().evaluate_solana(rep).codes == ["safety.no_market"]
    assert SafetyChecker({k: v for k, v in CFG["safety"].items() if k != "lp_min_pool_usd"}).evaluate_solana(rep).codes \
        == ["safety.no_market"]
    assert checker().evaluate_solana(rep, {"lp_min_pool_usd": 4_000}).ok
    # a deep pool that is only paired with a junk token is no pool at all
    rep = report(markets=[pool("P", quote="JUNK", quote_usd=900_000)])
    assert checker().evaluate_solana(rep).codes == ["safety.no_market"]
    # no markets at all: the old wording
    v = checker().evaluate_solana(report(markets=[]))
    assert v.codes == ["safety.no_market"] and v.reasons == ["no market / LP data"]


def test_legacy_fake_report_still_passes():
    legacy = {"mintAuthority": None, "freezeAuthority": None, "score_normalised": 5, "totalHolders": 5000,
              "markets": [{"pubkey": "POOL", "lp": {"lpLockedPct": 40}}, {"pubkey": "POOL2", "lp": {"lpLockedPct": 100}}],
              "topHolders": [{"owner": "POOL", "pct": 40}] + [{"owner": f"w{i}", "pct": 2} for i in range(10)]}
    v = checker().evaluate_solana(legacy)                     # no USD depth anywhere: best lock over the pools
    assert v.ok and v.codes == []
    assert v.facts["lp_depth_unknown"] is True and v.facts["lp_locked_pct"] == 100 and v.facts["lp_depth_usd"] is None
    legacy["markets"][1]["lp"]["lpLockedPct"] = 50
    v = checker().evaluate_solana(legacy)
    assert v.codes == ["safety.lp_locked"] and v.reasons == ["only 50% of LP locked/burned"]
    # one market with a USD figure switches the whole report to the live rule
    legacy["markets"][1]["lp"].update(lpLockedPct=100, baseMint="COIN", quoteMint=constants.WSOL, quoteUSD=10)
    v = checker().evaluate_solana(dict(legacy, mint="COIN"))
    assert v.codes == ["safety.no_market"] and "lp_depth_unknown" not in v.facts
    assert "lp_depth_unknown" not in checker().evaluate_solana(wif()).facts


def test_dev_share_and_unknown_fails_closed():
    supply = {"supply": 1_000_000}
    assert dev_pct({"creator": None, "creatorBalance": 500_000, "token": supply}) == 0.0
    assert dev_pct({"creator": "", "token": supply}) == 0.0
    assert dev_pct({"creator": "DEV", "creatorBalance": 70_000, "token": supply}) == pytest.approx(7.0)
    assert dev_pct({"creator": "DEV", "creatorBalance": 0, "token": supply}) == 0.0
    assert dev_pct({"creator": "DEV", "token": supply}) is None                    # balance missing
    assert dev_pct({"creator": "DEV", "creatorBalance": 5}) is None                # supply missing
    assert dev_pct({"creator": "DEV", "creatorBalance": 5, "token": {"supply": 0}}) is None
    assert dev_pct(wif()) == 0.0 and dev_pct(young()) == 0.0                       # no creator; creator holding nothing

    v = checker().evaluate_solana(report(creatorBalance=70_000))
    assert v.codes == ["safety.dev"] and v.reasons == ["dev wallet still holds 7.0%"]
    assert v.facts["dev_pct"] == pytest.approx(7.0)
    assert checker().evaluate_solana(report(creatorBalance=50_000)).ok             # exactly at the 5% limit
    for broken in ({"creatorBalance": None}, {"token": {}}):
        v = checker().evaluate_solana(report(**broken))
        assert not v.ok and v.codes == ["safety.dev_unknown"] and v.facts["dev_pct"] is None
    # a creator who shows up in the holder list is still counted (the older reading)
    v = checker().evaluate_solana(report(topHolders=[{"owner": "DEV", "pct": 7}]))
    assert v.codes == ["safety.dev"] and v.facts["dev_pct"] == pytest.approx(7.0)


def test_insider_share_from_flagged_holders():
    rep = wif()
    assert insider_pct(rep) == 0.0
    ratio = sum(n["currentHolding"] for n in rep["insiderNetworks"]) / rep["token"]["supply"]
    v = checker().evaluate_solana(rep)
    assert ratio > 1 and v.facts["insider_net_ratio"] == pytest.approx(ratio)      # over 100% of supply: not a share
    assert "safety.insiders" not in v.codes and v.facts["insider_pct"] == 0.0      # stored, never a gate
    for h in rep["topHolders"][:2]:
        h["insider"] = True
    want = sum(h["pct"] for h in rep["topHolders"][:2])
    assert want > CFG["safety"]["max_insider_cluster_pct"] and insider_pct(rep) == pytest.approx(want)
    v = checker().evaluate_solana(rep)
    assert "safety.insiders" in v.codes and f"bundled/insider wallets control {want:.1f}%" in v.reasons
    assert v.facts["insider_pct"] == pytest.approx(want)
    # a network "holding" 90% of supply changes nothing on its own
    v = checker().evaluate_solana(report(insiderNetworks=[{"currentHolding": 900_000}]))
    assert v.ok and v.facts["insider_net_ratio"] == pytest.approx(0.9)
    # flagged holders under the limit pass, over it fail
    holders = [{"owner": f"w{i}", "pct": 5, "insider": True} for i in range(4)]
    assert checker().evaluate_solana(report(topHolders=holders[:3])).ok            # 15% == limit
    assert checker().evaluate_solana(report(topHolders=holders)).codes == ["safety.insiders"]


def test_new_token2022_extensions_blocked():
    user_list = checker(block_token2022_extensions=["permanentDelegate"])          # a config that omits the new two
    for sc in (user_list, checker()):
        for ext, needle in (("pausableConfig", "pause"), ("scaledUiAmountConfig", "scaled")):
            v = sc.evaluate_solana(report(token_extensions={ext: {"authority": "SOMEONE"}}))
            assert v.codes == ["safety.token2022"] and needle in v.reasons[0].lower()
    # the young coin lists both keys as null (extension not in use): nothing to block
    rep = young()
    assert {"pausableConfig", "scaledUiAmountConfig"} <= set(rep["token_extensions"])
    assert "safety.token2022" not in checker().evaluate_solana(rep).codes


def test_codes_and_facts_filled():
    v = checker().evaluate_solana(wif())
    assert v.codes == ["safety.single_holder", "safety.top10"]
    assert v.reasons == ["single wallet holds 15.4%", f"top-10 wallets hold {v.facts['top10_pct']:.1f}%"]
    assert FACT_KEYS <= set(v.facts)
    assert v.facts["holders"] == 828720 and v.facts["score"] == 1 and v.facts["dev_pct"] == 0.0
    assert v.facts["single_pct"] == pytest.approx(15.4467, abs=1e-3) and 30 < v.facts["top10_pct"] < 50

    v = checker().evaluate_solana(young())
    assert v.codes == YOUNG_CODES
    assert v.reasons[:2] == ["rugcheck risk score 2916 > 1000", "danger: Low Liquidity"] and v.reasons[3] == "only 53 holders"
    assert FACT_KEYS <= set(v.facts) and v.facts["holders"] == 53 and v.facts["score"] == 2916

    # everything wrong at once: one code per failing check, in the order the checks run
    bad = report(mintAuthority="DEV", freezeAuthority="DEV", rugged=True, transferFee={"pct": 5},
                 token_extensions={"permanentDelegate": {"delegate": "X"}, "transferHook": {"programId": "Y"}},
                 tokenMeta={"mutable": True}, score=5000,
                 risks=[{"level": "danger", "name": "A"}, {"level": "danger", "name": "B"}, {"level": "warn", "name": "C"}],
                 markets=[pool("POOL", locked=40)], totalHolders=40, creatorBalance=70_000,
                 creatorTokens=[{"mint": str(i)} for i in range(25)],
                 topHolders=[{"owner": f"w{i}", "pct": 9, "insider": True} for i in range(4)])
    v = checker(reject_mutable_metadata=True).evaluate_solana(bad)
    assert v.codes == ["safety.mint_authority", "safety.freeze_authority", "safety.rugged", "safety.token2022",
                       "safety.transfer_fee", "safety.mutable_metadata", "safety.score", "safety.danger",
                       "safety.lp_locked", "safety.holders", "safety.single_holder", "safety.top10",
                       "safety.dev", "safety.creator_tokens", "safety.insiders"]
    assert len(v.codes) == len(set(v.codes)) and len(v.reasons) == len(v.codes) + 2   # 2 extensions, 2 danger risks
    assert set(v.codes) | {"safety.no_market", "safety.dev_unknown", "safety.holders_unknown"} == set(SAFETY_CODES)
    assert v.facts["lp_locked_pct"] == 40 and v.facts["single_pct"] == 9 and v.facts["top10_pct"] == 36
    assert v.facts["insider_pct"] == 36 and v.facts["holders"] == 40 and v.facts["score"] == 5000

    v = checker().evaluate_solana(report(tokenMeta={"mutable": True}))             # a note is not a failure
    assert v.ok and v.codes == [] and "mutable" in v.reasons[0] and FACT_KEYS <= set(v.facts)
    assert v.facts["lp_locked_pct"] == 100 and v.facts["lp_depth_usd"] == 100_000 and v.facts["top10_pct"] == 20

    # check() hands the codes and facts on
    async def go(rep):
        sc = SafetyChecker(CFG["safety"], http=client(lambda req: httpx.Response(200, json=rep)))
        return await sc.check("ANY")
    failed, passed = run(go(young())), run(go(report()))
    assert failed.codes == YOUNG_CODES and failed.facts["holders"] == 53
    assert passed.ok and passed.codes == [] and passed.facts["lp_locked_pct"] == 100

    # the new fields have defaults: building a Verdict or a Position the old way still works
    old = Verdict(True, ["note"], 3)
    assert (old.codes, old.facts, old.trip, old.trip_usd, old.gates) == ([], {}, None, 0.0, None)
    assert Verdict(False).codes is not Verdict(False).codes
    p = Position("TOKEN", "SYM", 1.0, 2.0, 2.0)
    assert p.lane == "" and p.quoted_trip_pct is None


# ── constants ────────────────────────────────────────────────
def test_usdc_constant_single_and_matches_fixture():
    rep = wif()
    usdc_pool = next(m for m in rep["markets"] if m["marketType"] == "meteoraDlmm")
    assert usdc_pool["lp"]["quoteMint"] == constants.USDC                          # the mint live data prices at $1
    assert usdc_pool["lp"]["quotePrice"] == pytest.approx(1.0, abs=0.01)
    assert load("dexs_tokens_v1.3rows.json")[0]["quoteToken"]["address"] == constants.WSOL
    assert constants.STABLES == {constants.USDC, constants.USDT}

    src = {p.relative_to(ROOT).as_posix(): p.read_text(encoding="utf-8") for p in (ROOT / "ctmc").rglob("*.py")}
    for literal in (constants.USDC, constants.USDT, constants.WSOL):
        assert [name for name, text in src.items() if literal in text] == ["ctmc/constants.py"]
        assert src["ctmc/constants.py"].count(literal) == 1
    assert not [name for name, text in src.items() if "EPjFWJ5D" in text]          # the old, wrong address

    from ctmc.data import market
    from ctmc.execution import broker
    assert market.USDC == broker.USDC == constants.USDC
    assert scorer.QUOTES == {constants.WSOL, constants.USDC, constants.USDT}
    assert tracker.STABLES == constants.STABLES and tracker.WSOL == scorer.WSOL == constants.WSOL
    assert not extract_coins(f"send {constants.USDC} or {constants.WSOL}").mints   # money, never a trade target


# ── DexScreener marks ────────────────────────────────────────
def test_marks_returns_price_pair_and_depth():
    rows = load("dexs_tokens_v1.3rows.json")
    mints = [r["baseToken"]["address"] for r in rows]
    urls = []

    def handler(req):
        urls.append(req.url)
        asked = req.url.path.rsplit("/", 1)[1].split(",")
        return httpx.Response(200, json=[r for r in rows if r["baseToken"]["address"] in asked])

    async def go(market, wanted):
        return await market.marks(wanted)

    m = Market(http=client(handler))
    out = run(go(m, mints))
    assert out == {r["baseToken"]["address"]: (float(r["priceUsd"]), r["pairAddress"], r["liquidity"]["usd"]) for r in rows}
    assert out[mints[1]] == (0.1155, rows[1]["pairAddress"], 83084.66)             # whatever pool the endpoint gave
    assert len(urls) == 1 and urls[0].host == "api.dexscreener.com"
    assert urls[0].path == "/tokens/v1/solana/" + ",".join(mints)

    urls.clear()                                                                   # 65 mints -> 30 + 30 + 5
    out = run(go(m, mints + [f"FAKE{i:02d}" for i in range(62)]))
    assert [len(u.path.rsplit("/", 1)[1].split(",")) for u in urls] == [30, 30, 5] and set(out) == set(mints)
    urls.clear()
    assert run(go(m, [])) == {} and not urls

    # several pools for one mint -> the most liquid; no price -> absent; the mint as QUOTE side -> absent
    thin = rows[1]
    deep = dict(copy.deepcopy(thin), pairAddress="DEEPPAIR", priceUsd="0.1160", liquidity={"usd": 3_000_000})
    no_price = copy.deepcopy(rows[0])
    del no_price["priceUsd"]
    as_quote = copy.deepcopy(rows[2])
    as_quote["quoteToken"], as_quote["baseToken"] = as_quote["baseToken"], {"address": "OTHERBASE", "symbol": "X"}
    m = Market(http=client(lambda req: httpx.Response(200, json=[thin, deep, no_price, as_quote])))
    assert run(go(m, mints)) == {mints[1]: (0.116, "DEEPPAIR", 3_000_000.0)}
    m = Market(http=client(lambda req: httpx.Response(200, json=[deep, thin])))
    assert run(go(m, mints))[mints[1]][1] == "DEEPPAIR"                            # whatever the order


# ── report cache ─────────────────────────────────────────────
def test_report_cache_bounded_on_assignment():
    sc = checker()
    for i in range(25):
        sc.last_report[f"m{i}"] = {"n": i}                    # plain item assignment, as the engine does
    assert len(sc.last_report) == 20 and "m4" not in sc.last_report
    assert sc.last_report.get("m5") == {"n": 5} and sc.last_report["m24"] == {"n": 24}
    sc.last_report["m5"] = {"n": "again"}                     # written again = fresh again
    sc.last_report["m25"] = {}
    assert len(sc.last_report) == 20 and "m5" in sc.last_report and "m6" not in sc.last_report

    async def go():
        fetched = SafetyChecker(CFG["safety"], http=client(lambda req: httpx.Response(200, json=report())))
        for i in range(22):
            assert (await fetched.check(f"k{i}")).ok
        return fetched.last_report
    cache = run(go())
    assert len(cache) == 20 and "k1" not in cache and "k2" in cache and "k21" in cache


# ── call hooks ───────────────────────────────────────────────
def test_call_hooks_count_requests_and_report_429():
    calls, limits, seen, quotes = [], [], [], []
    status = {"code": 200}

    def handler(req):
        seen.append(len(calls))                               # hooks fired so far, when the request leaves
        if status["code"] != 200:
            return httpx.Response(status["code"], json={})
        host, path = req.url.host, req.url.path
        if "rugcheck" in host:
            return httpx.Response(200, json=report())
        if "/token-pairs/v1/" in path:
            return httpx.Response(200, json=load("dexs_token_pairs_v1.4rows.json"))
        if "/tokens/v1/" in path:
            return httpx.Response(200, json=load("dexs_tokens_v1.3rows.json"))
        if path == "/latest/dex/search":
            return httpx.Response(200, json={"pairs": load("dexs_token_pairs_v1.4rows.json")})
        if path.endswith("/swap/v2/order"):
            quotes.append(dict(req.url.params))
            buying = req.url.params["inputMint"] == constants.USDC
            return httpx.Response(200, json={**dict(req.url.params), "inAmount": req.url.params["amount"], "swapMode":"ExactIn", "outAmount": "1000000" if buying else "48500000"})
        if "/price/" in path:
            return httpx.Response(200, json={"COIN": {"usdPrice": 1.5, "blockId":1000}, constants.WSOL: {"blockId":1000}})
        raise AssertionError(f"unexpected request {req.url}")

    http = client(handler)
    m, sc = Market(http=http), SafetyChecker(CFG["safety"], http=http)
    m.jupiter.interval = 0
    m.birdeye_key = ""

    async def everything():
        return (await m.snapshot("COIN"), await m.round_trip("COIN", 50), await m.prices(["COIN"]),
                await m.marks([f"M{i}" for i in range(31)]), await sc.report("COIN"))

    assert m.on_call is None and m.on_limit is None and sc.on_call is None and sc.on_limit is None
    plain = run(everything())                                 # hooks unset (the default): works as before
    assert len(seen) == 7 and not calls

    m.on_call = sc.on_call = lambda host, n: calls.append((host, n))
    m.on_limit = sc.on_limit = limits.append
    seen.clear()
    quotes.clear()
    snap, trip, px, marks, rep = run(everything())
    assert calls == [("dexscreener", 1), ("jupiter", 1), ("jupiter", 1), ("jupiter", 1),
                     ("dexscreener", 1), ("dexscreener", 1), ("rugcheck", 1)]
    assert seen == [1, 2, 3, 4, 5, 6, 7] and not limits       # each hook BEFORE its request
    assert snap.symbol == "USELESS" and trip == pytest.approx(0.03) and px == {"COIN": 1.5} and rep["mint"] == "COIN"
    assert (snap.liquidity_usd, trip, px, rep) == (plain[0].liquidity_usd, plain[1], plain[2], plain[4])
    assert [q["inputMint"] for q in quotes] == [constants.USDC, "COIN"] and quotes[1]["outputMint"] == constants.USDC

    for call, host in ((lambda: m.snapshot("X"), "dexscreener"), (lambda: m.round_trip("X", 50), "jupiter"),
                       (lambda: m.prices(["X"]), "jupiter"), (lambda: m.marks(["X"]), "dexscreener"),
                       (lambda: sc.report("X"), "rugcheck")):
        for code, expected in ((429, [host]), (500, [])):     # only a 429 is a rate limit
            status["code"] = code
            limits.clear()
            with pytest.raises(httpx.HTTPStatusError):
                run(call())
            assert limits == expected
    # the two DexScreener searches draw on the same allowance, so they are counted as well
    status["code"] = 200
    calls.clear()

    async def searches():
        return await m.search_ticker("USELESS", 1_000), await m.search_name("useless")
    found, named = run(searches())
    assert calls == [("dexscreener", 1), ("dexscreener", 1)] and found.symbol == "USELESS" and len(named) == 1

    status["code"] = 429                                      # hooks unset again: a 429 still raises, nothing else
    m.on_call = m.on_limit = sc.on_call = sc.on_limit = None
    limits.clear()
    with pytest.raises(httpx.HTTPStatusError):
        run(m.snapshot("X"))
    with pytest.raises(httpx.HTTPStatusError):
        run(sc.report("X"))
    assert not limits


# ── Helius paging ────────────────────────────────────────────
def test_helius_paging_sends_before_signature(monkeypatch):
    monkeypatch.setenv("HELIUS_API_KEY", "test-key")
    asked = []

    def handler(req):
        asked.append(dict(req.url.params))
        page = len(asked)
        rows = [{"signature": f"FAKESIG-{page}-{i:03d}", "timestamp": 4_000_000_000} for i in range(100)]
        return httpx.Response(200, json=rows if page < 3 else [])

    async def go(fn):
        asked.clear()
        async with client(handler) as http:
            return await fn(http)

    for fn in (lambda http: scorer.fetch_swaps("FAKEWALLET", max_pages=5, http=http),
               lambda http: discover.pool_swaps(http, "FAKEPOOL", 5)):
        assert len(run(go(fn))) == 200 and len(asked) == 3
        assert "before-signature" not in asked[0]
        assert [a["before-signature"] for a in asked[1:]] == ["FAKESIG-1-099", "FAKESIG-2-099"]
        assert all("before" not in a for a in asked)
