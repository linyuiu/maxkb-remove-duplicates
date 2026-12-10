"""Size the text worker pool and its caches against the effective resource limits."""

from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
import sys


CGROUP_ROOT = Path("/sys/fs/cgroup")
PROCESS_RESERVE_BYTES = 64 * 1024**2


def cgroup_paths(controller):
    try:
        memberships = Path("/proc/self/cgroup").read_text().splitlines()
    except OSError:
        memberships = []
    roots = {CGROUP_ROOT, CGROUP_ROOT / controller}
    for line in memberships:
        _, controllers, group = line.split(":", 2)
        relative = Path(group.lstrip("/"))
        if ".." in relative.parts:
            continue
        if not controllers:
            root = CGROUP_ROOT
        elif controller in controllers.split(","):
            root = CGROUP_ROOT / controllers
            roots.add(root)
        else:
            continue
        roots.update(root / path for path in (relative, *relative.parents))
    return roots


def cgroup_values(paths, *filenames):
    for path in paths:
        try:
            yield tuple((path / name).read_text().strip() for name in filenames)
        except OSError:
            continue


def effective_cpus():
    cpus = getattr(os, "process_cpu_count", os.cpu_count)() or 1
    if hasattr(os, "sched_getaffinity"):
        cpus = min(cpus, len(os.sched_getaffinity(0)))
    paths = cgroup_paths("cpu")
    for (limit,) in cgroup_values(paths, "cpu.max"):
        quota, period = limit.split()
        if quota != "max" and int(period) > 0:
            cpus = min(cpus, max(1, int(quota) // int(period)))
    for quota, period in cgroup_values(paths, "cpu.cfs_quota_us", "cpu.cfs_period_us"):
        if int(quota) > 0 and int(period) > 0:
            cpus = min(cpus, max(1, int(quota) // int(period)))
    return cpus


def effective_memory():
    limits = []
    try:
        limits.append(os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE"))
    except (OSError, ValueError):
        if sys.platform == "darwin":
            try:
                limits.append(int(subprocess.check_output(["/usr/sbin/sysctl", "-n", "hw.memsize"], timeout=2)))
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
    paths = cgroup_paths("memory")
    for filename in ("memory.max", "memory.limit_in_bytes"):
        limits.extend(int(value) for (value,) in cgroup_values(paths, filename) if value.isdecimal())
    return min((limit for limit in limits if 0 < limit < 1 << 60), default=0)


@dataclass(frozen=True)
class TextResources:
    workers: int
    memory_bytes: int
    parent_cache_bytes: int
    worker_cache_bytes: int

    @classmethod
    def for_limits(cls, cpus, memory_bytes, *, parallel=True):
        budget = memory_bytes // 2
        # Reserve space for the coordinator and worker interpreters before sizing caches.
        workers = min(cpus // 2, budget // PROCESS_RESERVE_BYTES - 1) if parallel else 1
        workers = max(1, workers)
        processes = workers + 1 if workers > 1 else 1
        per_process = max(0, budget // processes - PROCESS_RESERVE_BYTES)
        return cls(workers, budget, per_process, per_process if workers > 1 else 0)

    @classmethod
    def detect(cls, *, parallel=True):
        return cls.for_limits(effective_cpus(), effective_memory(), parallel=parallel)
