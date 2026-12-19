"""hv_hist.py --out F.json [--n 96] [--p 0.25] [--kmax 3] [--seed 1] [--len 200]: lateness histories for an 8-way stick
held on the diagonal (the user's keys overlap 1-8 fr on nearly every turn, 2026-12-19): each move is k = 1..kmax fr
late with probability p, and "hv": true makes search.py / fruit_eval.py apply it only to Left/Right -> Up/Down turns."""
import argparse, json, random
ap = argparse.ArgumentParser(); ap.add_argument("--out", required=True); ap.add_argument("--n", type=int, default=96)
ap.add_argument("--p", type=float, default=0.25); ap.add_argument("--kmax", type=int, default=3)
ap.add_argument("--seed", type=int, default=1); ap.add_argument("--len", type=int, default=200)
ap.add_argument("--level", type=int, default=21)
a = ap.parse_args(); rng = random.Random(a.seed)
H = [{"late": [rng.randint(1, a.kmax) if rng.random() < a.p else 0 for _ in range(a.len)], "hv": True} for _ in range(a.n)]
json.dump({str(a.level): H}, open(a.out, "w"))
