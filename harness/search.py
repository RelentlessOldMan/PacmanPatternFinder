"""Beam search for robust Pac-Man routes, using MAME as the simulator.

A route is the direction taken at each node (junction or corner), never reversing. Presses are
"early": made as soon as the previous node is passed. Measured in MAME, any press made at least
4px before the turn gives an identical game, so the only timing requirement is that each turn's
early-press window (passing previous node -> 4px before turn) is long enough: --minwin frames.

Every candidate move is run from each requested level's start state; a move survives only if
it survives on all of them, which is how one route gets shared across a group of levels.
"""
import re
import sys
import argparse
import collections
import copy
import itertools
import json
import os
import pickle
import queue
import random
import threading
import zlib
import health
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field, replace

import maze
import pillprobe
from worker import MAME, MAME_MEM, Worker, STATE_DIR
import worker as _worker


@dataclass
class Cand:
    route: list
    tile: tuple
    heading: str
    eaten: frozenset
    frames: int
    risk: float
    fruits: int  # min over levels
    sims: list
    segs: list
    score: float = 0.0
    after: int = -1  # moves played since the goal was reached (-1: not yet)
    ghosts: int = 0  # ghosts eaten, summing each move's lowest over the sims
    parent: "Cand" = field(default=None, repr=False, compare=False)  # --booey: redoes the parent's last move
    dropped: int = 0  # --drop-sims: jitter/history sims that died (or met a ghost) and were let go


# Savestates live in the RAM of the worker that made them (our patched MAME, mame-patches/) unless
# --no-ram: OWNER maps a state name to that worker's index. FILED is the states any worker can
# load: the level starts (files), and states whose bytes this process holds in SHARED (fetched with
# mget for a snapshot, the checkpoint or a job another worker took over; handed over with mset).
RAM = False
OWNER = {}
FILED = set()
SHARED = {}  # state name -> its memory slot's bytes, zlib-packed (~4.7x smaller: 8 beam snapshots fit in RAM)
RAM_CAP = 200000  # --ram-cap: past this many memory states, new states go to files (~8 KB each)


def load_state(w, name, held):
    if OWNER.get(name) == w.idx:
        return w.cmd(f"mload {name} {held}")
    if name in OWNER and name not in FILED:
        raise RuntimeError(f"state {name} is only in worker {OWNER[name]}'s memory, not {w.idx}'s")
    if name in SHARED:
        if getattr(w, "shared", None) != name:  # slot "_sh" holds the last shared state it was given
            r = w.cmd(f"mset _sh {zlib.decompress(SHARED[name]).hex()}")
            if r != "ok":
                raise RuntimeError(r)
            w.shared = name
        return w.cmd(f"mload _sh {held}")
    return w.cmd(f"load {name} {held}")


def save_state(w, name):
    if RAM and len(OWNER) < RAM_CAP:
        r = w.cmd(f"msave {name}")
        if r != "ok":
            raise RuntimeError(r)
        OWNER[name] = w.idx
    else:
        w.cmd(f"save {name}")
        FILED.add(name)


def owner_of(sims):
    """The worker whose memory holds (some of) these states, if they aren't all files."""
    owners = {OWNER[base(s)] for s in sims if base(s) in OWNER and base(s) not in FILED}
    assert len(owners) <= 1, owners  # a candidate's sims all come from one job, on one worker
    return owners.pop() if owners else None


COPY_SECONDS = [0.0]  # time spent fetching memory states into SHARED


def write_out(w, names):
    """Fetch the bytes of states held in this worker's memory into SHARED, so any worker can load them."""
    t = time.perf_counter()
    for n in names:
        if n not in FILED and OWNER.get(n) == w.idx:
            r = w.cmd(f"mget {n}")
            if not r.startswith("ok "):
                raise RuntimeError(r)
            SHARED[n] = zlib.compress(bytes.fromhex(r[3:]), 6)
            FILED.add(n)
    COPY_SECONDS[0] += time.perf_counter() - t


def forget(w, sims, keep=()):
    """Free this worker's memory copies of these sims' states (not those of `keep`)."""
    if RAM:
        ks = {base(s) for s in keep}
        names = [n for n in {base(s) for s in sims} - ks if OWNER.get(n) == w.idx and n not in FILED]
        for n in names:
            del OWNER[n]
        if names:
            drop(w, names)


def drop(w, names):
    for i in range(0, len(names), 200):
        w.cmd("mdrop " + " ".join(names[i:i + 200]))


class Pool:
    """Workers with job affinity: a job that needs states held in one worker's memory (need=) is
    queued for that worker; jobs whose states are all files go to a shared queue that any free
    worker takes from (after its own). place() decides which jobs to move off their worker."""

    def __init__(self, n, mame=MAME, idle=False):
        with ThreadPoolExecutor(n) as ex:
            self.workers = list(ex.map(lambda _: Worker(mame, idle), range(n)))
        for i, w in enumerate(self.workers):
            w.idx = i
        self.n = n
        self.cv = threading.Condition()
        self.own = [collections.deque() for _ in range(n)]
        self.urgent = [collections.deque() for _ in range(n)]
        self.shared = collections.deque()
        self.closed = False
        self.moved = 0
        self.busy = [0.0] * n  # seconds each worker spent running jobs
        self.done = 0  # jobs finished
        self.threads = [threading.Thread(target=self._loop, args=(w,), daemon=True) for w in self.workers]
        for t in self.threads:
            t.start()

    def _put(self, q, fn, args):
        fut = Future()
        with self.cv:
            q.append((fn, args, fut))
            self.cv.notify_all()
        return fut

    def submit(self, fn, *args, need=()):
        k = owner_of(need)
        return self._put(self.shared if k is None else self.own[k], fn, args)

    def on(self, k, fn, *args):
        """Run fn(worker k, *args) on worker k, ahead of its queued jobs."""
        return self._put(self.urgent[k], fn, args)

    def _loop(self, w):
        i = w.idx
        while True:
            with self.cv:
                while not (self.closed or self.urgent[i] or self.own[i] or self.shared):
                    self.cv.wait()
                if self.closed:
                    return
                fn, args, fut = (self.urgent[i] or self.own[i] or self.shared).popleft()
            if fut.set_running_or_notify_cancel():
                t = time.perf_counter()
                try:
                    fut.set_result(fn(w, *args))
                except BaseException as e:
                    fut.set_exception(e)
                self.busy[i] += time.perf_counter() - t
                self.done += 1

    def close(self):
        with self.cv:
            self.closed = True
            self.cv.notify_all()
        for t in self.threads:
            t.join()
        for w in self.workers:
            w.close()


def place(pool, needs):
    """Before submitting jobs (needs: each job's sims): keep each job with the worker holding its
    states up to an even share of the work (cost ~ number of sims), and write the states of the
    rest to files (each owner its own, in parallel, while the workers are idle) so any worker can
    take them from the shared queue."""
    cost = [len(n) for n in needs]
    cap = sum(cost) / pool.n
    load = [0] * pool.n
    moving = set()
    for i in sorted(range(len(needs)), key=lambda i: -cost[i]):
        k = owner_of(needs[i])
        if k is None:
            continue
        if load[k] == 0 or load[k] + cost[i] <= cap:
            load[k] += cost[i]
        else:
            moving.add(i)
    pool.moved += len(moving)
    write_out_all(pool, {base(s) for i in moving for s in needs[i]})


def write_out_all(pool, names):
    """Make sure these states exist as files (each owner writes its own, in parallel)."""
    by = {}
    for n in names:
        if n in OWNER and n not in FILED:
            by.setdefault(OWNER[n], []).append(n)
    for f in [pool.on(k, write_out, v) for k, v in by.items()]:
        f.result()


def free_ram(pool, keep):
    """Drop the memory copies of states outside `keep`."""
    by = {}
    for n, k in list(OWNER.items()):
        if n not in keep:
            del OWNER[n]
            by.setdefault(k, []).append(n)
    for f in [pool.on(k, drop, v) for k, v in by.items()]:
        f.result()


DEPTH = [0]  # the move the search is on, for the HEALTH lines
_ids = itertools.count()
_id_lock = threading.Lock()


# savestates of concurrent runs share STATE_DIR, so every name carries this run's prefix
RUN = f"r{os.getpid()}"


def new_name():
    with _id_lock:
        return f"{RUN}n{next(_ids)}"


def parse_seg(r):
    st, fr, mc, mr, mind, dots, tc, tr, win, fruits, lead, gone, *g = r.split()
    g = list(map(int, g))  # ghosts eaten, gmiss, sq (the tightest two-ghost squeeze, emu only; 999 = none),
    # bd (the closest blue ghost at the end, px), mindh (mind over ghosts not blue), bf (the farthest blue ghost); emu only
    ghosts, gmiss, sq, bd, mindh, bf, spread = (g + [0, 0, 999, 999, int(mind), 0, 999][len(g):])[:7]
    if ALL_GHOSTS and gmiss and st in ("ok", "clear"):
        st = "ghostmiss"  # --all-ghosts: an energizer ran out before all 4 ghosts were eaten
    return dict(st=st, ghosts=ghosts, fr=int(fr), node=(int(mc), int(mr)), mind=int(mind), dots=int(dots),
                tile=(int(tc), int(tr)), win=int(win), fruits=int(fruits), lead=int(lead), gone=int(gone), sq=sq,
                bd=bd, mindh=mindh, bf=bf, spread=spread)


BADLOADS = []
ALL_GHOSTS = False  # --all-ghosts
BUNCH_COST = 0  # --bunch-cost: score per tile to the farthest ghost at a move's end (energizers left, not blue)
BUNCH_ALWAYS = False  # --bunch-always: --bunch-cost also once the energizers are gone
BUNCH_FROM = 0  # --bunch-from: only from this frame (1 s levels: once the ghosts chase for good)
GHOST_PULL = 0  # --ghost-pull: score per tile to the closest blue ghost at a move's end
PILL_PROBE = 0  # --pill-probe: energizers within this many tiles are test-eaten at each move's end (emu only)
PROBE_COST = 0.0  # --probe-cost: score per tile the best probed energizer's ghost tour runs past its blue time
BLUE_BOUND = False  # --blue-bound: drop a move that ends with blue ghosts that can't all be reached in time


def base(sim):
    """Savestate name of a sim: strips the late marker "*" and the jitter seed "~s"."""
    return sim.split("~")[0].split("@")[0].rstrip("*")


def jitter_lag(sim, depth, corner):
    """A jitter sim ("name~seed") presses every turn a fixed pseudo-random number of frames late,
    the same ranges validate.py uses, so the search tests the timings the validator will.
    "name~fK" presses every turn exactly K frames late (a consistently late player)."""
    tag = sim.split("~")[1]
    if tag.startswith("f"):
        return int(tag[1:])
    if tag.startswith("h"):
        hist = HISTORIES[tag]
        return hist[depth] if depth < len(hist) else 0
    seed = int(tag)
    return random.Random(seed * 7919 + depth).randint(0, JITTER_CORNER if corner else JITTER)


RAMP_CAP = 45  # --ramp-sims: most frames one corner press may be late
RAMP_FREE = 4  # about how many frames of a late corner press cost nothing (Pac-Man may turn up to 4 px early)


def ramp_tag(sim):
    """A ramp sim "name~r<rate>_<cushion>_<behind>_<li>" (--ramp-sims): a player who keeps falling behind, to be
    cushion + rate * move frames late at every move; behind = frames it is behind the on-time game of level index li
    (measured, not the sum of its late presses: the first frames of a late corner press cost nothing)."""
    rate, cush, behind, li = sim.split("~")[1][1:].split("_")
    return float(rate), float(cush), int(behind), int(li)


def ramp_lag(sim, depth, corner):
    """A ramp sim catches up on its lateness at corner turns, where a late press only makes Pac-Man wait at
    the wall (at a junction it would miss the turn)."""
    rate, cush, behind, _ = ramp_tag(sim)
    need = round(cush + rate * (depth + 1) - behind)
    return max(0, min(RAMP_CAP, need + RAMP_FREE)) if corner and need > 0 else 0


def stepped_lag(lag):
    """Saving the state at the end of a move costs one emulated frame, so a sim that is reloaded for
    every move starts each move one frame later than straight-through play (validate.py, a human).
    Press one frame sooner to make "k frames late" mean the same thing in both."""
    return max(0, lag - 1)


