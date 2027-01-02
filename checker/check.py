"""The Trenches background checker.

Runs every 10 minutes on the Mac (checker/run_local.sh, started by launchd), with
GitHub Actions as a backup when the Mac is asleep (.github/workflows/checker.yml).
1. Pulls the same Solana coins the app shows (DEX Screener, free, no key).
2. Runs every strategy in rules.json against them.
3. Forward test: logs the first time each coin passes each strategy, then records
   its price about 1 hour, 1 day and 7 days later. No hindsight: prices are only
   filled in when that time actually arrives.
4. Alert log: writes "new hit" and "dropped off" events.
5. Phone push: sends a bundled ntfy notification (only if the NTFY_TOPIC secret is set).

Usage: python3 check.py <rules.json> <data folder>
Only the Python standard library is used, so there are no outside packages to trust.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

API = "https://api.dexscreener.com"
CHAIN = "solana"
UA = {"User-Agent": "the-trenches-checker/1.0"}

# rule key -> (metric, is_minimum, readable label). Must match RULES in index.html.
RULES = {
    "minLiq": ("liq", True, "Min Liquidity"), "minMcap": ("mcap", True, "Min Mcap"),
    "maxMcap": ("mcap", False, "Max Mcap"), "minAgeH": ("ageH", True, "Min Pair Age"),
    "maxAgeH": ("ageH", False, "Max Pair Age"), "minVol24": ("vol24", True, "Min Vol 24h"),
    "minVol1h": ("vol1h", True, "Min Vol 1h"), "minVolSpike": ("spike", True, "Min Vol Spike"),
    "minChg1h": ("chg1h", True, "Min 1h Move"), "maxChg1h": ("chg1h", False, "Max 1h Move"),
    "minChg24": ("chg24", True, "Min 24h Move"), "maxChg24": ("chg24", False, "Max 24h Move"),
    "minTx1h": ("tx1h", True, "Min Trades 1h"), "minBuyPct": ("buyPct", True, "Min Buys 1h"),
    "minLiqPct": ("liqPct", True, "Min Liq/Mcap"), "minVolPct": ("volPct", True, "Min Vol/Mcap"),
}
# Checkpoint name -> (seconds after the hit, how long the window stays open).
# GitHub's schedule can run late, so each window allows some slack. Missed = "x".
CHECKPOINTS = {"h1": (3600, 2 * 3600), "d1": (86400, 4 * 3600), "d7": (7 * 86400, 12 * 3600)}
KEEP_RECORDS_S = 8 * 86400
MAX_RECORDS = 12000
KEEP_ALERTS_S = 7 * 86400
MAX_ALERTS = 500


def get(path):
    req = urllib.request.Request(API + path, headers=UA)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def safe_addr(a):
    return isinstance(a, str) and 20 <= len(a) <= 64 and a.isascii() and a.isalnum()


def clean(s):
    """Token names are written by anyone: drop links and odd characters."""
    s = str(s or "")
    s = " ".join(w for w in s.split() if "://" not in w and not w.lower().startswith("www."))
    return "".join(c for c in s if c.isalnum() or c in " .$_-").strip()[:22]


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def shape(x, now):
    mcap = num(x.get("marketCap") or x.get("fdv")) or None
    liq = num((x.get("liquidity") or {}).get("usd"))
    tx = (x.get("txns") or {}).get("h1") or {}
    b, s = int(num(tx.get("buys"))), int(num(tx.get("sells")))
    vol = x.get("volume") or {}
    v24, v1 = num(vol.get("h24")), num(vol.get("h1"))
    chg = x.get("priceChange") or {}
    created = x.get("pairCreatedAt")
    age_h = (now * 1000 - created) / 3.6e6 if created else None
    spike = v1 / (v24 / min(24, max(1, age_h))) if v24 and age_h else 0
    return {
        "pair": str(x.get("pairAddress") or ""), "token": str((x.get("baseToken") or {}).get("address") or ""),
        "sym": clean((x.get("baseToken") or {}).get("symbol")) or "?",
        "price": num(x.get("priceUsd")) or None, "liq": liq, "mcap": mcap, "vol24": v24, "vol1h": v1,
        "chg1h": num(chg.get("h1")), "chg5m": num(chg.get("m5")), "chg24": num(chg.get("h24")), "tx1h": b + s,
        "buyPct": b / (b + s) * 100 if b + s else 0, "ageH": age_h,
        "liqPct": liq / mcap * 100 if mcap else 0, "volPct": v24 / mcap * 100 if mcap else 0, "spike": spike,
    }


def is_late(p):
    """The app's "Probably late" flag (same numbers as lateWhy in index.html): 1 = flagged when it passed."""
    return int(p["chg1h"] >= 100 or (p["chg1h"] >= 30 and p["chg5m"] <= -5))


