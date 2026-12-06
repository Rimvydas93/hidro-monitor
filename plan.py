"""Hydro plan: Nord Pool LT prices (Elering) -> A/B on/off plan -> command times -> Telegram.
Posts to Telegram only when the future commands differ from the previous plan."""
import json, os, sys, urllib.request, urllib.parse
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import numpy as np

TZ = ZoneInfo("Europe/Vilnius")
LEAD = {"A": 6, "B": 4}          # minutes, command -> producing
Q_T, TAIL, KK = 5.77, 76.74, 130 / 3.78
AREA = 1e5                        # placeholder pond area, m2
H_MAX, H_FLOOR, LA, LB = 80.19, 79.80, 79.85, 79.90
MAXRUNS, TERM_P, START_COST = 3, 240.0, 3.0   # starts per turbine per day; EUR lost per start (lead time)
net = lambda p: p - max(0.0573 * p, 5.22) + 0.20


def env(name, default=None):
    v = os.environ.get(name, "").strip()
    return v if v else default


def get_prices(d0):
    mid = datetime(d0.year, d0.month, d0.day, tzinfo=TZ)
    s = mid.astimezone(timezone.utc); e = (mid + timedelta(days=2)).astimezone(timezone.utc)
    url = "https://dashboard.elering.ee/api/nps/price?" + urllib.parse.urlencode(
        {"start": s.strftime("%Y-%m-%dT%H:%M:%S.000Z"), "end": e.strftime("%Y-%m-%dT%H:%M:%S.000Z")})
    data = json.load(urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "dasma"}), timeout=30))
    m = {int(x["timestamp"]): float(x["price"]) for x in data["data"]["lt"]}
    base = int(s.timestamp()); out = []
    for i in range(192):
        v = m.get(base + 900 * i)
        if v is None: break
        out.append(v)
    return mid, out


def solve(prices, s0, h0, a0, b0, qin):
    T = len(prices) - s0
    step = 0.005; N = int(round((H_MAX - H_FLOOR) / step)) + 1; hs = H_FLOOR + step * np.arange(N)
    NEG = -1e18
    V = {(min(max(int(round((h0 - H_FLOOR) / step)), 0), N - 1), a0, b0, 0, 0): 0.0}; par = []
    for t in range(T):
        p = net(prices[s0 + t]); NV = {}; P = {}; newday = (s0 + t) == 96
        for (i, pa, pb, ra0, rb0), v in V.items():
            h = hs[i]; ra, rb = (0, 0) if newday else (ra0, rb0)
            for a in (0, 1):
                if a and h < LA: continue
                for b in (0, 1):
                    if b and h < LB: continue
                    nra = ra + (1 if a and not pa else 0); nrb = rb + (1 if b and not pb else 0)
                    if nra > MAXRUNS or nrb > MAXRUNS: continue
                    e = (a + b) * KK * (h - TAIL) * 0.25
                    nh = min(h + (qin - (a + b) * Q_T) * 900 / AREA, H_MAX)
                    if nh < H_FLOOR: continue
                    j = int(round((nh - H_FLOOR) / step)); key = (j, a, b, nra, nrb); val = v + e / 1000 * p - START_COST * ((nra - ra) + (nrb - rb))
                    if val > NV.get(key, NEG): NV[key] = val; P[key] = (i, pa, pb, ra0, rb0)
        V = NV; par.append(P)
        if not V: return None
    best = None
    for key, v in V.items():
        h = hs[key[0]]; tv = max(h - 79.90, 0) * AREA * (KK * (h - TAIL) / (Q_T * 3600)) / 1000 * net(TERM_P)
        if best is None or v + tv > best[0]: best = (v + tv, key)
    tot, key = best; seq = []
    for t in range(T - 1, -1, -1):
        seq.append((key[1], key[2])); key = par[t][key]
    return seq[::-1], tot


