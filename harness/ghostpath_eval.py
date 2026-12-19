"""ghostpath_eval.py ROUTE.json|route --hist H.json [--k 3] [--w 0] [--n 96]: plays a 21+ route on time and on each
lateness history, and at every move also from the on-time game with this move's press 1..k frames late. Per move it
prints the closest any of these cases' ghosts comes to any case's Pac-Man (emu_server "trace check": cross_ghost),
next to the plain closest ghost within the same game: where the cross figure is small, a ghost goes there in some
lateness case."""
import argparse, json
from search import parse_seg, tokens
from worker import Worker

ap = argparse.ArgumentParser(); ap.add_argument("route"); ap.add_argument("--hist", default="")
ap.add_argument("--k", type=int, default=3); ap.add_argument("--w", type=int, default=0)
ap.add_argument("--n", type=int, default=96); ap.add_argument("--level", type=int, default=21)
a = ap.parse_args()
R = tokens(json.load(open(a.route))["route"] if a.route.endswith(".json") else a.route)
H = json.load(open(a.hist))[str(a.level)][:a.n] if a.hist else []
w = Worker("emu", idle=True); w.cmd("newgame"); w.cmd(f"level {a.level}"); w.cmd("msave s0")
sims = [("s0", None)] + [(f"s0", h) for h in H]  # (state, history)
held = "L"; alive = [True] * len(sims); cur = ["s0"] * len(sims)
for m, d in enumerate(R, 1):
    w.cmd("trace on")
    own, dead = 999, 0
    for i, (st0, h) in enumerate(sims):
        if not alive[i]: continue
        hd, hv = (h["late"], h.get("hv")) if isinstance(h, dict) else (h, False)
        k = (hd[m - 1] if hd and m - 1 < len(hd) else 0) if d != held else 0
        if hv and not (held in "LR" and d in "UD"): k = 0
        w.cmd(f"mload {cur[i]} {held}")
        s = parse_seg(w.cmd(f"seg {d} 4 {k}" if k else f"seg {d} E 0"))
        if s["st"] not in ("ok", "clear"):
            alive[i] = False; dead += 1; continue
        if i == 0: own = s["mind"]
        cur[i] = f"m{m}_{i}"; w.cmd(f"msave {cur[i]}")
    if d != held:  # this move's press late, from the on-time game
        for k in range(1, a.k + 1):
            w.cmd(f"mload m{m - 1}_0 {held}" if m > 1 else f"mload s0 {held}")
            w.cmd(f"seg {d} 4 {k}")
    cx = w.cmd(f"trace check {a.w}").split()
    for i in range(len(sims)):  # free the previous move's states
        w.cmd(f"mdrop m{m - 1}_{i}") if m > 1 else None
    print(f"move {m:3d} {held}->{d}  on-time closest {own:3d}  across cases {cx[1]:>3} (clock {cx[2]})  dead {dead}  alive {sum(alive)}", flush=True)
    held = d
    if not alive[0]: break