def run_child(w, sims, held, opt, minwin, route=(), expect=None, corner=False, pills=()):
    """Run one move on every sim; stop at the first failure.

    Returns (status, sims, results); on failure (status, index of the failing sim, None). The
    first len(sims0) sims are always the per-level on-time sims, in level order.

    A sim name "name~seed" is a jitter sim (see jitter_lag); `corner` says whether this move's
    node is a corner, and len(route) is the move number.

    A sim name ending in "*" is a "late player" variant: it presses every corner turn `minwin`
    frames after passing the previous node, so at a tight corner Pac-Man pauses against the wall
    first. When an on-time sim takes a corner whose window is shorter than `minwin`, a late variant
    is spawned from it; from then on the route has to survive both.
    """
    if BRANCH:
        return run_child_branch(w, sims, held, opt, minwin, route, expect)
    out, res, spawned = [], [], []

    def fail(st, i):  # free the states this move saved
        if GHOST_PATHS:
            w.cmd("trace check 0")  # (turns tracing off)
        if out or spawned:
            forget(w, out + spawned)
        return st, i, None
    if GHOST_PATHS:
        w.cmd("trace on")
    for i, sim in enumerate(sims):
        late = sim.endswith("*")
        jit = "~" in sim
        name0 = base(sim)
        got = load_state(w, name0, held)
        if expect and got != expect:
            BADLOADS.append((sim, "".join(route), expect, got, load_state(w, name0, held)))
            return fail("badload", i)
        lag = 0
        ramp = jit and sim.split("~")[1].startswith("r")
        if opt != held:
            lag = (minwin if late else ramp_lag(sim, len(route), corner) if ramp
                   else jitter_lag(sim, len(route), corner) if jit else 0)
            if jit and sim.split("~")[1] in HIST_HV and not (held in "LR" and opt[0] in "UD"):
                lag = 0
        if len(opt) > 1:  # --booey's "R4": R pressed 4 frames late (run_booey)
            r = parse_seg(w.cmd(f"seg {opt[0]} 4 {opt[1:]}"))
        elif LATE_REL and lag:  # k frames after the last press that still corners cleanly
            r = parse_seg(w.cmd(f"seg {opt} 4 {lag}"))
        else:
            r = parse_seg(w.cmd(f"seg {opt} E {stepped_lag(lag)}"))
        ck = HIST_CLOCK.get(sim.split("~")[1]) if jit else None
        if ck and r["st"] == "ok" and len(route) + 1 == ck[0]:
            c = int.from_bytes(bytes.fromhex(w.cmd("mem 4DC2 2").split()[1]), "little") + ck[1]
            w.cmd(f"poke 4DC2 {c.to_bytes(2, 'little').hex()}")
        if ramp and r["st"] in ("ok", "clear") and r["mind"] < RAMP_MIN_GHOST:
            return fail("ramp", i)  # --ramp-sims are never let go: the margin is a hard rule
        if jit and not ramp and DROP_SIMS and (r["st"] not in ("ok", "clear")
                                  or (len(route) + 1 > MIN_GHOST_FROM and r["mind"] < MIN_GHOST)):
            continue  # --drop-sims: let this sloppy game go (make_child counts it)
        if SQUEEZE and r["st"] in ("ok", "clear") and len(route) + 1 > SQUEEZE_FROM and r["sq"] < SQUEEZE:
            return fail("squeeze", i)  # --squeeze: two ghosts closing in from opposite sides
        if r["st"] not in ("ok", "clear"):
            if r["st"] == "stuck":
                print(f"STUCK route={''.join(route)}+{opt} {r}", flush=True)
            return fail(r["st"], i)
        # a late press at a corner only makes Pac-Man pause there; at a junction it sends him the
        # wrong way, so junctions get the full window and corners a shorter one
        corner = len(maze.exits(*r["node"])) == 2
        if not late and not jit and opt != held and r["win"] < (CORNER_MINWIN if corner else minwin):
            return fail("shortwin", i)
        if BLUE_BOUND and not late and not jit and r["st"] == "ok" and r["bd"] < 999:
            b = w.cmd("pblue")  # --blue-bound: these blue ghosts can't all be caught in the blue time left
            if b.startswith("ok ") and pillprobe.doomed(json.loads(b[3:])):
                return fail("bluebound", i)
        name = new_name()
        save_state(w, name)
        if PILL_PROBE and i == 0 and pills and r["st"] == "ok" and r["bd"] >= 999:
            b = w.cmd(f"pprobe {opt[0]} {PILL_PROBE} " + " ".join(f"{pc},{pr}" for pc, pr in pills))
            if b.startswith("ok "):
                r = dict(r, probe=json.loads(b[3:]))
        if ramp:  # the on-time sims come first, one per level in level order, and are never dropped
            rate, cush, behind, li = ramp_tag(sim)
            tag = f"~r{rate:g}_{cush:g}_{behind + r['fr'] - res[li]['fr']}_{li}"
        else:
            tag = sim[sim.index("~"):] if jit else ""
        out.append(name + ("*" if late else "") + tag)
        res.append(r)
        if not late and not jit and corner and opt != held and r["win"] < minwin and LATE_VARIANTS:
            load_state(w, name0, held)
            rl = parse_seg(w.cmd(f"seg {opt} E {stepped_lag(minwin)}"))
            if rl["st"] not in ("ok", "clear"):
                return fail("late-" + rl["st"], i)
            lname = new_name()
            save_state(w, lname)
            spawned.append(lname + "*")
            res.append(rl)
    if GHOST_PATHS:  # --ghost-paths: this move's press also 1..K frames late from each on-time game, then no ghost of
        px, k, cw = GHOST_PATHS  # any case may come within px of Pac-Man of any case (emu_server cross_ghost)
        if opt != held and len(route) + 1 > MIN_GHOST_FROM:
            for sim in sims:
                if not sim.endswith("*") and "~" not in sim:
                    for lag in range(1, k + 1):
                        load_state(w, base(sim), held); w.cmd(f"seg {opt} 4 {lag}")
        d = int(w.cmd(f"trace check {cw}").split()[1])
        if len(route) + 1 > MIN_GHOST_FROM and d < px:
            forget(w, out + spawned)
            return "ghostpath", 0, None
        for r in res:
            r["gpath"] = d
    return ("clear" if all(r["st"] == "clear" for r in res) else "ok"), out + spawned, res


REVERSE = False  # --reverse: "x" moves (turn back mid-corridor) are allowed
START = (13, 23)  # Pac-Man's start tile (heading L)
REVERSE_ANY = False  # --reverse-any: also "x<i>": turn back on any uneaten dot ahead (path index i)


def tokens(route):
    """A route string or list as moves: "L", "x", "x3", "R4" (--booey: R pressed 4 frames late), ..."""
    return re.findall(r"x\d*|[LRUD]\d*", route) if isinstance(route, str) else list(route)


def rev_spots(tile, heading, eaten, any_dot=False, any_tile=0):
    """The turn-back moves from here: [(move, spot, tiles walked)]. "x" (rev_spot); with any_dot also
    "x<i>": turn back on path[i], any uneaten dot before the next node (the rest is left for later), and
    "x0" as the first move: turn right on the start tile (David Race's openings go right at once)."""
    out = []
    if any_dot and ((not eaten and tile == START and heading == "L") or (eaten and any_tile >= 99)):
        out.append(("x0", tile, [tile]))  # (any_tile 99: a --prefix turning back where it stands, e.g. from a booeywalk)
    rv = rev_spot(tile, heading, eaten)
    if rv:
        out.append(("x",) + rv)
    if any_dot:
        node, path = maze.next_node(*tile, heading)
        for i, t in enumerate(path):
            if i and t != node and not (rv and t == rv[0]) and (
                    (t in maze.DOTS and t not in eaten) or i <= any_tile):  # any_tile: --pill-hunt's empty corridors
                out.append((f"x{i}", t, path[:i + 1]))
    return out


def rev_spot(tile, heading, eaten):
    """--reverse: where an "x" move turns back: on the last uneaten dot before the next node, when
    every tile from there to the node is already eaten. Returns (spot, tiles walked) or None."""
    node, path = maze.next_node(*tile, heading)
    left = [i for i, t in enumerate(path) if t in maze.DOTS and t not in eaten]
    if not left or path[left[-1]] == node:
        return None
    return path[left[-1]], path[:left[-1] + 1]


def run_rev(w, sims, held, spot, expect=None, depth=None):
    """An "x" move on every sim: keep going to `spot`, then push the opposite way (server "reverse").
    Returns like run_child; ghosts / ghostmiss as seg (emu_server's reverse; MAME's server.lua reports none)."""
    out, res = [], []
    for i, sim in enumerate(sims):
        got = load_state(w, base(sim), held)
        if expect and got != expect:
            BADLOADS.append((sim, "x", expect, got, None))
            forget(w, out)
            return "badload", i, None
        f0 = int(w.cmd("peek").split()[1][2:])
        lag = 0  # a late game pushes the reverse late too (its lag at this move, as run_child; depth None: on time)
        if depth is not None and "~" in sim and not sim.split("~")[1].startswith("r"):
            lag = jitter_lag(sim, depth, False)
        p = w.cmd(f"reverse {maze.REV[held]} {spot[0]} {spot[1]}" + (f" {lag}" if lag else "")).split()
        if p[0] != "ok":
            forget(w, out)
            return p[0], i, None
        tc, tr = map(int, p[2][5:].split(","))
        dots, mind, fruits, gone = int(p[3][5:]), int(p[4][5:]), int(p[5][7:]), int(p[6][5:])
        ghosts, gmiss = (int(p[7][7:]), int(p[8][6:])) if len(p) > 8 else (0, 0)
        bd, mindh = (int(p[9][3:]), int(p[10][6:])) if len(p) > 10 else (999, mind)
        bf = int(p[11][3:]) if len(p) > 11 else 0
        if ALL_GHOSTS and gmiss:
            forget(w, out)
            return "ghostmiss", i, None
        res.append(dict(st="clear" if dots >= 244 else "ok", ghosts=ghosts, fr=int(p[1][2:]) - f0, node=spot, mind=mind,
                        dots=dots, tile=(tc, tr), win=99, fruits=fruits, lead=0, gone=gone, bd=bd, mindh=mindh, bf=bf))
        name = new_name()
        save_state(w, name)
        # keep the sim's late flag and ~tag, as run_child does (without them a late sim plays on time after a reverse)
        out.append(name + ("*" if sim.split("~")[0].endswith("*") else "") + (sim[sim.index("~"):] if "~" in sim else ""))
        if res[-1]["st"] == "ok":  # the tile as the next move's load sees it (its frame can cross a tile edge)
            g = load_state(w, name, maze.REV[held]).split()
            res[-1]["tile"] = (int(g[1]), int(g[2]))
    return ("clear" if all(r["st"] == "clear" for r in res) else "ok"), out, res


BOOEY = 0  # --booey K: a move that dies is retried after redoing the move before it up to K frames late
BOOEY_DEPTH = 1  # --booey-depth: also redo the move 2 (.. N) before it late


def ancestors(c, n):
    """c's parent, grandparent, .. (up to n)."""
    out = []
    while c.parent is not None and len(out) < n:
        c = c.parent
        out.append(c)
    return out


def run_booey(w, sims, held, prev, rest, expect=None):
    """--booey: Pac-Man died on the last of `rest`, the moves after `prev`. Redo `prev` pressed k = 1..BOOEY frames
    late (seg "4 k": k frames after he is within 4 px of the node; at a corner he waits at the wall), which moves
    him a few pixels against the ghosts, then `rest` on time: a head-on ghost that killed him can swap tiles with
    him in one frame (a booey: no collision), or be dodged. The first k that survives wins.
    Returns (status, k, [[state] per move], [[result] per move]), or (status, 0, None, None)."""
    (sim,) = sims  # one on-time sim (--no-late, one level)
    for k in range(1, BOOEY + 1):
        got = load_state(w, base(sim), held)
        if expect and got != expect:
            BADLOADS.append((sim, "booey", expect, got, None))
            return "badload", 0, None, None
        a = parse_seg(w.cmd(f"seg {prev} 4 {k}"))
        if a["st"] != "ok":
            return "booey-" + a["st"], 0, None, None  # missed the turn (or died first): later presses do too
        names, results, h = [new_name()], [a], prev
        save_state(w, names[0])
        for m in rest:
            load_state(w, names[-1], h)  # (as the next move of a search would)
            b = parse_seg(w.cmd(f"seg {m} E 0"))
            if b["st"] not in ("ok", "clear"):
                break
            names.append(new_name())
            save_state(w, names[-1])
            results.append(b)
            h = m
        else:
            return results[-1]["st"], k, [[n] for n in names], [[r] for r in results]
        forget(w, names)
    return "booey-dead", 0, None, None


