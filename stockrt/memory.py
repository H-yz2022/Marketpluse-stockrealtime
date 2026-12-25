"""Keeping the server's memory down (Streamlit Community Cloud stops an app that goes over its limit: emails from
11 to 18 Dec 2026, "temporarily restricting access").

On Linux, the allocator behind Python (glibc malloc) gives each thread that allocates its own memory arena - up to
8 per CPU core - and rarely hands freed memory back to the system. The worker downloads with up to 24 threads and
builds pandas tables in them, so its memory crept up job after job, and the web process (a thread per visitor, the
scheduler, the job supervisor) the same. Two arenas per process and a trim after each job keep it flat. Windows and
macOS have their own allocators: everything here does nothing there.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import gc
import os
import sys

M_ARENA_MAX = -8          # mallopt parameter (glibc's malloc.h)
ARENAS = 2


def _libc():
    if not sys.platform.startswith("linux"):
        return None
    try:
        return ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6")
    except OSError:
        return None


def limit_arenas(n: int = ARENAS) -> bool:
    """At most `n` malloc arenas for this process from now on (threads started later share them)."""
    libc = _libc()
    if libc is None or not hasattr(libc, "mallopt"):
        return False
    return bool(libc.mallopt(M_ARENA_MAX, n))


def trim() -> None:
    """Collect garbage and return the freed memory to the system."""
    gc.collect()
    libc = _libc()
    if libc is not None and hasattr(libc, "malloc_trim"):
        libc.malloc_trim(0)


def env(base: dict | None = None) -> dict:
    """Environment for a child process: two arenas from its very first allocation."""
    e = dict(os.environ if base is None else base)
    e.setdefault("MALLOC_ARENA_MAX", str(ARENAS))
    return e


def rss_mb(pid: int | None = None) -> float | None:
    """A process's resident memory in MB (Linux: /proc; elsewhere psutil when installed; else None)."""
    pid = pid or os.getpid()
    try:
        with open(f"/proc/{pid}/status", encoding="ascii") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except OSError:
        pass
    try:
        import psutil

        return psutil.Process(pid).memory_info().rss / 2**20
    except Exception:  # noqa: BLE001 - not installed, or the process is gone
        return None


def container_mb() -> tuple[float | None, float | None]:
    """(used, limit) of the whole container in MB, from its cgroup - what Streamlit Cloud measures. (None, None)
    outside a container."""
    for used_f, limit_f in (("/sys/fs/cgroup/memory.current", "/sys/fs/cgroup/memory.max"),
                            ("/sys/fs/cgroup/memory/memory.usage_in_bytes",
                             "/sys/fs/cgroup/memory/memory.limit_in_bytes")):
        try:
            with open(used_f) as f:
                used = int(f.read().strip()) / 2**20
        except (OSError, ValueError):
            continue
        try:
            with open(limit_f) as f:
                raw = f.read().strip()
            limit = None if raw == "max" or int(raw) > 2**50 else int(raw) / 2**20
        except (OSError, ValueError):
            limit = None
        return used, limit
    return None, None
