"""FastAPI app: OpenAI endpoints, /api/*, static files.

Backends are live processes managed by the scheduler; requests are
forwarded via httpx to the ready backend for the requested model.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, Request, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse, FileResponse
from fastapi.staticfiles import StaticFiles
import httpx

from . import __version__, APP_NAME
from .backends import replica_health_url
from .config import (ModelSpec, Settings, ConfigError, load_models, save_models,
                     load_settings, save_settings, archive_to_trash, validate_models)
from .events import EventBus
from .gpu import GpuTelemetry
from .memory import read_process_tree_ram_gb
from .scheduler import Scheduler, model_vram_per_gpu
from . import proxy as proxy_mod
from .stepdown import StepDownState, default_state_path

STATIC_DIR = Path(__file__).parent / "static"

logger = logging.getLogger(__name__)


class AppState:
    def __init__(self, config_dir: Path, clock=None, gpu_inventory=None,
                 memory_provider=None, process_ram_reader=None):
        self.config_dir = Path(config_dir)
        self.models_path = self.config_dir / "models.json"
        self.settings_path = self.config_dir / "settings.json"
        self.settings = load_settings(self.settings_path)
        self.models = load_models(self.models_path)
        self.events = EventBus(ring_size=self.settings.log_ring)
        self.clock = clock
        self._process_ram_reader = process_ram_reader
        self.sched = Scheduler(self.settings, self.models, events=self.events,
                               clock=clock,
                               gpu_inventory=gpu_inventory,
                               memory_provider=memory_provider)
        self.telemetry = GpuTelemetry(self.settings)
        self.request_log: list = []
        self.start_time = time.time()
        self.live_backends: dict = {}   # instance key -> BackendHandle
        self._last_liveness_check = 0.0
        self._last_idle_reset_check = 0.0
        self._tick_task: Optional[asyncio.Task] = None
        self.stepdown_path = default_state_path(self.config_dir)
        self.stepdown = StepDownState.load(self.stepdown_path)
        # drop a stale step-down state whose models no longer exist
        if self.stepdown.active:
            default_ok = self.stepdown.default_model and self.sched.find_model(self.stepdown.default_model)
            fallback_ok = self.stepdown.fallback_model and self.sched.find_model(self.stepdown.fallback_model)
            if not (default_ok and fallback_ok):
                self.stepdown = StepDownState()
                self.stepdown.clear(self.stepdown_path)
        self.sched.stepdown = self.stepdown

    # ---------- persistence helpers ----------

    def trash_dir(self) -> Path:
        d = Path(self.settings.trash_dir)
        if not d.is_absolute():
            d = self.config_dir.parent / d
        return d

    def save_models(self):
        save_models(self.models_path, self.models, trash_dir=self.trash_dir())

    def save_models_quiet(self):
        save_models(self.models_path, self.models, trash_dir=None)

    def save_settings(self):
        save_settings(self.settings_path, self.settings, trash_dir=self.trash_dir())

    def rebuild_inventory(self):
        inv = self.telemetry.host_gpus()
        self.sched.set_inventory(inv)
        self.telemetry.settings = self.settings
        return inv

    def add_request_log(self, entry: dict):
        entry = dict(entry)
        entry.setdefault("prefix", "[switchgear]")
        self.request_log.append(entry)
        if len(self.request_log) > 500:
            self.request_log = self.request_log[-500:]
        log_path = getattr(self.settings, "request_log_path", None)
        if log_path:
            try:
                p = Path(log_path).expanduser()
                p.parent.mkdir(parents=True, exist_ok=True)
                with p.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(entry, separators=(",", ":"), ensure_ascii=False) + "\n")
            except Exception as e:
                logger.warning("failed writing request_log_path %s: %s", log_path, e)


def _status_payload(state: AppState) -> dict:
    s = state.sched.status()
    s["app"] = "switchgear"
    s["version"] = __version__
    s["app_name"] = state.settings.app_name
    s["uptime_s"] = round(time.time() - state.start_time, 1)
    s["live"] = True
    s["stepdown"] = _stepdown_state_dict(state)
    hm = state.sched.host_memory().to_dict()
    hm["min_free_ram_gb"] = round(float(getattr(state.settings, "min_free_ram_gb", 4.0) or 0.0), 2)
    s["host_memory"] = hm
    if isinstance(s.get("settings_summary"), dict):
        s["settings_summary"]["min_free_ram_gb"] = hm["min_free_ram_gb"]
    return s


def _stepdown_state_dict(state: AppState) -> dict:
    sd = state.stepdown.to_dict() if state.stepdown else {"active": False}
    if sd.get("active"):
        dm = state.sched.find_model(sd.get("default_model") or "")
        fm = state.sched.find_model(sd.get("fallback_model") or "")
        sd["default_name"] = (dm.swap_name or dm.id) if dm else sd.get("default_model")
        sd["fallback_name"] = (fm.swap_name or fm.id) if fm else sd.get("fallback_model")
    return sd


def _apply_stepdown_override(state: AppState, model, body: dict):
    """If step-down is active and `model` is the stepped-down default model,
    serve the request from the fallback instead (rewrite body model)."""
    sd = state.stepdown
    if sd is None or not sd.active or not sd.default_model:
        return model, body
    default = state.sched.find_model(sd.default_model)
    if default is None or model.id != default.id:
        return model, body
    fallback = state.sched.find_model(sd.fallback_model or "")
    if fallback is None or not fallback.enabled:
        return model, body
    new_body = dict(body)
    new_body["model"] = fallback.swap_name or fallback.id
    return fallback, new_body


def _openai_error(message: str, err_type: str = "invalid_request_error", status: int = 404):
    return JSONResponse(status_code=status,
                        content={"error": {"message": message, "type": err_type}})


def create_app(config_dir: str | Path = "config", clock=None,
               gpu_inventory=None, memory_provider=None,
               process_ram_reader=None) -> FastAPI:
    state = AppState(Path(config_dir), clock=clock, gpu_inventory=gpu_inventory,
                     memory_provider=memory_provider,
                     process_ram_reader=process_ram_reader)
    app = FastAPI(title="Switchgear", version=__version__)
    app.state.app_state = state

    @app.middleware("http")
    async def _api_only_port_guard(request: Request, call_next):
        api_ports = getattr(state.settings, "api_only_ports", None) or []
        if api_ports:
            srv = request.scope.get("server")
            srv_port = srv[1] if isinstance(srv, (tuple, list)) and len(srv) >= 2 else None
            if srv_port in api_ports:
                path = request.url.path
                method = request.method.upper()
                is_admin_write = method != "GET" and any(
                    path == p or path.startswith(p + "/")
                    for p in ("/api/models", "/api/settings", "/api/config", "/api/stepdown", "/api/restore")
                )
                is_unload = path == "/unload" or path.startswith("/unload/")
                if is_admin_write or is_unload:
                    return JSONResponse(
                        status_code=403,
                        content={"error": {"message": "admin endpoint disabled on API-only port", "type": "forbidden"}},
                    )
        return await call_next(request)

    # ---------- lifespan ----------

    @app.on_event("startup")
    async def _startup():
        # One app may be served by multiple uvicorn listeners.
        # Each server fires this hook; autoload and the tick loop must run once.
        # Without this guard the second tick loop double-spawns every live
        # backend, and a 2-GPU TP2 model OOMs itself.
        if getattr(state, "_started", False):
            return
        state._started = True
        state._live_sync_lock = asyncio.Lock()
        state.sched.autoload_defaults()
        state._tick_task = asyncio.create_task(_tick_loop(state))

    @app.on_event("shutdown")
    async def _shutdown():
        # Fired once per uvicorn server; do the teardown exactly once.
        if getattr(state, "_shut_down", False):
            return
        state._shut_down = True
        task = getattr(state, "_tick_task", None)
        if task:
            task.cancel()
            try:
                await asyncio.wait_for(task, timeout=5.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
        # stop live backends concurrently, short grace then SIGKILL
        handles = list(state.live_backends.values())
        state.live_backends.clear()
        if handles:
            await asyncio.gather(*(handle_stop(state, h, fast=True) for h in handles),
                                 return_exceptions=True)

    # ---------- static ----------

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    async def index():
        idx = STATIC_DIR / "index.html"
        if idx.exists():
            return FileResponse(str(idx))
        return JSONResponse({"app": "switchgear", "version": __version__,
                             "message": "Switchgear — unified GPU model scheduler"})

    # ---------- OpenAI sync endpoints ----------

    @app.get("/v1/models")
    async def v1_models():
        return _live_models_list(state.models)

    @app.post("/v1/chat/completions")
    async def v1_chat(request: Request):
        body = await request.json()
        return await _run_sync(state, request, body, kind="chat", path="chat/completions")

    @app.post("/v1/completions")
    async def v1_completions(request: Request):
        body = await request.json()
        return await _run_sync(state, request, body, kind="completion", path="completions")

    @app.post("/v1/embeddings")
    async def v1_embeddings(request: Request):
        body = await request.json()
        return await _run_embeddings(state, request, body)

    # ---------- async jobs ----------

    @app.post("/api/jobs", status_code=202)
    async def api_jobs_create(request: Request):
        body = await request.json()
        model_name = body.get("model") or body.get("model_id")
        if not model_name:
            raise HTTPException(400, "model is required")
        kind = body.get("kind", "chat")
        priority = int(body.get("priority", 0) or 0)
        payload = body.get("payload") or {}
        try:
            job = state.sched.enqueue(model_name, kind=kind, priority=priority,
                                      source="async", payload=payload)
        except KeyError:
            raise HTTPException(404, f"unknown model {model_name!r}")
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"job_id": job.id, "status": job.status}

    @app.get("/api/jobs")
    async def api_jobs_list(status: Optional[str] = None, limit: int = 100):
        return {"jobs": state.sched.queue_list(status=status, limit=limit)}

    @app.get("/api/jobs/{job_id}")
    async def api_jobs_get(job_id: str):
        job = state.sched.get_job(job_id)
        if job is None:
            raise HTTPException(404, "job not found")
        return job.to_dict()

    @app.delete("/api/jobs/{job_id}")
    async def api_jobs_delete(job_id: str):
        try:
            job = state.sched.cancel(job_id)
        except KeyError:
            raise HTTPException(404, "job not found")
        return {"job_id": job.id, "status": job.status}

    @app.post("/api/jobs/{job_id}/promote")
    async def api_jobs_promote(job_id: str):
        try:
            job = state.sched.promote(job_id)
        except KeyError:
            raise HTTPException(404, "job not found")
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"job_id": job.id, "priority": job.priority, "status": job.status}

    # ---------- queue ----------

    @app.get("/api/queue")
    async def api_queue(status: Optional[str] = None, limit: int = 100):
        return {"jobs": state.sched.queue_list(status=status, limit=limit)}

    @app.post("/api/queue/test")
    async def api_queue_test(request: Request):
        body = await request.json()
        model_name = body.get("model") or body.get("model_id")
        if not model_name:
            raise HTTPException(400, "model is required")
        count = int(body.get("count", 1) or 1)
        priority = int(body.get("priority", 0) or 0)
        duration_s = body.get("duration_s")
        payload: dict = {}
        if duration_s is not None:
            try:
                payload["duration_s"] = float(duration_s)
            except (TypeError, ValueError):
                raise HTTPException(400, "duration_s must be a number")
        jobs = []
        for _ in range(max(1, min(count, 50))):
            try:
                job = state.sched.enqueue(model_name, kind="test", priority=priority,
                                          source="gui", payload=dict(payload))
            except KeyError:
                raise HTTPException(404, f"unknown model {model_name!r}")
            except ValueError as e:
                raise HTTPException(400, str(e))
            jobs.append({"job_id": job.id, "status": job.status})
        return {"jobs": jobs}

    # ---------- status / gpus ----------

    @app.get("/api/status")
    async def api_status():
        return _status_payload(state)

    @app.get("/api/gpus")
    async def api_gpus():
        inv = state.sched.inventory()
        reserved = {}
        instances_on = {}
        for inst in state.sched.instances.values():
            if inst.state == "unloading":
                continue
            m = state.sched.models.get(inst.model_id)
            per = model_vram_per_gpu(m) if m else 0.0
            for gid in inst.gpus:
                reserved[gid] = reserved.get(gid, 0.0) + per
                instances_on.setdefault(gid, []).append({
                    "model_id": inst.model_id, "replica_n": inst.replica_n,
                    "state": inst.state, "active": inst.active,
                })
        host = state.telemetry.host_gpus()
        host_by_id = {g.id: g for g in host} if host else {}
        out = []
        for g in inv:
            entry = {
                "id": g.id, "key": g.key, "vendor": g.vendor,
                "vendor_index": g.vendor_index, "name": g.name,
                "total_vram_gb": g.total_vram_gb,
                "used_vram_gb": g.used_vram_gb,
                "temp_c": g.temp_c, "util_pct": g.util_pct, "power_w": g.power_w,
                "source": g.source,
                "reserved_vram_gb": round(reserved.get(g.id, 0.0), 2),
                "instances": instances_on.get(g.id, []),
            }
            h = host_by_id.get(g.id)
            if h is not None:
                entry["host"] = h.to_dict()
            out.append(entry)
        return {
            "gpus": out,
            "host_gpus": [g.to_dict() for g in host] if host else [],
            "count": len(out),
        }

    # ---------- models CRUD ----------

    @app.get("/api/models")
    async def api_models_list():
        return {"models": [m.to_dict() for m in state.models]}

    @app.post("/api/models", status_code=201)
    async def api_models_create(request: Request):
        body = await request.json()
        try:
            spec = ModelSpec.from_dict(body)
        except ConfigError as e:
            raise HTTPException(400, str(e))
        if any(m.id == spec.id for m in state.models):
            raise HTTPException(409, f"model {spec.id!r} already exists")
        state.models.append(spec)
        state.sched.models[spec.id] = spec
        state.save_models()
        return spec.to_dict()

    @app.get("/api/models/{model_id}")
    async def api_models_get(model_id: str):
        m = state.sched.model(model_id)
        if m is None:
            raise HTTPException(404, "model not found")
        return m.to_dict()

    @app.put("/api/models/{model_id}")
    async def api_models_update(model_id: str, request: Request):
        body = await request.json()
        body = dict(body)
        body["id"] = model_id
        try:
            spec = ModelSpec.from_dict(body)
        except ConfigError as e:
            raise HTTPException(400, str(e))
        idx = next((i for i, m in enumerate(state.models) if m.id == model_id), None)
        if idx is None:
            raise HTTPException(404, "model not found")
        prev = state.models[idx]
        if "measured_vram_gb" not in body:
            if spec.vram_gb == prev.vram_gb and spec.command == prev.command:
                spec.measured_vram_gb = prev.measured_vram_gb
        if "measured_ram_gb" not in body:
            if spec.ram_gb == prev.ram_gb and spec.command == prev.command:
                spec.measured_ram_gb = prev.measured_ram_gb
        state.models[idx] = spec
        state.sched.models[spec.id] = spec
        state.save_models()
        return spec.to_dict()

    @app.delete("/api/models/{model_id}")
    async def api_models_delete(model_id: str):
        idx = next((i for i, m in enumerate(state.models) if m.id == model_id), None)
        if idx is None:
            raise HTTPException(404, "model not found")
        # force-unload any instances
        state.sched.force_evict(model_id)
        state.models.pop(idx)
        state.sched.models.pop(model_id, None)
        state.save_models()
        return {"deleted": model_id}

    @app.post("/api/models/{model_id}/duplicate")
    async def api_models_duplicate(model_id: str):
        m = state.sched.model(model_id)
        if m is None:
            raise HTTPException(404, "model not found")
        base = f"{m.id}-copy"
        new_id = base
        i = 2
        while any(x.id == new_id for x in state.models):
            new_id = f"{base}-{i}"
            i += 1
        d = m.to_dict()
        d["id"] = new_id
        d["display_name"] = f"{m.display_name} (copy)"
        try:
            spec = ModelSpec.from_dict(d)
        except ConfigError as e:
            raise HTTPException(400, str(e))
        state.models.append(spec)
        state.sched.models[spec.id] = spec
        state.save_models()
        return spec.to_dict()

    @app.post("/api/models/{model_id}/load")
    async def api_models_load(model_id: str, request: Request):
        m = state.sched.model(model_id)
        if m is None:
            raise HTTPException(404, "model not found")
        body = await request.json() if request.headers.get("content-length") not in (None, "0") else {}
        gpus = body.get("gpus") if isinstance(body, dict) else None
        try:
            inst = state.sched.load_model(model_id, gpus=gpus)
        except ValueError as e:
            raise HTTPException(409, str(e))
        return inst.to_dict(state.sched._now())

    async def _optional_json_body(request: Request) -> dict:
        raw = await request.body()
        if not raw or not raw.strip():
            return {}
        try:
            data = json.loads(raw)
        except Exception:
            raise HTTPException(400, "invalid JSON body")
        return data if isinstance(data, dict) else {}

    def _parse_replica_n(body) -> Optional[int]:
        if not isinstance(body, dict):
            return None
        raw = body.get("replica_n")
        if raw is None or raw == "":
            return None
        if isinstance(raw, bool):
            raise HTTPException(400, "replica_n must be an integer")
        try:
            return int(raw)
        except (TypeError, ValueError):
            raise HTTPException(400, "replica_n must be an integer")

    @app.post("/api/models/{model_id}/unload")
    async def api_models_unload(model_id: str, request: Request):
        m = state.sched.model(model_id)
        if m is None:
            raise HTTPException(404, "model not found")
        body = await _optional_json_body(request)
        replica_n = _parse_replica_n(body)
        insts = state.sched.instances_for(model_id)
        if replica_n is not None:
            insts = [i for i in insts if i.replica_n == replica_n]
        if not insts:
            raise HTTPException(404, "model not loaded")
        # graceful: wait up to 5s for active jobs to drain, ignore hold
        deadline = time.time() + 5.0
        while any(i.active > 0 for i in insts) and time.time() < deadline:
            await asyncio.sleep(0.1)
            state.sched.tick()
        if any(i.active > 0 for i in insts):
            raise HTTPException(409, "model has active jobs; not unloading")
        for inst in list(insts):
            state.sched.unload_instance(inst.key, reason="manual")
        return {"unloaded": model_id}

    @app.post("/api/models/{model_id}/reload")
    async def api_models_reload(model_id: str):
        """Serialized stop-then-start of a loaded model (same GPUs).

        The scheduler swaps in a new instance immediately; the live sync
        stops the old process (awaited, SIGKILL escalation, port free)
        before it spawns the new one.
        """
        m = state.sched.model(model_id)
        if m is None:
            raise HTTPException(404, "model not found")
        insts = state.sched.instances_for(m.id)
        if not insts:
            raise HTTPException(404, "model not loaded")
        deadline = time.time() + 5.0
        while any(i.active > 0 for i in insts) and time.time() < deadline:
            await asyncio.sleep(0.1)
            state.sched.tick()
        if any(i.active > 0 for i in insts):
            raise HTTPException(409, "model has active jobs; not reloading")
        out = []
        for inst in list(insts):
            gpus, pinned = list(inst.gpus), inst.pinned
            state.sched.unload_instance(inst.key, reason="reload")
            try:
                new = state.sched.load_model(m.id, gpus=gpus, replica_n=inst.replica_n)
            except ValueError as e:
                raise HTTPException(409, f"reload failed: {e}")
            new.pinned = pinned
            out.append(new.key)
        return {"reloading": m.id, "instances": out}

    @app.post("/api/models/{model_id}/pin")
    async def api_models_pin(model_id: str, request: Request):
        body = await _optional_json_body(request)
        pinned = bool(body.get("pinned", True))
        replica_n = _parse_replica_n(body)
        inst = state.sched.set_pinned(model_id, pinned, replica_n=replica_n)
        if inst is None:
            raise HTTPException(404, "model not loaded")
        return inst.to_dict(state.sched._now())

    @app.post("/api/models/{model_id}/extend-hold")
    async def api_models_extend_hold(model_id: str, request: Request):
        body = await _optional_json_body(request)
        try:
            seconds = int(body.get("seconds", 300))
        except (TypeError, ValueError):
            raise HTTPException(400, "seconds must be an integer")
        replica_n = _parse_replica_n(body)
        inst = state.sched.extend_hold(model_id, seconds, replica_n=replica_n)
        if inst is None:
            raise HTTPException(404, "model not loaded")
        return inst.to_dict(state.sched._now())

    @app.post("/api/models/{model_id}/force-evict")
    async def api_models_force_evict(model_id: str, request: Request):
        if state.sched.model(model_id) is None:
            raise HTTPException(404, "model not found")
        body = await _optional_json_body(request)
        replica_n = _parse_replica_n(body)
        evicted = state.sched.force_evict(model_id, replica_n=replica_n)
        return {"evicted": [i.key for i in evicted]}

    @app.post("/api/models/{model_id}/enable")
    async def api_models_enable(model_id: str, request: Request):
        m = state.sched.model(model_id)
        if m is None:
            raise HTTPException(404, "model not found")
        body = await request.json()
        enabled = bool(body.get("enabled", True))
        m.enabled = enabled
        state.sched.models[m.id] = m
        state.save_models()
        return m.to_dict()

    # ---------- settings ----------

    @app.get("/api/settings")
    async def api_settings_get():
        return state.settings.to_dict()

    @app.put("/api/settings")
    async def api_settings_put(request: Request):
        body = await request.json()
        try:
            new = Settings.from_dict(body)
        except ConfigError as e:
            raise HTTPException(400, str(e))
        state.settings = new
        state.sched.apply_settings(new)
        state.sched._emit("config_changed", {"app_name": new.app_name,
                                             "default_hold_seconds": new.default_hold_seconds})
        state.telemetry.settings = new
        try:
            state.events.ring_size = new.log_ring
            state.events._ring.maxlen = new.log_ring
        except Exception:
            pass
        state.save_settings()
        state.rebuild_inventory()
        return state.settings.to_dict()

    # ---------- config export / backup ----------

    @app.get("/api/config/export")
    async def api_config_export():
        return {
            "models": [m.to_dict() for m in state.models],
            "settings": state.settings.to_dict(),
        }

    @app.post("/api/config/backup")
    async def api_config_backup():
        trash = state.trash_dir()
        trash.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y%m%d-%H%M%S")
        dest = trash / f"config-backup-{ts}.json"
        i = 1
        while dest.exists():
            dest = trash / f"config-backup-{ts}-{i}.json"
            i += 1
        bundle = {
            "models": [m.to_dict() for m in state.models],
            "settings": state.settings.to_dict(),
        }
        dest.write_text(json.dumps(bundle, indent=2) + "\n")
        return {"path": str(dest)}

    @app.post("/api/config/import")
    async def api_config_import(request: Request):
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(400, "config bundle must be an object")
        if "models" not in body and "settings" not in body:
            raise HTTPException(400, "bundle must include 'models' and/or 'settings'")
        new_models = None
        new_settings = None
        try:
            if "models" in body and body["models"] is not None:
                if not isinstance(body["models"], list):
                    raise ConfigError("models must be a list")
                new_models = validate_models(body["models"])
            if "settings" in body and body["settings"] is not None:
                new_settings = Settings.from_dict(body["settings"])
        except ConfigError as e:
            raise HTTPException(400, str(e))
        if new_models is not None:
            state.models = new_models
            state.sched.models = {m.id: m for m in new_models}
            state.save_models()
        if new_settings is not None:
            state.settings = new_settings
            state.sched.apply_settings(new_settings)
            state.telemetry.settings = new_settings
            try:
                state.events.ring_size = new_settings.log_ring
                state.events._ring.maxlen = new_settings.log_ring
            except Exception:
                pass
            state.save_settings()
            state.rebuild_inventory()
        state.sched._emit("config_changed", {
            "app_name": state.settings.app_name,
            "default_hold_seconds": state.settings.default_hold_seconds,
            "imported": True,
        })
        return {
            "models": len(state.models),
            "settings": state.settings.to_dict(),
        }

    # ---------- step-down (1-GPU co-schedule) ----------

    async def _graceful_unload_inst(inst, timeout_s=5.0):
        deadline = time.time() + timeout_s
        while inst.active > 0 and time.time() < deadline:
            state.sched.tick()
            await asyncio.sleep(0.1)
        state.sched.unload_instance(inst.key, reason="stepdown")
        return True

    @app.post("/api/stepdown")
    async def api_stepdown(request: Request):
        body = await request.json() if request.headers.get("content-length") not in (None, "0") else {}
        sd = state.stepdown
        default_name = state.settings.idle_fallback_model
        if not default_name:
            raise HTTPException(400, "settings.idle_fallback_model is not set")
        default = state.sched.find_model(default_name)
        if default is None:
            raise HTTPException(400, f"unknown idle_fallback_model {default_name!r}")
        fallback_name = body.get("fallback") or state.settings.stepdown_fallback_model
        if not fallback_name:
            raise HTTPException(400, "fallback model is required (body.fallback or settings.stepdown_fallback_model)")
        fallback = state.sched.find_model(fallback_name)
        if fallback is None:
            raise HTTPException(404, f"unknown fallback model {fallback_name!r}")
        if not fallback.enabled:
            raise HTTPException(400, f"fallback model {fallback.id!r} is disabled")
        inv = state.sched.inventory()
        inv_ids = {g.id for g in inv}
        fallback_gpus = body.get("fallback_gpus")
        if fallback_gpus is None:
            fallback_gpus = [inv[0].id] if inv else []
        try:
            fallback_gpus = [int(g) for g in fallback_gpus]
        except Exception:
            raise HTTPException(400, "fallback_gpus must be a list of ints")
        reserve_gpus = body.get("reserve_gpus")
        if reserve_gpus is None:
            reserve_gpus = [g.id for g in inv if g.id not in fallback_gpus]
        try:
            reserve_gpus = [int(g) for g in reserve_gpus]
        except Exception:
            raise HTTPException(400, "reserve_gpus must be a list of ints")
        for g in fallback_gpus + reserve_gpus:
            if g not in inv_ids:
                raise HTTPException(400, f"unknown GPU {g}")
        if set(fallback_gpus) & set(reserve_gpus):
            raise HTTPException(400, "fallback_gpus and reserve_gpus must not overlap")
        if not fallback_gpus:
            raise HTTPException(400, "fallback_gpus must not be empty")
        reason = str(body.get("reason") or "")

        # idempotent: same params already active -> return current state
        if (sd.active and sd.fallback_model == fallback.id
                and sd.fallback_gpus == fallback_gpus
                and sd.reserve_gpus == reserve_gpus
                and sd.default_model == default.id):
            return _stepdown_state_dict(state)

        # (1) unload every instance using any reserve GPU or using >1 GPU
        reserve_set = set(reserve_gpus)
        for inst in list(state.sched.instances.values()):
            if len(inst.gpus) > 1 or any(g in reserve_set for g in inst.gpus):
                await _graceful_unload_inst(inst)

        # (2) unload any existing fallback instances, then load fallback pinned
        for inst in list(state.sched.instances_for(fallback.id)):
            await _graceful_unload_inst(inst)

        new_sd = StepDownState(
            active=True,
            default_model=default.id,
            fallback_model=fallback.id,
            fallback_gpus=list(fallback_gpus),
            reserve_gpus=list(reserve_gpus),
            reason=reason,
            created_at=time.time(),
        )
        old_sd = state.stepdown
        state.stepdown = new_sd
        state.sched.stepdown = new_sd
        try:
            state.sched.load_model(fallback.id, gpus=fallback_gpus)
            state.sched.set_pinned(fallback.id, True)
        except ValueError as e:
            state.stepdown = old_sd
            state.sched.stepdown = old_sd
            raise HTTPException(409, f"cannot load fallback: {e}")

        # (3) persist + suspend autoload (scheduler reads state.stepdown)
        state.stepdown.save(state.stepdown_path)
        state.events.publish("stepdown", {
            "default_model": default.id,
            "fallback_model": fallback.id,
            "fallback_gpus": list(fallback_gpus),
            "reserve_gpus": list(reserve_gpus),
            "reason": reason,
        })
        return _stepdown_state_dict(state)

    @app.post("/api/restore")
    async def api_restore():
        sd = state.stepdown
        if sd is None or not sd.active:
            return _stepdown_state_dict(state)
        default_id = sd.default_model
        fallback_id = sd.fallback_model
        # (1) clear override + reservation + persistence
        state.stepdown = StepDownState()
        state.sched.stepdown = state.stepdown
        state.stepdown.clear(state.stepdown_path)
        # (2) unload fallback when idle (graceful)
        if fallback_id:
            for inst in list(state.sched.instances_for(fallback_id)):
                await _graceful_unload_inst(inst)
        # (3) reload the default model
        if default_id:
            try:
                state.sched.load_model(default_id)
            except ValueError:
                pass
        # (4) resume autoload (flag cleared above)
        state.events.publish("restore", {"default_model": default_id,
                                         "fallback_model": fallback_id})
        return _stepdown_state_dict(state)

    @app.get("/api/stepdown")
    async def api_stepdown_get():
        return _stepdown_state_dict(state)

    # ---------- Runtime status & unload API ----------

    @app.get("/health")
    async def health():
        from fastapi.responses import PlainTextResponse
        return PlainTextResponse("OK", status_code=200)

    @app.get("/running")
    async def running():
        now = state.sched._now()
        out = []
        for inst in state.sched.instances.values():
            m = state.sched.models.get(inst.model_id)
            if m is None:
                continue
            handle = state.live_backends.get(inst.key)
            port = handle.port if handle else m.port
            if inst.state == "ready":
                st = "ready"
            elif inst.state == "unloading":
                st = "stopping"
            else:
                st = "starting"
            ttl = 0 if inst.pinned else int(inst.hold_seconds or 0)
            out.append({
                "model": m.swap_name or m.id,
                "state": st,
                "cmd": m.command,
                "proxy": f"http://127.0.0.1:{port}" if port else "",
                "ttl": ttl,
                "name": m.display_name,
                "description": "",
            })
        return {"running": out}

    async def _graceful_unload(inst, timeout_s=5.0):
        deadline = time.time() + timeout_s
        while inst.active > 0 and time.time() < deadline:
            state.sched.tick()
            await asyncio.sleep(0.1)
        # ignore hold; force-unload even if still active (drop-in compatibility)
        state.sched.unload_instance(inst.key, reason="manual")
        return True

    @app.post("/api/models/unload")
    async def api_models_unload_all():
        for inst in list(state.sched.instances.values()):
            await _graceful_unload(inst)
        return {"msg": "ok"}

    @app.post("/api/models/unload/{model}")
    async def api_models_unload_one(model: str):
        m = state.sched.find_model(model)
        if m is None:
            return JSONResponse(status_code=404,
                                content={"error": f"unknown model {model!r}"})
        for inst in list(state.sched.instances_for(m.id)):
            await _graceful_unload(inst)
        return {"msg": "ok"}

    @app.get("/unload")
    async def unload_all_get():
        for inst in list(state.sched.instances.values()):
            await _graceful_unload(inst)
        return {"msg": "ok"}

    @app.post("/unload")
    async def unload_all_post():
        for inst in list(state.sched.instances.values()):
            await _graceful_unload(inst)
        return {"msg": "ok"}

    # ---------- upstream reverse proxy (load-on-demand) ----------

    async def _ensure_loaded(model, timeout_s=60.0):
        """Ensure the model is loaded; wait like a sync request. Returns Instance or None."""
        inst = _ready_instance(state, model)
        if inst is not None:
            return inst
        try:
            state.sched.load_model(model.id)
        except ValueError:
            pass
        start = time.time()
        while time.time() - start < timeout_s:
            state.sched.tick()
            inst = _ready_instance(state, model)
            if inst is not None:
                return inst
            await asyncio.sleep(0.1)
        return None

    def _ready_instance(st, model):
        for inst in st.sched.instances.values():
            if inst.model_id == model.id and inst.state == "ready":
                return inst
        return None

    def _touch_instance(inst):
        now = state.sched._now()
        inst.last_activity = now
        inst.hold_deadline = now + inst.hold_seconds
        inst.hold_expired_emitted = False

    def _upstream_port(model, inst):
        handle = state.live_backends.get(inst.key)
        if handle is not None:
            return handle.port
        return model.port

    @app.api_route("/upstream/{model}/{path:path}",
                   methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"])
    async def upstream_http(request: Request, model: str, path: str):
        m = state.sched.find_model(model)
        if m is None:
            return JSONResponse(status_code=404,
                                content={"error": f"unknown model {model!r}"})
        if not m.enabled:
            return JSONResponse(status_code=404,
                                content={"error": f"model {m.id!r} is disabled"})
        m, _ = _apply_stepdown_override(state, m, {})
        inst = await _ensure_loaded(m)
        if inst is None:
            return JSONResponse(status_code=503,
                                content={"error": f"model {m.id!r} not ready"})
        _touch_instance(inst)
        port = _upstream_port(m, inst)
        if not port:
            return JSONResponse(status_code=502,
                                content={"error": "no upstream port"})
        url = f"http://127.0.0.1:{port}/{path}"
        if request.url.query:
            url += "?" + request.url.query
        fwd_headers = {}
        for k, v in request.headers.items():
            lk = k.lower()
            if lk in ("host", "content-length", "connection", "keep-alive",
                      "transfer-encoding", "upgrade", "te", "trailer"):
                continue
            fwd_headers[k] = v
        body = await request.body()
        try:
            async with httpx.AsyncClient(timeout=None, follow_redirects=False) as client:
                resp = await client.request(request.method, url,
                                            content=body, headers=fwd_headers)
        except Exception as e:
            return JSONResponse(status_code=502,
                                content={"error": f"upstream error: {e}"})
        from fastapi.responses import Response
        resp_headers = {}
        for k, v in resp.headers.items():
            lk = k.lower()
            if lk in ("content-length", "transfer-encoding", "connection", "keep-alive"):
                continue
            resp_headers[k] = v
        return Response(content=resp.content, status_code=resp.status_code,
                        headers=resp_headers)

    @app.websocket("/upstream/{model}/{path:path}")
    async def upstream_ws(websocket: WebSocket, model: str, path: str):
        await websocket.accept()
        m = state.sched.find_model(model)
        if m is None:
            await websocket.close(code=1008)
            return
        if not m.enabled:
            await websocket.close(code=1008)
            return
        m, _ = _apply_stepdown_override(state, m, {})
        inst = await _ensure_loaded(m)
        if inst is None:
            await websocket.close(code=1011)
            return
        _touch_instance(inst)
        port = _upstream_port(m, inst)
        if not port:
            await websocket.close(code=1011)
            return
        url = f"ws://127.0.0.1:{port}/{path}"
        if websocket.url.query:
            url += "?" + websocket.url.query
        from websockets.asyncio.client import connect
        try:
            async with connect(url) as upstream:
                async def client_to_upstream():
                    try:
                        while True:
                            msg = await websocket.receive()
                            if msg["type"] == "websocket.disconnect":
                                break
                            if msg.get("bytes") is not None:
                                await upstream.send(msg["bytes"])
                            elif msg.get("text") is not None:
                                await upstream.send(msg["text"])
                    except Exception:
                        pass

                async def upstream_to_client():
                    try:
                        async for msg in upstream:
                            if isinstance(msg, bytes):
                                await websocket.send_bytes(msg)
                            else:
                                await websocket.send_text(msg)
                    except Exception:
                        pass

                await asyncio.gather(client_to_upstream(), upstream_to_client(),
                                     return_exceptions=True)
        except Exception:
            try:
                await websocket.close(code=1011)
            except Exception:
                pass

    @app.get("/gateway/active")
    @app.get("/v1/gateway/active")
    async def gateway_active():
        active_m = state.sched.active_model_for_alias()
        loaded = []
        for inst in state.sched.instances.values():
            m = state.sched.models.get(inst.model_id)
            if m is None:
                continue
            loaded.append({
                "id": m.id,
                "model": m.swap_name or m.id,
                "replica_n": inst.replica_n,
                "state": inst.state,
                "gpus": list(inst.gpus),
                "active": inst.active,
                "capabilities": list(m.capabilities or []),
            })
        return {
            "active_model": (active_m.swap_name or active_m.id) if active_m else None,
            "active_model_id": active_m.id if active_m else None,
            "loaded": loaded,
        }

    # ---------- events / logs ----------

    @app.get("/api/events")
    async def api_events():
        async def gen():
            q = state.events.subscribe()
            try:
                while True:
                    try:
                        entry = await asyncio.wait_for(q.get(), timeout=1.0)
                        yield f"event: {entry['type']}\ndata: {json.dumps(entry['data'])}\n\n"
                    except asyncio.TimeoutError:
                        snap = _status_payload(state)
                        yield f"event: status\ndata: {json.dumps(snap)}\n\n"
            finally:
                state.events.unsubscribe(q)
        return StreamingResponse(gen(), media_type="text/event-stream")

    @app.get("/api/logs")
    async def api_logs(limit: int = 100):
        return {
            "events": state.events.recent(limit),
            "requests": state.request_log[-limit:],
        }

    return app


# ---------- live-mode helpers ----------


_MODEL_CONTEXT_LEN: dict[str, int] = {}


def _live_models_list(models: list) -> dict:
    """OpenAI list format for live mode: one canonical id per enabled model."""
    import time as _time
    data = []
    now = int(_time.time())
    for m in models:
        if not getattr(m, "enabled", True):
            continue
        name = getattr(m, "swap_name", None) or m.id
        entry = {"id": name, "object": "model", "created": now,
                 "owned_by": "switchgear"}
        ctx = getattr(m, "max_model_len", None) or _MODEL_CONTEXT_LEN.get(m.id)
        if ctx:
            entry["max_model_len"] = ctx
            entry["context_length"] = ctx
        caps = getattr(m, "capabilities", None) or []
        if caps:
            entry["capabilities"] = list(caps)
        data.append(entry)
    return {"object": "list", "data": data}


_IMAGE_PART_TYPES = ("image_url", "input_image", "image")


def _msg_image_parts(msg) -> list:
    if not isinstance(msg, dict):
        return []
    c = msg.get("content")
    if not isinstance(c, list):
        return []
    return [p for p in c if isinstance(p, dict) and p.get("type") in _IMAGE_PART_TYPES]


def _has_image(body: dict) -> bool:
    for msg in (body.get("messages") or []):
        if _msg_image_parts(msg):
            return True
    return False


def _strip_history_images(body: dict) -> tuple[dict, int, bool]:
    """Strip image parts from earlier turns (not the latest user message).

    Returns (updated_body, stripped_count, latest_user_has_image).
    """
    msgs = body.get("messages") or []
    last_user = max((i for i, m in enumerate(msgs) if isinstance(m, dict) and m.get("role") == "user"), default=-1)
    latest_has_image = last_user >= 0 and bool(_msg_image_parts(msgs[last_user]))
    new_msgs = []
    stripped = 0
    for idx, msg in enumerate(msgs):
        parts = _msg_image_parts(msg)
        if parts and idx != last_user:
            new_msg = dict(msg)
            new_msg["content"] = [
                {"type": "text", "text": "[earlier image omitted: active model is text-only]"}
                if (isinstance(p, dict) and p.get("type") in _IMAGE_PART_TYPES) else p
                for p in msg["content"]
            ]
            new_msgs.append(new_msg)
            stripped += len(parts)
        else:
            new_msgs.append(msg)
    if stripped == 0:
        return body, 0, latest_has_image
    new_body = dict(body)
    new_body["messages"] = new_msgs
    return new_body, stripped, latest_has_image


def _ready_vision_model(state: AppState) -> Optional[ModelSpec]:
    for inst in state.sched.instances.values():
        if inst.state == "ready":
            m = state.sched.models.get(inst.model_id)
            if m is not None and m.enabled and "vision" in (m.capabilities or []):
                return m
    return None


def _prepare_request(state: AppState, request: Request, body: dict):
    """Resolve model (incl. 'active' alias & step-down), vision routing, and model defaults.

    Returns (model, updated_body, error_response).
    """
    model_name = body.get("model")
    if not model_name:
        return None, body, _openai_error("model is required", "invalid_request_error", 400)
    if (getattr(state.settings, "enable_active_alias", True)
            and str(model_name).strip().lower() in ("active", "active-chat")):
        model = state.sched.active_model_for_alias()
        if model is None:
            return None, body, _openai_error("no active model available", "invalid_request_error", 404)
        body = dict(body)
        body["model"] = model.swap_name or model.id
    else:
        model = state.sched.find_model(model_name)
        if model is None:
            return None, body, _openai_error(f"unknown model {model_name!r}", "invalid_request_error", 404)
        if not model.enabled:
            return None, body, _openai_error(f"model {model.id!r} is disabled", "invalid_request_error", 404)

    model, body = _apply_stepdown_override(state, model, body)

    any_vision = any(m.enabled and "vision" in (m.capabilities or []) for m in state.models)
    if any_vision and "vision" not in (model.capabilities or []) and _has_image(body):
        if getattr(state.settings, "strip_history_images_for_text_models", True):
            body, _, latest_has_image = _strip_history_images(body)
        else:
            latest_has_image = True
        if latest_has_image:
            vis = _ready_vision_model(state)
            if vis is not None:
                model = vis
                body = dict(body)
                body["model"] = vis.swap_name or vis.id

    effort_map = getattr(model, "reasoning_effort_map", None) or {}
    if effort_map:
        eff = body.get("reasoning_effort")
        if isinstance(eff, str) and eff.strip().lower() in effort_map:
            body = dict(body)
            body["reasoning_effort"] = effort_map[eff.strip().lower()]

    defaults = getattr(model, "default_params", None) or {}
    if defaults:
        body = dict(body)
        for k, v in defaults.items():
            if k not in body or body[k] is None:
                body[k] = v

    return model, body, None


def _extract_usage_from_dict(data: Any) -> tuple[Optional[int], Optional[int], Optional[int]]:
    if not isinstance(data, dict):
        return None, None, None
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return None, None, None
    pt = usage.get("prompt_tokens", usage.get("input_tokens"))
    ct = usage.get("completion_tokens", usage.get("output_tokens"))
    tot = usage.get("total_tokens")
    try:
        pt = int(pt) if pt is not None else None
    except (TypeError, ValueError):
        pt = None
    try:
        ct = int(ct) if ct is not None else None
    except (TypeError, ValueError):
        ct = None
    try:
        tot = int(tot) if tot is not None else None
    except (TypeError, ValueError):
        tot = None
    if tot is None and pt is not None and ct is not None:
        tot = pt + ct
    return pt, ct, tot


def _usage_from_sse_tail(buf: bytes) -> tuple[Optional[int], Optional[int], Optional[int]]:
    if not buf:
        return None, None, None
    try:
        text = buf.decode("utf-8", "replace")
    except Exception:
        return None, None, None
    for line in reversed(text.splitlines()):
        s = line.strip()
        if not s.startswith("data:"):
            continue
        payload = s[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            d = json.loads(payload)
        except Exception:
            continue
        pt, ct, tot = _extract_usage_from_dict(d)
        if pt is not None or ct is not None or tot is not None:
            return pt, ct, tot
    return None, None, None


def _buf_has_first_token(buf: bytes) -> bool:
    if not buf or b"data:" not in buf:
        return False
    try:
        text = buf.decode("utf-8", "replace")
    except Exception:
        return False
    for line in text.splitlines():
        s = line.strip()
        if not s.startswith("data:"):
            continue
        payload = s[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            d = json.loads(payload)
        except Exception:
            continue
        if not isinstance(d, dict):
            continue
        for ch in d.get("choices") or ():
            if not isinstance(ch, dict):
                continue
            if isinstance(ch.get("text"), str) and ch["text"]:
                return True
            delta = ch.get("delta") if isinstance(ch.get("delta"), dict) else ch.get("message")
            if isinstance(delta, dict):
                for k in ("content", "reasoning_content", "reasoning", "text"):
                    val = delta.get(k)
                    if (isinstance(val, str) and val) or (isinstance(val, list) and val):
                        return True
                if delta.get("tool_calls"):
                    return True
    return False


def _record_request_metric(state: AppState, *, model_id: str, requested: Optional[str],
                           path: str, status: Optional[int], t0: float,
                           usage: tuple[Optional[int], Optional[int], Optional[int]] = (None, None, None),
                           t_first: Optional[float] = None, error: Optional[str] = None):
    pt, ct, tot = usage
    entry: dict[str, Any] = {
        "ts": time.time(),
        "model": model_id,
        "path": f"/v1/{path}" if not path.startswith("/") else path,
        "status": status,
        "run_s": round(max(0.0, time.perf_counter() - t0), 3),
    }
    if requested and requested != model_id:
        entry["requested"] = requested
    if t_first is not None:
        ttft = round(max(0.0, t_first - t0), 3)
        entry["ttft_s"] = ttft
    if pt is not None:
        entry["prompt_tokens"] = pt
    if ct is not None:
        entry["completion_tokens"] = ct
    if tot is not None:
        entry["tokens"] = tot
    if error:
        entry["error"] = str(error)[:160]
    state.add_request_log(entry)


def _live_headers(request: Request) -> dict:
    """Forward-relevant headers (never log authorization)."""
    h = {}
    auth = request.headers.get("authorization")
    if auth:
        h["authorization"] = auth
    ct = request.headers.get("content-type")
    if ct:
        h["content-type"] = ct
    accept = request.headers.get("accept")
    if accept:
        h["accept"] = accept
    return h


async def _wait_for_running(state: AppState, request: Request, job_id: str,
                            timeout_s: float, keepalive_s: float,
                            start: float, last_keepalive: float = 0.0):
    """Wait until the job is running (instance ready). Returns (job, keepalive)."""
    while True:
        state.sched.tick()
        j = state.sched.get_job(job_id)
        if j is None:
            return None, last_keepalive
        if j.status == "running":
            return j, last_keepalive
        if j.status in ("done", "failed", "cancelled"):
            return j, last_keepalive
        try:
            if await request.is_disconnected():
                try:
                    state.sched.cancel(job_id)
                except Exception:
                    pass
                return None, last_keepalive
        except Exception:
            pass
        now = time.time()
        if now - start > timeout_s:
            try:
                state.sched.cancel(job_id)
            except Exception:
                pass
            return j, last_keepalive
        await asyncio.sleep(0.02)


async def _run_sync_live(state: AppState, request: Request, body: dict, kind: str, path: str):
    t0 = time.perf_counter()
    requested_name = body.get("model")
    model, body, err_resp = _prepare_request(state, request, body)
    if err_resp is not None:
        return err_resp

    stream = bool(body.get("stream", False))
    try:
        job = state.sched.enqueue(model.id, kind=kind, priority=0,
                                  source="sync", payload={"model": requested_name,
                                                          "stream": stream})
    except ValueError as e:
        return _openai_error(str(e), "invalid_request_error", 400)

    timeout_s = float(state.settings.sync_wait_timeout_s or 900)
    keepalive_s = float(state.settings.sse_keepalive_s or 10)
    start = time.time()

    if stream:
        job_id = job.id
        last_keepalive = 0.0

        async def gen():
            nonlocal last_keepalive
            tail = bytearray()
            line_buf = bytearray()
            t_first = None
            resp_status = None
            metric_err = None
            recorded = False
            try:
                # wait for the job to be running (instance ready)
                while True:
                    state.sched.tick()
                    j = state.sched.get_job(job_id)
                    if j is None:
                        return
                    if j.status == "running":
                        break
                    if j.status in ("done", "failed", "cancelled"):
                        metric_err = f"job {j.status}: {j.error or j.reason or ''}"
                        resp_status = 503
                        yield proxy_mod.sse_data_line({
                            "error": {"message": metric_err,
                                      "type": "model_unavailable"}})
                        yield "data: [DONE]\n\n"
                        return
                    now = time.time()
                    if now - start > timeout_s:
                        try:
                            state.sched.cancel(job_id)
                        except Exception:
                            pass
                        metric_err = "model busy"
                        resp_status = 503
                        yield proxy_mod.sse_data_line({
                            "error": {"message": "model busy ... use /api/jobs",
                                      "type": "model_unavailable"}})
                        yield "data: [DONE]\n\n"
                        return
                    if now - last_keepalive >= keepalive_s:
                        yield ": keepalive\n\n"
                        last_keepalive = now
                    await asyncio.sleep(0.02)
                # forward upstream
                j = state.sched.get_job(job_id)
                handle = state.live_backends.get(j.instance_key) if j and j.instance_key else None
                if handle is None or handle.process is None:
                    metric_err = "model backend not ready"
                    resp_status = 503
                    yield proxy_mod.sse_data_line({
                        "error": {"message": metric_err,
                                  "type": "server_error"}})
                    yield "data: [DONE]\n\n"
                    try:
                        state.sched.cancel(job_id)
                    except Exception:
                        pass
                    return
                fwd_headers = _live_headers(request)
                client = httpx.AsyncClient(timeout=None)
                try:
                    resp = await proxy_mod.forward_live(
                        client, model.id, handle.port, path, body, True,
                        model.upstream_model_name, fwd_headers)
                    resp_status = resp.status_code
                except Exception as e:
                    await client.aclose()
                    metric_err = f"upstream error: {e}"
                    resp_status = 502
                    yield proxy_mod.sse_data_line({
                        "error": {"message": metric_err,
                                  "type": "server_error"}})
                    yield "data: [DONE]\n\n"
                    try:
                        state.sched.complete_job(job_id, error=str(e))
                    except Exception:
                        pass
                    return
                try:
                    async for chunk in resp.aiter_bytes():
                        if chunk:
                            tail.extend(chunk)
                            if len(tail) > 8192:
                                del tail[:-8192]
                            if t_first is None:
                                line_buf.extend(chunk)
                                if b"\n" in line_buf or len(line_buf) > 16384:
                                    if _buf_has_first_token(bytes(line_buf)):
                                        t_first = time.perf_counter()
                                        line_buf.clear()
                                    else:
                                        nl = line_buf.rfind(b"\n")
                                        if nl >= 0:
                                            del line_buf[:nl + 1]
                                        elif len(line_buf) > 16384:
                                            del line_buf[:-4096]
                        yield chunk
                    try:
                        state.sched.complete_job(job_id, result={"status": resp.status_code})
                    except Exception:
                        pass
                except Exception as e:
                    metric_err = str(e)
                    try:
                        state.sched.cancel(job_id)
                    except Exception:
                        pass
                finally:
                    try:
                        await resp.aclose()
                    except Exception:
                        pass
                    try:
                        await client.aclose()
                    except Exception:
                        pass
            finally:
                if not recorded:
                    recorded = True
                    _record_request_metric(
                        state,
                        model_id=model.id,
                        requested=requested_name,
                        path=path,
                        status=resp_status,
                        t0=t0,
                        usage=_usage_from_sse_tail(bytes(tail)),
                        t_first=t_first,
                        error=metric_err,
                    )
                # client disconnected mid-wait/mid-stream: cancel the job
                j = state.sched.get_job(job_id)
                if j is not None and j.status in ("queued", "waiting_model", "running"):
                    try:
                        state.sched.cancel(job_id)
                    except Exception:
                        pass

        return StreamingResponse(gen(), media_type="text/event-stream")

    # non-stream
    j, _ = await _wait_for_running(state, request, job.id, timeout_s, keepalive_s, start)
    if j is None:
        _record_request_metric(state, model_id=model.id, requested=requested_name,
                               path=path, status=503, t0=t0, error="client disconnected")
        return JSONResponse(status_code=503, content={
            "error": {"message": "client disconnected",
                      "type": "client_disconnected"}})
    if j.status in ("done", "failed", "cancelled"):
        if j.status == "failed":
            msg = f"job failed: {j.error or j.reason or ''}"
            _record_request_metric(state, model_id=model.id, requested=requested_name,
                                   path=path, status=503, t0=t0, error=msg)
            return _openai_error(msg, "server_error", 503)
        if j.status == "cancelled":
            _record_request_metric(state, model_id=model.id, requested=requested_name,
                                   path=path, status=503, t0=t0, error="model busy")
            return JSONResponse(status_code=503, content={
                "error": {"message": "model busy ... use /api/jobs",
                          "type": "model_unavailable"}})
        _record_request_metric(state, model_id=model.id, requested=requested_name,
                               path=path, status=500, t0=t0, error="job finished unexpectedly")
        return _openai_error("job finished unexpectedly", "server_error", 500)
    if j.status != "running":
        _record_request_metric(state, model_id=model.id, requested=requested_name,
                               path=path, status=503, t0=t0, error=f"job {j.status}")
        return _openai_error(f"job {j.status}", "server_error", 503)

    handle = state.live_backends.get(j.instance_key) if j.instance_key else None
    if handle is None or handle.process is None:
        try:
            state.sched.cancel(j.id)
        except Exception:
            pass
        _record_request_metric(state, model_id=model.id, requested=requested_name,
                               path=path, status=503, t0=t0, error="model backend not ready")
        return _openai_error("model backend not ready", "server_error", 503)

    fwd_headers = _live_headers(request)
    try:
        async with httpx.AsyncClient(timeout=None) as client:
            resp = await proxy_mod.forward_live(
                client, model.id, handle.port, path, body, False,
                model.upstream_model_name, fwd_headers)
    except Exception as e:
        try:
            state.sched.complete_job(j.id, error=str(e))
        except Exception:
            pass
        _record_request_metric(state, model_id=model.id, requested=requested_name,
                               path=path, status=502, t0=t0, error=str(e))
        return _openai_error(f"upstream error: {e}", "server_error", 502)
    try:
        state.sched.complete_job(j.id, result={"status": resp.status_code})
    except Exception:
        pass
    try:
        data = resp.json()
    except Exception:
        _record_request_metric(state, model_id=model.id, requested=requested_name,
                               path=path, status=resp.status_code, t0=t0)
        return JSONResponse(status_code=resp.status_code, content=resp.text,
                            media_type="text/plain")
    _record_request_metric(state, model_id=model.id, requested=requested_name,
                           path=path, status=resp.status_code, t0=t0,
                           usage=_extract_usage_from_dict(data))
    return JSONResponse(status_code=resp.status_code, content=data)


async def _run_embeddings_live(state: AppState, request: Request, body: dict):
    t0 = time.perf_counter()
    model_name = body.get("model")
    if not model_name:
        return _openai_error("model is required", "invalid_request_error", 400)
    if (getattr(state.settings, "enable_active_alias", True)
            and str(model_name).strip().lower() in ("active", "active-chat")):
        model = state.sched.active_model_for_alias()
        if model is None:
            return _openai_error("no active model available", "invalid_request_error", 404)
        body = dict(body)
        body["model"] = model.swap_name or model.id
    else:
        model = state.sched.find_model(model_name)
        if model is None:
            return _openai_error(f"unknown model {model_name!r}", "invalid_request_error", 404)
        if not model.enabled:
            return _openai_error(f"model {model.id!r} is disabled", "invalid_request_error", 404)
    model, body = _apply_stepdown_override(state, model, body)

    try:
        job = state.sched.enqueue(model.id, kind="embedding", priority=0,
                                  source="sync", payload={"model": model_name})
    except ValueError as e:
        return _openai_error(str(e), "invalid_request_error", 400)

    timeout_s = float(state.settings.sync_wait_timeout_s or 900)
    start = time.time()
    j, _ = await _wait_for_running(state, request, job.id, timeout_s, 10.0, start)
    if j is None:
        _record_request_metric(state, model_id=model.id, requested=model_name,
                               path="embeddings", status=503, t0=t0, error="client disconnected")
        return JSONResponse(status_code=503, content={
            "error": {"message": "client disconnected",
                      "type": "client_disconnected"}})
    if j.status in ("done", "failed", "cancelled"):
        if j.status == "failed":
            msg = f"job failed: {j.error or j.reason or ''}"
            _record_request_metric(state, model_id=model.id, requested=model_name,
                                   path="embeddings", status=503, t0=t0, error=msg)
            return _openai_error(msg, "server_error", 503)
        _record_request_metric(state, model_id=model.id, requested=model_name,
                               path="embeddings", status=503, t0=t0, error="model busy")
        return JSONResponse(status_code=503, content={
            "error": {"message": "model busy ... use /api/jobs",
                      "type": "model_unavailable"}})
    if j.status != "running":
        _record_request_metric(state, model_id=model.id, requested=model_name,
                               path="embeddings", status=503, t0=t0, error=f"job {j.status}")
        return _openai_error(f"job {j.status}", "server_error", 503)

    handle = state.live_backends.get(j.instance_key) if j.instance_key else None
    if handle is None or handle.process is None:
        try:
            state.sched.cancel(j.id)
        except Exception:
            pass
        _record_request_metric(state, model_id=model.id, requested=model_name,
                               path="embeddings", status=503, t0=t0, error="model backend not ready")
        return _openai_error("model backend not ready", "server_error", 503)

    fwd_headers = _live_headers(request)
    try:
        async with httpx.AsyncClient(timeout=None) as client:
            resp = await proxy_mod.forward_live(
                client, model.id, handle.port, "embeddings", body, False,
                model.upstream_model_name, fwd_headers)
    except Exception as e:
        try:
            state.sched.complete_job(j.id, error=str(e))
        except Exception:
            pass
        _record_request_metric(state, model_id=model.id, requested=model_name,
                               path="embeddings", status=502, t0=t0, error=str(e))
        return _openai_error(f"upstream error: {e}", "server_error", 502)
    try:
        state.sched.complete_job(j.id, result={"status": resp.status_code})
    except Exception:
        pass
    try:
        data = resp.json()
    except Exception:
        _record_request_metric(state, model_id=model.id, requested=model_name,
                               path="embeddings", status=resp.status_code, t0=t0)
        return JSONResponse(status_code=resp.status_code, content=resp.text,
                            media_type="text/plain")
    _record_request_metric(state, model_id=model.id, requested=model_name,
                           path="embeddings", status=resp.status_code, t0=t0,
                           usage=_extract_usage_from_dict(data))
    return JSONResponse(status_code=resp.status_code, content=data)


# ---------- sync request machinery ----------


async def _run_sync(state: AppState, request: Request, body: dict, kind: str, path: str):
    """Run a sync completion request on the live backend."""
    return await _run_sync_live(state, request, body, kind, path)


async def _run_embeddings(state: AppState, request: Request, body: dict):
    """Run an embeddings request on the live backend."""
    return await _run_embeddings_live(state, request, body)


# ---------- background loop ----------

# service shutdown budget per backend (all stopped concurrently):
# stop_command <= 20 s, SIGTERM grace 10 s, SIGKILL + reap <= 10 s
SHUTDOWN_STOP_COMMAND_S = 20.0
SHUTDOWN_TERM_GRACE_S = 10.0

# live-mode liveness: check every N seconds (user: once a minute is plenty).
LIVENESS_HEALTH_TIMEOUT_S = 5.0


async def _check_live_liveness(state: AppState):
    """Detect dead/unhealthy live backends and respawn them.

    A backend is considered dead if its process exited or its health_url does
    not return 200. On death we stop the handle, fail any running jobs for
    the model, remove the instance and reload a fresh one if the model is
    still enabled. Queued jobs are left in the queue so they can run against
    the respawned backend.
    """
    sched = state.sched
    live = state.live_backends
    now = time.time()
    interval = float(getattr(state.settings, "liveness_check_interval_s", 60.0) or 60.0)
    if now - getattr(state, "_last_liveness_check", 0.0) < interval:
        return
    state._last_liveness_check = now

    for key in list(live.keys()):
        handle = live.get(key)
        if handle is None:
            continue
        inst = sched.instances.get(key)
        if inst is None or inst.state != "ready":
            continue
        model = sched.models.get(inst.model_id)
        if model is None:
            continue
        alive = handle.process is not None and handle.process.returncode is None
        healthy = False
        if alive:
            hurl = getattr(handle, "health_url", "") or replica_health_url(model, handle.port)
            if hurl:
                try:
                    async with httpx.AsyncClient(timeout=LIVENESS_HEALTH_TIMEOUT_S) as client:
                        r = await client.get(hurl)
                        healthy = r.status_code == 200
                except Exception:
                    healthy = False
            else:
                healthy = True
        if alive and healthy:
            continue
        # --- backend is dead ---
        logger.warning("live backend %s died (alive=%s healthy=%s)", key, alive, healthy)
        sched._emit("model_failed", {"model_id": inst.model_id,
                                     "replica_n": inst.replica_n,
                                     "error": "backend died"})
        live.pop(key, None)
        try:
            await handle_stop(state, handle)
        except Exception:
            logger.exception("failed to stop dead handle %s", key)
        finally:
            sched.stop_done(handle.inst_uid)
        # fail running jobs for this model; queued jobs stay queued
        for job in list(sched.jobs.values()):
            if job.model_id == inst.model_id and job.status == "running":
                try:
                    sched.complete_job(job.id, error=f"model {inst.model_id!r} crashed")
                except Exception:
                    pass
        # remove the dead instance (emits unload events), then clear the
        # pending_stop added by unload_instance because we already reaped it
        uid = handle.inst_uid
        try:
            sched.unload_instance(key, reason="crash")
        except Exception:
            logger.exception("unload_instance failed for %s", key)
        finally:
            if uid:
                sched.stop_done(uid)
        # respawn if the model is still enabled
        if not model.enabled:
            continue
        try:
            sched.load_model(model.id)
            logger.info("respawned live backend for %s", model.id)
        except Exception as e:
            logger.exception("respawn failed for %s: %s", model.id, e)
            sched._emit("model_failed", {"model_id": inst.model_id,
                                         "replica_n": inst.replica_n,
                                         "error": f"respawn failed: {e}"})


async def _reset_live_backend(state: AppState, key: str, handle, reason: str) -> bool:
    """Stop a live backend and reload the model. Returns True if respawned."""
    sched = state.sched
    inst = sched.instances.get(key)
    if inst is None:
        return False
    model = sched.models.get(inst.model_id)
    if model is None or not model.enabled:
        return False
    live = state.live_backends
    live.pop(key, None)
    try:
        await handle_stop(state, handle)
    except Exception:
        logger.exception("failed to stop handle %s", key)
    finally:
        sched.stop_done(handle.inst_uid)
    uid = handle.inst_uid
    try:
        sched.unload_instance(key, reason=reason)
    except Exception:
        logger.exception("unload_instance failed for %s", key)
    finally:
        if uid:
            sched.stop_done(uid)
    try:
        sched.load_model(model.id)
        logger.info("reset live backend for %s (%s)", model.id, reason)
        return True
    except Exception as e:
        logger.exception("reset failed for %s: %s", model.id, e)
        sched._emit("model_failed", {"model_id": inst.model_id,
                                     "replica_n": inst.replica_n,
                                     "error": f"reset failed: {e}"})
        return False


async def _check_idle_resets(state: AppState):
    """Periodic idle reset: if a backend is idle (no active or queued jobs),
    restart it. Skipped while a job is running or step-down is active."""
    sched = state.sched
    if sched.stepdown is not None and sched.stepdown.active:
        return
    now = time.time()
    interval = float(getattr(state.settings, "idle_reset_interval_s", 1200.0) or 1200.0)
    if now - getattr(state, "_last_idle_reset_check", 0.0) < interval:
        return
    state._last_idle_reset_check = now
    live = state.live_backends
    for key, handle in list(live.items()):
        inst = sched.instances.get(key)
        if inst is None or inst.state != "ready":
            continue
        model = sched.models.get(inst.model_id)
        if model is None or not model.enabled:
            continue
        if inst.active > 0:
            continue
        if inst.ready_at <= 0 or now - inst.ready_at < interval:
            continue
        has_queued = any(
            j.model_id == inst.model_id and j.status in ("queued", "waiting_model")
            for j in sched.jobs.values()
        )
        if has_queued:
            continue
        logger.info("idle backend %s: resetting", key)
        await _reset_live_backend(state, key, handle, "idle_reset")


async def _tick_loop(state: AppState):
    while True:
        try:
            state.sched.tick()
            await _sync_live_backends(state)
            await _check_live_liveness(state)
            await _check_idle_resets(state)
        except Exception:
            pass
        await asyncio.sleep(0.25)

def _snapshot_gpu_used_vram(state: AppState) -> dict[int, float]:
    if state.sched._inventory is None:
        try:
            inv = state.telemetry.refresh(force=True)
        except Exception:
            inv = []
    else:
        inv = state.sched.inventory()
    return {g.id: float(getattr(g, "used_vram_gb", 0.0) or 0.0) for g in inv}


def _record_first_load_footprint(
    state: AppState, model: ModelSpec, inst, handle,
    vram_before: dict[int, float], ram_before,
) -> None:
    """Measure GPU VRAM and host RAM delta on a model's first load and persist."""
    vram_after = _snapshot_gpu_used_vram(state)
    ram_after = state.sched.host_memory()
    deltas = [
        vram_after[gid] - vram_before.get(gid, 0.0)
        for gid in inst.gpus
        if gid in vram_after
    ]
    obs_vram_gb = max((d for d in deltas if d > 0.0), default=0.0)
    reader = getattr(state, "_process_ram_reader", None)
    pgid_rss_gb = (
        reader(handle.pid) if reader is not None
        else read_process_tree_ram_gb(handle.pid)
    )
    ram_delta_gb = 0.0
    if ram_before is not None and ram_before.total_gb > 0 and ram_after.total_gb > 0:
        ram_delta_gb = max(0.0, float(ram_before.available_gb) - float(ram_after.available_gb))
    obs_ram_gb = round(max(float(pgid_rss_gb or 0.0), ram_delta_gb), 2)

    recorded = False
    if model.measured_vram_gb is None and obs_vram_gb >= 0.05:
        model.measured_vram_gb = round(obs_vram_gb, 2)
        if model.vram_gb <= 0:
            model.vram_gb = model.measured_vram_gb
        recorded = True
    if model.measured_ram_gb is None and obs_ram_gb >= 0.05:
        model.measured_ram_gb = round(obs_ram_gb, 2)
        if model.ram_gb <= 0:
            model.ram_gb = model.measured_ram_gb
        recorded = True
    if recorded:
        try:
            state.save_models_quiet()
        except Exception as e:
            logger.warning("failed persisting measured footprint for %s: %s", model.id, e)
        state.sched._emit(
            "model_footprint_recorded",
            {
                "model_id": model.id,
                "replica_n": inst.replica_n,
                "measured_vram_gb": model.measured_vram_gb,
                "measured_ram_gb": model.measured_ram_gb,
                "vram_gb": model.vram_gb,
                "ram_gb": model.ram_gb,
            },
        )