def run_child_branch(w, sims, held, opt, minwin, route=(), expect=None):
    """--branch N: at a turn, every sim splits into one per press 0..N frames late (counted from the
    last clean-cornering point); children that leave the game in an identical state (RAM hash) merge.
    Each level keeps its on-time sim (the first len(SIMS0) sims, in level order) plus others
    ("name@<level index>.<late presses so far>.<fruits so far>"; the on-time sims carry the same
    suffix). Fruits are counted per sim because variants eat a fruit on different moves: the
    candidate's fruit count is the lowest total over its sims, not a sum of per-move minimums.
    Without --late-budget, at most BRANCH_CAP others per level, a random sample (not exhaustive).
    With --late-budget K, a sim that has used K late presses only plays on time, merges keep the
    fewest late presses, and nothing is sampled: every combination of up to K late presses per
    level is followed exactly. More than BRANCH_CAP others in a level rejects the move ("toomany")."""
    n0 = len(SIMS0)
    main, extra, res, seen = [None] * n0, {}, [], {}
    unused = []  # states segb saved that merged away
    made = []  # states saved for this move, freed again if the move fails

    def fail(st, i):
        if made or unused:
            forget(w, made + unused)
        return st, i, None
    for i, sim in enumerate(sims):
        lv, used, fr = map(int, sim.split("@")[1].split(".")) if "@" in sim else (i, 0, 0)
        lags = range(BRANCH + 1) if opt != held and used < LATE_BUDGET else [0]
        batch = {}
        for k in lags:
            if not batch:  # segb, once run, has played every late press
                got = load_state(w, base(sim), held)
                if expect and got != expect:
                    BADLOADS.append((sim, "".join(route), expect, got, load_state(w, base(sim), held)))
                    return fail("badload", i)
            if k == 1 and RAM and len(OWNER) + BRANCH < RAM_CAP:
                # the late presses share every frame up to the press: one segb plays them
                names = [new_name() for _ in range(BRANCH)]
                for j, line in enumerate(w.cmd(f"segb {opt} 4 " + " ".join(names)).split(" | ")):
                    parts = line.rsplit(" ", 1)
                    batch[j + 1] = (names[j], parts[0], parts[1])
                    OWNER[names[j]] = w.idx
                unused += names
            if k in batch:
                name, line, h = batch[k]
                r = parse_seg(line)
            else:
                name, h = None, None
                r = parse_seg(w.cmd(f"seg {opt} 4 {k}" if k else f"seg {opt} E 0"))
            if SQUEEZE and r["st"] in ("ok", "clear") and len(route) + 1 > SQUEEZE_FROM and r["sq"] < SQUEEZE:
                return fail("squeeze", i)
            if r["st"] not in ("ok", "clear"):
                return fail(r["st"], i)
            r["fruits"] += fr  # running total for this sim
            if r["gone"] - r["fruits"] > 2 - NEED_FRUITS or (FIRST_FRUIT and r["gone"] and not r["fruits"]):
                return fail("fruitless", i)  # a fruit it needed came and went uneaten
            on_time = i < n0 and k == 0
            if on_time and opt != held:
                corner = len(maze.exits(*r["node"])) == 2
                if r["win"] < (CORNER_MINWIN if corner else minwin):
                    return fail("shortwin", i)
            if h is None:
                h = w.cmd("hash").split()[1]
            late = used + (k > 0)
            key = (lv, h)
            if key in seen and not on_time:
                if seen[key] is not None and late < extra[lv][seen[key]][1]:
                    extra[lv][seen[key]][1] = late
                continue
            if name is None:
                name = new_name()
                save_state(w, name)
            else:
                unused.remove(name)
            made.append(name)
            res.append(r)
            if on_time:
                main[i] = f"{name}@{lv}.0.{r['fruits']}"
                seen[key] = None
            else:
                seen[key] = len(extra.setdefault(lv, []))
                extra[lv].append([name, late, r["fruits"]])
    if unused:
        forget(w, unused)
    if LATE_BUDGET < 10**9:
        if any(len(v) > BRANCH_CAP for v in extra.values()):
            return fail("toomany", 0)
        kept = [f"{n}@{lv}.{late}.{f}" for lv, v in sorted(extra.items()) for n, late, f in v]
    else:
        rng = random.Random("".join(route) + opt)
        kept = [f"{n}@{lv}.0.{f}" for lv, v in sorted(extra.items())
                for n, _, f in (v if len(v) <= BRANCH_CAP else rng.sample(v, BRANCH_CAP))]
    return ("clear" if all(r["st"] == "clear" for r in res) else "ok"), main + kept, res


CLUSTER_COST = 40
GAP_COST = 0  # --gap-cost: score penalty per empty tile needed to walk between the groups of dots left
CORNER_MINWIN = 8
LATE_VARIANTS = True
TURN_COST = 0.0
EMPTY_COST = 0.0  # --empty-cost
JITTER, JITTER_CORNER = 8, 10
HISTORIES = {}  # "h<level>_<j>" -> per-move lateness, from exhaust.py --dump
GHOST_PATHS = None  # --ghost-paths: (px, late frames, clock window)
HIST_HV = set()  # history tags whose lateness only hits Left/Right -> Up/Down turns (an 8-way stick on the diagonal)
HIST_CLOCK = {}  # "h<level>_<j>" -> (move, n): after that move, move the ghosts' scatter/chase clock (0x4DC2) n frames
# (n<0: their turnarounds come later; the work machine's ghosts, 2026-12-18). Hist entries {"late": [...], "clock": [m, n]}
BRANCH, BRANCH_CAP = 0, 0
LATE_BUDGET = 10**9  # --late-budget: late presses per level that --branch follows exactly
DROP_SIMS, DROP_COST = 0, 300.0  # --drop-sims, --drop-cost
RAMP_MIN_GHOST = 8  # --ramp-min-ghost
SQUEEZE, SQUEEZE_FROM = 0, 0  # --squeeze, --squeeze-from (emu/seg.h squeeze(); needs a pacemu.dll with that field)
MIN_GHOST, MIN_GHOST_FROM = 0, 0  # --min-ghost, --min-ghost-from (run_child drops sims by them with --drop-sims)
LATE_REL = False  # --late-rel: jitter/fixed sims count lateness from the turn, not the previous junction
GOAL = maze.DOTS  # --leave-pockets: every dot but the energizer pockets, which are never entered
AVOID = frozenset()


NEED_FRUITS = 0  # --need-fruits (of the level's 2): --branch drops a move as soon as one is missed
FIRST_FRUIT = False  # --first-fruit: also drop a move as soon as the first fruit is missed
SAFE_AFTER = 0  # --safe-after: moves every sim must survive past the goal before it counts


def done(c):
    return GOAL <= c.eaten


def finished(c):
    """The goal is reached and every sim has lived SAFE_AFTER more moves (not just reached it with
    a ghost about to land on Pac-Man)."""
    return c.after >= SAFE_AFTER


def allowed(c, node, opt):
    """Never reverse; stay out of the pockets until the goal is reached."""
    return opt != maze.REV[c.heading] and (c.after >= 0 or maze.step(*node, opt) not in AVOID)


FRUIT_TILE = (13, 17)
FRUIT_PULL = 0.0  # --fruit-pull: score per tile of distance to an uneaten fruit that is out


GUIDE = []  # --guide: the dots in the order a guide walk (floor.py, ghost-free) first eats them
GUIDE_SETS = []  # GUIDE_SETS[n]: its first n dots
GUIDE_COST = 0.0  # --guide-cost: per eaten dot outside the guide's first len(eaten) + GUIDE_SLACK
GUIDE_SLACK = 0  # --guide-slack
GUIDE_UNTIL = 0  # --guide-until: follow the guide only for this many dots (0: all)


def load_guide(spec):
    """--guide FILE[:i]: walk i (default: the best) of a floor.py result."""
    f, _, i = spec.partition(":")
    r = json.load(open(f))
    walk = r["walks"][int(i)]["walk"] if i else r["walk"]
    order = []
    for t in map(tuple, walk):
        if t in maze.DOTS and t not in order:
            order.append(t)
    GUIDE[:] = order
    GUIDE_SETS[:] = [frozenset(order[:n]) for n in range(len(order) + 1)]


def score(c):
    left = GOAL - c.eaten
    if GUIDE and not (GUIDE_UNTIL and len(c.eaten) >= GUIDE_UNTIL):
        # --guide: head for the guide's next dot, and pay for every dot eaten out of its order
        nxt = next((t for t in GUIDE if t not in c.eaten), None)
        near = maze.bfs_dist(c.tile, {nxt}) if nxt else 0
        off = len(c.eaten - GUIDE_SETS[min(len(c.eaten) + GUIDE_SLACK, len(GUIDE))]) * GUIDE_COST
    else:
        near, off = maze.bfs_dist(c.tile, left), 0
    # a fruit is out once its dot count (70, 170) is reached until eaten (one that left uneaten is pruned: --need-fruits)
    out = (len(c.eaten) >= 70 and c.fruits < 1) or (len(c.eaten) >= 170 and c.fruits < 2)
    pull = FRUIT_PULL * maze.bfs_dist(c.tile, {FRUIT_TILE}) if FRUIT_PULL and out else 0
    # each stranded pocket of dots costs a long trip back later (with a faster red ghost)
    return (len(c.eaten) * 10 - c.frames * FRAME_COST - near * 6 - c.risk * 2 + c.fruits * 400
            + c.ghosts * 300 * ALL_GHOSTS - pull - (GHOST_PULL * getattr(c, "bd", 999) / 8 if getattr(c, "bd", 999) < 999 else 0) - (BUNCH_COST * min(getattr(c, "spread", 0), 240) / 8
                if BUNCH_COST and c.frames >= BUNCH_FROM and (BUNCH_ALWAYS or maze.ENERGIZERS - c.eaten) and getattr(c, "bd", 999) >= 999 else 0) - off - (PROBE_COST * c.pshort / 8 if PROBE_COST and getattr(c, "pshort", None) is not None else 0) - maze.clusters(left) * CLUSTER_COST - n_turns(c) * TURN_COST - sum(sg.get("empty", 0) for sg in c.segs) * EMPTY_COST - (maze.gaps(left) * GAP_COST if GAP_COST else 0))


def n_turns(c):
    return sum(s["turn"] for s in c.segs)


def solution_cost(c):
    """Which of two clearing routes is better: faster, and (with --turn-cost) fewer turns."""
    return c.frames * FRAME_COST + n_turns(c) * TURN_COST


FRAME_COST = 0.25  # --frame-cost
SCORE_NOISE, SEED = 0.0, 1  # --score-noise, --seed
SUBDIR = "pacman"  # where this run's workers keep savestate files under STATE_DIR (emu: "emu")


def clean_orphans(sub):
    """Delete savestate files left by runs that are no longer running (killed searches never clean up after
    themselves; a million leftovers made later runs hang)."""
    import csv, subprocess
    alive = {int(r[1]) for r in csv.reader(subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True,
                                                          text=True).stdout.splitlines()) if len(r) > 1} if os.name == "nt" else None
    n = 0
    with os.scandir(STATE_DIR / sub) as it:
        for e in it:
            m = re.match(r"r(\d+)(n|start)", e.name)
            if m and alive is not None and int(m.group(1)) not in alive:
                try:
                    os.unlink(e.path); n += 1
                except OSError:
                    pass
    if n:
        print(f"clean_orphans: deleted {n} savestate files of dead runs", flush=True)


def cleanup(keep, pattern="n*"):
    names = {base(k) for k in keep}
    for n in [n for n in SHARED if n not in names]:
        del SHARED[n]
        FILED.discard(n)
    keep = {f"{n}.sta" for n in names}
    for f in (STATE_DIR / SUBDIR).glob(f"{RUN}{pattern}.sta"):
        if f.name not in keep:
            try:
                f.unlink()
                FILED.discard(f.stem)
            except OSError:
                pass


START_AT = None  # --start-walk: (tile, heading, dots eaten, frames, fruits, ghosts) of the start state