def commands(seq, s0, a0, b0, mid):
    """Command times from on/off slots. Rules: A lead 6, B lead 4; starts/stops of the two turbines 1 min apart (B first)."""
    ev = {}   # planned slot -> {"START":set, "STOP":set}
    prev = (a0, b0)
    for t, cur in enumerate(seq + [None]):
        if cur is None: break
        for k, n in enumerate("AB"):
            if cur[k] != prev[k]:
                ev.setdefault(s0 + t, {"START": [], "STOP": []})["START" if cur[k] else "STOP"].append(n)
        prev = cur
    out = []
    for s, d in sorted(ev.items()):
        T = mid + timedelta(minutes=15 * s)
        st = d["START"]
        for n in st:
            off = LEAD[n] + (1 if len(st) == 2 and n == "B" else 0)
            out.append((T - timedelta(minutes=off), n, "START", T))
        sp = d["STOP"]
        for n in sp:
            off = 1 if (len(sp) == 2 and n == "B") else 0
            out.append((T - timedelta(minutes=off), n, "STOP", T))
    out.sort(key=lambda x: x[0])
    return out


def send(text):
    data = urllib.parse.urlencode({"chat_id": os.environ["TELEGRAM_CHAT_ID"], "text": text}).encode()
    url = f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/sendMessage"
    urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=30).read()


def main():
    now = datetime.now(TZ); d0 = now.date()
    mid, prices = get_prices(d0)
    have_tm = len(prices) >= 192
    lvl = env("LEVEL"); live = lvl is not None
    state = json.load(open("plan_state.json")) if os.path.exists("plan_state.json") else {}
    if live:
        h0 = float(lvl); rate = float(env("RATE_MM_H", "90")) / 1000
        a0 = 1 if env("A_ON", "1") in ("1", "yes", "true") else 0
        b0 = 1 if env("B_ON", "0") in ("1", "yes", "true") else 0
        s0 = int((now - mid).total_seconds() // 900) + 1
        qin = (a0 + b0) * Q_T + rate * AREA / 3600
        h0 += rate * (s0 * 900 - (now - mid).total_seconds()) / 3600
        state.update(level=float(lvl), rate=rate, qin=qin)
    else:
        qin = state.get("qin", Q_T + 0.095 * AREA / 3600); h0 = 80.0; a0 = b0 = 1
        if not have_tm: print("tomorrow prices not published, nothing to do"); return
        s0 = 96
    if s0 >= len(prices) - 1: print("no prices left"); return
    r = solve(prices, s0, h0, a0, b0, qin)
    if r is None: print("infeasible"); return
    seq, tot = r
    cmds = commands(seq, s0, a0, b0, mid)
    cmds = [c for c in cmds if c[3] > now]
    cur = [f"{c[0]:%Y-%m-%d %H:%M} {c[1]} {c[2]} (producing {c[3]:%H:%M})" if c[2] == "START" else f"{c[0]:%Y-%m-%d %H:%M} {c[1]} {c[2]}" for c in cmds]
    prev = json.load(open("plan_last.json")) if os.path.exists("plan_last.json") else []
    nowkey = f"{now:%Y-%m-%d %H:%M}"
    first = nowkey if live else f"{(mid + timedelta(days=1)):%Y-%m-%d} 00:00"
    prev_future = [x for x in prev if x[:16] >= first]
    cur = [x for x in cur if x[:16] >= first]
    lines = []; last = None
    for x in cur:
        d = x[:10]
        if d != last: lines.append(f"{d[8:]}-{d[5:7]}:"); last = d
        lines.append(f"{x[11:]}")
    state_txt = f"A {'on' if a0 else 'off'}, B {'on' if b0 else 'off'}, level {h0:.2f}" if live else "price-only (no screenshot)"
    msg = f"PLAN {now:%d-%m %H:%M} Vilnius, COMMAND TIMES [{state_txt}]\n" + ("\n".join(lines) if lines else "no starts/stops: keep current state")
    print(msg); print("prev future:", prev_future); print("new:", cur)
    json.dump(state, open("plan_state.json", "w"))
    summ = os.environ.get("GITHUB_STEP_SUMMARY")
    if cur == prev_future and prev:
        note = "NO CHANGE in working plan: nothing sent to Telegram."
        print(note)
        if summ: open(summ, "a").write(note + "\n\n```\n" + msg + "\n```\n")
        return
    send(msg)
    json.dump(cur, open("plan_last.json", "w"))
    if summ: open(summ, "a").write("PLAN CHANGED, sent to Telegram.\n\n```\n" + msg + "\n```\n")


main()