async def _sync_live_backends(state: AppState):
    """Spawn/stop live backends to match scheduler instances (live mode only).

    Readiness in live mode = health_url returns 200 (poll every 1 s up to
    startup_timeout_s). On timeout or process exit -> instance failed, event
    model_failed, queued jobs for it fail with a clear error, process group
    cleaned up.
    """
    lock = getattr(state, "_live_sync_lock", None)
    if lock is None:
        state._live_sync_lock = asyncio.Lock()
        lock = state._live_sync_lock
    async with lock:
        await _sync_live_backends_inner(state)


async def _sync_live_backends_inner(state: AppState):
    """One serialized pass: stop stale backends FIRST, then spawn new ones.

    A handle is stale when its instance was unloaded OR replaced by a new
    instance under the same key (e.g. the idle default re-armed as
    "model#0"); matching is by Instance.uid, not by key. Stops are awaited
    to completion (process group gone, port free) before any spawn, so a
    reload is always stop-then-start.
    """
    from .backends import make_backend
    sched = state.sched
    live = state.live_backends
    # 1) stop handles whose instance is gone or was replaced
    for key in list(live.keys()):
        handle = live[key]
        inst = sched.instances.get(key)
        if inst is not None and (not handle.inst_uid or handle.inst_uid == inst.uid):
            continue
        live.pop(key, None)
        try:
            await handle_stop(state, handle)
        finally:
            sched.stop_done(handle.inst_uid)
    # unloads that never had a live process (unloaded while queued/failed)
    tracked = {h.inst_uid for h in live.values()}
    for uid in list(sched.pending_stops):
        if uid not in tracked:
            sched.stop_done(uid)
    # 2) spawn for loading instances
    for inst in list(sched.instances.values()):
        if inst.state != "loading":
            continue
        if inst.key in live:
            continue
        model = sched.models.get(inst.model_id)
        if model is None:
            continue
        try:
            need_measure = (model.measured_vram_gb is None or model.measured_ram_gb is None)
            vram_before = _snapshot_gpu_used_vram(state) if need_measure else {}
            ram_before = state.sched.host_memory() if need_measure else None
            backend = make_backend(state.settings, model)
            handle = await backend.start(model, inst.gpus, inst.device_env, inst.replica_n)
            handle.inst_uid = inst.uid
            if sched.instances.get(inst.key) is not inst:
                # unloaded/replaced while starting: tear it straight down
                try:
                    await handle_stop(state, handle)
                finally:
                    sched.stop_done(inst.uid)
                continue
            if need_measure:
                _record_first_load_footprint(state, model, inst, handle, vram_before, ram_before)
            live[inst.key] = handle
            inst.state = "ready"
            inst.ready_at = sched._now()
            sched._loading_models.discard(inst.model_id)
            sched._emit("model_ready", {"model_id": inst.model_id,
                                        "replica_n": inst.replica_n,
                                        "gpus": list(inst.gpus)})
        except Exception as e:
            # readiness failure: instance failed, event model_failed,
            # queued jobs for it fail with a clear error, process group cleaned up
            sched._emit("model_failed", {"model_id": inst.model_id,
                                         "replica_n": inst.replica_n,
                                         "error": str(e)})
            for job in list(sched.jobs.values()):
                if job.model_id == inst.model_id and job.status in ("queued", "waiting_model"):
                    try:
                        sched.complete_job(
                            job.id,
                            error=f"model {inst.model_id!r} failed to start: {e}")
                    except Exception:
                        pass
            if sched.instances.get(inst.key) is inst:
                sched.instances.pop(inst.key, None)
                sched._loading_models.discard(inst.model_id)
            sched.stop_done(inst.uid)


async def handle_stop(state: AppState, handle, fast: bool = False):
    """Stop one live backend. fast=True is the service-shutdown path: short
    stop_command budget and SIGTERM grace, then SIGKILL."""
    from .backends import LiveProcessBackend, make_backend
    model = state.sched.models.get(handle.model_id)
    backend = make_backend(state.settings, model) if model else LiveProcessBackend()
    if not hasattr(backend, "_reap_group"):
        await backend.stop(handle)
        return
    if fast:
        await backend.stop(handle, model, term_grace_s=SHUTDOWN_TERM_GRACE_S,
                           stop_command_timeout_s=SHUTDOWN_STOP_COMMAND_S,
                           port_free_timeout_s=5.0)
    else:
        await backend.stop(handle, model)