def fails(p, r):
    out = []
    for k, t in r.items():
        if k not in RULES or t in (None, ""):
            continue
        metric, is_min, label = RULES[k]
        v = p.get(metric)
        if v is None or (v < float(t) if is_min else v > float(t)):
            out.append(label)
    return out


def lookup(tokens, now):
    """Fetch pair data for token addresses, 30 per request. Returns (best pair per token, all pairs by address, ok)."""
    best, by_pair, ok = {}, {}, False
    tokens = [t for t in dict.fromkeys(tokens) if safe_addr(t)]
    for i in range(0, len(tokens), 30):
        try:
            data = get(f"/tokens/v1/{CHAIN}/{','.join(tokens[i:i + 30])}")
            ok = True
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            print("lookup failed:", e)
            continue
        for x in data if isinstance(data, list) else []:
            if x.get("chainId") != CHAIN:
                continue
            p = shape(x, now)
            if not safe_addr(p["pair"]):
                continue
            by_pair[p["pair"]] = p
            if p["token"] not in best or p["liq"] > best[p["token"]]["liq"]:
                best[p["token"]] = p
        time.sleep(0.25)
    return best, by_pair, ok


def load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save(path, obj):
    with open(path, "w") as f:
        json.dump(obj, f, separators=(",", ":"))


def push(topic, title, body, click):
    req = urllib.request.Request(
        "https://ntfy.sh/" + topic, data=body.encode("utf-8"), method="POST",
        headers={**UA, "Title": title, "Tags": "fire", "Click": click})
    try:
        urllib.request.urlopen(req, timeout=15).read()
        return True
    except (urllib.error.URLError, TimeoutError) as e:
        print("push failed:", type(e).__name__)  # never print the topic
        return False


def money(n):
    if not n:
        return "-"
    for d, s in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if n >= d:
            return f"${n / d:.1f}{s}"
    return f"${n:.0f}"


