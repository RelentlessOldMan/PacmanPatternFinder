"""death_moves.py <hist.json> [--route F] [--level 5] [--min-ghost 8]: replay the route with each drifted history and
print where each one fails: the move, 'dead' or 'near' (a ghost within --min-ghost px, alive), and the nearest ghost."""
import argparse, collections, json, os
import maze
from search import parse_seg, rev_spots, tokens
from worker import Worker
ap = argparse.ArgumentParser(); ap.add_argument("hist")
ap.add_argument("--route", default="../best/L5-20_keep70_115.json"); ap.add_argument("--level", type=int, default=5)
ap.add_argument("--min-ghost", type=int, default=8)
a = ap.parse_args()
R = tokens(json.load(open(a.route))["route"]); H = json.load(open(a.hist))[str(a.level)]
w = Worker("emu", idle=True); w.cmd("newgame"); w.cmd(f"level {a.level}"); w.cmd("msave s")
NAMES = "Blinky Pinky Inky Clyde".split()
first_dead, first_near = collections.Counter(), collections.Counter()
SPOTS = {}  # x move index -> spot, from the on-time game: search.py turns every sim back where the on-time one does
for j, h in enumerate([[0]] + H):
    j -= 1
    w.cmd("mload s L"); held = "L"; near = None; tile, eaten = (13, 23), set()
    for i, d in enumerate(R):
        if d[0] == "x":  # a reverse (search.py --reverse-any), pushed h[i] frames late; as replay_route.play
            if j < 0:
                SPOTS[i] = {mv: (sp, wk) for mv, sp, wk in rev_spots(tile, held, eaten, True, 99)}[d]
            spot, walked = SPOTS[i]
            k = (h[i] if i < len(h) else 0) * (os.environ.get("DM_REVLAG", "1") == "1")
            p = w.cmd(f"reverse {maze.REV[held]} {spot[0]} {spot[1]}" + (f" {k}" if k else "")).split()
            if p[0] != "ok":
                s = dict(st=p[0], mind=0)
            else:
                eaten |= set(walked) & maze.DOTS; held = maze.REV[held]
                s = dict(st="clear" if int(p[3][5:]) >= 244 else "ok", mind=int(p[4][5:]))
                tile = tuple(map(int, p[2][5:].split(",")))  # (replay_route reloads for this tile; that runs a frame)
                if s["st"] == "ok":  # as search.py: save, then the next move loads it (mload marks seg's counters)
                    w.cmd("msave _rv"); w.cmd(f"mload _rv {held}")
        else:
            k = (h[i] if i < len(h) else 0) if d != held else 0
            node, path = maze.next_node(*tile, held)
            s = parse_seg(w.cmd(f"seg {d} 4 {k}" if k else f"seg {d} E 0"))
            eaten |= (set(path) | {s["tile"]}) & maze.DOTS; tile, held = s["tile"], d
        if j < 0:
            continue
        if os.environ.get("DM_TRACE"): print(f"TR {i + 1} {d} {tile} {w.cmd('peek').split()[1]}", flush=True)
        if near is None and s["mind"] < a.min_ghost:
            near = (i + 1, s["mind"])
        if s["st"] not in ("ok", "clear"):
            print(f"game {j}: DEAD at move {i + 1}; first near miss {near}"); first_dead[i + 1] += 1; break
    else:
        if j < 0:
            continue
        print(f"game {j}: alive; first near miss {near}")
    if near: first_near[near[0]] += 1
print("deaths by move:", sorted(first_dead.items()))
print("first near-miss (<%d px) by move:" % a.min_ghost, sorted(first_near.items()))
