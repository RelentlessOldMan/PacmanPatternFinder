"""pac21search: looks for a level 21+ Pac-Man route (both fruits) that's safer than nou120 when the player is late,
and keeps looking until the window is closed. Nothing to set up: put pacman.zip (the MAME Pac-Man ROM set) next to
pac21search.exe, or drag it onto the window when asked, and leave it running.

Each search is harness/search.py on pacemu with the ghost-path check (--ghost-paths) and its own random settings, so
PCs running this don't search alike. Every route a search finds is played on time and on 192 late games (the
lateness histories hist_HV21a/b, as harness/fruit_eval.py); only routes that survive more of them than nou120 are
shown, in the window and in FOUND.txt. Closing the window ends the searches; the next start carries on from their
checkpoints.

"pac21search.exe --search ARGS" runs one search, "--score ROUTE" scores one route (what the window starts)."""
import ctypes
import json
import msvcrt
import os
import random
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

FROZEN = getattr(sys, "frozen", False)
BASE = Path(sys.executable if FROZEN else __file__).resolve().parent  # the folder the user unpacked
DATA = Path(getattr(sys, "_MEIPASS", BASE.parent / "harness"))  # bundled hist_*.json, maze.txt, pacemu.dll
WORK = BASE / "work"
ROM = BASE / "pacman.zip"
os.environ.setdefault("PACMAN_ROM", str(ROM))
os.environ.setdefault("PACMAN_STATE_DIR", str(WORK / "state"))
if not FROZEN:
    sys.path[:0] = [str(BASE.parent / "harness"), str(BASE.parent / "emu")]
PC = os.environ.get("COMPUTERNAME", "pc")
BELOW_NORMAL = 0x4000
DOTS = 244

# nou120 on the same 192 late games (harness/fruit_eval.py): levels cleared out of 96 per set
NOU120 = {"frames": 3277, "HV21a": 43, "HV21b": 13}
SCORE_SETS = ["HV21a", "HV21b"]


def search_args(rng):
    """One search's settings, rolled at random so different searches (and PCs) look in different places."""
    px = rng.choice([8, 9, 10, 11, 12])
    k = rng.choice([3, 3, 4])
    beam = rng.choice([150, 200, 300])
    noise = rng.choice([10, 15, 25])
    seed = rng.randrange(1, 10**9)
    label = f"px{px} late{k} beam{beam}"
    args = (f"--levels 21 --need-fruits 2 --history-sims {DATA / 'hist_HV21a.json'} --late-rel --min-ghost 8 "
            f"--ghost-paths {px}:{k} --beam {beam} --safe-after 3 --gap-cost 5 --family-depth 6 --family-cap 12 "
            f"--solutions 20 --workers 3 --empty-cost 10 --max-empty-run 12 --frame-cost 0.6 --endgame 50 "
            f"--endgame-cands 16 --endgame-plans 16 --score-noise {noise} --health-every 60 --seed {seed}")
    return label, seed, args


def run_search(args):
    import search
    sys.argv = ["search.py"] + args
    search.main()


def score(route):
    """Play the route on time and on every lateness history; print one JSON line."""
    from search import parse_seg, tokens
    from worker import Worker
    w = Worker("emu", idle=True); w.cmd("newgame"); w.cmd("level 21"); w.cmd("msave s")
    R = tokens(route)

    def play(h):
        hv = False
        if isinstance(h, dict):
            h, hv = h["late"], h.get("hv")
        w.cmd("mload s L"); held, fr, fruits = "L", 0, 0
        for m, d in enumerate(R, 1):
            k = (h[m - 1] if h and m - 1 < len(h) else 0) if d != held else 0
            if hv and not (held in "LR" and d in "UD"):  # only Left/Right -> Up/Down turns run late
                k = 0
            s = parse_seg(w.cmd(f"seg {d} 4 {k}" if k else f"seg {d} E 0")); held = d; fr += s["fr"]
            fruits += s["fruits"]
            if s["st"] == "clear":
                return fruits >= 2, fr
            if s["st"] != "ok":
                return False, fr
        return False, fr

    ok, fr = play(None)
    out = {"ontime": ok, "frames": fr}
    for name in SCORE_SETS:
        out[name] = sum(play(h)[0] for h in json.load(open(DATA / f"hist_{name}.json"))["21"]) if ok else 0
    print(json.dumps(out), flush=True)