def main(rules_path, data_dir):
    now = int(time.time())
    cfg = load(rules_path, {})
    strategies = {sid: s for sid, s in cfg.get("strategies", {}).items() if s.get("r")}
    acfg = cfg.get("alerts", {})
    os.makedirs(data_dir, exist_ok=True)
    state = load(os.path.join(data_dir, "state.json"), {})
    fwd = load(os.path.join(data_dir, "forward.json"), {"records": []})
    alog = load(os.path.join(data_dir, "alerts.json"), {"alerts": []})
    records, alerts = fwd.get("records", []), alog.get("alerts", [])
    gap = int(os.environ.get("SKIP_IF_FRESH_S") or 0)
    if gap and now - int(fwd.get("updated") or 0) < gap:
        print("skip: the Mac checker ran recently")
        return

    # 1. Coins to look at: the app's feeds + anything still being tracked.
    addrs = []
    for path in ("/token-profiles/latest/v1", "/token-boosts/latest/v1", "/token-boosts/top/v1"):
        try:
            for x in get(path) or []:
                if x.get("chainId") == CHAIN and safe_addr(x.get("tokenAddress")):
                    addrs.append(x["tokenAddress"])
        except (urllib.error.URLError, TimeoutError, ValueError) as e:
            print("feed failed:", path, e)
    prev = state.get("prev", {})  # strategy -> {pair: token}
    tracked = [tok for d in prev.values() for tok in d.values()]

    def window_open(rec):
        for k, (after, span) in CHECKPOINTS.items():
            if rec.get(k) is None and rec["at"] + after <= now <= rec["at"] + after + span:
                return True
        return False
    pending = [r["tok"] for r in records if window_open(r)]
    best, by_pair, ok = lookup(addrs + tracked + pending, now)
    if not ok:
        print("DEX Screener unreachable, nothing changed")
        return
    coins = list(best.values())
    feed = set(addrs) | set(tracked)
    universe = [p for p in coins if p["token"] in feed]

    # 2. Which coins pass which strategy.
    passing = {sid: {p["pair"]: p for p in universe if not fails(p, s["r"])} for sid, s in strategies.items()}

    # 3. Forward test: new record the first time a coin passes a strategy (once per 24h).
    recent = {(r["s"], r["pair"]) for r in records if now - r["at"] < 86400}
    for sid, d in passing.items():
        for pair, p in d.items():
            if (sid, pair) not in recent and p["price"]:
                records.append({"s": sid, "pair": pair, "tok": p["token"], "sym": p["sym"], "at": now,
                                "p0": p["price"], "mc": round(p["mcap"] or 0), "late": is_late(p), "h1": None, "d1": None, "d7": None})
    # Fill checkpoints that are due right now; mark missed ones.
    for r in records:
        for k, (after, span) in CHECKPOINTS.items():
            if r.get(k) is not None:
                continue
            if now > r["at"] + after + span:
                r[k] = "x"  # the checker didn't run in time: leave it out of the stats
            elif now >= r["at"] + after:
                p = by_pair.get(r["pair"])
                if p and p["price"]:
                    r[k] = p["price"]
                elif r["tok"] in best:
                    r[k] = 0  # token still listed but this pair/price is gone: counted as -100%
    records = [r for r in records if now - r["at"] < KEEP_RECORDS_S][-MAX_RECORDS:]

    # 4. Alert log (skip on the very first run so it doesn't flood).
    new_events = []
    if state.get("seeded"):
        alerted = {(a["pair"], c) for a in alerts if a["k"] == "new" and now - a["t"] < 86400 for c in a["s"]}
        fresh = {}
        for sid, d in passing.items():
            for pair, p in d.items():
                if pair not in prev.get(sid, {}) and (pair, sid) not in alerted:
                    fresh.setdefault(pair, (p, []))[1].append(sid)
        for pair, (p, sids) in fresh.items():
            a = {"t": now, "k": "new", "pair": pair, "tok": p["token"], "sym": p["sym"], "s": sids,
                 "mc": round(p["mcap"] or 0), "c1": round(p["chg1h"], 1)}
            alerts.append(a)
            new_events.append(a)
        gone = {}
        for sid, d in prev.items():
            if sid not in strategies:
                continue
            for pair, tok in d.items():
                if pair in passing.get(sid, {}):
                    continue
                p = by_pair.get(pair)
                why = f"Now fails {fails(p, strategies[sid]['r'])[0]}" if p and fails(p, strategies[sid]["r"]) else "No longer listed"
                g = gone.setdefault(pair, {"t": now, "k": "drop", "pair": pair, "tok": tok,
                                           "sym": (p or {}).get("sym") or state.get("sym", {}).get(pair, "?"), "s": [], "why": why})
                g["s"].append(sid)
        alerts.extend(gone.values())
    alerts = [a for a in alerts if now - a["t"] < KEEP_ALERTS_S][-MAX_ALERTS:]

    # 5. Phone push: bundle everything new since the last push, respecting quiet hours.
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    notify = set(acfg.get("notify", list(strategies)))
    unpushed = state.get("unpushed", []) + [a for a in new_events if notify & set(a["s"])]
    tz = ZoneInfo(acfg.get("timezone", "Australia/Melbourne"))
    hour = datetime.fromtimestamp(now, tz).hour
    q0, q1 = acfg.get("quietHours", [23, 7])
    quiet = (hour >= q0 or hour < q1) if q0 > q1 else (q0 <= hour < q1)
    due = now - state.get("lastPush", 0) >= 60 * acfg.get("pushEveryMin", 30)
    if topic and unpushed and due and not quiet:
        codes = {sid: s["code"] for sid, s in cfg.get("strategies", {}).items()}
        lines = [f"{a['sym']}  {' '.join(codes.get(s, '?') for s in a['s'])}  {money(a['mc'])} mcap" for a in unpushed[-6:]]
        extra = len(unpushed) - 6
        if extra > 0:
            lines.append(f"+{extra} more in the app")
        repo = os.environ.get("GITHUB_REPOSITORY", "/")
        owner, name = repo.split("/", 1)
        click = f"https://{owner}.github.io/{name}/#alerts" if owner else "https://dexscreener.com"
        n = len(unpushed)
        if push(topic, f"The Trenches: {n} new hit{'s' if n != 1 else ''}", "\n".join(lines), click):
            unpushed, state["lastPush"] = [], now
    state["unpushed"] = unpushed[-50:]

    # 6. Save.
    state["prev"] = {sid: {pair: p["token"] for pair, p in d.items()} for sid, d in passing.items()}
    state["sym"] = {pair: p["sym"] for d in passing.values() for pair, p in d.items()}
    state["seeded"] = True
    meta = {"updated": now, "coins": len(universe),
            "since": min([r["at"] for r in records], default=now)}
    save(os.path.join(data_dir, "state.json"), state)
    save(os.path.join(data_dir, "forward.json"), {**meta, "records": records})
    save(os.path.join(data_dir, "alerts.json"), {**meta, "alerts": alerts})
    print(f"ok: {len(universe)} coins, {len(records)} forward records, {len(new_events)} new alerts, push={'on' if topic else 'off'}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
