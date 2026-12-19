"""Health of a running search, for its log: this process's memory, the machine's free memory (Windows,
through ctypes, no psutil), and a background thread that logs a HEALTH line every so often and marks
problems with WARN so they show at a glance (findstr WARN *.log)."""
import ctypes
import os
import threading
import time
from ctypes import wintypes


class _MemStatus(ctypes.Structure):
    _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


class _ProcMem(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
                ("PrivateUsage", ctypes.c_size_t)]


def free_mb():
    """The machine's free physical memory, MB (None off Windows)."""
    if os.name != "nt":
        return None
    m = _MemStatus(); m.dwLength = ctypes.sizeof(m)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
    return m.ullAvailPhys // 2**20


def total_mb():
    if os.name != "nt":
        return None
    m = _MemStatus(); m.dwLength = ctypes.sizeof(m)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
    return m.ullTotalPhys // 2**20


def proc_mem():
    """(private MB, working set MB, page faults so far) of this process (None off Windows)."""
    if os.name != "nt":
        return None
    p = _ProcMem(); p.cb = ctypes.sizeof(p)
    k, ps = ctypes.windll.kernel32, ctypes.windll.psapi
    k.GetCurrentProcess.restype = wintypes.HANDLE
    ps.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcMem), wintypes.DWORD]
    ps.GetProcessMemoryInfo(k.GetCurrentProcess(), ctypes.byref(p), p.cb)
    return p.PrivateUsage // 2**20, p.WorkingSetSize // 2**20, p.PageFaultCount


class Monitor:
    """Logs `HEALTH ...` every `every` seconds with stats() (a dict of extra fields; must include "jobs",
    the jobs finished so far) and WARN flags:
      lowmem   the machine has under min_free MB free (it will swap: everything slows)
      bigmem   this process's private memory is over max_mb
      slow     jobs/min under a third of the best interval so far, 5 intervals in a row
      swap     this process's working set is under half its private memory (it is being paged out)"""

    def __init__(self, log, stats, every=60, min_free=1024, max_mb=2500):
        self.log, self.stats, self.every, self.min_free, self.max_mb = log, stats, every, min_free, max_mb
        self.t0 = time.time(); self.best = 0.0; self.n = 0; self.slow = 0
        self.last = (self.t0, 0)
        self.stop = threading.Event()
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while not self.stop.wait(self.every):
            try:
                self.log(self.line())
            except Exception as e:  # the monitor must never take the search down
                self.log(f"HEALTH error {e!r}")

    def line(self):
        s = dict(self.stats()); now = time.time()
        jobs = s.pop("jobs"); t, j = self.last; self.last = (now, jobs)
        rate = (jobs - j) * 60 / max(1e-9, now - t); self.n += 1
        warn = []
        fm, pm = free_mb(), proc_mem()
        if fm is not None and fm < self.min_free:
            warn.append("lowmem")
        if pm and pm[0] > self.max_mb:
            warn.append("bigmem")
        if pm and pm[0] > 500 and pm[1] < pm[0] / 2:
            warn.append("swap")
        self.slow = self.slow + 1 if self.n > 3 and self.best > 0 and rate < self.best / 3 else 0
        if self.slow >= 5:  # jobs differ in size (an endgame job plays many moves), so one slow interval means little
            warn.append("slow")
        if self.n > 1:
            self.best = max(self.best, rate)
        extra = " ".join(f"{k}={v}" for k, v in s.items())
        mem = f" priv={pm[0]}MB ws={pm[1]}MB" if pm else ""
        return (f"HEALTH t={now - self.t0:.0f}s jobs/min={rate:.0f} (best {self.best:.0f}){mem}"
                f" free={fm}MB {extra}" + (f" WARN {','.join(warn)}" if warn else ""))
