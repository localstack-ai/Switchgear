"""Cached GPU telemetry facade.

Wraps gpu_probe.discover_gpus with a short TTL cache (~2s) and a 5s subprocess
timeout. Never raises; returns [] on failure.
"""
from __future__ import annotations

import time
from typing import Optional

from .gpu_probe import discover_gpus, GpuInfo


class GpuTelemetry:
    def __init__(self, settings=None, ttl_s: float = 2.0):
        self.settings = settings
        self.ttl_s = ttl_s
        self._cache: Optional[list] = None
        self._cache_ts: float = 0.0

    def refresh(self, force: bool = False) -> list:
        now = time.time()
        if not force and self._cache is not None and (now - self._cache_ts) < self.ttl_s:
            return self._cache
        try:
            gpus = discover_gpus(self.settings)
        except Exception:
            gpus = []
        self._cache = gpus
        self._cache_ts = now
        return gpus

    def host_gpus(self) -> list:
        """Real discovered GPUs (may be [] when no GPU CLIs are present)."""
        return self.refresh()

    def invalidate(self):
        self._cache = None
        self._cache_ts = 0.0
