"""Energizer timing math for search.py --pill-probe / --blue-bound (all 16 ghosts).

Blue time is counted in moving frames (emu_server.blue_state: the fright counter stands still through each
ghost-eat freeze). Speeds are the arcade's (Pac-Man Dossier) blue-time speeds, 100% = 1.25 px a frame:
Pac-Man 90% / 95% / 100% (L1 / L2-4 / L5+), the ghosts 50% / 55% / 60%. A tile is 8 px.

tour(): the shortest walk (maze tiles) from Pac-Man through every blue ghost, best order.
  est   - the ghosts standing still: a guide to how well the four are lined up, not a proof.
  bound - each ghost may have come up to VG * blue frames towards Pac-Man (so each leg shrinks by that on both
          ends) and Pac-Man may cut corners: a lower bound. Longer than the blue time left -> the 4 can't be eaten.
"""
import itertools
import maze

PX = 1.25
HOUSE_DOOR = (13, 11)  # a ghost inside the house (walls in maze.txt) is measured from its door


def speeds(level):
    vp = 0.90 if level == 1 else 0.95 if level <= 4 else 1.0
    vg = 0.50 if level == 1 else 0.55 if level <= 4 else 0.60
    return vp * PX, vg * PX


def _d(a, b):
    if not maze.is_open(*a):
        a = HOUSE_DOOR
    if not maze.is_open(*b):
        b = HOUSE_DOOR
    return maze.bfs_dist(a, {b})


def tour(p, gs, shrink_first=0.0, shrink=0.0):
    if not gs:
        return 0.0
    best = 1e9
    for order in itertools.permutations(gs):
        t, at = 0.0, p
        for k, g in enumerate(order):
            t += max(0.0, _d(at, g) - (shrink_first if k == 0 else shrink))
            at = g
            if t >= best:
                break
        best = min(best, t)
    return best


def est_frames(blue, level, p, gs):
    """Frames to walk the ghosts-standing-still tour."""
    vp, _ = speeds(level)
    return tour(p, gs) * 8 / vp


def bound_frames(blue, level, p, gs):
    """A lower bound on the moving frames needed to eat every ghost in gs (see the module doc)."""
    vp, vg = speeds(level)
    r = vg * blue / 8 + 1  # tiles a ghost can come towards Pac-Man, +1 for tile rounding
    return max(0.0, tour(p, gs, r, 2 * r) * 8 / vp - 8)  # -8: corner cutting (up to 4 px a turn)


def doomed(state):
    """state = emu_server.blue_state(); True when the blue ghosts left can't all be reached in the blue time left."""
    blue, p, level, gs = state
    return bool(gs) and bound_frames(blue, level, tuple(p), [tuple(g) for g in gs]) > blue


def shortfall(probe):
    """--pill-probe: for the best energizer probed, how many frames the still-ghost tour runs past the blue time
    (0 = the four look reachable; None = no energizer in range). Dead / unreached probes count as far off."""
    best = None
    for t, st, n, state in probe:
        if st == "far":
            continue
        if st != "ate":
            s = 120.0
        else:
            blue, p, level, gs = state
            s = max(0.0, est_frames(blue, level, tuple(p), [tuple(g) for g in gs]) - blue) + 4 * (4 - len(gs)) * 8
        best = s if best is None else min(best, s)
    return best
