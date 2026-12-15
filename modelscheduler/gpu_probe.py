"""Vendor-agnostic GPU discovery probes.

One probe class per vendor; each probe() -> list[GpuInfo] and never raises
(missing CLI / timeout / bad JSON -> []). discover_gpus() runs all probes,
merges, filters, and assigns global sequential ids.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

VENDOR_NAMES = {"amd": "AMD ROCm", "nvidia": "NVIDIA CUDA", "intel": "INTEL",
                "vulkan": "VULKAN", "apple": "APPLE", "generic": "GENERIC", "custom": "GENERIC"}

VENDOR_IDS = {"0x1002": "amd", "0x10de": "nvidia", "0x8086": "intel", "0x1e0f": "intel"}


@dataclass
class GpuInfo:
    id: int = 0
    key: str = ""
    vendor: str = "generic"
    vendor_index: int = 0
    name: str = ""
    uuid: Optional[str] = None
    total_vram_gb: float = 0.0
    used_vram_gb: float = 0.0
    temp_c: Optional[float] = None
    util_pct: Optional[float] = None
    power_w: Optional[float] = None
    source: str = "unknown"

    def to_dict(self) -> dict:
        return {
            "id": self.id, "key": self.key, "vendor": self.vendor,
            "vendor_index": self.vendor_index, "name": self.name, "uuid": self.uuid,
            "total_vram_gb": round(self.total_vram_gb, 2),
            "used_vram_gb": round(self.used_vram_gb, 2),
            "temp_c": self.temp_c, "util_pct": self.util_pct, "power_w": self.power_w,
            "source": self.source,
        }


def _num(v: Any) -> Optional[float]:
    if v is None:
        return None
    if isinstance(v, str):
        v = v.strip()
        if not v or v.upper() in ("N/A", "NA", "NONE", "NULL", "-"):
            return None
        try:
            return float(v.replace(",", "").split()[0])
        except (ValueError, IndexError):
            return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _run(cmd, timeout=5.0, runner=None):
    """Run a command; return (stdout, None) or (None, error). Never raises."""
    if runner is not None:
        try:
            return runner(cmd), None
        except Exception as e:
            return None, e
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            return None, RuntimeError(r.stderr.strip() or f"exit {r.returncode}")
        return r.stdout, None
    except FileNotFoundError:
        return None, FileNotFoundError(cmd[0])
    except subprocess.TimeoutExpired:
        return None, TimeoutError(cmd[0])
    except Exception as e:
        return None, e


_ASIC_CACHE = {"ts": 0.0, "runner": None, "names": {}}


def amd_asic_names(runner=None, ttl_s: float = 60.0) -> dict:
    """Map amd-smi vendor_index -> market_name from `amd-smi static --asic --json`.

    Guarded (missing CLI / timeout / bad JSON -> {}) and cached for ttl_s.
    """
    now = time.time()
    if _ASIC_CACHE["runner"] is runner and (now - _ASIC_CACHE["ts"]) < ttl_s:
        return dict(_ASIC_CACHE["names"])
    names: dict = {}
    if shutil.which("amd-smi") is not None or runner is not None:
        out, err = _run(["amd-smi", "static", "--asic", "--json"], runner=runner)
        if out:
            try:
                data = json.loads(out)
                for g in data.get("gpu_data", []) if isinstance(data, dict) else []:
                    if not isinstance(g, dict):
                        continue
                    idx = _num(g.get("gpu"))
                    asic = g.get("asic") or {}
                    name = asic.get("market_name") or asic.get("product_name")
                    if idx is not None and name:
                        names[int(idx)] = str(name).strip()
            except Exception:
                pass
    _ASIC_CACHE.update({"ts": now, "runner": runner, "names": names})
    return dict(names)


def _mib_to_gb(v: Any) -> Optional[float]:
    n = _num(v)
    return n / 1024.0 if n is not None else None


def _mb_to_gb(v: Any) -> Optional[float]:
    n = _num(v)
    return n / 1024.0 if n is not None else None


# ---------------- probes ----------------

class NvidiaSmiProbe:
    name = "nvidia"

    def probe(self, runner=None) -> list:
        if shutil.which("nvidia-smi") is None and runner is None:
            return []
        out, err = _run([
            "nvidia-smi",
            "--query-gpu=index,name,memory.total,memory.used,temperature.gpu,utilization.gpu,power.draw,uuid",
            "--format=csv,noheader,nounits",
        ], runner=runner)
        if out is None:
            return []
        return parse_nvidia_smi_csv(out)


def parse_nvidia_smi_csv(text: str) -> list:
    gpus = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 8:
            continue
        idx = _num(parts[0])
        if idx is None:
            continue
        name = parts[1]
        total = _mib_to_gb(parts[2])
        used = _mib_to_gb(parts[3])
        temp = _num(parts[4])
        util = _num(parts[5])
        power = _num(parts[6])
        uuid = parts[7] if parts[7] and parts[7].upper() != "N/A" else None
        gpus.append(GpuInfo(
            vendor="nvidia", vendor_index=int(idx), name=name, uuid=uuid,
            total_vram_gb=total or 0.0, used_vram_gb=used or 0.0,
            temp_c=temp, util_pct=util, power_w=power, source="nvidia-smi",
        ))
    return gpus


class AmdSmiProbe:
    name = "amd"

    def probe(self, runner=None) -> list:
        if shutil.which("amd-smi") is None and runner is None:
            return []
        out, err = _run(["amd-smi", "metric", "-m", "-u", "-t", "-p", "--json"], runner=runner)
        if out is None:
            return []
        return parse_amd_smi_json(out)


def _amd_val(v: Any) -> Optional[float]:
    """Extract numeric value from amd-smi {value, unit} or plain value."""
    if isinstance(v, dict):
        return _num(v.get("value"))
    return _num(v)


def parse_amd_smi_json(text: str) -> list:
    try:
        data = json.loads(text)
    except Exception:
        return []
    gpu_data = data.get("gpu_data", data if isinstance(data, list) else [])
    gpus = []
    for g in gpu_data:
        if not isinstance(g, dict):
            continue
        idx = _num(g.get("gpu"))
        if idx is None:
            continue
        usage = g.get("usage") or {}
        power = g.get("power") or {}
        temp = g.get("temperature") or {}
        mem = g.get("mem_usage") or {}
        util = _amd_val((usage.get("gfx_activity") if isinstance(usage, dict) else None))
        power_w = _amd_val((power.get("socket_power") if isinstance(power, dict) else None))
        temp_c = _amd_val((temp.get("edge") if isinstance(temp, dict) else None))
        total_mb = _amd_val((mem.get("total_vram") if isinstance(mem, dict) else None))
        used_mb = _amd_val((mem.get("used_vram") if isinstance(mem, dict) else None))
        gpus.append(GpuInfo(
            vendor="amd", vendor_index=int(idx), name="AMD GPU",
            total_vram_gb=(total_mb / 1024.0 if total_mb is not None else 0.0),
            used_vram_gb=(used_mb / 1024.0 if used_mb is not None else 0.0),
            temp_c=temp_c, util_pct=util, power_w=power_w, source="amd-smi",
        ))
    return gpus


class RocmSmiProbe:
    name = "amd"

    def probe(self, runner=None) -> list:
        if shutil.which("rocm-smi") is None and runner is None:
            return []
        out, err = _run(["rocm-smi", "--json"], runner=runner)
        if out is None:
            return []
        return parse_rocm_smi_json(out)


def parse_rocm_smi_json(text: str) -> list:
    try:
        data = json.loads(text)
    except Exception:
        return []
    gpus = []
    for key, card in data.items():
        if not isinstance(card, dict):
            continue
        m = None
        if isinstance(key, str):
            import re
            mm = re.search(r"card(\d+)", key)
            if mm:
                m = int(mm.group(1))
        if m is None:
            m = _num(card.get("card"))
        if m is None:
            continue
        name = card.get("Card series") or card.get("Card model") or card.get("name") or "AMD GPU"
        total_mb = _num(card.get("VRAM Total") or card.get("VRAM total") or card.get("total_vram"))
        used_mb = _num(card.get("VRAM Used") or card.get("VRAM used") or card.get("used_vram"))
        temp = _num(card.get("Temperature (Sensor edge)") or card.get("Temperature") or card.get("temp"))
        util = _num(card.get("GPU use (%)") or card.get("GPU use") or card.get("utilization"))
        power = _num(card.get("Power") or card.get("power"))
        gpus.append(GpuInfo(
            vendor="amd", vendor_index=int(m), name=str(name),
            total_vram_gb=(total_mb / 1024.0 if total_mb is not None else 0.0),
            used_vram_gb=(used_mb / 1024.0 if used_mb is not None else 0.0),
            temp_c=temp, util_pct=util, power_w=power, source="rocm-smi",
        ))
    return gpus


class SysfsProbe:
    name = "sysfs"

    def probe(self, runner=None) -> list:
        root = Path("/sys/class/drm")
        if not root.exists():
            return []
        raw = []
        for card in sorted(root.glob("card*")):
            device = card / "device"
            if not device.exists():
                continue
            vendor_hex = _read_text(device / "vendor")
            vendor = VENDOR_IDS.get(vendor_hex.strip().lower() if vendor_hex else "", "generic")
            if vendor == "generic":
                continue
            total_bytes = _read_int(device / "mem_info_vram_total")
            used_bytes = _read_int(device / "mem_info_vram_used")
            busy = _read_int(device / "gpu_busy_percent")
            if total_bytes is None:
                continue
            name = _read_text(device / "product_name") or f"{vendor} GPU"
            temp_c = _hwmon_temp(device)
            power_w = _hwmon_power(device)
            raw.append((vendor, name.strip(), total_bytes, used_bytes, busy, temp_c, power_w))
        # assign vendor_index sequentially within each vendor group (stable by card order)
        gpus = []
        counters = {}
        for vendor, name, total_bytes, used_bytes, busy, temp_c, power_w in raw:
            idx = counters.get(vendor, 0)
            counters[vendor] = idx + 1
            gpus.append(GpuInfo(
                vendor=vendor, vendor_index=idx, name=name,
                total_vram_gb=total_bytes / (1024.0 ** 3),
                used_vram_gb=(used_bytes or 0) / (1024.0 ** 3),
                temp_c=temp_c, util_pct=float(busy) if busy is not None else None,
                power_w=power_w, source="sysfs",
            ))
        return gpus


def _read_text(p: Path) -> Optional[str]:
    try:
        return p.read_text().strip()
    except Exception:
        return None


def _read_int(p: Path) -> Optional[int]:
    t = _read_text(p)
    if t is None:
        return None
    try:
        return int(t.split()[0])
    except (ValueError, IndexError):
        return None


def _card_index(card: Path) -> int:
    import re
    m = re.search(r"card(\d+)", card.name)
    return int(m.group(1)) if m else 0


def _hwmon_temp(device: Path) -> Optional[float]:
    for hw in sorted(device.glob("hwmon*")):
        for f in ("temp1_input", "temp1_max"):
            t = _read_int(hw / f)
            if t is not None:
                return t / 1000.0 if t > 100 else float(t)
    return None


def _hwmon_power(device: Path) -> Optional[float]:
    for hw in sorted(device.glob("hwmon*")):
        for f in ("power1_average", "power1_input", "power1_max"):
            t = _read_int(hw / f)
            if t is not None:
                return t / 1_000_000.0 if t > 1000 else float(t)
    return None


class IntelProbe:
    name = "intel"

    def probe(self, runner=None) -> list:
        if shutil.which("xpu-smi") is None and runner is None:
            return []
        out, err = _run(["xpu-smi", "discovery", "--json"], runner=runner)
        if out is None:
            return []
        try:
            data = json.loads(out)
        except Exception:
            return []
        gpus = []
        for i, g in enumerate(data if isinstance(data, list) else data.get("gpus", [])):
            if not isinstance(g, dict):
                continue
            gpus.append(GpuInfo(
                vendor="intel", vendor_index=int(_num(g.get("index") or i) or i),
                name=str(g.get("name") or "Intel GPU"),
                total_vram_gb=_num(g.get("total_vram_gb") or g.get("memory_total_gb")) or 0.0,
                used_vram_gb=_num(g.get("used_vram_gb") or g.get("memory_used_gb")) or 0.0,
                temp_c=_num(g.get("temperature_c") or g.get("temp_c")),
                util_pct=_num(g.get("utilization_pct") or g.get("util_pct")),
                power_w=_num(g.get("power_w") or g.get("power")),
                source="xpu-smi",
            ))
        return gpus


class VulkanProbe:
    name = "vulkan"

    def probe(self, runner=None) -> list:
        if shutil.which("vulkaninfo") is None and runner is None:
            return []
        out, err = _run(["vulkaninfo", "--summary"], runner=runner)
        if out is None:
            return []
        return parse_vulkaninfo_summary(out)


def parse_vulkaninfo_summary(text: str) -> list:
    gpus = []
    idx = 0
    for line in text.splitlines():
        line = line.strip()
        if "deviceName" in line:
            name = line.split("=", 1)[-1].strip().strip('"')
            gpus.append(GpuInfo(vendor="vulkan", vendor_index=idx, name=name, source="vulkaninfo"))
            idx += 1
    return gpus


class AppleProbe:
    name = "apple"

    def probe(self, runner=None) -> list:
        if shutil.which("system_profiler") is None and runner is None:
            return []
        out, err = _run(["system_profiler", "SPDisplaysDataType", "-json"], runner=runner)
        if out is None:
            return []
        try:
            data = json.loads(out)
        except Exception:
            return []
        gpus = []
        for i, disp in enumerate(data.get("SPDisplaysDataType", []) if isinstance(data, dict) else []):
            if not isinstance(disp, dict):
                continue
            mem = _num(disp.get("spdisplays_vram") or disp.get("vram"))
            gpus.append(GpuInfo(
                vendor="apple", vendor_index=i,
                name=str(disp.get("spdisplays_chipset_model") or disp.get("model") or "Apple GPU"),
                total_vram_gb=(mem / (1024.0 ** 3) if mem and mem > 1e9 else (mem or 0.0)),
                source="system_profiler",
            ))
        return gpus


class CustomGpuProbe:
    """Manual definitions from settings.custom_gpus."""
    name = "custom"

    def __init__(self, custom_gpus=None):
        self.custom_gpus = custom_gpus or []

    def probe(self, runner=None) -> list:
        gpus = []
        for i, g in enumerate(self.custom_gpus):
            if not isinstance(g, dict):
                continue
            gpus.append(GpuInfo(
                vendor=str(g.get("vendor", "generic")).lower(),
                vendor_index=int(_num(g.get("vendor_index") or i) or i),
                name=str(g.get("name") or "Custom GPU"),
                total_vram_gb=_num(g.get("vram_gb")) or 0.0,
                used_vram_gb=_num(g.get("used_vram_gb")) or 0.0,
                temp_c=_num(g.get("temp_c")),
                util_pct=_num(g.get("util_pct")),
                power_w=_num(g.get("power_w")),
                source="custom",
            ))
        return gpus


# ---------------- merge / assign ----------------

def discover_gpus(settings=None, runner=None, probes=None) -> list:
    """Run all probes, merge, filter, assign global ids."""
    ignore = set(getattr(settings, "ignore_gpus", []) or [])
    min_vram = float(getattr(settings, "min_vram_gb", 4.0) or 4.0)
    custom = getattr(settings, "custom_gpus", []) or []
    if probes is None:
        probes = [NvidiaSmiProbe(), AmdSmiProbe(), RocmSmiProbe(), SysfsProbe(),
                  IntelProbe(), VulkanProbe(), AppleProbe(), CustomGpuProbe(custom)]
    # dedup amd-smi vs rocm-smi vs sysfs by (vendor, vendor_index)
    seen = {}
    for p in probes:
        try:
            found = p.probe(runner=runner)
        except Exception:
            found = []
        for g in found:
            if g.total_vram_gb < min_vram:
                continue
            key = (g.vendor, g.vendor_index)
            # first probe wins; amd-smi/rocm-smi preferred over sysfs by probe order
            if key in seen:
                continue
            seen[key] = g
    # drop ignored vendor_indexes (ignore_gpus refers to global-ish indices; also match vendor_index)
    out = []
    for (vendor, vidx), g in seen.items():
        if vidx in ignore:
            continue
        out.append(g)
    out.sort(key=lambda g: (g.vendor, g.vendor_index))
    # prefer the amd-smi asic market_name over the generic "AMD GPU" label
    if any(g.vendor == "amd" for g in out):
        asic_names = amd_asic_names(runner=runner)
        for g in out:
            if g.vendor != "amd":
                continue
            nm = asic_names.get(g.vendor_index)
            if nm:
                g.name = nm
    for i, g in enumerate(out):
        g.id = i
        g.key = f"{g.vendor}:{g.vendor_index}"
    return out