def start_walk(spec, levels):
    """--start-walk WALK.json:K: play a booeywalk result (a walk + late presses, e.g. race_bw's on David Race's walk)
    to the first frame on walk index K and start the search there; returns the saved state's name."""
    global START_AT
    import booeywalk as B
    path, k = spec.rsplit(":", 1); k = int(k); W = json.load(open(path))
    assert len(levels) == 1, "--start-walk: one level"
    B.LEVEL = levels[0]; B.init(W["walk"])
    seen, ix, g, last, fruit = set(), [0], [0], [None], [0, False]

    class At(Exception):
        pass

    def hook(fr):
        t = B.srv.tile(); seen.add(t)
        while ix[0] + 1 < len(B.P) and B.P[ix[0] + 1] == t: ix[0] += 1
        v = B.srv.score(); d = v - last[0] if last[0] is not None else 0; last[0] = v
        if 200 <= d < 2000 and d - d % 200 in (200, 400, 800, 1600): g[0] += 1
        up = B.srv.rd(0x4DD2) != 0
        if fruit[1] and not up and d >= 100: fruit[0] += 1
        fruit[1] = up
        if ix[0] >= k: raise At(fr)
    try:
        st = B.play(W["late"], hook=hook)
        sys.exit(f"--start-walk: walk index {k} not reached ({st})")
    except At as e:
        fr = e.args[0]
    name = f"{RUN}startwalk_L{levels[0]}"
    B.srv.handle(f"save {name}"); FILED.add(name)
    eaten = frozenset(seen & maze.DOTS)
    assert len(eaten) == B.srv.dots(), (len(eaten), B.srv.dots())
    h = B.DIRS[k - 1]
    START_AT = (B.P[k], h, eaten, fr, fruit[0], g[0])
    print(f"start-walk {path} index {k}: {B.P[k]} heading {h}, frame {fr}, {len(eaten)} dots, {g[0]} ghosts, "
          f"{fruit[0]} fruits", flush=True)
    return name


def make_starts(pool, levels):
    def mk(w, lv):
        w.cmd("newgame"); w.cmd(f"level {lv}"); w.cmd(f"save {RUN}start_L{lv}")
        if os.environ.get("PACMAN_HOLD") == "R":  # R held through READY (David Race): start once Pac-Man heads right;
            w.cmd(f"load {RUN}start_L{lv} R"); n = 2  # frames here don't count (add n to the RESULT frames)
            while " dir=0 " not in w.cmd("peek"):
                w.cmd("wait 1"); n += 1
            w.cmd(f"save {RUN}start_L{lv}"); n += 1
            return w.cmd("peek") + f" hold=R +{n}fr"
        return w.cmd("peek")
    for lv in levels:
        print("start", lv, pool.submit(mk, lv).result())
    FILED.update(f"{RUN}start_L{lv}" for lv in levels)
    return [f"{RUN}start_L{lv}" for lv in levels]


def make_child(c, path, opt, sims, res):
    r0 = res[0]
    ch = Cand(c.route + [opt], r0["tile"], maze.REV[c.heading] if opt[0] == "x" else opt[0],
              c.eaten | (frozenset(path) & maze.DOTS) | (frozenset([r0["tile"]]) & maze.DOTS),
              c.frames + max(r["fr"] for r in res) + 1,  # + the frame the move's state load runs
              c.risk + max(0, 24 - min(r["mindh" if ALL_GHOSTS else "mind"] for r in res)),  # (blue ghosts aren't a risk)
              min(r["fruits"] for r in res) if BRANCH else c.fruits + min(r["fruits"] for r in res), sims,
              c.segs + [dict(node=r0["node"], dir=opt, turn=opt[0] != c.heading,
                             win=min(r["win"] for r in res), mind=min(r["mind"] for r in res),
                             frames=r0["fr"])])
    ch.segs[-1]["empty"] = len(ch.eaten) == len(c.eaten)  # --empty-cost: a move that eats no dot
    ch.ghosts = c.ghosts + min(r["ghosts"] for r in res)
    ch.spread = max(r.get("spread", 999) for r in res)  # the farthest ghost at the end: how bunched the four are
    ch.bd = max(r.get("bd", 999) for r in res)  # the closest blue ghost at the end (the farthest over the sims)
    ch.dropped = c.dropped + max(0, len(c.sims) - len(sims))
    # dots left as this move eats the last energizer (None: it doesn't); see --last-pill-left
    # --pill-gate: the farthest blue ghost at the end of a move that eats an energizer (0: it doesn't eat one)
    ch.pill_far = max(r.get("bf", 0) for r in res) if (maze.ENERGIZERS & ch.eaten) - c.eaten else 0
    ch.ate_pill = bool((maze.ENERGIZERS & ch.eaten) - c.eaten)
    ch.pill_left = len(GOAL - ch.eaten) if (maze.ENERGIZERS - c.eaten) and not (maze.ENERGIZERS - ch.eaten) else None
    ch.parent = c if BOOEY else None
    ch.pshort = pillprobe.shortfall(res[0]["probe"]) if "probe" in res[0] else None  # --pill-probe
    ch.after = c.after + 1 if c.after >= 0 else (0 if done(ch) else -1)
    # --score-noise: a fixed (per --seed and route) random nudge, so restarts explore
    noise = random.Random(f"{SEED} {''.join(ch.route)}").uniform(0, SCORE_NOISE) if SCORE_NOISE else 0
    ch.score = score(ch) - ch.dropped * DROP_COST + noise + (100000 + 1000 * ch.after if ch.after >= 0 else 0)
    return ch


def plan_moves(tile, heading, left, rng, k=3, cap=80):
    """A complete cleanup route through every dot in `left`: repeatedly head for one of the k
    nearest moves that eats something (random pick, so each call gives a different order)."""
    import heapq
    left, moves = set(left), []
    while left and len(moves) < cap:
        # Dijkstra over (tile, heading) by tiles walked, never reversing
        pq, seen, goals, tie = [(0, 0, tile, heading, ())], set(), [], itertools.count(1)
        while pq and len(goals) < k:
            dist, _, t, h, ms = heapq.heappop(pq)
            if (t, h) in seen or len(ms) > 25:
                continue
            seen.add((t, h))
            node, path = maze.next_node(*t, h)
            for opt in maze.exits(*node):
                nt = maze.step(*node, opt)
                if opt == maze.REV[h] or nt in AVOID:
                    continue
                walked = set(path) | {nt}
                if walked & left:
                    goals.append((ms + (opt,), nt, opt))
                else:
                    heapq.heappush(pq, (dist + len(path), next(tie), nt, opt, ms + (opt,)))
        if not goals:
            return None
        ms, _, _ = rng.choice(goals)
        for opt in ms:  # walk the chosen moves, eating as we go
            node, path = maze.next_node(*tile, heading)
            tile, heading = maze.step(*node, opt), opt
            left -= set(path) | {tile}
            moves.append(opt)
    return moves if not left else None


def rollout(w, c, moves, minwin):
    """Play a whole planned move list from candidate c on all its sims.

    Returns (clearing child, None) or (None, (status, failing sim index, dots left)). In memory,
    each step's states are freed once the next step is made; only a clearing child's are kept."""
    c0 = c
    for opt in moves:
        node, path = maze.next_node(*c.tile, c.heading)
        st, sims, res = run_child(w, c.sims, c.heading, opt, minwin, c.route,
                                  corner=len(maze.exits(*node)) == 2)
        if c is not c0:
            forget(w, c.sims, keep=sims if res is not None else ())
        if res is None:
            return None, (st, sims, len(GOAL - c.eaten))
        c = make_child(c, path, opt, sims, res)
        if DROP_SIMS and c.dropped > DROP_SIMS:
            forget(w, c.sims)
            return None, ("dropped", None, len(GOAL - c.eaten))
        if st == "clear" or finished(c):
            return c, None
        if c.after >= 0:  # goal reached: any continuation that every sim survives will do
            s = survive(w, c, minwin)
            if s is not c:
                forget(w, c.sims)
            return (s, None) if s else (None, ("dead-after-goal", None, 0))
    forget(w, c.sims if c is not c0 else ())
    return None, ("unfinished", None, len(GOAL - c.eaten))


def survive(w, c, minwin):
    """Depth-first: extend c past the goal until finished(), trying every option at each node."""
    if finished(c):
        return c
    node, path = maze.next_node(*c.tile, c.heading)
    for opt in maze.exits(*node):
        if allowed(c, node, opt):
            st, sims, res = run_child(w, c.sims, c.heading, opt, minwin, c.route,
                                      corner=len(maze.exits(*node)) == 2)
            if res is not None:
                k = make_child(c, path, opt, sims, res)
                s = survive(w, k, minwin)
                if s is not k:
                    forget(w, sims, keep=s.sims if s else ())
                if s:
                    return s
    return None


def endgame(pool, beam, args, rng):
    """Try full planned cleanup routes from the best few candidates that have few dots left."""
    cands = [c for c in beam if len(GOAL - c.eaten) <= args.endgame][:args.endgame_cands]
    plans, tried = [], set()
    for c in cands:
        for _ in range(args.endgame_plans):
            mv = plan_moves(c.tile, c.heading, GOAL - c.eaten, rng)
            if mv and (id(c), tuple(mv)) not in tried:
                tried.add((id(c), tuple(mv)))
                plans.append((c, mv))
    if RAM:  # all on the shared queue: rollouts vary a lot in length, so any free worker takes the next
        write_out_all(pool, {base(s) for c, _ in plans for s in c.sims})
    jobs = [pool.submit(rollout, c, mv, args.minwin, need=c.sims) for c, mv in plans]
    sols, why = [], {}
    for j in jobs:
        s, fail = j.result()
        if s is not None and s.fruits >= args.need_fruits and (not ALL_GHOSTS or s.ghosts >= 16):
            sols.append(s)
        elif fail:
            st, i, left = fail
            who = "-" if i is None else sim_label(SIMS0, i)
            k = f"{st}:{who}"
            n, tot = why.get(k, (0, 0))
            why[k] = (n + 1, tot + left)
    summary = {k: f"{n}x avg{tot / n:.0f}left" for k, (n, tot) in sorted(why.items(), key=lambda kv: -kv[1][0])}
    return sorted(sols, key=solution_cost), len(jobs), summary


JOIN = {}  # --join: (tile, heading) -> [(move J, dots eaten before it, the route's moves from J on)]
JOIN_ROUTE = []


def load_join(spec, guide):
    """--join FILE[:A-B]: rejoin a known route before any of its moves A..B (default all). With guide, also
    follow its dot order (--guide-cost / --guide-slack), so the beam stays near routes that can rejoin."""
    f, _, ab = spec.partition(":")
    R = tokens(json.load(open(f))["route"])
    a, b = map(int, ab.split("-")) if ab else (1, len(R))
    JOIN_ROUTE[:] = R
    tile, heading, eaten, order = (13, 23), "R" if os.environ.get("PACMAN_HOLD") == "R" else "L", frozenset(), []
    for j, opt in enumerate(R, 1):
        if a <= j <= b:
            JOIN.setdefault((tile, heading), []).append((j, eaten, R[j - 1:]))
        node, path = maze.next_node(*tile, heading)
        tile, heading = maze.step(*node, opt), opt
        for t in list(path) + [tile]:
            if t in maze.DOTS and t not in eaten:
                eaten |= {t}; order.append(t)
    if guide:
        GUIDE[:] = order
        GUIDE_SETS[:] = [frozenset(order[:n]) for n in range(len(order) + 1)]


def join(pool, beam, args, tried):
    """--join: from each beam candidate standing where the known route stood before one of its moves J, with
    at least the dots it had eaten by then, play the known route's moves from J on with all the sims."""
    plans = []
    for c in beam:
        for j, ej, rest in JOIN.get((c.tile, c.heading), ()):
            key = (tuple(c.route), j)
            if key not in tried and ej <= c.eaten and c.route != JOIN_ROUTE[:j - 1]:
                tried.add(key); plans.append((c, j, rest))
    if RAM and plans:
        write_out_all(pool, {base(s) for c, _, _ in plans for s in c.sims})
    jobs = [pool.submit(rollout, c, rest, args.minwin, need=c.sims) for c, _, rest in plans]
    sols, why = [], collections.Counter()
    for (c, j, _), fut in zip(plans, jobs):
        s, fail = fut.result()
        if s is not None and s.fruits >= args.need_fruits:
            sols.append(s)
        elif s is not None:
            why[f"fruitless@J{j}"] += 1
        else:
            why[f"{fail[0]}@J{j}"] += 1
    return sorted(sols, key=solution_cost), len(jobs), dict(why.most_common(8))


HUNT_STATS = {}


