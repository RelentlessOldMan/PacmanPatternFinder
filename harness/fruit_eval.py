"""fruit_eval.py ROUTES.json --hist a.json,b.json [--part i/n]: for each route ({"name": route} or a route_splice
candidate list), play it on time and on every lateness history (pacemu), and count per set the games that die before
eating the 2nd fruit and the games that die at all. Prints the on-time frames, the move each fruit is eaten on, and
the deaths by move. A history may be {"late": [...], "clock": [m, n]}: after move m the ghosts' scatter/chase clock
(0x4DC2) moves n frames (n<0: later turnarounds), as search.py's HIST_CLOCK; with "hv": true only
Left/Right -> Up/Down turns are late (an 8-way stick held on the diagonal), as search.py's HIST_HV."""
import argparse, collections, json
from search import parse_seg, tokens
from worker import Worker

ap = argparse.ArgumentParser()
ap.add_argument("routes"); ap.add_argument("--hist", required=True); ap.add_argument("--level", type=int, default=21)
a = ap.parse_args()
J = json.load(open(a.routes))
routes = J if isinstance(J, dict) else {f"cand{i}": c["route"] for i, c in enumerate(J)}
w = Worker("emu", idle=True); w.cmd("newgame"); w.cmd(f"level {a.level}"); w.cmd("msave s")


def play(R, h):
    ck = hv = None
    if isinstance(h, dict):
        h, ck, hv = h["late"], h.get("clock"), h.get("hv")
    w.cmd("mload s L"); held, fr, fruits, fm = "L", 0, 0, []
    for m, d in enumerate(R, 1):
        k = (h[m - 1] if h and m - 1 < len(h) else 0) if d != held else 0
        if hv and not (held in "LR" and d in "UD"): k = 0  # "hv": only Left/Right -> Up/Down turns run late
        s = parse_seg(w.cmd(f"seg {d} 4 {k}" if k else f"seg {d} E 0")); held = d; fr += s["fr"]
        if ck and s["st"] == "ok" and m == ck[0]:
            c = int.from_bytes(bytes.fromhex(w.cmd("mem 4DC2 2").split()[1]), "little") + ck[1]
            w.cmd(f"poke 4DC2 {c.to_bytes(2, 'little').hex()}")
        if s["fruits"]: fruits += s["fruits"]; fm.append(m)
        if s["st"] == "clear": return "clear", m, fr, fm
        if s["st"] != "ok": return "dead", m, fr, fm
    return "end", len(R), fr, fm


for name, r in routes.items():
    R = tokens(r)
    st, m, fr, fm = play(R, None)
    print(f"{name}: {len(R)} moves, on time {st} {fr} fr, fruits on moves {fm}", flush=True)
    for hf in a.hist.split(","):
        H = json.load(open(hf))[str(a.level)]
        pre = dead = 0; where = collections.Counter()
        for h in H:
            st, m, fr, f2 = play(R, h)
            if st != "clear":
                dead += 1; where[m // 10 * 10] += 1
                pre += len(f2) < 2
        print(f"   {hf}: dead before 2nd fruit {pre}/{len(H)}, dead at all {dead}/{len(H)}, deaths by move {dict(sorted(where.items()))}", flush=True)
