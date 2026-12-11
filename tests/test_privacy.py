"""Privacy guard: this repository is public.

No wallet address, transaction signature or dated balance of the owner may reach it. These
tests look at every file git tracks plus every new file `git add` would pick up, so a leak is
caught before the commit, not after it.

The owner keeps his own addresses (and any signature he wants guarded) in
data/private/own_addresses.txt, one per line. That folder is ignored by git; where the file is
missing (any machine but his) the own-address test says so and is skipped.
"""
from __future__ import annotations

import re
import string
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]
FIXTURES = "tests/fixtures/"
ALLOWED = ROOT / FIXTURES / "public_addresses.txt"
OWN = ROOT / "data" / "private" / "own_addresses.txt"
LESSONS = ROOT / "docs" / "LESSONS.md"
PUBLIC_DOCS = ("docs/LESSONS.md", "README.md", "docs/METRICS.md")   # ranges and ratios only (spec section 8)

BASE58 = set(string.digits + string.ascii_letters) - set("0OIl")   # the alphabet of Solana addresses and signatures
ADDRESS_MIN, SIGNATURE_MIN = 32, 80                 # a Solana address is 32-44 characters, a signature 87-88
TEXT_SUFFIXES = {".py", ".md", ".yaml", ".yml", ".txt"}
EVM = re.compile(r"0x[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?(?![0-9a-fA-F])")   # an EVM address or transaction hash


def repo_files() -> list[str]:
    """Tracked files plus untracked ones that are not ignored - what a commit could publish."""
    out = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                         cwd=ROOT, capture_output=True, check=True).stdout.decode("utf-8")
    return sorted(f for f in out.split("\0") if f and (ROOT / f).is_file())


def read(rel: str) -> str:
    return (ROOT / rel).read_bytes().decode("utf-8", errors="replace")


def base58_tokens(text: str, shortest: int = ADDRESS_MIN) -> list[str]:
    """Unbroken runs of letters and digits that are pure base58 and at least `shortest` long."""
    return [t for t in re.findall(r"[A-Za-z0-9]+", text) if len(t) >= shortest and set(t) <= BASE58]


def allowed_addresses() -> dict[str, str]:
    """address -> what it is, from tests/fixtures/public_addresses.txt."""
    out = {}
    for n, line in enumerate(ALLOWED.read_text(encoding="utf-8").splitlines(), 1):
        if line.strip() and not line.lstrip().startswith("#"):
            address, _, what = (part.strip() for part in line.partition("#"))
            assert address and " " not in address and what, f"public_addresses.txt line {n}: want `address  # what it is`"
            out[address] = what
    return out


def own_entries(text: str) -> list[tuple[int, str]]:
    """(line number, address or signature) for every entry of the owner's private list."""
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        entry = line.split("#")[0].strip()
        if entry:
            assert len(entry) >= 20 and " " not in entry, \
                f"own_addresses.txt line {n} is not one address or signature - it cannot be guarded"
            out.append((n, entry))
    return out


def leaks(entries: list[tuple[int, str]], texts: dict[str, str]) -> list[str]:
    """Where an entry occurs. Names the file and the list's line number, never the address itself."""
    found = []
    for rel, text in texts.items():
        lowered = text.lower()
        for n, entry in entries:
            if entry in text or (entry[:2].lower() == "0x" and entry.lower() in lowered):   # hex ignores case
                found.append(f"{rel} contains the entry on line {n} of own_addresses.txt")
    return found


def test_gitignore_covers_private_dir():
    lines = [line.strip() for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()]
    assert "data/private/" in lines
    for name in ("own_addresses.txt", "anything-else.csv"):         # git agrees: ignored, and not tracked by force
        ignored = subprocess.run(["git", "check-ignore", "-q", f"data/private/{name}"], cwd=ROOT)
        assert ignored.returncode == 0, f"data/private/{name} is not ignored by git"
    assert not [f for f in repo_files() if f.startswith("data/private/")]


