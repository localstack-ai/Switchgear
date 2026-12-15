"""Scheduler engine: queue, placement, holds, state machine.

Pure synchronous logic with an injectable clock (tests fast-forward time).
Backends are live processes: the caller (app/proxy) signals readiness via
mark_ready() and completes jobs via complete_job() when the actual request
finishes.
"""
from __future__ import annotations

import math
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .config import ModelSpec, Settings
from .events import EventBus
from .gpu_probe import GpuInfo
from .memory import HostMemory, read_host_memory
from .stepdown import StepDownState

# ---------------------------------------------------------------- models

JOB_STATUSES = ("queued", "waiting_model", "running", "done", "failed", "cancelled")
INSTANCE_STATES = ("loading", "ready", "unloading")


@dataclass
class Job:
    id: str
    model_id: str
    kind: str = "chat"
    priority: int = 0
    source: str = "async"
    payload: dict = field(default_factory=dict)
    status: str = "queued"
    created: float = 0.0
    started: Optional[float] = None
    finished: Optional[float] = None
    wait_s: float = 0.0
    duration_s: float = 0.0
    gpus: list = field(default_factory=list)
    result: Optional[dict] = None
    error: Optional[str] = None
    reason: Optional[str] = None
    seq: int = 0
    done_at: Optional[float] = None
    _requeued_at_front: bool = False
    instance_key: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "id": self.id, "model_id": self.model_id, "kind": self.kind,
            "priority": self.priority, "source": self.source,
            "status": self.status, "created": self.created,
            "started": self.started, "finished": self.finished,
            "wait_s": round(self.wait_s, 2), "duration_s": round(self.duration_s, 2),
            "gpus": list(self.gpus), "result": self.result,
            "error": self.error, "reason": self.reason,
        }


@dataclass
class Instance:
    model_id: str
    replica_n: int
    gpus: list = field(default_factory=list)
    state: str = "loading"
    active: int = 0
    max_concurrency: int = 1
    pinned: bool = False
    last_activity: float = 0.0
    hold_seconds: int = 900
    hold_deadline: float = 0.0
    hold_total_s: int = 900
    device_env: dict = field(default_factory=dict)
    ready_at: float = 0.0
    created_at: float = 0.0
    hold_expired_emitted: bool = False
    # unique per load; distinguishes a re-armed instance from the one it
    # replaces even when both share the same key ("model#0")
    uid: str = field(default_factory=lambda: uuid.uuid4().hex)

    @property
    def key(self) -> str:
        return f"{self.model_id}#{self.replica_n}"

    def hold_remaining_s(self, now: float) -> float:
        return max(0.0, self.hold_deadline - now)

    def evictable(self, now: float) -> bool:
        return (self.state == "ready" and self.active == 0
                and not self.pinned and now >= self.hold_deadline)

    def to_dict(self, now: float) -> dict:
        return {
            "model_id": self.model_id, "replica_n": self.replica_n,
            "gpus": list(self.gpus), "state": self.state,
            "active": self.active, "max_concurrency": self.max_concurrency,
            "pinned": self.pinned,
            "hold_remaining_s": round(self.hold_remaining_s(now), 1),
            "hold_total_s": self.hold_total_s,
            "last_activity": self.last_activity,
            "device_env": dict(self.device_env),
            "created_at": self.created_at,
        }


# ---------------------------------------------------------------- clock

class FakeClock:
    """Injectable clock for tests."""

    def __init__(self, t: float = 0.0):
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float):
        self.t += s


def default_clock() -> Callable[[], float]:
    return time.time


# ---------------------------------------------------------------- scheduler