def beats(sc):
    """Safer than nou120: survives more of the unseen set (HV21b) and no fewer of both sets together."""
    return bool(sc) and sc["ontime"] and sc["HV21b"] > NOU120["HV21b"] and \
        sc["HV21a"] + sc["HV21b"] >= NOU120["HV21a"] + NOU120["HV21b"]


def kill_with_me():
    """Put this process (and so every search it starts) in a job that Windows ends when this window closes."""
    from ctypes import wintypes
    k = ctypes.windll.kernel32
    k.CreateJobObjectW.restype = wintypes.HANDLE
    k.GetCurrentProcess.restype = wintypes.HANDLE
    k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]

    class Basic(ctypes.Structure):
        _fields_ = [("a", ctypes.c_int64), ("b", ctypes.c_int64), ("LimitFlags", wintypes.DWORD),
                    ("c", ctypes.c_size_t), ("d", ctypes.c_size_t), ("e", wintypes.DWORD),
                    ("f", ctypes.c_size_t), ("g", wintypes.DWORD), ("h", wintypes.DWORD)]

    class Ext(ctypes.Structure):
        _fields_ = [("basic", Basic), ("io", ctypes.c_uint64 * 6), ("p", ctypes.c_size_t * 4)]

    job = k.CreateJobObjectW(None, None)
    info = Ext(); info.basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    k.SetInformationJobObject(job, 9, ctypes.byref(info), ctypes.sizeof(info))
    k.AssignProcessToJobObject(job, k.GetCurrentProcess())
    return job  # kept open until this process ends


