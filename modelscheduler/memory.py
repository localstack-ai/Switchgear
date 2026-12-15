"""Host system RAM and backend process-tree memory probes (pure stdlib)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

_GIB = 1024.0 * 1024.0 * 1024.0
_KIB_PER_GIB = 1024.0 * 1024.0


@dataclass
class HostMemory:
    total_gb: float = 0.0
    available_gb: float = 0.0
    used_gb: float = 0.0
    source: str = "unknown"

    def to_dict(self) -> dict:
        return {
            "total_gb": round(float(self.total_gb), 2),
            "available_gb": round(float(self.available_gb), 2),
            "used_gb": round(float(self.used_gb), 2),
            "source": self.source,
        }


def _parse_kib_line(value_part: str) -> Optional[int]:
    parts = value_part.split()
    if not parts:
        return None
    try:
        return int(parts[0])
    except (TypeError, ValueError):
        return None


def read_host_memory(meminfo_path: str | Path = "/proc/meminfo") -> HostMemory:
    """Read host system RAM from /proc/meminfo (or sysconf fallback). Never raises."""
    p = Path(meminfo_path)
    try:
        if p.exists():
            vals: dict[str, int] = {}
            for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
                if ":" not in line:
                    continue
                key, rest = line.split(":", 1)
                kb = _parse_kib_line(rest)
                if kb is not None:
                    vals[key.strip()] = kb
            total_kib = vals.get("MemTotal")
            if total_kib and total_kib > 0:
                avail_kib = vals.get("MemAvailable")
                if avail_kib is None:
                    avail_kib = (
                        vals.get("MemFree", 0)
                        + vals.get("Buffers", 0)
                        + vals.get("Cached", 0)
                    )
                avail_kib = max(0, min(total_kib, avail_kib))
                total_gb = total_kib / _KIB_PER_GIB
                available_gb = avail_kib / _KIB_PER_GIB
                used_gb = max(0.0, total_gb - available_gb)
                return HostMemory(
                    total_gb=total_gb,
                    available_gb=available_gb,
                    used_gb=used_gb,
                    source="proc_meminfo",
                )
    except Exception:
        pass

    try:
        page_size = os.sysconf("SC_PAGE_SIZE")
        phys_pages = os.sysconf("SC_PHYS_PAGES")
        if page_size > 0 and phys_pages > 0:
            total_gb = (page_size * phys_pages) / _GIB
            avail_gb = 0.0
            try:
                avail_pages = os.sysconf("SC_AVPHYS_PAGES")
                if avail_pages >= 0:
                    avail_gb = (page_size * avail_pages) / _GIB
            except (ValueError, OSError, AttributeError):
                pass
            return HostMemory(
                total_gb=total_gb,
                available_gb=avail_gb,
                used_gb=max(0.0, total_gb - avail_gb),
                source="sysconf",
            )
    except Exception:
        pass

    return HostMemory()


def _proc_pgid(stat_path: Path) -> Optional[int]:
    try:
        text = stat_path.read_text(encoding="utf-8", errors="replace")
        rparen = text.rfind(")")
        if rparen == -1:
            return None
        fields = text[rparen + 1 :].split()
        # After ')': [0]=state, [1]=ppid, [2]=pgrp
        if len(fields) < 3:
            return None
        return int(fields[2])
    except Exception:
        return None


def _proc_rss_kib(status_path: Path) -> int:
    try:
        for line in status_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("VmRSS:"):
                kb = _parse_kib_line(line.split(":", 1)[1])
                return max(0, kb or 0)
    except Exception:
        pass
    return 0


def read_process_tree_ram_gb(
    pid: Optional[int], proc_root: str | Path = "/proc"
) -> Optional[float]:
    """Sum VmRSS (GiB) across `pid` and all processes sharing its process group."""
    if pid is None or pid <= 0:
        return None
    root = Path(proc_root)
    if not root.exists():
        return None
    try:
        target_pgid = _proc_pgid(root / str(pid) / "stat")
        if target_pgid is None:
            try:
                target_pgid = os.getpgid(pid)
            except OSError:
                target_pgid = pid

        total_kib = 0
        matched = False
        for entry in root.iterdir():
            if not entry.name.isdigit():
                continue
            proc_pid = int(entry.name)
            pgid = _proc_pgid(entry / "stat")
            if proc_pid == pid or (pgid is not None and pgid == target_pgid):
                matched = True
                total_kib += _proc_rss_kib(entry / "status")
        if not matched:
            return None
        return round(total_kib / _KIB_PER_GIB, 2)
    except Exception:
        return None