class Scheduler:
    def __init__(self, settings: Settings, models: list, events: Optional[EventBus] = None,
                 clock: Optional[Callable[[], float]] = None,
                 gpu_inventory: Optional[list] = None,
                 memory_provider: Optional[Callable[[], HostMemory]] = None):
        self.settings = settings
        self.models: dict[str, ModelSpec] = {m.id: m for m in models}
        self.events = events if events is not None else EventBus()
        self.clock = clock or default_clock()
        self._inventory = gpu_inventory  # list[GpuInfo]; None -> build from settings
        self._memory_provider = memory_provider
        self.jobs: dict[str, Job] = {}
        self.instances: dict[str, Instance] = {}
        self._seq = 0
        self._loading_models: set = set()
        self._scale_out_blocked: dict[str, str] = {}
        self.stepdown: Optional[StepDownState] = None
        # live mode: uids of unloaded instances whose backend process has not
        # been confirmed stopped yet. Default/idle autoload waits on these so
        # a reload is always stop-then-start, never overlapping.
        self.pending_stops: set = set()

    # ---------- inventory ----------

    def host_memory(self) -> HostMemory:
        if self._memory_provider is not None:
            return self._memory_provider()
        return read_host_memory()

    def _available_ram_gb(self, ignore: Optional[set] = None) -> Optional[float]:
        mem = self.host_memory()
        if mem is None or mem.total_gb <= 0:
            return None
        avail = float(mem.available_gb)
        for inst in self.instances.values():
            m = self.models.get(inst.model_id)
            if m is None:
                continue
            ram_need = model_ram_gb(m)
            if ram_need <= 0:
                continue
            is_ignored = bool(ignore and inst.key in ignore)
            if inst.state == "loading" and not is_ignored:
                avail -= ram_need
            elif is_ignored and inst.state == "ready":
                avail += ram_need
        return max(0.0, avail)

    def _has_enough_ram(self, model: ModelSpec, ignore: Optional[set] = None) -> tuple[bool, str]:
        need = model_ram_gb(model)
        if need <= 0:
            return True, ""
        avail = self._available_ram_gb(ignore=ignore)
        if avail is None:
            return True, ""
        floor = float(getattr(self.settings, "min_free_ram_gb", 4.0) or 0.0)
        if avail - need < floor:
            return (
                False,
                f"insufficient system RAM for {model.id!r}: needs {need:.1f} GB + {floor:.1f} GB headroom, only {avail:.1f} GB available",
            )
        return True, ""

    def inventory(self) -> list:
        if self._inventory is not None:
            return self._inventory
        from .gpu import GpuTelemetry
        return GpuTelemetry(self.settings).host_gpus()

    def set_inventory(self, gpus: list):
        self._inventory = gpus

    def apply_settings(self, new_settings):
        """Swap the live settings object and refresh hold deadlines."""
        self.settings = new_settings
        now = self._now()
        for inst in self.instances.values():
            model = self.models.get(inst.model_id)
            new_hold = self.effective_hold(model) if model is not None else inst.hold_seconds
            inst.hold_seconds = new_hold
            inst.hold_total_s = new_hold
            if inst.hold_deadline - now <= 0:
                inst.hold_deadline = now + new_hold
        return self.settings

    # ---------- helpers ----------

    def _now(self) -> float:
        return self.clock()

    def _emit(self, event_type: str, data: Optional[dict] = None):
        self.events.publish(event_type, data)

    def model(self, model_id: str) -> Optional[ModelSpec]:
        return self.models.get(model_id)

    def find_model(self, name: str) -> Optional[ModelSpec]:
        n = str(name).strip().lower()
        for m in self.models.values():
            if m.matches(n):
                return m
        return None

    def tier_hold(self, model: ModelSpec) -> int:
        if model.hold_seconds is not None:
            return int(model.hold_seconds)
        return int(self.settings.tier_hold(model.priority_tier))

    def effective_hold(self, model: ModelSpec) -> int:
        h = self.tier_hold(model)
        return h if h is not None else int(self.settings.default_hold_seconds)

    def max_replicas_for(self, model: ModelSpec) -> int:
        if model.max_replicas == "auto" or model.max_replicas == 0:
            return self._max_replicas_auto(model)
        return int(model.max_replicas)

    def _max_replicas_auto(self, model: ModelSpec) -> int:
        # Total capacity is active/loading replicas plus how many more fit right now.
        current = len([i for i in self.instances.values()
                       if i.model_id == model.id and i.state != "unloading"])
        return max(1, current + self._free_replica_slots(model))

    def _free_replica_slots(self, model: ModelSpec) -> int:
        gpus = self.inventory()
        count = 0
        free = self._free_capacity(gpus)
        # count how many more fit on GPUs
        for _ in range(8):
            placed = self._best_fit(model, free)
            if placed is None:
                break
            count += 1
            for gid in placed:
                free[gid] -= model_vram_per_gpu(model)
        need_ram = model_ram_gb(model)
        if need_ram > 0:
            avail_ram = self._available_ram_gb()
            if avail_ram is not None:
                floor = float(getattr(self.settings, "min_free_ram_gb", 4.0) or 0.0)
                ram_slots = int(max(0.0, avail_ram - floor) // need_ram)
                return min(count, ram_slots)
        return count

    def _required_gpus(self, model: ModelSpec) -> int:
        if model.gpu_count != "auto":
            return int(model.gpu_count)
        gpus = self.inventory()
        if not gpus:
            return 1
        smallest = min(g.total_vram_gb for g in gpus)
        total = model.vram_gb * (model.tp if model.tp else 1)
        if total <= 0:
            return 1
        return max(1, math.ceil(total / smallest))

    def _reserved_gpus(self) -> set:
        if self.stepdown is None or not self.stepdown.active:
            return set()
        return set(self.stepdown.reserve_gpus)

    def _allowed_on_reserved(self, model: ModelSpec) -> bool:
        return bool(model.allow_on_reserved) or model.priority_tier == "image"

    def _candidate_gpus(self, model: ModelSpec) -> list:
        gpus = self.inventory()
        reserved = self._reserved_gpus()
        allow_reserved = self._allowed_on_reserved(model)
        out = []
        for g in gpus:
            if reserved and g.id in reserved and not allow_reserved:
                continue
            if model.allowed_gpus and g.id not in model.allowed_gpus:
                continue
            if model.required_vendor != "any" and g.vendor != model.required_vendor:
                continue
            out.append(g)
        return out

    def _free_capacity(self, gpus: list, ignore: Optional[set] = None) -> dict:
        """free VRAM per GPU id, ignoring instances in `ignore` (set of instance keys)."""
        free = {g.id: g.total_vram_gb for g in gpus}
        for inst in self.instances.values():
            if inst.state == "unloading":
                continue
            if ignore and inst.key in ignore:
                continue
            m = self.models.get(inst.model_id)
            if m is None:
                continue
            per = model_vram_per_gpu(m)
            for gid in inst.gpus:
                free[gid] = free.get(gid, 0.0) - per
        return free

    def _best_fit(self, model: ModelSpec, free: dict, ignore: Optional[set] = None) -> Optional[list]:
        """Return list of global GPU ids for the model, or None if no fit."""
        candidates = self._candidate_gpus(model)
        if not candidates:
            return None
        k = self._required_gpus(model)
        if k > len(candidates):
            return None
        allow_coloc = model.allow_colocation or self.settings.allow_colocation_default
        per = model_vram_per_gpu(model)
        best = None
        best_score = None
        # single-vendor constraint for multi-GPU unless allow_mixed_vendor
        vendors = {g.vendor for g in candidates}
        single_vendor = len(vendors) == 1
        for combo in _combinations(candidates, k):
            if k > 1 and not model.allow_mixed_vendor:
                if len({g.vendor for g in combo}) > 1:
                    continue
            # vendor constraint already applied via candidates
            ok = True
            for g in combo:
                if allow_coloc:
                    if free.get(g.id, 0.0) < per:
                        ok = False
                        break
                else:
                    # no colocation: GPU must be free of instances and have room
                    if self._gpu_has_instances(g.id, ignore=ignore):
                        ok = False
                        break
                    if free.get(g.id, 0.0) < per:
                        ok = False
                        break
            if not ok:
                continue
            # score: minimize leftover VRAM; prefer fewest models on chosen GPUs
            leftover = sum(free.get(g.id, 0.0) - per for g in combo)
            n_models = sum(1 for g in combo if self._gpu_has_instances(g.id, ignore=ignore))
            score = (leftover, n_models, tuple(g.id for g in combo))
            if best_score is None or score < best_score:
                best_score = score
                best = [g.id for g in combo]
        return best

    def _gpu_has_instances(self, gid: int, ignore: Optional[set] = None) -> bool:
        for inst in self.instances.values():
            if inst.state == "unloading":
                continue
            if ignore and inst.key in ignore:
                continue
            if gid in inst.gpus:
                return True
        return False

    def _device_env(self, model: ModelSpec, gpus: list) -> dict:
        """Compute device env vars from assigned vendor(s). Values = vendor indices.

        "env" mode (default): vendor device vars as today. "launcher" mode: no
        vendor device vars (the launcher picks devices itself). In BOTH modes
        SWITCHGEAR_GPUS is always set (comma list of vendor indices).
        """
        vendor_indices = ",".join(str(g.vendor_index) for g in gpus)
        env = {}
        if model.device_env_mode != "launcher":
            if model.device_env_vars:
                env.update({name: vendor_indices for name in model.device_env_vars})
            else:
                for v in {g.vendor for g in gpus}:
                    vidx = ",".join(str(g.vendor_index) for g in gpus if g.vendor == v)
                    if v == "amd":
                        env["ROCR_VISIBLE_DEVICES"] = vidx
                        env["HIP_VISIBLE_DEVICES"] = vidx
                    elif v == "nvidia":
                        env["CUDA_VISIBLE_DEVICES"] = vidx
                    elif v == "intel":
                        env["ONEAPI_DEVICE_SELECTOR"] = f"level_zero:{vidx}"
                    elif v == "vulkan":
                        env["GGML_VK_VISIBLE_DEVICES"] = vidx
                    elif v in ("generic", "custom"):
                        if self.settings.custom_device_env_var:
                            env[self.settings.custom_device_env_var] = vidx
        env["SWITCHGEAR_GPUS"] = vendor_indices
        return env

    # ---------- queue ----------

    def enqueue(self, model_id: str, kind: str = "chat", priority: int = 0,
                source: str = "async", payload: Optional[dict] = None) -> Job:
        model = self.find_model(model_id)
        if model is None:
            raise KeyError(f"unknown model {model_id!r}")
        if not model.enabled:
            raise ValueError(f"model {model.id!r} is disabled")
        if len(self._active_jobs()) >= self.settings.max_queue:
            raise ValueError("queue full")
        self._seq += 1
        job = Job(
            id=f"job-{uuid.uuid4().hex[:10]}",
            model_id=model.id, kind=kind, priority=int(priority),
            source=source, payload=payload or {}, created=self._now(),
            seq=self._seq,
        )
        self.jobs[job.id] = job
        self._emit("job_queued", {"job_id": job.id, "model_id": job.model_id,
                                  "priority": job.priority})
        self.tick()
        return job

    def _active_jobs(self) -> list:
        return [j for j in self.jobs.values()
                if j.status in ("queued", "waiting_model", "running")]

    def _queued_jobs(self) -> list:
        return [j for j in self.jobs.values() if j.status in ("queued", "waiting_model")]

    def _sorted_queue(self) -> list:
        return sorted(self._queued_jobs(),
                      key=lambda j: (-j.priority, j.seq))

    def promote(self, job_id: str) -> Job:
        job = self.jobs.get(job_id)
        if job is None:
            raise KeyError(job_id)
        if job.status not in ("queued", "waiting_model"):
            raise ValueError("job not queued")
        job.priority = max((j.priority for j in self._queued_jobs()), default=0) + 1
        self._emit("job_promoted", {"job_id": job.id, "priority": job.priority})
        return job

    def cancel(self, job_id: str) -> Job:
        job = self.jobs.get(job_id)
        if job is None:
            raise KeyError(job_id)
        if job.status in ("done", "failed", "cancelled"):
            return job
        now = self._now()
        if job.status == "running":
            inst = self._instance_for_job(job)
            if inst is not None:
                inst.active = max(0, inst.active - 1)
                inst.last_activity = now
                inst.hold_deadline = now + inst.hold_seconds
        job.status = "cancelled"
        job.instance_key = None
        job.finished = now
        job.duration_s = (job.finished - job.started) if job.started else 0.0
        job.wait_s = (job.started - job.created) if job.started else (now - job.created)
        self._emit("job_cancelled", {"job_id": job.id, "model_id": job.model_id})
        return job

    def _instance_for_job(self, job: Job) -> Optional[Instance]:
        if job.instance_key:
            inst = self.instances.get(job.instance_key)
            if inst is not None:
                return inst
        for inst in self.instances.values():
            if inst.model_id == job.model_id and inst.state == "ready":
                return inst
        return None

    def complete_job(self, job_id: str, result: Optional[dict] = None,
                     error: Optional[str] = None) -> Job:
        job = self.jobs.get(job_id)
        if job is None:
            raise KeyError(job_id)
        if job.status in ("done", "failed", "cancelled"):
            return job
        now = self._now()
        inst = self._instance_for_job(job)
        if inst is not None:
            inst.active = max(0, inst.active - 1)
            inst.last_activity = now
            inst.hold_deadline = now + inst.hold_seconds
            inst.hold_expired_emitted = False
        job.status = "failed" if error else "done"
        job.finished = now
        job.duration_s = (now - job.started) if job.started else 0.0
        job.wait_s = (job.started - job.created) if job.started else (now - job.created)
        job.result = result
        job.error = error
        job.instance_key = None
        self._emit("job_failed" if error else "job_done",
                   {"job_id": job.id, "model_id": job.model_id})
        return job

    # ---------- loading / unloading ----------

    def load_model(self, model_id: str, gpus: Optional[list] = None,
                   replica_n: Optional[int] = None) -> Instance:
        model = self.find_model(model_id)
        if model is None:
            raise KeyError(f"unknown model {model_id!r}")
        if not model.enabled:
            raise ValueError(f"model {model.id!r} is disabled")
        now = self._now()
        if replica_n is None:
            replica_n = self._next_replica_n(model.id)
        # find placement
        if gpus is None:
            free = self._free_capacity(self.inventory())
            gpus = self._best_fit(model, free)
            if gpus is None:
                raise ValueError(f"no free GPUs for {model.id!r}")
        else:
            # validate requested gpus
            inv = {g.id: g for g in self.inventory()}
            if len(gpus) != self._required_gpus(model):
                raise ValueError(f"model needs {self._required_gpus(model)} GPUs, got {len(gpus)}")
            reserved = self._reserved_gpus()
            if reserved and not self._allowed_on_reserved(model):
                for gid in gpus:
                    if gid in reserved:
                        raise ValueError("step-down active: GPU %s is reserved" % gid)
            for gid in gpus:
                if gid not in inv:
                    raise ValueError(f"unknown GPU {gid}")
        ram_ok, ram_reason = self._has_enough_ram(model)
        if not ram_ok:
            raise ValueError(ram_reason)
        gpus_objs = [g for g in self.inventory() if g.id in gpus]
        device_env = self._device_env(model, gpus_objs)
        hold = self.effective_hold(model)
        inst = Instance(
            model_id=model.id, replica_n=replica_n, gpus=list(gpus),
            state="loading", max_concurrency=model.max_concurrency,
            last_activity=now, hold_seconds=hold,
            hold_deadline=now + hold,
            hold_total_s=hold, device_env=device_env,
            ready_at=0.0, created_at=now,
        )
        self.instances[inst.key] = inst
        self._loading_models.add(model.id)
        self._emit("model_loading", {"model_id": model.id, "replica_n": replica_n,
                                     "gpus": list(gpus), "device_env": device_env})
        return inst

    def _next_replica_n(self, model_id: str) -> int:
        n = 0
        for inst in self.instances.values():
            if inst.model_id == model_id:
                n = max(n, inst.replica_n + 1)
        return n

    def unload_instance(self, key: str, reason: str = "manual") -> Optional[Instance]:
        inst = self.instances.get(key)
        if inst is None:
            return None
        now = self._now()
        self._emit("model_unloading", {"model_id": inst.model_id,
                                       "replica_n": inst.replica_n, "reason": reason})
        # requeue running jobs at front
        for job in list(self.jobs.values()):
            if job.model_id == inst.model_id and job.status == "running":
                job.status = "queued"
                job.started = None
                job.finished = None
                job._requeued_at_front = True
                job.priority = max((j.priority for j in self._queued_jobs()), default=0) + 1
                job.seq = self._seq  # keep FIFO-ish but front via priority
                self._emit("job_queued", {"job_id": job.id, "model_id": job.model_id,
                                          "priority": job.priority, "requeued": True})
        self.instances.pop(key)
        self._loading_models.discard(inst.model_id)
        self.pending_stops.add(inst.uid)
        self._emit("model_unloaded", {"model_id": inst.model_id,
                                      "replica_n": inst.replica_n, "reason": reason})
        return inst

    def stop_done(self, uid: str) -> None:
        """Live backend for an unloaded instance is confirmed stopped."""
        self.pending_stops.discard(uid)

    def force_evict(self, model_id: str, replica_n: Optional[int] = None) -> list:
        keys = [k for k, inst in self.instances.items()
                if inst.model_id == model_id and (replica_n is None or inst.replica_n == replica_n)]
        out = []
        for k in keys:
            inst = self.unload_instance(k, reason="force_evict")
            if inst is not None:
                self._emit("evicted", {"model_id": inst.model_id,
                                       "replica_n": inst.replica_n})
                out.append(inst)
        return out

    def extend_hold(self, model_id: str, seconds: int, replica_n: Optional[int] = None) -> Optional[Instance]:
        inst = self._find_instance(model_id, replica_n)
        if inst is None:
            return None
        inst.hold_deadline += seconds
        inst.hold_total_s += seconds
        inst.hold_expired_emitted = False
        self._emit("hold_extended", {"model_id": inst.model_id,
                                     "replica_n": inst.replica_n, "seconds": seconds})
        return inst

    def set_pinned(self, model_id: str, pinned: bool, replica_n: Optional[int] = None) -> Optional[Instance]:
        inst = self._find_instance(model_id, replica_n)
        if inst is None:
            return None
        inst.pinned = bool(pinned)
        self._emit("pinned" if pinned else "unpinned",
                   {"model_id": inst.model_id, "replica_n": inst.replica_n})
        return inst

    def _find_instance(self, model_id: str, replica_n: Optional[int] = None) -> Optional[Instance]:
        for inst in self.instances.values():
            if inst.model_id == model_id and (replica_n is None or inst.replica_n == replica_n):
                return inst
        return None

    # ---------- main tick ----------

    def tick(self):
        now = self._now()
        self._check_holds(now)
        self._dispatch(now)
        self._scale_out(now)
        self._swap_or_wait(now)
        self._idle_fallback(now)

    def mark_ready(self, key: str) -> Optional[Instance]:
        """Signal that a loading instance's backend is healthy and ready.

        Called by the app layer when the backend health poll succeeds (or by
        tests driving the state machine directly).
        """
        inst = self.instances.get(key)
        if inst is None or inst.state != "loading":
            return None
        inst.state = "ready"
        inst.ready_at = self._now()
        self._loading_models.discard(inst.model_id)
        self._emit("model_ready", {"model_id": inst.model_id,
                                   "replica_n": inst.replica_n,
                                   "gpus": list(inst.gpus)})
        return inst

    def _check_holds(self, now: float):
        for inst in self.instances.values():
            if (inst.state == "ready" and inst.active == 0
                    and now >= inst.hold_deadline and not inst.hold_expired_emitted):
                inst.hold_expired_emitted = True
                self._emit("hold_expired", {"model_id": inst.model_id,
                                            "replica_n": inst.replica_n})

    def _dispatch(self, now: float):
        # dispatch queued jobs to ready instances (least-loaded replica first)
        queued = self._sorted_queue()
        for job in queued:
            if job.status not in ("queued", "waiting_model"):
                continue
            model = self.models.get(job.model_id)
            if model is None:
                continue
            # only dispatch if model is loaded
            ready = [i for i in self.instances.values()
                     if i.model_id == job.model_id and i.state == "ready"]
            if not ready:
                continue
            # pick least-loaded replica with a free slot
            ready.sort(key=lambda i: (i.active, i.replica_n))
            target = None
            for inst in ready:
                if inst.active < inst.max_concurrency:
                    target = inst
                    break
            if target is None:
                continue
            job.status = "running"
            job.started = now
            job.wait_s = now - job.created
            job.gpus = list(target.gpus)
            job.instance_key = target.key
            target.active += 1
            target.last_activity = now
            target.hold_deadline = now + target.hold_seconds
            target.hold_expired_emitted = False
            self._emit("job_started", {"job_id": job.id, "model_id": job.model_id,
                                       "replica_n": target.replica_n,
                                       "gpus": list(target.gpus)})

    def _scale_out(self, now: float):
        # If demand for a loaded model exceeds its threshold/slots and another
        # replica fits on free GPUs (no eviction needed), load it.
        candidate_ids = (
            self._loading_models
            | {j.model_id for j in self._queued_jobs()}
            | {i.model_id for i in self.instances.values() if i.active > 0}
        )
        for model_id in list(candidate_ids):
            model = self.models.get(model_id)
            if model is None or not model.enabled:
                continue
            ready = [i for i in self.instances.values()
                     if i.model_id == model_id and i.state == "ready"]
            if not ready:
                continue
            queued = [j for j in self._queued_jobs() if j.model_id == model_id]
            total_active = sum(i.active for i in ready)
            total_slots = sum(i.max_concurrency for i in ready)
            if model.scale_out_threshold is not None:
                if total_active + len(queued) <= len(ready) * int(model.scale_out_threshold):
                    self._scale_out_blocked.pop(model_id, None)
                    continue
            else:
                if not queued or len(queued) <= total_slots - total_active:
                    self._scale_out_blocked.pop(model_id, None)
                    continue
            current = len([i for i in self.instances.values()
                           if i.model_id == model_id and i.state != "unloading"])
            if model.max_replicas not in ("auto", 0) and current >= int(model.max_replicas):
                continue
            # does a replica fit on free GPUs?
            free = self._free_capacity(self.inventory())
            gpus = self._best_fit(model, free)
            if gpus is None:
                continue
            # does host system RAM have enough room + headroom?
            ram_ok, ram_reason = self._has_enough_ram(model)
            if not ram_ok:
                if self._scale_out_blocked.get(model_id) != ram_reason:
                    self._scale_out_blocked[model_id] = ram_reason
                    self._emit("scale_out_blocked", {"model_id": model_id, "reason": ram_reason})
                continue
            max_r = self.max_replicas_for(model)
            if current >= max_r:
                continue
            self._scale_out_blocked.pop(model_id, None)
            try:
                self.load_model(model_id, gpus=gpus)
            except ValueError:
                continue

    def _swap_or_wait(self, now: float):
        queued = self._sorted_queue()
        if not queued:
            return
        loaded_ids = {i.model_id for i in self.instances.values()}
        unloaded = [j for j in queued
                    if j.model_id not in loaded_ids
                    and self.models.get(j.model_id) is not None
                    and self.models[j.model_id].enabled]
        if not unloaded:
            return
        # same-model draining: defer any swap while a loaded model has queued jobs
        for j in queued:
            if j.model_id in loaded_ids:
                # loaded model has pending work; no swap yet — mark all blocked jobs
                for j2 in unloaded:
                    if j2.status in ("done", "failed", "cancelled"):
                        continue
                    self._set_waiting_model(j2, self._wait_reason(j2, now))
                return
        # head-of-queue job drives the swap decision
        self._try_load_for(unloaded[0], now)
        # every other blocked job surfaces as waiting_model with a human reason
        loaded_ids = {i.model_id for i in self.instances.values()}
        for j in unloaded[1:]:
            if j.model_id in loaded_ids:
                continue  # now loaded; dispatch will pick it up
            if j.status in ("done", "failed", "cancelled"):
                continue
            self._set_waiting_model(j, self._wait_reason(j, now))

    def _try_load_for(self, job: Job, now: float):
        model = self.models[job.model_id]
        free = self._free_capacity(self.inventory())
        gpus = self._best_fit(model, free)
        ram_ok, ram_reason = self._has_enough_ram(model)
        if gpus is not None and ram_ok:
            try:
                self.load_model(model.id, gpus=gpus)
                return
            except ValueError:
                pass
        # step-down active: models not allowed on reserved GPUs queue instead of evicting
        if self._reserved_gpus() and not self._allowed_on_reserved(model):
            self._set_waiting_model(job, "step-down active")
            return
        # need eviction: find minimal evictable set whose removal makes it fit
        evictable = [i for i in self.instances.values() if i.evictable(now)]
        if not evictable:
            if gpus is not None and not ram_ok:
                self._set_waiting_model(job, ram_reason)
            else:
                self._set_waiting_model(job, self._wait_reason(job, now))
            return
        # try subsets (small)
        best_set = None
        saw_gpu_fit_ram_fail = False
        for r in range(1, len(evictable) + 1):
            for combo in _combinations(evictable, r):
                ignore = {i.key for i in combo}
                free2 = self._free_capacity(self.inventory(), ignore=ignore)
                gpus2 = self._best_fit(model, free2, ignore=ignore)
                if gpus2 is not None:
                    ev_ram_ok, ev_ram_reason = self._has_enough_ram(model, ignore=ignore)
                    if ev_ram_ok:
                        best_set = combo
                        break
                    saw_gpu_fit_ram_fail = True
                    ram_reason = ev_ram_reason
            if best_set is not None:
                break
        if best_set is None:
            if (gpus is not None and not ram_ok) or saw_gpu_fit_ram_fail:
                self._set_waiting_model(job, ram_reason)
            else:
                self._set_waiting_model(job, self._wait_reason(job, now))
            return
        # unload evictable instances, then load
        for inst in best_set:
            self.unload_instance(inst.key, reason="swap")
            self._emit("evicted", {"model_id": inst.model_id,
                                   "replica_n": inst.replica_n, "reason": "swap"})
        free3 = self._free_capacity(self.inventory())
        gpus3 = self._best_fit(model, free3)
        if gpus3 is None:
            self._set_waiting_model(job, self._wait_reason(job, now))
            return
        try:
            self.load_model(model.id, gpus=gpus3)
        except ValueError:
            self._set_waiting_model(job, self._wait_reason(job, now))

    def _wait_reason(self, job: Job, now: float) -> str:
        model = self.models.get(job.model_id)
        if model is None:
            return "waiting for model"
        if self._reserved_gpus() and not self._allowed_on_reserved(model):
            return "step-down active"
        blocking = [i for i in self.instances.values()
                    if not i.evictable(now)]
        if not blocking:
            return "waiting for GPUs"
        earliest = min(blocking, key=lambda i: i.hold_deadline)
        remaining = max(0.0, earliest.hold_deadline - now)
        if earliest.pinned:
            return f"waiting for pinned {earliest.model_id}"
        return f"waiting for hold on {earliest.model_id}: {int(remaining)} s"

    def _set_waiting_model(self, job: Job, reason: str):
        """Mark a job waiting_model; emit swap_wait only on the status transition."""
        was_waiting = job.status == "waiting_model"
        job.status = "waiting_model"
        job.reason = reason
        if not was_waiting:
            self._emit("swap_wait", {"job_id": job.id, "model_id": job.model_id,
                                     "reason": reason})

    def _emit_swap_wait(self, job: Job):
        self._set_waiting_model(job, job.reason or "waiting for model")

    def _idle_fallback(self, now: float):
        if self.stepdown is not None and self.stepdown.active:
            return  # idle_fallback autoload suspended during step-down
        if self.pending_stops:
            return  # an old backend is still stopping; re-arm after it exits
        if self._queued_jobs():
            return
        if self.instances:
            return
        fb = self.settings.idle_fallback_model
        if not fb:
            return
        model = self.find_model(fb)
        if model is None or not model.enabled:
            return
        try:
            self.load_model(model.id)
        except ValueError:
            pass

    # ---------- autoload ----------

    def autoload_defaults(self):
        suspended = (self.stepdown is not None and self.stepdown.active)
        default_id = self.settings.idle_fallback_model
        if self.pending_stops:
            return  # wait for in-progress stops; idle_fallback re-arms later
        for model in self.models.values():
            if not (model.autoload_default and model.enabled):
                continue
            if suspended and default_id and model.matches(default_id):
                continue  # idle_fallback autoload suspended during step-down
            target_replicas = min(max(1, int(getattr(model, "autoload_replicas", 1) or 1)),
                                  self.max_replicas_for(model))
            existing = len([i for i in self.instances.values() if i.model_id == model.id])
            for _ in range(max(0, target_replicas - existing)):
                try:
                    self.load_model(model.id)
                except ValueError:
                    break

    def active_model_for_alias(self) -> Optional[ModelSpec]:
        """Resolve virtual 'active' model alias: ready interactive -> any ready -> idle fallback -> enabled."""
        ready_models = []
        for inst in self.instances.values():
            if inst.state == "ready":
                m = self.models.get(inst.model_id)
                if m is not None and m.enabled:
                    ready_models.append(m)
        for m in ready_models:
            if m.priority_tier == "interactive":
                return m
        if ready_models:
            return ready_models[0]
        if self.settings.idle_fallback_model:
            fb = self.find_model(self.settings.idle_fallback_model)
            if fb is not None and fb.enabled:
                return fb
        enabled = [m for m in self.models.values() if m.enabled]
        for m in enabled:
            if m.priority_tier == "interactive":
                return m
        return enabled[0] if enabled else None

    # ---------- status ----------

    def status(self) -> dict:
        now = self._now()
        by_status = {}
        for j in self.jobs.values():
            by_status[j.status] = by_status.get(j.status, 0) + 1
        instances = [i.to_dict(now) for i in self.instances.values()]
        return {
            "uptime_s": 0.0,
            "queue_depth": {s: by_status.get(s, 0) for s in JOB_STATUSES},
            "active_requests": sum(i.active for i in self.instances.values()),
            "instances": instances,
            "settings_summary": {
                "default_hold_seconds": self.settings.default_hold_seconds,
                "idle_fallback_model": self.settings.idle_fallback_model,
                "app_name": self.settings.app_name,
            },
        }

    def queue_list(self, status: Optional[str] = None, limit: int = 100) -> list:
        jobs = list(self.jobs.values())
        if status:
            jobs = [j for j in jobs if j.status == status]
        jobs.sort(key=lambda j: (-j.priority, j.seq))
        return [j.to_dict() for j in jobs[:limit]]

    def get_job(self, job_id: str) -> Optional[Job]:
        return self.jobs.get(job_id)

    def get_instance(self, model_id: str, replica_n: Optional[int] = None) -> Optional[Instance]:
        return self._find_instance(model_id, replica_n)

    def instances_for(self, model_id: str) -> list:
        return [i for i in self.instances.values() if i.model_id == model_id]


# ---------------------------------------------------------------- helpers

def model_vram_per_gpu(model: ModelSpec) -> float:
    return max(float(model.vram_gb or 0.0), float(model.measured_vram_gb or 0.0))


def model_ram_gb(model: ModelSpec) -> float:
    return max(float(model.ram_gb or 0.0), float(model.measured_ram_gb or 0.0))


def _combinations(items: list, r: int):
    if r == 0:
        yield ()
        return
    if r == 1:
        for x in items:
            yield (x,)
        return
    n = len(items)
    if r > n:
        return
    for i in range(n - r + 1):
        for tail in _combinations(items[i + 1:], r - 1):
            yield (items[i],) + tail
