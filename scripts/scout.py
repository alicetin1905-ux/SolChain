"""Scout: a growing pool of wallets worth scoring, and a cheap first check of which ones are quiet traders.

Every daily leaderboard (data/traders.json) and early-buyer scan (data/early.json) only shows the wallets of that
day, and most of them are bots. The scout keeps every profitable wallet it has seen in data/scout.json, then makes
one RPC call per wallet (its last 1,000 transactions) to tell quiet, active traders from bots and dead wallets.
scripts/score.py then gives its full backtest to the quiet ones, wallets that made money on more tokens first,
and the scout remembers who failed so the next run can try new wallets.

Env:
  SCOUT_CHECKS   wallets to check per run (default 300; one getSignaturesForAddress call each)
"""
import calendar, json, os, subprocess, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paper as P

PATH = f"{P.DATA}/scout.json"
CHECKS = int(os.environ.get("SCOUT_CHECKS") or 300)
MAX_TXS_PER_DAY = 150    # more transactions a day than this is a bot or a wallet swarmed by copy bots
MIN_TXS = 10             # fewer in its last 1,000 is a wallet that hardly trades
ACTIVE_HOURS = 72        # a wallet must have traded this recently to be worth copying now
RECHECK_DAYS = 7
RESCORE_DAYS = 14        # a wallet that failed scoring is not scored again for this long
KEEP_DAYS = 45           # wallets not seen on a leaderboard for this long are forgotten, unless quiet


def load():
    try:
        return json.load(open(PATH))
    except FileNotFoundError:
        return {"wallets": {}}


def add(pool, wallet, src, token, pnl_usd, day):
    w = pool["wallets"].setdefault(wallet, {"src": src, "tokens": [], "pnlUsd": 0, "firstSeen": day})
    if token and token not in w["tokens"]:
        w["tokens"].append(token)
        w["pnlUsd"] = round(w["pnlUsd"] + (pnl_usd or 0), 2)
    w["lastSeen"] = max(w.get("lastSeen", day), day)


def merge(pool, traders, early, day):
    for r in traders:
        if r.get("botLike") == "no" and (r.get("pnlUsd") or 0) > 0:
            add(pool, r["wallet"], "leaderboard", r.get("bestToken"), r["pnlUsd"], day)
    for r in early.get("wallets", []):
        if not r.get("sniper"):
            for h in r.get("hits", []):
                add(pool, r["wallet"], "early", h.get("symbol"), 0, day)


def merge_history(pool, days=KEEP_DAYS):
    """Seed an empty pool from older versions of the leaderboard files in git (needs a full checkout)."""
    for path in ("data/traders.json", "data/early.json"):
        try:
            revs = subprocess.check_output(["git", "log", f"--since={days}.days", "--format=%h %cI", "--", path], text=True).split("\n")
        except Exception:
            return
        for line in filter(None, revs):
            rev, when = line.split()
            try:
                data = json.loads(subprocess.check_output(["git", "show", f"{rev}:{path}"]))
            except Exception:
                continue
            merge(pool, data if path.endswith("traders.json") else [], data if path.endswith("early.json") else {}, when[:10])


def check(wallet):
    """Transactions a day over its last 1,000 successful ones, and hours since the newest."""
    page = P.rpc("getSignaturesForAddress", [wallet, {"limit": 1000}]) or []
    ok = [s for s in page if s.get("err") is None and s.get("blockTime")]
    if not ok:
        return {"txs": 0, "txPerDay": 0, "lastActiveH": None}
    span = max(1 / 24, (time.time() - ok[-1]["blockTime"]) / 86400)
    return {"txs": len(ok), "txPerDay": round(len(ok) / span, 1), "lastActiveH": round((time.time() - ok[0]["blockTime"]) / 3600, 1)}


def quiet(w):
    return (w.get("txs", 0) >= MIN_TXS and w.get("txPerDay", 1e9) <= MAX_TXS_PER_DAY
            and w.get("lastActiveH") is not None and w["lastActiveH"] <= ACTIVE_HOURS)


def days_since(iso):
    return (time.time() - calendar.timegm(time.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S"))) / 86400 if iso else 1e9


def note_scores(pool):
    """Remember which scouted wallets the last scoring run rejected, so they rest before being scored again."""
    try:
        scores = json.load(open(f"{P.DATA}/scores.json"))
    except FileNotFoundError:
        return
    for r in scores.get("wallets", []):
        w = pool["wallets"].get(r["wallet"])
        if w is not None and r.get("scoredAt") and r["scoredAt"] > w.get("scoredAt", ""):
            w["scoredAt"], w["flags"] = r["scoredAt"], r.get("flags", [])


def picks(n, pool=None):
    """Quiet, active wallets to score, most tokens won first; wallets that failed scoring recently rest."""
    pool = pool or load()
    ws = [(a, w) for a, w in pool["wallets"].items() if quiet(w)
          and not (w.get("flags") and days_since(w.get("scoredAt")) < RESCORE_DAYS)]
    ws.sort(key=lambda aw: (-len(aw[1]["tokens"]), -aw[1]["pnlUsd"]))
    return [a for a, _ in ws[:n]]


def main():
    pool = load()
    if not pool["wallets"]:
        merge_history(pool)
    day = P.now_iso()[:10]
    for path, empty in (("traders.json", []), ("early.json", {})):
        try:
            data = json.load(open(f"{P.DATA}/{path}"))
        except FileNotFoundError:
            data = empty
        merge(pool, data if path == "traders.json" else [], data if path == "early.json" else {}, day)
    note_scores(pool)
    cutoff = time.strftime("%Y-%m-%d", time.gmtime(time.time() - KEEP_DAYS * 86400))
    pool["wallets"] = {a: w for a, w in pool["wallets"].items() if w["lastSeen"] >= cutoff or quiet(w)}
    due = [a for a, w in pool["wallets"].items() if days_since(w.get("checkedAt")) >= RECHECK_DAYS]
    due.sort(key=lambda a: ("checkedAt" in pool["wallets"][a], -len(pool["wallets"][a]["tokens"]), -pool["wallets"][a]["pnlUsd"]))
    due = due[:CHECKS]
    print(f"{len(pool['wallets'])} wallets in the pool; checking {len(due)}", file=sys.stderr)
    failed = 0
    for a, res in zip(due, P.POOL.map(lambda a: _safe_check(a), due)):
        if res is None:
            failed += 1
            continue
        pool["wallets"][a].update(res, checkedAt=P.now_iso())
    n_quiet = sum(quiet(w) for w in pool["wallets"].values())
    pool.update(updatedAt=P.now_iso(), rules={"maxTxsPerDay": MAX_TXS_PER_DAY, "minTxs": MIN_TXS, "activeHours": ACTIVE_HOURS,
                                              "rescoreDays": RESCORE_DAYS}, quiet=n_quiet)
    json.dump(pool, open(PATH, "w"), separators=(",", ":"))
    print(f"{n_quiet} quiet, active wallets; {failed} checks failed; next to score: {len(picks(10**6, pool))}", file=sys.stderr)


def _safe_check(a):
    try:
        return check(a)
    except Exception as e:
        print(f"  {a[:6]}: {e}", file=sys.stderr)
        return None


if __name__ == "__main__":
    main()