def test_no_own_address_in_tracked_files():
    # the matcher itself, on made-up values (this part runs everywhere)
    wallet, signature, hexed = "9" * 40, "8" * 88, "0x" + "aB" * 20
    entries = own_entries(f"# my wallets\n{wallet}  # main\n\n{signature}\n{hexed}\n")
    assert entries == [(2, wallet), (4, signature), (5, hexed)]
    texts = {"clean.py": "nothing to see", "notes.md": f"sent to {wallet} today", "log.txt": f"sig={signature}",
             "evm.md": hexed.lower(), "near.md": wallet[:-1]}
    assert leaks(entries, texts) == ["notes.md contains the entry on line 2 of own_addresses.txt",
                                     "log.txt contains the entry on line 4 of own_addresses.txt",
                                     "evm.md contains the entry on line 5 of own_addresses.txt"]
    assert wallet not in " ".join(leaks(entries, texts))            # a failure message never repeats the address
    with pytest.raises(AssertionError):
        own_entries("short\n")                                       # a line that cannot be guarded is an error
    assert not OWN.is_relative_to(ROOT / "tests") and "data/private/own_addresses.txt" not in repo_files()

    if not OWN.exists():
        pytest.skip("data/private/own_addresses.txt is not on this machine - the own-address check did NOT run "
                    "(it runs on the owner's machine, before every commit)")
    entries = own_entries(OWN.read_text(encoding="utf-8"))
    assert entries, "data/private/own_addresses.txt is empty - list your addresses, one per line"
    found = leaks(entries, {rel: read(rel) for rel in repo_files()})
    assert not found, "PRIVATE ADDRESS IN THE REPOSITORY:\n  " + "\n  ".join(found)


def test_no_unlisted_base58_in_tracked_text():
    # the detector itself, on made-up values
    address, signature = "Z" * 43, "3" * 88
    assert base58_tokens(f'MINT = "{address}"  # see {signature}') == [address, signature]
    assert base58_tokens("0" * 40 + " " + "O" * 40 + " " + "l" * 40 + " " + "I" * 40) == []    # not base58 at all
    assert base58_tokens("Z" * 31) == [] and base58_tokens("a_long_snake_case_identifier_is_not_an_address") == []
    assert EVM.findall("to 0x" + "aB" * 20 + ", tx 0x" + "9f" * 32) == ["0x" + "aB" * 20, "0x" + "9f" * 32]

    allowed = allowed_addresses()
    assert allowed and all(ADDRESS_MIN <= len(a) <= 44 and set(a) <= BASE58 for a in allowed)
    files = repo_files()
    for must in ("config.yaml", "ctmc/constants.py", "docs/LESSONS.md", "tests/test_privacy.py", "README.md"):
        assert must in files                                         # the scan really sees the tree
    unlisted, signatures = [], []
    for rel in files:
        fixture_data = rel.startswith(FIXTURES) and rel.endswith(".json")      # public third-party API samples
        text = read(rel)
        if Path(rel).suffix in TEXT_SUFFIXES and not fixture_data:
            unlisted += [f"{rel}: {t[:6]}... ({len(t)} characters)" for t in base58_tokens(text) if t not in allowed]
            unlisted += [f"{rel}: {t[:6]}... (hex address or transaction hash)" for t in EVM.findall(text)]
        if not rel.startswith(FIXTURES):
            signatures += [f"{rel}: {t[:6]}... ({len(t)} characters)" for t in base58_tokens(text, SIGNATURE_MIN)]
    assert not signatures, "signature-length string outside tests/fixtures/:\n  " + "\n  ".join(signatures)
    assert not unlisted, ("address-shaped string that is not in tests/fixtures/public_addresses.txt "
                          "(add it there with a comment ONLY if it is public):\n  " + "\n  ".join(unlisted))