def pill_hunt(pool, beam, args):
    """--pill-hunt D: from the top few candidates, every move sequence of up to D moves (node moves through eaten
    corridors too, so Pac-Man can loop round and wait; turn-backs where there are dots) that eats an energizer and
    all 4 ghosts after it, alive. 1 s blue levels: the beam ranks single moves and never lines a pill up."""
    seen_tiles, starts = set(), []
    HUNT_STATS.clear(); HUNT_STATS.update(pills=0, best=0, fails={})
    for c in sorted(beam[:args.pill_hunt_cands * 4], key=lambda c: getattr(c, "spread", 999)):  # bunched ghosts first
        if (c.tile, c.heading) in seen_tiles or not (maze.ENERGIZERS - c.eaten) or c.frames < args.pill_hunt_from:
            continue
        seen_tiles.add((c.tile, c.heading)); starts.append(c)
        HUNT_STATS["spread0"] = min(HUNT_STATS.get("spread0", 999), getattr(c, "spread", 999))
        if len(starts) >= args.pill_hunt_cands:
            break
    frontier = [(c, None) for c in starts]  # (candidate, ghosts count when this path ate its pill)
    wins, tried = [], 0
    for step in range(args.pill_hunt + 4):
        jobs = []
        for c, g0 in frontier:
            if g0 is None and step >= args.pill_hunt:
                continue  # no pill eaten in D moves: the next ones only finish a pill already eaten
            node, path = maze.next_node(*c.tile, c.heading)
            exp = f"ok {c.tile[0]} {c.tile[1]} {len(c.eaten)}" if c.route else None
            for opt in maze.exits(*node):
                if allowed(c, node, opt):
                    jobs.append((c, g0, path, opt, pool.submit(run_child, c.sims, c.heading, opt, args.minwin, c.route,
                                                               exp, len(maze.exits(*node)) == 2, need=c.sims)))
            for mv, spot, walked in rev_spots(c.tile, c.heading, c.eaten, True, args.pill_hunt_turn):
                jobs.append((c, g0, walked, mv, pool.submit(run_rev, c.sims, c.heading, spot, exp, len(c.route), need=c.sims)))
        nxt, keys = [], set()
        for c, g0, path, opt, fut in jobs:
            st, sims, res = fut.result()
            tried += 1
            if res is None:
                if g0 is not None:
                    HUNT_STATS["fails"][st] = HUNT_STATS["fails"].get(st, 0) + 1
                continue
            ch = make_child(c, path, opt, sims, res)
            if g0 is not None or ch.ate_pill:
                HUNT_STATS["best"] = max(HUNT_STATS["best"], ch.ghosts - (c.ghosts if g0 is None else g0))
            if ch.ate_pill and g0 is None:
                HUNT_STATS["pills"] += 1
                HUNT_STATS["pspread"] = min(HUNT_STATS.get("pspread", 999), getattr(c, "spread", 999))
            if max(r["gone"] for r in res) - ch.fruits > 2 - NEED_FRUITS:
                continue
            left = GOAL - ch.eaten
            if left and left <= maze.ENERGIZERS:
                continue
            if (args.pill_dots and ch.ate_pill
                    and len(ch.eaten) < args.pill_dots[min(3, 3 - len(left & maze.ENERGIZERS))]):
                HUNT_STATS["fails"]["pilldots"] = HUNT_STATS["fails"].get("pilldots", 0) + 1
                continue  # --pill-dots applies to the hunt too
            if g0 is None and ch.ate_pill:
                g0 = c.ghosts
            elif g0 is not None and ch.ate_pill:
                continue  # a second pill before the first one's 4: wasted
            if g0 is not None and ch.ghosts >= g0 + 4:
                wins.append(ch)
                continue
            if g0 is not None and step >= args.pill_hunt + 3:
                continue
            k = (ch.tile, ch.heading, ch.eaten, ch.frames, g0)
            if k not in keys:
                keys.add(k); nxt.append((ch, g0))
        if len(nxt) > args.pill_hunt_cap:  # keep the paths that ate a pill, then the rest by score
            nxt.sort(key=lambda x: (x[1] is None, getattr(x[0], "spread", 999) if x[1] is None else -x[0].score))
            nxt = nxt[:args.pill_hunt_cap]
        frontier = nxt
        if not frontier:
            break
    wins.sort(key=lambda c: -c.score)
    return wins, tried, len(starts)


SIMS0 = []


def sim_label(sims0, i):
    """Failing-sim index -> level label ("L5", jitter sims "L5~"); indexes past the starting
    sims are late-press variants."""
    if i >= len(sims0):
        return "late"
    s = sims0[i].split("start_")[-1]
    return s.split("~")[0] + "~" if "~" in s else s


CKPT_KEYS = ("depth", "beam", "best_partial", "best_depth", "solution", "snapshots", "last_beam",
             "backtracks", "misses", "last_target")


def trim_parents(x, memo=None):
    """A copy of x (Cands in lists / tuples / dicts) whose parent chains stop after BOOEY_DEPTH: all the search
    reads (ancestors), and an 800-move chain is too deep for pickle."""
    memo = {} if memo is None else memo
    if isinstance(x, Cand):
        if id(x) not in memo:
            head = cur = copy.copy(x)
            for _ in range(BOOEY_DEPTH):
                if cur.parent is None:
                    break
                cur.parent = copy.copy(cur.parent); cur = cur.parent
            cur.parent = None
            memo[id(x)] = head
        return memo[id(x)]
    if isinstance(x, list):
        return [trim_parents(v, memo) for v in x]
    if isinstance(x, tuple):
        return tuple(trim_parents(v, memo) for v in x)
    if isinstance(x, dict):
        return {k: trim_parents(v, memo) for k, v in x.items()}
    return x


def save_checkpoint(args, sims0, state, rng):
    """Everything the search loop needs to carry on (--resume), written atomically, with the bytes
    of the savestates it refers to (SHARED: the beam and snapshots were just fetched)."""
    state = dict(state, rng=rng.getstate(), sims0=sims0, histories=HISTORIES, hist_hv=sorted(HIST_HV), hist_clock=HIST_CLOCK, run=RUN, shared=SHARED)
    tmp = args.checkpoint + ".tmp"
    state = trim_parents(state)
    with open(tmp, "wb") as f:
        pickle.dump(state, f)
    os.replace(tmp, args.checkpoint)


