"""mk_late_hist.py <out.json> <p> [--n 200] [--len 200] [--seed S] [--level 21]: held-out lateness histories for
death_moves.py in late_cal.py's model: every move 1 frame late with chance p (death_moves applies it to turns and
reverses only)."""
import argparse, json, random
ap = argparse.ArgumentParser(); ap.add_argument("out"); ap.add_argument("p", type=float)
ap.add_argument("--n", type=int, default=200); ap.add_argument("--len", type=int, default=200)
ap.add_argument("--seed", type=int, default=7); ap.add_argument("--level", default="21")
a = ap.parse_args(); rng = random.Random(a.seed)
json.dump({a.level: [[1 if rng.random() < a.p else 0 for _ in range(a.len)] for _ in range(a.n)]}, open(a.out, "w"))