def total_ram_gb():
    class M(ctypes.Structure):
        _fields_ = [("len", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [(n, ctypes.c_ulonglong) for n in "abcdefg"]
    m = M(); m.len = ctypes.sizeof(M)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
    return m.a / 2**30


def rom_ok(path):
    try:
        import emu
        emu.rom(path)
        return True
    except Exception:
        return False


def get_rom():
    while not ROM.exists() or not rom_ok(ROM):
        print("pac21search needs the Pac-Man ROM set (pacman.zip, from MAME).")
        print("Drag pacman.zip onto this window and press Enter:")
        p = Path(input("> ").strip().strip('"'))
        if p.is_file() and rom_ok(p):
            shutil.copy(p, ROM)
        else:
            print("That isn't the Pac-Man ROM set.\n")


def fmt_time(s):
    s = int(s)
    return f"{s // 3600}h{s % 3600 // 60:02d}m" if s >= 3600 else f"{s // 60}m"


def progress(log):
    """(dots eaten by the best route so far, the search's depth in moves) from its log."""
    try:
        with open(log, "rb") as f:
            f.seek(0, 2); f.seek(max(0, f.tell() - 20000))
            text = f.read().decode(errors="replace")
    except OSError:
        return 0, 0
    best = [int(x) for x in re.findall(r" best=(\d+)", text)]
    d = re.findall(r"(?m)^d=(\d+)", text)
    return (max(best) if best else 0), (int(d[-1]) if d else 0)


def new_solutions(log, offsets):
    """Routes in SOLUTION/RESULT lines added to this log since last time (whole lines only)."""
    try:
        with open(log, "rb") as f:
            f.seek(offsets.get(log, 0)); data = f.read()
    except OSError:
        return []
    end = data.rfind(b"\n") + 1
    offsets[log] = offsets.get(log, 0) + end
    out = []
    for l in data[:end].decode(errors="replace").splitlines():
        if " SOLUTION #" in l or l.startswith("RESULT cleared=True"):
            r = l.partition(" route=")[2].strip()
            if r:
                out.append(r)
    return out


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "--search":
        return run_search(sys.argv[2:])
    if len(sys.argv) > 1 and sys.argv[1] == "--score":
        return score(sys.argv[2])
    ctypes.windll.kernel32.SetConsoleTitleW("pac21search")
    _job = kill_with_me()  # noqa: F841
    get_rom()
    (WORK / "state" / "emu").mkdir(parents=True, exist_ok=True)
    logs = WORK / "logs"; logs.mkdir(exist_ok=True)
    state_f = WORK / "state.json"
    st = json.loads(state_f.read_text()) if state_f.exists() else {}
    st.setdefault("running", []); st.setdefault("routes", {}); st.setdefault("offsets", {})
    st.setdefault("done", 0); st.setdefault("dead", 0); st.setdefault("since", time.strftime("%Y-%m-%d %H:%M"))
    st.setdefault("took", [])  # seconds each finished search ran: the only honest guide to time left
    routes = st["routes"]  # route -> {"score": None | {...}, "when", "label", "seed"}
    parallel = max(1, min((os.cpu_count() or 4) // 3, int((total_ram_gb() - 4) // 2)))
    me = [sys.executable] if FROZEN else [sys.executable, __file__]
    rng = random.Random()
    running = {}  # tag -> [Popen, job, start time]
    scoring = None
    events = []

    def save():
        st["running"] = [r[1] for r in running.values()]
        tmp = state_f.with_suffix(".tmp"); tmp.write_text(json.dumps(st, indent=1)); os.replace(tmp, state_f)

    def note(msg):
        events.append(f"{time.strftime('%m-%d %H:%M')}  {msg}"); del events[:-6]

    def start(job, resume=False):
        tag = job["tag"]
        a = job["args"].split() + ["--out", str(logs / f"{tag}.json"), "--checkpoint", str(WORK / f"{tag}.ckpt")]
        if resume:
            a.append("--resume")
        log = open(logs / f"{tag}.log", "a" if resume else "w")
        p = subprocess.Popen(me + ["--search"] + a, stdout=log, stderr=subprocess.STDOUT, cwd=WORK,
                             creationflags=BELOW_NORMAL | subprocess.CREATE_NO_WINDOW)
        running[tag] = [p, job, time.time() - job.get("ran", 0)]
        save()

    def write_found():
        good = sorted(((r, e) for r, e in routes.items() if beats(e["score"])),
                      key=lambda x: (x[1]["score"]["HV21b"] + x[1]["score"]["HV21a"]), reverse=True)
        L = ["Level 21+ routes safer than nou120, best first.",
             "Survived = cleared the level with both fruits, out of 96 games played late (HV21b: games the",
             "search never saw, the fairer test).",
             f"   nou120:  survived HV21b {NOU120['HV21b']}/96, HV21a {NOU120['HV21a']}/96, on time {NOU120['frames']} frames", ""]
        for r, e in good:
            sc = e["score"]
            L += [f"survived HV21b {sc['HV21b']}/96, HV21a {sc['HV21a']}/96, on time {sc['frames']} frames"
                  f"   ({e['when']}, {PC}, {e['label']}, seed {e['seed']})", f"   route={r}", ""]
        if good:
            (BASE / "FOUND.txt").write_text("\n".join(L))
        return len(good)

    def copy_found():
        f = BASE / "FOUND.txt"
        if write_found() and f.exists():
            subprocess.run("clip", input=f.read_text(), text=True, shell=True)
            note("Copied what's been found to the clipboard: paste it to Claude.")
        else:
            note("Nothing better than nou120 to copy yet.")

    def score_step():
        nonlocal scoring
        if scoring:
            p, r, outf = scoring
            if p.poll() is None:
                return
            try:
                routes[r]["score"] = json.loads(outf.read_text().strip().splitlines()[-1])
            except Exception:
                routes[r]["score"] = {"ontime": False, "frames": 0, "HV21a": 0, "HV21b": 0}
            scoring = None; save(); write_found()
            sc = routes[r]["score"]
            if beats(sc):
                note(f"BEATS nou120: survived {sc['HV21b']} + {sc['HV21a']} of 96 + 96 (nou120 "
                     f"{NOU120['HV21b']} + {NOU120['HV21a']}). See FOUND.txt")
                ctypes.windll.user32.FlashWindow(ctypes.windll.kernel32.GetConsoleWindow(), True)
        todo = [r for r, e in routes.items() if e["score"] is None]
        if todo:
            outf = WORK / "score.out"
            p = subprocess.Popen(me + ["--score", todo[0]], stdout=open(outf, "w"), stderr=subprocess.STDOUT,
                                 cwd=WORK, creationflags=BELOW_NORMAL | subprocess.CREATE_NO_WINDOW)
            scoring = (p, todo[0], outf)

    def show():
        good = write_found()
        ctypes.windll.kernel32.SetConsoleTitleW(
            f"pac21search - {good} BEAT nou120" if good else "pac21search - nothing better than nou120 yet")
        os.system("cls")
        print(f"pac21search on {PC}, running since {st['since']}\n")
        if good:
            print("*" * 66 + f"\n   {good} ROUTE(S) BEAT nou120 - press C to copy them, then paste to Claude\n"
                  + "*" * 66 + "\n")
        else:
            print("Nothing better than nou120 yet. (Found routes appear here and in FOUND.txt.)\n")
        print(f"Searching ({len(running)} at once):")
        for tag, (p, job, t0) in running.items():
            dots, d = progress(logs / f"{tag}.log")
            el = time.time() - t0
            if st["took"]:  # a search's progress through the level isn't steady (the end is slowest): go by past searches
                avg = sum(st["took"]) / len(st["took"])
                left = f"about {fmt_time(avg - el)} left" if avg > el else "running long"
            else:
                left = "time left: known after the first search ends"
            print(f"   {job['label']:<20} best route so far eats {100 * dots // DOTS:3d}% of the dots"
                  f"   running {fmt_time(el):>6}   {left}")
        checked = sum(1 for e in routes.values() if e["score"] is not None)
        print(f"\nSearches finished: {st['done']} ({st['dead']} found nothing).  Routes checked against nou120: "
              f"{checked}" + ("  (checking one now)" if scoring else ""))
        if events:
            print("\n" + "\n".join(events))
        print("\nC = copy what's been found (to paste to Claude). Leave this window open; closing it stops the"
              "\nsearch, and next time it carries on.")

    for job in st["running"]:  # cut off last time: carry on
        start(job, resume=(WORK / f"{job['tag']}.ckpt").exists())
    shown = 0
    while True:
        while len(running) < parallel:
            label, seed, args = search_args(rng)
            tag = f"{time.strftime('%m%d_%H%M')}_s{seed}"
            start({"tag": tag, "label": label, "seed": seed, "args": args})
        for tag, (p, job, t0) in list(running.items()):
            for r in new_solutions(str(logs / f"{tag}.log"), st["offsets"]):
                if r not in routes:
                    routes[r] = {"score": None, "when": time.strftime("%Y-%m-%d %H:%M"), "label": job["label"],
                                 "seed": job["seed"]}
            job["ran"] = time.time() - t0
            if p.poll() is not None:
                del running[tag]
                ck = WORK / f"{tag}.ckpt"
                if ck.exists():
                    ck.unlink()
                st["done"] += 1
                st["took"] = (st["took"] + [time.time() - t0])[-20:]
                st["dead"] += not any(e["seed"] == job["seed"] for e in routes.values())
                if time.time() - t0 < 120:  # failing at once: something's wrong, don't spin
                    note("A search stopped right away; trying again in 10 minutes. (work\\logs has the details)")
                    show(); time.sleep(600)
                save()
        score_step()
        if time.time() - shown > 30:
            shown = time.time(); save(); show()

        for _ in range(50):  # wait 5 s, watching for C (copy)
            if msvcrt.kbhit() and msvcrt.getwch().lower() == "c":
                copy_found(); show()
            time.sleep(0.1)


if __name__ == "__main__":
    main()