# docs/LESSONS.md carries lessons as ranges and ratios, never as dated balances
MONEY = re.compile(r"\$\s?\d|\d\s?(?:usd|dollars?)\b", re.I)
DATE = re.compile(
    r"\b(?i:january|february|april|june|july|august|september|october|november|december"
    r"|jan|feb|apr|jun|jul|aug|sept?|oct|nov|dec)\b"
    r"|\b(?:March|Mar|May)\b"                                        # as months these need their capital letter
    r"|\b\d{4}-\d{2}-\d{2}\b"                                        # ISO date
    r"|(?<![\d$.,])(?:19|20)\d{2}(?![\d%]|[.,]\d)")                  # a four-digit year (not an amount)
DENY = [re.compile(p, re.I) for p in (
    r"largest (single )?(buy|position|size|trade)",
    r"(idle|inactive|no trades?) for \d+",
    r"\d+ (days|weeks|months) (idle|inactive|of activity|active)",
    r"peak(ed)? (at|of|near) \$",
    r"(one|a single) (trade|buy|coin) (lost|made|cost)",
    # generic shapes of an activity span, an idle span and a trade count (none of them taken from the record)
    r"\b(years?|months?) of ([\w-]+ ){0,3}(trading|activity)\b",
    r"\b(empty|idle|inactive|dormant|silent|unfunded|untouched) for (\d+ |a few |several |many )?"
    r"(hours|days|weeks|months|years)\b",
    r"\b(a few|several|some|many|\d+) (hundred|thousand) (buys|trades|sells|swaps)\b")]


def statements(text: str) -> list[str]:
    """A document as single statements: each paragraph or bullet list as one line, each table row on its own."""
    out, block = [], []
    for line in text.splitlines() + [""]:
        if line.strip() and not line.lstrip().startswith("|"):
            block.append(line.strip())
            continue
        if block:
            out.append(" ".join(block))
            block = []
        if line.strip():
            out.append(line.strip())
    return out


def dated_amounts(text: str) -> list[str]:
    return [s for s in statements(text) if MONEY.search(s) and DATE.search(s)]


def denied(text: str) -> list[str]:
    flat = " ".join(text.split())
    return [m.group(0) for pattern in DENY for m in pattern.finditer(flat)]


def test_lessons_doc_has_no_dated_amounts():
    # the detectors themselves, on invented sentences
    for bad in ("the balance was about $123 in March", "worth $7 on 2001-02-03", "in 1999 it held $42",
                "roughly 300 USD by sept", "about $5k early in the year,\nthen nothing until June",
                "| Feb | $10 | one row |"):
        assert dated_amounts(bad), bad
    for fine in ("a fixed $50 quote", "roughly 0.3% of graduates in 2025", "it may cost $5 to march on",
                 "| a cap | $2000 at most |\n| a year | 2025 |", "from $1,999 to $2,024.50", "$12 today\n\nlater, in June"):
        assert not dated_amounts(fine), fine
    for bad in ("his Largest single buy", "idle for 12 days", "no trade for 3 weeks", "40 days of\nactivity",
                "it peaked at $9", "a peak of $9", "One trade lost most of it", "a single coin made the year",
                "notes from five years of simulated trading", "nine months of bot trading on a test chain",
                "a test pool left **empty for months**", "dormant for a few months", "a few thousand sells",
                "several thousand trades"):
        assert denied(bad), bad
    assert not denied("the largest pool; a peak of interest; one trade in three; 12 days later")
    assert not denied("Paper-trade for weeks; thousands of trades a week; hundreds of wallets; tradable for weeks; "
                      "what trading by hand taught; a year of price data; the test pool sat empty")

    for rel in PUBLIC_DOCS:                                          # the rule covers all three public docs
        text = read(rel)
        assert not dated_amounts(text), (rel, dated_amounts(text))
        assert not denied(text), (rel, denied(text))
    text = LESSONS.read_text(encoding="utf-8")
    # ... and the lessons themselves are still in it
    for lesson in ("position cap", "profit lock", "real order size", "measure first", "rejected"):
        assert lesson in text, lesson
