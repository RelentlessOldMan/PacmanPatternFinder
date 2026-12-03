"""late_cal.py --route F --levels 5,6,... --ps 0.01,0.02 [--games N] [--k 1] [--seed S] [--out F]: how often a route
clears a level when each turn is pressed k frames late (seg "4 k": the pre-turn is lost) with chance p, else on
time (held early). For each p and level: clears out of N games and the deaths by (ghost, move). Used to find the
lateness at which the 5-20 route starts failing, as a realistic bound for level 21 routes."""
import argparse, collections, json, random
from search import parse_seg, tokens
from worker import Worker

ap = argparse.ArgumentParser()
ap.add_argument("--route", required=True); ap.add_argument("--levels", required=True)
ap.add_argument("--ps", default="0.01,0.02,0.03,0.05,0.08,0.12"); ap.add_argument("--games", type=int, default=100)
ap.add_argument("--k", type=int, default=1); ap.add_argument("--seed", type=int, default=1)
ap.add_argument("--out", default="")
a = ap.parse_args()
R = tokens(json.load(open(a.route))["route"])
NAMES = "Blinky Pinky Inky Clyde".split()
w = Worker("emu", idle=True)


def killer():
    m = bytes.fromhex(w.cmd("mem 4D00 10").split()[1])
    d = [abs(m[g * 2 + 1] - m[9]) + abs(m[g * 2] - m[8]) for g in range(4)]
    return NAMES[d.index(min(d))]


res = {}
for lv in a.levels.split(","):
    w.cmd("newgame"); w.cmd(f"level {lv}"); w.cmd("msave s0")
    for p in map(float, a.ps.split(",")):
        rng = random.Random(a.seed * 1000 + int(lv)); ok, deaths = 0, collections.Counter()
        for g in range(a.games):
            w.cmd("mload s0 L"); held = "L"; dead = None
            for i, d in enumerate(R):
                k = a.k if d != held and rng.random() < p else 0
                s = parse_seg(w.cmd(f"seg {d} 4 {k}" if k else f"seg {d} E 0")); held = d
                if s["st"] not in ("ok", "clear"):
                    dead = f"{killer()}@{i + 1}"; break
                if s["st"] == "clear":
                    break
            if dead:
                deaths[dead] += 1
            else:
                ok += 1
        res[f"{lv} {p}"] = dict(level=int(lv), p=p, clears=ok, games=a.games, deaths=dict(deaths))
        print(f"level {lv} p {p}: {ok}/{a.games} clear  {dict(deaths.most_common(4))}", flush=True)
if a.out:
    json.dump(res, open(a.out, "w"), indent=1)