def search(pool, sims0, args, log=print, resume=None):
    SIMS0[:] = sims0
    t0 = time.time()
    n = len(sims0)
    beam = [Cand([], (13, 23), "R" if os.environ.get("PACMAN_HOLD") == "R" else "L", frozenset(), 0, 0.0, 0, sims0, [])]
    if START_AT:  # --start-walk: from a booeywalk state part way through the level
        t, h, eaten, fr, fru, g = START_AT
        beam = [Cand([], t, h, eaten, fr, 0.0, fru, sims0, [], ghosts=g)]
    # --prefix: play a given opening (e.g. a human's, from watch.py) and search on from its end.
    # A late-press variant that dies in the opening is dropped (the player has to avoid that
    # timing) rather than cutting the opening short; only an on-time death ends it.
    dropped = 0
    global LATE_BUDGET
    budget = LATE_BUDGET
    for opt in ([] if resume else tokens(args.prefix or "")):
        c = beam[0]
        # --prefix-on-time [N]: no late presses in the first N moves (default all); BRANCH stays on so the
        # sims keep their fruit counts
        on_time = args.prefix_on_time is not None and len(c.route) < args.prefix_on_time
        LATE_BUDGET = 0 if on_time else budget
        node, path = maze.next_node(*c.tile, c.heading)
        if opt[0] == "x":  # a turn-back (--reverse)
            mv = {m: (sp, wk) for m, sp, wk in rev_spots(c.tile, c.heading, c.eaten, True, 99)}.get(opt)
            st, sims, res = pool.submit(run_rev, c.sims, c.heading, mv[0],
                                        f"ok {c.tile[0]} {c.tile[1]} {len(c.eaten)}" if c.route else None,
                                        len(c.route), need=c.sims).result() if mv else ("nospot", 0, None)
            if res is None:
                log(f"prefix fails at move {len(c.route) + 1} ({opt}): {st} at {c.tile} {c.heading} spots {[m for m, _, _ in rev_spots(c.tile, c.heading, c.eaten, True, 99)]}")
                break
            beam = [make_child(c, mv[1], opt, sims, res)]
            continue
        while True:
            st, sims, res = pool.submit(run_child, c.sims, c.heading, opt, 0, c.route,  # minwin 0: a given opening's
                                        # press windows are what they are (Race's reversal at a junction has none)
                                        f"ok {c.tile[0]} {c.tile[1]} {len(c.eaten)}" if c.route else None,
                                        len(maze.exits(*node)) == 2, need=c.sims).result()
            if res is not None or sims < n or args.prefix_on_time is not None:
                break  # with --prefix-on-time, a late variant dying in the prefix fails it
            log(f"prefix move {len(c.route) + 1} ({opt} at {node}): dropping a late variant ({st})")
            c = replace(c, sims=c.sims[:sims] + c.sims[sims + 1:])
            dropped += 1
        if res is None:
            log(f"prefix fails at move {len(c.route) + 1} ({opt} at {node}): {st} on {sim_label(sims0, sims)}")
            break
        beam = [make_child(c, path, opt, sims, res)]
    LATE_BUDGET = budget
    if args.prefix:
        log(f"prefix: {len(beam[0].route)}/{len(tokens(args.prefix))} moves, {len(beam[0].eaten)} dots, {dropped} late variants dropped")
    pre_n = len(beam[0].segs) if args.prefix and not resume else 0  # --max-empty-run counts only searched moves
    best_partial, best_depth, solution = beam[0], len(beam[0].route), None
    found = {}  # --solutions: route -> clearing candidate
    join_tried = set()  # --join: (route, J) already played

    def collect(sol):
        """Record a clearing route; once --solutions of them are found, the best is the answer."""
        nonlocal solution
        r = "".join(sol.route)
        if r in found:
            return
        found[r] = sol
        if args.solutions > 1:
            out = summarize(sol, args.levels, True)
            with open(args.out + ".sols.jsonl", "a") as f:
                f.write(json.dumps({k: out[k] for k in ("route", "n_moves", "n_turns", "frames", "min_window",
                                                         "fruits", "goal_at")}) + "\n")
            log(f"d={depth} SOLUTION #{len(found)}: {out['n_moves']} moves {out['n_turns']} turns "
                f"{out['frames']} frames route={r}")
        if len(found) >= args.solutions:
            solution = min(found.values(), key=solution_cost)
    rng = random.Random(args.seed)
    # backtracking: the beam narrows to one family of routes near the end, and when that family
    # dies the search has nothing to fall back on. Keep a beam snapshot every 5 moves; on a dead
    # end, rewind (further each time it fails again) and drop the ancestors of the dead family.
    snapshots, last_beam, backtracks, misses, last_target = [], beam, 0, 0, None
    peak_ram = 0
    depth = len(beam[0].route) - 1
    if resume:
        (depth, beam, best_partial, best_depth, solution, snapshots, last_beam, backtracks, misses,
         last_target) = (resume[k] for k in CKPT_KEYS)
        rng.setstate(resume["rng"])
        log(f"resumed at d={depth} from {args.checkpoint}")
        depth -= 1
    while True:
        depth += 1
        DEPTH[0] = depth
        if depth % 5 == 0 and not (snapshots and snapshots[-1][0] == depth):
            snapshots = (snapshots + [(depth, beam)])[-args.snapshots:]
            write_out_all(pool, {base(s) for c in beam for s in c.sims})
            if args.checkpoint and depth >= args.checkpoint_from and depth % args.checkpoint_every == 0:
                save_checkpoint(args, sims0, dict(
                    depth=depth, beam=beam, best_partial=best_partial, best_depth=best_depth, solution=solution,
                    snapshots=snapshots, last_beam=last_beam, backtracks=backtracks, misses=misses,
                    last_target=last_target), rng)
        jobs = []
        if RAM:
            place(pool, [c.sims for c in beam for opt in maze.exits(*maze.next_node(*c.tile, c.heading)[0])
                         if allowed(c, maze.next_node(*c.tile, c.heading)[0], opt)])
        for c in beam:
            node, path = maze.next_node(*c.tile, c.heading)
            for opt in maze.exits(*node):
                if allowed(c, node, opt):
                    jobs.append((c, path, opt, pool.submit(run_child, c.sims, c.heading, opt, args.minwin, c.route,
                                                         f"ok {c.tile[0]} {c.tile[1]} {len(c.eaten)}" if c.route else None,
                                                         len(maze.exits(*node)) == 2,
                                                         tuple(maze.ENERGIZERS - c.eaten) if PILL_PROBE else (),
                                                         need=c.sims)))
            for mv, spot, walked in (rev_spots(c.tile, c.heading, c.eaten, REVERSE_ANY) if REVERSE else []):
                jobs.append((c, walked, mv, pool.submit(run_rev, c.sims, c.heading, spot,
                                                        f"ok {c.tile[0]} {c.tile[1]} {len(c.eaten)}" if c.route else None,
                                                        len(c.route), need=c.sims)))
        children, fails, by_sim = {}, {}, {}

        def consider(ch, st, res):
            if ch.dropped > DROP_SIMS and DROP_SIMS:
                fails["dropped"] = fails.get("dropped", 0) + 1  # --drop-sims: too many sloppy games lost
                return
            if len(ch.route) > args.min_ghost_from and ch.segs[-1]["mind"] < args.min_ghost:
                fails["ghost"] = fails.get("ghost", 0) + 1  # --min-ghost: a ghost came too close
                return
            if max(r["gone"] for r in res) - ch.fruits > 2 - NEED_FRUITS:
                fails["fruitless"] = fails.get("fruitless", 0) + 1  # --need-fruits: a fruit came and went uneaten
                return
            left = GOAL - ch.eaten
            if ALL_GHOSTS and left and left <= maze.ENERGIZERS:
                fails["lastpill"] = fails.get("lastpill", 0) + 1  # --all-ghosts: an energizer as the last dot ends
                return  # the level with all 4 ghosts still blue
            if ALL_GHOSTS and left & maze.ENERGIZERS and len(left - maze.ENERGIZERS) < max(1, args.last_pill_left):
                fails["pillstuck"] = fails.get("pillstuck", 0) + 1  # an energizer still to eat, too few dots left
                return  # to keep back after it: a dead end that only shows at the end
            if (ALL_GHOSTS and args.pill_spread and len(left & maze.ENERGIZERS) > 1
                    and len(left - maze.ENERGIZERS) < (len(left & maze.ENERGIZERS) - 1) * args.pill_spread
                    + args.last_pill_left):
                fails["pillspread"] = fails.get("pillspread", 0) + 1  # --pill-spread: energizers saved for the end,
                return  # too few dots left to space them out (the beam's way round a ghost miss)
            if ALL_GHOSTS and getattr(ch, "pill_left", None) is not None and ch.pill_left < args.last_pill_left:
                fails["pillleft"] = fails.get("pillleft", 0) + 1  # --last-pill-left: too few dots kept back
                return
            if (ALL_GHOSTS and args.last_pill_gate and getattr(ch, "pill_left", None) is not None
                    and ch.pill_far > args.last_pill_gate):
                fails["lastgate"] = fails.get("lastgate", 0) + 1  # --last-pill-gate: the same, last energizer only
                return
            if ALL_GHOSTS and args.pill_after and getattr(ch, "ate_pill", False) and ch.frames < args.pill_after:
                fails["pillearly"] = fails.get("pillearly", 0) + 1  # --pill-after: 1 s blue levels; the ghosts only
                return  # bunch once scatter/chase ends, so the energizers wait (Pac-Man loiters)
            if (ALL_GHOSTS and args.pill_dots and getattr(ch, "ate_pill", False)
                    and len(ch.eaten) < args.pill_dots[min(3, 3 - len(left & maze.ENERGIZERS))]):
                fails["pilldots"] = fails.get("pilldots", 0) + 1  # --pill-dots: energizer k eaten with too few
                return  # dots before it (Race on L2 waits: 97/147/201/219)
            if ALL_GHOSTS and args.pill_gate and getattr(ch, "pill_far", 0) > args.pill_gate:
                fails["pillgate"] = fails.get("pillgate", 0) + 1  # --pill-gate: ghosts too spread out to eat all 4
                return
            if args.max_empty_run and not finished(ch):
                run = 0
                for sg in reversed(ch.segs[pre_n:]):
                    if not sg.get("empty"):
                        break
                    run += 1
                if run > args.max_empty_run:
                    fails["emptyrun"] = fails.get("emptyrun", 0) + 1  # --max-empty-run: too long without a dot
                    return
            r0 = res[0]
            if r0["dots"] != len(ch.eaten) and args.debug:
                print(f"DOTMISMATCH game={r0['dots']} mine={len(ch.eaten)} route={''.join(ch.route)}", flush=True)
            if st == "clear" or finished(ch):
                if ch.fruits < args.need_fruits:
                    fails["nofruit"] = fails.get("nofruit", 0) + 1
                elif ALL_GHOSTS and ch.ghosts < 16:  # (per-move lowest over the sims: can only undercount)
                    fails["fewghosts"] = fails.get("fewghosts", 0) + 1
                else:
                    collect(ch)
                return
            key = (ch.tile, ch.heading, ch.eaten)
            if args.key_keep > 1:  # --key-keep: several per state (they differ in ghost positions the key leaves out)
                ks = [(key, i) for i in range(args.key_keep)]
                free = [k for k in ks if k not in children]
                worst = min(ks, key=lambda k: children[k].score if k in children else -1e18)
                slot = free[0] if free else worst
                if slot not in children or children[slot].score < ch.score:
                    children[slot] = ch
            elif key not in children or children[key].score < ch.score:
                children[key] = ch
            if args.keep_fast:  # also keep the fastest way here: the best-scoring one can be slower (ghost terms)
                fk = key + ("fast",)
                if fk not in children or children[fk].frames > ch.frames:
                    children[fk] = ch
        deaths = []
        tw = tokens(args.trace) if args.trace else None
        for c, path, opt, fut in jobs:
            st, sims, res = fut.result()
            if tw and c.route + [opt] == tw[:len(c.route) + 1]:
                before = dict(fails)
                if res is not None:
                    consider(make_child(c, path, opt, sims, res), st, res)
                log(f"trace job {opt}: st={st} res={'none' if res is None else 'ok'} "
                    f"new fails {({k: v - before.get(k, 0) for k, v in fails.items() if v != before.get(k, 0)})}")
                if res is not None:
                    continue
            if res is None:
                who = sim_label(sims0, sims)
                fails[st] = fails.get(st, 0) + 1
                by_sim[who] = by_sim.get(who, 0) + 1
                if st == "dead" and opt[0] != "x":
                    deaths.append((c, opt))
                continue
            consider(make_child(c, path, opt, sims, res), st, res)
        # --booey: a move that died is retried with the move 1 (.. BOOEY_DEPTH) before it pressed late (run_booey)
        bjobs = []
        for c, opt in deaths if BOOEY else []:
            anc = [c] + ancestors(c, BOOEY_DEPTH)
            for back in range(1, len(anc)):
                p, moves = anc[back], c.route[len(c.route) - back:] + [opt]
                prev, rest = moves[0], moves[1:]
                if any(len(m) != 1 or m == "x" for m in moves) or prev == p.heading:
                    continue  # (a late press only changes anything on a turn; replayed moves must be plain)
                bjobs.append((p, moves, pool.submit(run_booey, p.sims, p.heading, prev, rest,
                                                    f"ok {p.tile[0]} {p.tile[1]} {len(p.eaten)}" if p.route else None,
                                                    need=p.sims)))
        for p, moves, fut in bjobs:
            st, k, sims, res = fut.result()
            if res is None:
                fails[st] = fails.get(st, 0) + 1
                continue
            ch = p
            for tok, s, r in zip([moves[0] + str(k)] + moves[1:], sims, res):
                ch = make_child(ch, maze.next_node(*ch.tile, ch.heading)[1], tok, s, r)
            fails["booey"] = fails.get("booey", 0) + 1  # (not a failure: rescues, counted with them)
            if len(moves) > 2:
                fails["booey2"] = fails.get("booey2", 0) + 1
            if res[-1][0]["mind"] < 6:
                fails["booey-through"] = fails.get("booey-through", 0) + 1
            consider(ch, st, res[-1])
        ranked = sorted({id(c): c for c in children.values()}.values(), key=lambda c: -c.score)
        per, fam, beam, held_back = {}, {}, [], []
        for c in ranked:
            k = (c.tile, c.heading)
            f = tuple(c.route[:-args.family_depth]) if args.family_depth else None
            if per.get(k, 0) < max(2, args.beam // 8):
                if f is not None and fam.get(f, 0) >= args.family_cap:
                    held_back.append(c)  # a big family only fills the slots the others leave
                    continue
                per[k] = per.get(k, 0) + 1
                fam[f] = fam.get(f, 0) + 1
                beam.append(c)
            if len(beam) >= args.beam:
                break
        beam += held_back[:args.beam - len(beam)]
        if args.fast_slots:  # also keep the fastest few children at each dot count (score can rank them out)
            inb, bydots = {id(c) for c in beam}, {}
            for c in sorted(ranked, key=lambda c: c.frames):
                g = bydots.setdefault(len(c.eaten), [])
                if len(g) < args.fast_slots:
                    g.append(c)
            beam += [c for g in bydots.values() for c in g if id(c) not in inb]
        beam.sort(key=lambda c: -c.score)
        if args.trace:  # --trace: where does a known route stand at this depth?
            want = tokens(args.trace)[:len(ranked[0].route)] if ranked else []
            hit = [i for i, c in enumerate(ranked) if c.route == want]
            if hit:
                c = ranked[hit[0]]
                log(f"d={depth} trace: rank {hit[0]}/{len(ranked)} {'IN' if any(b is c for b in beam) else 'OUT'} "
                    f"score {c.score:.0f} (beam last {beam[-1].score:.0f}) frames {c.frames} dots {len(c.eaten)} "
                    f"tile-full {per.get((c.tile, c.heading), 0)} family-full {fam.get(tuple(c.route[:-args.family_depth]) if args.family_depth else None, 0)}")
            else:
                par = [c for c in last_beam if c.route == want[:-1]] if last_beam else []
                log(f"d={depth} trace: LOST (parent {'in' if par else 'not in'} beam)")
        if args.endgame and solution is None and beam and depth % args.endgame_every == 0:
            sols, njobs, why = endgame(pool, beam, args, rng)
            if njobs:
                log(f"d={depth} endgame: {njobs} planned cleanups tried -> "
                    f"{f'CLEARED x{len(sols)}' if sols else 'none cleared'} {why}")
            for sol in sols:
                collect(sol)
        if JOIN and solution is None and beam:
            sols, njobs, why = join(pool, beam, args, join_tried)
            if njobs:
                log(f"d={depth} join: {njobs} rejoins tried -> {f'CLEARED x{len(sols)}' if sols else 'none cleared'} {why}")
            for sol in sols:
                collect(sol)
        if args.pill_hunt and solution is None and beam and depth % args.pill_hunt_every == 0:
            wins, ntried, nst = pill_hunt(pool, beam, args)
            if nst:
                log(f"d={depth} pill hunt: {nst} starts (tightest ghosts {HUNT_STATS.get('spread0')} px), {ntried} moves tried -> {len(wins)} with all 4; {HUNT_STATS['pills']} ate a pill, most ghosts {HUNT_STATS['best']}, tightest at a pill {HUNT_STATS.get('pspread')} px, after-pill fails {HUNT_STATS['fails']}"
                    + (f" (best {len(wins[0].eaten)} dots, {wins[0].frames} fr)" if wins else ""))
            if wins:
                beam = (wins[:max(1, args.beam // 4)] + beam)[:args.beam]
        if beam and len(beam[0].eaten) > len(best_partial.eaten):
            best_partial, best_depth, misses = beam[0], depth, 0
        if beam:
            last_beam = beam
        dead_end = solution is None and (not beam or depth - best_depth > args.stall)
        if dead_end and backtracks < args.backtracks:
            why = "beam died" if not beam else f"no progress past {len(best_partial.eaten)} dots"
            dead = {tuple(c.route) for c in last_beam}
            # a repeat failure (no new best since the last rewind) rewinds to before the last target
            limit = last_target - 1 if misses and last_target is not None else depth
            alive = []
            for back in range(1, len(snapshots) + 1):
                snap_depth, snap = snapshots[-back]
                if snap_depth > limit:
                    continue
                alive = [c for c in snap if not any(r[:len(c.route)] == tuple(c.route) for r in dead)]
                if alive:
                    break
            if alive:
                backtracks, misses, last_target = backtracks + 1, misses + 1, snap_depth
                log(f"d={depth} {why}: backtrack #{backtracks} to d={snap_depth}, "
                    f"{len(alive)}/{len(snap)} candidates left after dropping the dead family")
                snapshots = snapshots[:len(snapshots) - back + 1]
                snapshots[-1] = (snap_depth, alive)
                best_depth = max(best_depth, depth)  # restart the stall clock from the failure
                beam, depth = alive, snap_depth - 1  # the snapshot is the beam going into snap_depth
                continue
        if depth - best_depth > args.stall:
            log(f"d={depth} stalled: no progress past {len(best_partial.eaten)} dots for {args.stall} moves")
            return solution or (min(found.values(), key=solution_cost) if found else None), best_partial
        if BADLOADS and args.debug:
            for b in BADLOADS[:3]:
                print("BADLOAD sim=%s route=%s expected=%r got=%r retry=%r" % b, flush=True)
            BADLOADS.clear()
        top = beam[0] if beam else None
        peak_ram = max(peak_ram, len(OWNER))
        if RAM:
            free_ram(pool, {base(s) for c in beam + ([solution] if solution else []) + [a for c in beam for a in ancestors(c, BOOEY_DEPTH)]
                            + [a for _, snap in snapshots for c in snap for a in ancestors(c, BOOEY_DEPTH)] for s in c.sims})
        if depth % 10 == 0 or solution or not beam:
            ram = (f" ram={len(OWNER)} states (peak {peak_ram} ~{peak_ram * 0.0077 / 1024:.1f}GB)"
                   f" moved={pool.moved}" if RAM else "")
            log(f"d={depth} jobs={len(jobs)} kids={len(children)} fails={fails} on={by_sim} "
                f"best={len(top.eaten) if top else '-'} fruit={top.fruits if top else '-'} "
                f"t={time.time() - t0:.0f}s{ram} busy={sum(pool.busy) / max(1e-9, (time.time() - t0) * pool.n):.0%}"
                + (f" copy={COPY_SECONDS[0]:.0f}s" if RAM else ""))
            if _worker.CMD_TIME:  # PACMAN_CMDPROF=1
                log(f"d={depth} cmdprof: busy={sum(pool.busy):.0f}s " + " ".join(
                    f"{k}={n}/{t:.0f}s" for k, (n, t) in sorted(_worker.CMD_TIME.items(), key=lambda kv: -kv[1][1])))
        keep = ({s for c in beam for s in c.sims} | set(solution.sims if solution else []) | set(sims0)
                | {s for _, snap in snapshots for c in snap for s in c.sims}
                | {s for c in beam + [c for _, snap in snapshots for c in snap] for a in ancestors(c, BOOEY_DEPTH)
                   for s in a.sims})
        cleanup(keep)
        if solution is not None or not beam:
            return solution or (min(found.values(), key=solution_cost) if found else None), best_partial


def summarize(c, levels, cleared):
    turns = [s for s in c.segs if s["turn"]]
    return dict(levels=levels, cleared=cleared, dots=len(c.eaten), frames=c.frames, fruits=c.fruits, ghosts=c.ghosts,
                route="".join(c.route), n_moves=len(c.route), n_turns=len(turns),
                min_window=min((s["win"] for s in turns), default=99), segs=c.segs, end_sims=c.sims,
                goal_at=len(c.route) - c.after if c.after >= 0 else None, dropped=c.dropped)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--levels", default="1")
    ap.add_argument("--starts", default=None, help="comma list of savestate names to use instead of level jumps")
    ap.add_argument("--beam", type=int, default=96)
    ap.add_argument("--workers", type=int, default=10)
    ap.add_argument("--minwin", type=int, default=10)
    ap.add_argument("--need-fruits", type=int, default=0)
    ap.add_argument("--first-fruit", action="store_true", help="the fruit eaten must include the first one")
    ap.add_argument("--stall", type=int, default=30)
    ap.add_argument("--debug", action="store_true")
    ap.add_argument("--cluster-cost", type=float, default=40)
    ap.add_argument("--gap-cost", type=float, default=0,
                    help="score penalty per empty tile walked between the groups of dots left (a dot is worth 10)")
    ap.add_argument("--family-depth", type=int, default=0,
                    help="with --family-cap: candidates sharing their route up to this many moves ago are a family")
    ap.add_argument("--keep-fast", action="store_true", help="per (tile, heading, dots) state keep the fastest child too, not only the best-scoring")
    ap.add_argument("--fast-slots", type=int, default=0, help="beyond --beam, keep the N fastest children at each dot count")
    ap.add_argument("--trace", default="", help="debug: log the rank of this route's prefix at each depth")
    ap.add_argument("--key-keep", type=int, default=1, help="keep the N best-scoring children per (tile, heading, dots) state, not 1")
    ap.add_argument("--family-cap", type=int, default=8, help="--family-depth: most candidates kept per family")
    ap.add_argument("--corner-minwin", type=int, default=5)
    ap.add_argument("--endgame", type=int, default=40, help="plan full cleanups once this few dots are left (0=off)")
    ap.add_argument("--endgame-every", type=int, default=3)
    ap.add_argument("--endgame-cands", type=int, default=12)
    ap.add_argument("--endgame-plans", type=int, default=12)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--ghost-pull", type=float, default=0,
                    help="--all-ghosts: score cost per tile from the closest blue ghost at each move's end (try 20)")
    ap.add_argument("--pill-gate", type=int, default=0,
                    help="--all-ghosts: prune moves that eat an energizer while a blue ghost is more px away than this")
    ap.add_argument("--last-pill-gate", type=int, default=0,
                    help="--all-ghosts: --pill-gate for the last energizer only")
    ap.add_argument("--last-pill-left", type=int, default=0,
                    help="--all-ghosts: prune moves that eat the last energizer with fewer dots than this left")
    ap.add_argument("--pill-spread", type=int, default=0,
                    help="--all-ghosts: prune states with n energizers left and fewer than (n-1)*this + --last-pill-left dots")
    ap.add_argument("--pill-after", type=int, default=0,
                    help="--all-ghosts: prune moves that eat an energizer before this frame")
    ap.add_argument("--pill-dots", type=lambda v: [int(x) for x in v.split(",")], default=None,
                    help="--all-ghosts: a,b,c,d: prune moves that eat energizer k with fewer than the k-th count of dots eaten")
    ap.add_argument("--bunch-cost", type=float, default=0,
                    help="--all-ghosts: score per tile to the farthest ghost (not eyes) at a move's end, while energizers are left and none is blue")
    ap.add_argument("--bunch-from", type=int, default=0, help="--bunch-cost only from this frame")
    ap.add_argument("--bunch-always", action="store_true", help="--bunch-cost also after the last energizer is eaten")
    ap.add_argument("--pill-probe", type=int, default=0,
                    help="--all-ghosts, emu: at each move's end, test-eat every energizer within this many tiles "
                         "(shortest way) and time the ghost tour after it (pillprobe.py); used by --probe-cost")
    ap.add_argument("--probe-cost", type=float, default=0,
                    help="--pill-probe: score per tile the best probed energizer's still-ghost tour runs past its blue time")
    ap.add_argument("--blue-bound", action="store_true",
                    help="--all-ghosts, emu: drop a move that ends with blue ghosts that can't all be reached in "
                         "the blue time left, even if they came straight at Pac-Man (pillprobe.bound_frames)")
    ap.add_argument("--pill-hunt", type=int, default=0,
                    help="--all-ghosts: every so often, try every <= this many moves from the top candidates that eat an energizer and its 4 ghosts")
    ap.add_argument("--pill-hunt-every", type=int, default=10)
    ap.add_argument("--pill-hunt-turn", type=int, default=3, help="hunt turn-backs on any of the next this many tiles, dots or not")
    ap.add_argument("--pill-hunt-from", type=int, default=0, help="hunt only from candidates at least this many frames in")
    ap.add_argument("--pill-hunt-cands", type=int, default=6)
    ap.add_argument("--pill-hunt-cap", type=int, default=4000, help="paths kept per hunt step")
    ap.add_argument("--prefix", default="", help="opening route to play before searching (e.g. from watch.py)")
    ap.add_argument("--backtracks", type=int, default=20, help="max rewinds on dead ends (0 = old behaviour)")
    ap.add_argument("--checkpoint-from", type=int, default=20, help="no checkpoint before this move (early moves take seconds to redo)")
    ap.add_argument("--checkpoint-every", type=int, default=10, help="write the checkpoint every N moves (a multiple of 5)")
    ap.add_argument("--health-every", type=int, default=60, help="seconds between HEALTH lines in the log")
    ap.add_argument("--min-free", type=int, default=1024, help="HEALTH WARN lowmem under this many MB free on the machine")
    ap.add_argument("--max-mb", type=int, default=2500, help="HEALTH WARN bigmem when this process's private memory is over this (MB)")
    ap.add_argument("--snapshots", type=int, default=8, help="beam snapshots kept for backtracking (one per 5 moves)")
    ap.add_argument("--no-late", action="store_true", help="don't test late presses at tight corners")
    ap.add_argument("--jitter-sims", type=int, default=0,
                    help="per level, this many sims that press every turn randomly late (replaces late variants)")
    ap.add_argument("--jitter", type=int, default=8, help="jitter sims: max frames late at junctions")
    ap.add_argument("--jitter-corner", type=int, default=10, help="jitter sims: max frames late at corners")
    ap.add_argument("--fixed-sims", default="",
                    help="comma list K: per level, a sim that presses every turn exactly K frames late")
    ap.add_argument("--squeeze", type=int, default=0,
                    help="PX: fail a move where two ghosts (out of the house, on opposite sides of Pac-Man, both "
                         "closing in) are both within PX px; the farther one's distance is what counts")
    ap.add_argument("--ramp-min-ghost", type=int, default=None,
                    help="PX: a --ramp-sims sim fails when a ghost comes within PX px (default max(--min-ghost, 8))")
    ap.add_argument("--squeeze-from", type=int, default=0, help="--squeeze only from this move number on")
    ap.add_argument("--ramp-sims", default="", metavar="RATE:CUSHION[,...]",
                    help="per level, a sim that must live (no ghost within 8 px / --min-ghost) while falling behind to "
                         "CUSHION + RATE * move frames late at every move, the lateness added at corner turns")
    ap.add_argument("--ramp-levels", default="", help="--ramp-sims only on these levels (default all)")
    ap.add_argument("--history-sims", default="",
                    help="exhaust.py --dump file: per level, a sim replaying each distinct lateness history "
                         "(e.g. every way the opening can end), on time after it")
    ap.add_argument("--reverse", action="store_true", help="also try turning back mid-corridor (\"x\": on the last dot before an eaten stretch)")
    ap.add_argument("--fruit-pull", type=float, default=0.0, help="score per tile of distance to a fruit that is out")
    ap.add_argument("--score-noise", type=float, default=0.0, help="add a random 0..X (per --seed) to each beam score")
    ap.add_argument("--booey-depth", type=int, default=1,
                    help="--booey: also try pressing the move 2 (.. N) before the deadly one late")
    ap.add_argument("--guide", metavar="FILE[:i]",
                    help="follow a floor.py walk's dot order (i: its \"walks\" entry); see --guide-cost")
    ap.add_argument("--join", metavar="FILE[:A-B]",
                    help="also try rejoining a known route: from a candidate on the tile and heading the route had before "
                         "its move J (A<=J<=B) with every dot it had eaten by then, play the route's moves J.. on all sims")
    ap.add_argument("--join-guide", action="store_true",
                    help="--join: also follow the known route's dot order (--guide-cost / --guide-slack)")
    ap.add_argument("--guide-cost", type=float, default=20.0,
                    help="--guide: score cost per eaten dot outside the guide's first len(eaten) + --guide-slack")
    ap.add_argument("--guide-slack", type=int, default=10,
                    help="--guide: dots this far ahead in the guide's order count as in order")
    ap.add_argument("--guide-until", type=int, default=0,
                    help="--guide: follow it only until this many dots are eaten, then score as without it (0: all)")
    ap.add_argument("--booey", type=int, default=0,
                    help="K: when a move dies, retry it after pressing the move before 1..K frames late (\"R4\"), "
                         "to pass through the ghost (a booey) or dodge it; for the L21 speed route only")
    ap.add_argument("--reverse-any", action="store_true", help="--reverse, and turn back on any uneaten dot ahead (\"x<i>\")")
    ap.add_argument("--frame-cost", type=float, default=0.25, help="score penalty per frame (a dot is worth 10)")
    ap.add_argument("--turn-cost", type=float, default=0, help="score penalty per turn (a dot is worth 10)")
    ap.add_argument("--empty-cost", type=float, default=0,
                    help="score penalty per move that eats no dot, e.g. a loop to wait out the ghosts (a dot is worth 10)")
    ap.add_argument("--max-empty-run", type=int, default=0,
                    help="N: drop a branch once it makes more than N moves in a row that eat no dot (0: no limit)")
    ap.add_argument("--drop-sims", type=int, default=0,
                    help="N: a jitter/history sim that dies (or meets a ghost, --min-ghost) is let go instead of "
                         "failing the move, up to N per route, each costing --drop-cost (on-time sims never)")
    ap.add_argument("--drop-cost", type=float, default=300.0, help="--drop-sims: score cost per sim let go")
    ap.add_argument("--late-rel", action="store_true",
                    help="jitter/fixed sims press K frames after the last clean-cornering point (4px before the "
                         "turn) instead of K frames after leaving the previous junction")
    ap.add_argument("--branch", type=int, default=0,
                    help="every turn, each sim splits into presses 0..N frames late (from the last clean-cornering "
                         "point); identical states merge")
    ap.add_argument("--branch-cap", type=int, default=8,
                    help="--branch: max extra sims kept per level (with --late-budget: more rejects the move)")
    ap.add_argument("--prefix-on-time", type=int, nargs="?", const=10**9, default=None, metavar="N",
                    help="--branch: play the first N moves of --prefix on time only (default: all of it); late "
                         "presses are branched from there on, and one that dies inside the prefix fails it")
    ap.add_argument("--late-budget", type=int, default=None,
                    help="--branch: follow every combination of up to K late presses per level exactly")
    ap.add_argument("--leave-pockets", action="store_true",
                    help="goal: every dot except the 4 energizer pockets (maze.POCKETS), never entering them")
    ap.add_argument("--safe-after", type=int, default=3,
                    help="--leave-pockets: moves every sim must survive after the goal is reached")
    ap.add_argument("--start-walk", default=None, metavar="WALK.json:K",
                    help="start from a booeywalk result played to walk index K (one level; PACMAN_HOLD as for it)")
    ap.add_argument("--checkpoint", default=None,
                    help="write the search state here every 5 moves (default: <out>.ckpt; 'none' = off)")
    ap.add_argument("--resume", action="store_true",
                    help="carry on from --checkpoint (same arguments otherwise; code may have changed)")
    ap.add_argument("--ram-cap", type=int, default=200000,
                    help="memory savestates kept at most (~8 KB each, plus MAME itself); more go to files")
    ap.add_argument("--no-ram", action="store_true",
                    help="keep every savestate in a file and use stock MAME (default: states live in the "
                         "memory of the worker that made them, in our patched MAME, mame-0.289-mem/)")
    ap.add_argument("--mame", action="store_true",
                    help="run the game in MAME (default: pacemu, emu/, which plays exactly like it, faster; "
                         "check with emu_parity.py)")
    ap.add_argument("--no-idle-skip", action="store_true",
                    help="with our patched MAME, emulate Pac-Man's idle loop instead of skipping it")
    ap.add_argument("--solutions", type=int, default=1,
                    help="keep searching until this many distinct clearing routes are found (each appended "
                         "to <out>.sols.jsonl as it is found); the best one is the result")
    ap.add_argument("--all-ghosts", action="store_true",
                    help="every energizer must be followed by all 4 ghosts eaten, by every sim (else the move fails)")
    ap.add_argument("--min-ghost", type=int, default=0, metavar="PX",
                    help="drop a move if any sim lets a ghost come closer than PX pixels (|dx|+|dy|, 8 per tile)")
    ap.add_argument("--ghost-paths", default="", metavar="PX[:K[:W]]",
                    help="emu: drop a move if any ghost, in any game this move plays (on time, every lateness sim, "
                         "and this move's press 1..K frames late from each on-time game, default 3), comes within PX "
                         "px of Pac-Man in any of those games at the same scatter/chase clock (+-W frames): where a "
                         "ghost goes in some lateness case, Pac-Man must not go in any (from --min-ghost-from)")
    ap.add_argument("--min-ghost-from", type=int, default=0, metavar="N",
                    help="--min-ghost: only from move N+1 on")
    ap.add_argument("--out", default="result.json")
    args = ap.parse_args()
    global GHOST_PATHS, SUBDIR, RAM, EMPTY_COST, CLUSTER_COST, GAP_COST, CORNER_MINWIN, LATE_VARIANTS, TURN_COST, JITTER, JITTER_CORNER, LATE_REL, GOAL, AVOID, BRANCH, BRANCH_CAP, SAFE_AFTER, LATE_BUDGET, NEED_FRUITS, FIRST_FRUIT, RAM_CAP, ALL_GHOSTS, FRAME_COST, REVERSE, REVERSE_ANY, SCORE_NOISE, SEED, FRUIT_PULL, BOOEY, BOOEY_DEPTH, GUIDE_COST, GUIDE_SLACK, GUIDE_UNTIL, DROP_SIMS, DROP_COST, MIN_GHOST, MIN_GHOST_FROM, SQUEEZE, SQUEEZE_FROM, RAMP_MIN_GHOST, GHOST_PULL, BUNCH_COST, BUNCH_FROM, BUNCH_ALWAYS, PILL_PROBE, PROBE_COST, BLUE_BOUND
    CLUSTER_COST, CORNER_MINWIN, GAP_COST = args.cluster_cost, args.corner_minwin, args.gap_cost
    SCORE_NOISE, SEED, FRUIT_PULL = args.score_noise, args.seed, args.fruit_pull
    FRAME_COST, REVERSE, REVERSE_ANY = args.frame_cost, args.reverse or args.reverse_any, args.reverse_any
    BOOEY, BOOEY_DEPTH = args.booey, args.booey_depth
    GUIDE_COST, GUIDE_SLACK, GUIDE_UNTIL = args.guide_cost, args.guide_slack, args.guide_until
    if args.guide:
        load_guide(args.guide)
    if args.join:
        load_join(args.join, args.join_guide)
    assert not (REVERSE and args.branch), "--reverse: no --branch yet"
    LATE_VARIANTS = not args.no_late and not args.jitter_sims and not args.fixed_sims and not args.history_sims and not args.ramp_sims
    TURN_COST, JITTER, JITTER_CORNER = args.turn_cost, args.jitter, args.jitter_corner
    EMPTY_COST = args.empty_cost
    LATE_REL = args.late_rel
    if args.ghost_paths:
        gp = list(map(int, args.ghost_paths.split(":"))) + [3, 0]
        GHOST_PATHS = (gp[0], gp[1] if len(args.ghost_paths.split(":")) > 1 else 3, gp[2] if len(args.ghost_paths.split(":")) > 2 else 0)
    DROP_SIMS, DROP_COST, MIN_GHOST, MIN_GHOST_FROM = args.drop_sims, args.drop_cost, args.min_ghost, args.min_ghost_from
    SQUEEZE, SQUEEZE_FROM = args.squeeze, args.squeeze_from
    RAMP_MIN_GHOST = args.ramp_min_ghost if args.ramp_min_ghost is not None else max(args.min_ghost, 8)
    BRANCH, BRANCH_CAP = args.branch, args.branch_cap
    NEED_FRUITS = args.need_fruits
    ALL_GHOSTS = args.all_ghosts
    GHOST_PULL = args.ghost_pull
    BUNCH_COST, BUNCH_FROM = args.bunch_cost, args.bunch_from
    BUNCH_ALWAYS = args.bunch_always
    PILL_PROBE, PROBE_COST, BLUE_BOUND = args.pill_probe, args.probe_cost, args.blue_bound
    FIRST_FRUIT = args.first_fruit
    if args.late_budget is not None:
        LATE_BUDGET = args.late_budget
    if BRANCH:
        LATE_VARIANTS = False
    assert not (BOOEY and (args.branch or LATE_VARIANTS or args.jitter_sims or args.fixed_sims or args.history_sims
                           or len(args.levels.split(",")) > 1)), "--booey: one level, one on-time sim (--no-late)"
    if args.leave_pockets:
        GOAL, AVOID = maze.DOTS - maze.POCKETS, maze.POCKETS
        SAFE_AFTER = args.safe_after
    levels = [int(x) for x in args.levels.split(",")]
    RAM = not args.no_ram
    RAM_CAP = args.ram_cap
    if not args.mame:
        if not args.resume:  # a resumed run still needs its dead run's savestates
            clean_orphans("emu")
        SUBDIR = "emu"
        pool = Pool(args.workers, "emu", idle=not args.no_idle_skip)
    else:
        if RAM and not MAME_MEM.exists():
            raise SystemExit(f"{MAME_MEM} not found: build it (see mame-patches/README.md) or use --no-ram")
        pool = Pool(args.workers, MAME_MEM if RAM else MAME, idle=RAM and not args.no_idle_skip)
    args.checkpoint = None if args.checkpoint == "none" else args.checkpoint or args.out + ".ckpt"
    resume = None
    if args.resume:
        resume = pickle.load(open(args.checkpoint, "rb"))
        HISTORIES.update(resume["histories"]); HIST_HV.update(resume.get("hist_hv", []))
        HIST_CLOCK.update(resume.get("hist_clock", {}))
        SHARED.update({k: v if v[:2] == bytes([0x78, 0x9C]) else zlib.compress(v, 6)  # older checkpoints: raw bytes
                       for k, v in resume.get("shared", {}).items()})
        FILED.update(SHARED)
    mon_t0 = time.time()
    mon = health.Monitor(lambda s: print(s, flush=True), lambda: dict(jobs=pool.done, d=DEPTH[0], ram_states=len(OWNER),
                                           shared=f"{sum(map(len, SHARED.values())) >> 20}MB",
                                           busy=f"{sum(pool.busy) / max(1e-9, (time.time() - mon_t0) * pool.n):.0%}"),
                         every=args.health_every, min_free=args.min_free, max_mb=args.max_mb)
    if args.start_walk and not resume:
        args.starts = start_walk(args.start_walk, levels)
    sims0 = resume["sims0"] if resume else args.starts.split(",") if args.starts else make_starts(pool, levels)
    fixed = [int(k) for k in args.fixed_sims.split(",") if k]
    sims0 += [] if resume else ([f"{s}~{100 * (j + 1) + k}" for k in range(args.jitter_sims) for j, s in enumerate(sims0)]
              + [f"{s}~f{k}" for k in fixed for s in sims0])
    if args.ramp_sims and not resume:
        for spec in args.ramp_sims.split(","):
            rate, cush = spec.split(":")
            rl = [int(x) for x in args.ramp_levels.split(",")] if args.ramp_levels else levels
            sims0 += [f"{s}~r{float(rate):g}_{float(cush):g}_0_{li}" for li, s in enumerate(list(sims0[:len(levels)]))
                      if levels[li] in rl]
    if args.history_sims and not resume:
        hist = json.load(open(args.history_sims))
        for lv, s in zip(levels, list(sims0[:len(levels)])):
            for j, h in enumerate(hist.get(str(lv), [])):
                ck = None
                hv = False
                if isinstance(h, dict):
                    h, ck, hv = h["late"], h.get("clock"), h.get("hv", False)
                if any(h) or ck:  # the all-on-time history is the level's own sim
                    HISTORIES[f"h{lv}_{j}"] = h
                    if hv:
                        HIST_HV.add(f"h{lv}_{j}")
                    if ck:
                        HIST_CLOCK[f"h{lv}_{j}"] = tuple(ck)
                    sims0.append(f"{s}~h{lv}_{j}")
    solution, partial = search(pool, sims0, args, log=lambda s: print(s, flush=True), resume=resume)
    out = summarize(solution or partial, levels, solution is not None)
    json.dump(out, open(args.out, "w"), indent=1, default=list)
    print("RESULT cleared=%s dots=%d frames=%d fruits=%d moves=%d turns=%d minwin=%d route=%s" % (
        out["cleared"], out["dots"], out["frames"], out["fruits"], out["n_moves"], out["n_turns"],
        out["min_window"], out["route"]))
    pool.close()
    cleanup(set(), "*")
    if args.checkpoint and os.path.exists(args.checkpoint):  # ~3 GB each; only --resume of an unfinished run needs it
        os.remove(args.checkpoint)
    if resume and resume["run"] != RUN:  # the savestates the checkpointed run left behind
        for f in (STATE_DIR / SUBDIR).glob(f"{resume['run']}*.sta"):
            try:
                f.unlink()
            except OSError:
                pass


if __name__ == "__main__":
    main()

