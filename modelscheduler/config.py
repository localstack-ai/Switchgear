"""Config schema + JSON load/save/validate + _trash archiving.

Switchgear config: models.json (list of ModelSpec) and settings.json (Settings).
"""
from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
TIERS = ("interactive", "batch", "image", "embedding")
BACKEND_TYPES = ("radiance", "llama_cpp", "comfyui", "vllm", "custom")
VENDORS = ("any", "amd", "nvidia", "intel", "vulkan", "apple", "custom")
DEFAULT_TIER_HOLD = {"interactive": 900, "batch": 300, "image": 300, "embedding": 600}


class ConfigError(ValueError):
    pass


def _slug(s: Any) -> str:
    return str(s).strip().lower()


def _num(v: Any, name: str) -> float:
    if isinstance(v, bool) or v is None:
        raise ConfigError(f"{name} must be a number")
    try:
        return float(v)
    except (TypeError, ValueError):
        raise ConfigError(f"{name} must be a number, got {v!r}")


def _int(v: Any, name: str) -> int:
    if isinstance(v, bool):
        raise ConfigError(f"{name} must be an integer")
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ConfigError(f"{name} must be an integer, got {v!r}")
    if f != int(f):
        raise ConfigError(f"{name} must be an integer, got {v!r}")
    return int(f)


@dataclass
class ModelSpec:
    id: str
    display_name: str = ""
    aliases: list = field(default_factory=list)
    enabled: bool = True
    backend_type: str = "custom"
    command: str = ""
    stop_command: Optional[str] = None
    working_dir: str = ""
    env: dict = field(default_factory=dict)
    port: int = 0
    health_url: str = ""
    upstream_model_name: Optional[str] = None
    gpu_count: Any = 1           # int >=1 or "auto"
    allowed_gpus: list = field(default_factory=list)
    vram_gb: float = 0.0
    ram_gb: float = 0.0
    measured_vram_gb: Optional[float] = None
    measured_ram_gb: Optional[float] = None
    max_replicas: Any = 1        # int >=1, 0, or "auto"
    allow_colocation: bool = False
    max_concurrency: int = 1
    priority_tier: str = "interactive"
    hold_seconds: Optional[int] = None
    startup_timeout_s: int = 600
    autoload_default: bool = False
    notes: str = ""
    tp: Optional[int] = None
    required_vendor: str = "any"
    allow_mixed_vendor: bool = False
    device_env_vars: list = field(default_factory=list)
    replica_port_step: int = 1
    swap_name: Optional[str] = None
    device_env_mode: str = "env"
    stop_timeout_s: int = 120
    allow_on_reserved: bool = False
    max_model_len: Optional[int] = None
    capabilities: list = field(default_factory=list)
    default_params: dict = field(default_factory=dict)
    reasoning_effort_map: dict = field(default_factory=dict)
    scale_out_threshold: Optional[int] = None
    autoload_replicas: int = 1

    @classmethod
    def from_dict(cls, d: dict) -> "ModelSpec":
        if not isinstance(d, dict):
            raise ConfigError("model entry must be an object")
        mid = _slug(d.get("id") or d.get("name") or "")
        if not mid:
            raise ConfigError("model missing id")
        if not SLUG_RE.match(mid):
            raise ConfigError(f"model id {mid!r} is not a valid slug")
        gpu_count = d.get("gpu_count", d.get("tp", 1))
        if isinstance(gpu_count, str):
            if gpu_count.lower() != "auto":
                raise ConfigError(f"gpu_count must be int or 'auto', got {gpu_count!r}")
            gpu_count = "auto"
        else:
            gpu_count = _int(gpu_count, "gpu_count")
            if gpu_count < 1:
                raise ConfigError("gpu_count must be >= 1 or 'auto'")
        max_replicas = d.get("max_replicas", 1)
        if isinstance(max_replicas, str):
            if max_replicas.lower() != "auto":
                raise ConfigError(f"max_replicas must be int, 0, or 'auto'")
            max_replicas = "auto"
        else:
            max_replicas = _int(max_replicas, "max_replicas")
            if max_replicas < 0:
                raise ConfigError("max_replicas must be >= 0")
        tier = str(d.get("priority_tier", "interactive")).lower()
        if tier not in TIERS:
            raise ConfigError(f"priority_tier must be one of {TIERS}, got {tier!r}")
        backend = str(d.get("backend_type", "custom")).lower()
        if backend not in BACKEND_TYPES:
            raise ConfigError(f"backend_type must be one of {BACKEND_TYPES}, got {backend!r}")
        vendor = str(d.get("required_vendor", "any")).lower()
        if vendor not in VENDORS:
            raise ConfigError(f"required_vendor must be one of {VENDORS}, got {vendor!r}")
        hold = d.get("hold_seconds")
        if hold is not None and hold != "":
            hold = _int(hold, "hold_seconds")
            if hold < 0:
                raise ConfigError("hold_seconds must be >= 0")
        else:
            hold = None
        port = d.get("port", 0) or 0
        port = _int(port, "port")
        if port and not (1 <= port <= 65535):
            raise ConfigError(f"port {port} out of range")
        vram = _num(d.get("vram_gb", 0) or 0, "vram_gb")
        if vram < 0:
            raise ConfigError("vram_gb must be >= 0")
        ram = _num(d.get("ram_gb", 0) or 0, "ram_gb")
        if ram < 0:
            raise ConfigError("ram_gb must be >= 0")
        raw_mvram = d.get("measured_vram_gb")
        if raw_mvram is not None and raw_mvram != "":
            measured_vram = _num(raw_mvram, "measured_vram_gb")
            if measured_vram < 0:
                raise ConfigError("measured_vram_gb must be >= 0")
        else:
            measured_vram = None
        raw_mram = d.get("measured_ram_gb")
        if raw_mram is not None and raw_mram != "":
            measured_ram = _num(raw_mram, "measured_ram_gb")
            if measured_ram < 0:
                raise ConfigError("measured_ram_gb must be >= 0")
        else:
            measured_ram = None
        allowed = d.get("allowed_gpus", []) or []
        if not isinstance(allowed, list):
            raise ConfigError("allowed_gpus must be a list of ints")
        allowed = [_int(x, "allowed_gpus[]") for x in allowed]
        max_conc = _int(d.get("max_concurrency", 1) or 1, "max_concurrency")
        if max_conc < 1:
            raise ConfigError("max_concurrency must be >= 1")
        tp = d.get("tp")
        if tp is not None and tp != "":
            tp = _int(tp, "tp")
            if tp < 1:
                raise ConfigError("tp must be >= 1")
        else:
            tp = None
        aliases = d.get("aliases", []) or []
        if not isinstance(aliases, list):
            raise ConfigError("aliases must be a list")
        aliases = [str(a).strip() for a in aliases if str(a).strip()]
        env = d.get("env", {}) or {}
        if not isinstance(env, dict):
            raise ConfigError("env must be a dict")
        env = {str(k): str(v) for k, v in env.items()}
        device_env_vars = d.get("device_env_vars", []) or []
        if not isinstance(device_env_vars, list):
            raise ConfigError("device_env_vars must be a list")
        device_env_vars = [str(v).strip() for v in device_env_vars if str(v).strip()]
        swap_name = str(d.get("swap_name") or "").strip() or None
        device_env_mode = str(d.get("device_env_mode", "env") or "env").lower()
        if device_env_mode not in ("env", "launcher"):
            raise ConfigError(f"device_env_mode must be 'env' or 'launcher', got {device_env_mode!r}")
        stop_timeout_s = _int(d.get("stop_timeout_s", 120) or 120, "stop_timeout_s")
        if stop_timeout_s < 0:
            raise ConfigError("stop_timeout_s must be >= 0")
        max_model_len = d.get("max_model_len")
        if max_model_len is not None and max_model_len != "":
            max_model_len = _int(max_model_len, "max_model_len")
            if max_model_len < 1:
                raise ConfigError("max_model_len must be >= 1")
        else:
            max_model_len = None
        capabilities = d.get("capabilities", []) or []
        if not isinstance(capabilities, list):
            raise ConfigError("capabilities must be a list")
        capabilities = [str(c).strip().lower() for c in capabilities if str(c).strip()]
        default_params = d.get("default_params", {}) or {}
        if not isinstance(default_params, dict):
            raise ConfigError("default_params must be a dict")
        default_params = {str(k): v for k, v in default_params.items() if str(k).strip()}
        reasoning_effort_map = d.get("reasoning_effort_map", {}) or {}
        if not isinstance(reasoning_effort_map, dict):
            raise ConfigError("reasoning_effort_map must be a dict")
        reasoning_effort_map = {
            str(k).strip().lower(): str(v).strip()
            for k, v in reasoning_effort_map.items()
            if str(k).strip() and str(v).strip()
        }
        scale_out_threshold = d.get("scale_out_threshold")
        if scale_out_threshold is not None and scale_out_threshold != "":
            scale_out_threshold = _int(scale_out_threshold, "scale_out_threshold")
            if scale_out_threshold < 1:
                raise ConfigError("scale_out_threshold must be >= 1")
        else:
            scale_out_threshold = None
        autoload_replicas = d.get("autoload_replicas", 1)
        autoload_replicas = _int(1 if autoload_replicas in (None, "") else autoload_replicas, "autoload_replicas")
        if autoload_replicas < 1:
            raise ConfigError("autoload_replicas must be >= 1")
        return cls(
            id=mid,
            display_name=str(d.get("display_name") or d.get("display") or mid),
            aliases=aliases,
            enabled=bool(d.get("enabled", True)),
            backend_type=backend,
            command=str(d.get("command") or d.get("cmd") or ""),
            stop_command=(str(d.get("stop_command") or d.get("cmdStop") or "") or None),
            working_dir=str(d.get("working_dir") or ""),
            env=env,
            port=port,
            health_url=str(d.get("health_url") or ""),
            upstream_model_name=(str(d.get("upstream_model_name") or d.get("useModelName") or "") or None),
            gpu_count=gpu_count,
            allowed_gpus=allowed,
            vram_gb=vram,
            ram_gb=ram,
            measured_vram_gb=measured_vram,
            measured_ram_gb=measured_ram,
            max_replicas=max_replicas,
            allow_colocation=bool(d.get("allow_colocation", False)),
            max_concurrency=max_conc,
            priority_tier=tier,
            hold_seconds=hold,
            startup_timeout_s=_int(d.get("startup_timeout_s", 600) or 600, "startup_timeout_s"),
            autoload_default=bool(d.get("autoload_default", False)),
            notes=str(d.get("notes") or ""),
            tp=tp,
            required_vendor=vendor,
            allow_mixed_vendor=bool(d.get("allow_mixed_vendor", False)),
            device_env_vars=device_env_vars,
            replica_port_step=_int(d.get("replica_port_step", 1) or 1, "replica_port_step"),
            swap_name=swap_name,
            device_env_mode=device_env_mode,
            stop_timeout_s=stop_timeout_s,
            allow_on_reserved=bool(d.get("allow_on_reserved", False)),
            max_model_len=max_model_len,
            capabilities=capabilities,
            default_params=default_params,
            reasoning_effort_map=reasoning_effort_map,
            scale_out_threshold=scale_out_threshold,
            autoload_replicas=autoload_replicas,
        )

    def to_dict(self) -> dict:
        return asdict(self)

    def matches(self, name: str) -> bool:
        n = str(name).strip().lower()
        if n == self.id:
            return True
        if self.swap_name and n == str(self.swap_name).strip().lower():
            return True
        return any(str(a).strip().lower() == n for a in self.aliases)


@dataclass
class Settings:
    bind_host: str = "127.0.0.1"
    port: int = 8899
    default_hold_seconds: int = 900
    tier_hold_seconds: dict = field(default_factory=lambda: dict(DEFAULT_TIER_HOLD))
    sync_wait_timeout_s: int = 900
    sse_keepalive_s: int = 10
    idle_fallback_model: Optional[str] = None
    allow_colocation_default: bool = False
    max_queue: int = 1000
    log_ring: int = 2000
    trash_dir: str = "_trash"
    telemetry_interval_s: float = 2.0
    app_name: str = "Switchgear"
    ignore_gpus: list = field(default_factory=list)
    min_vram_gb: float = 4.0
    min_free_ram_gb: float = 4.0
    custom_gpus: list = field(default_factory=list)
    custom_device_env_var: Optional[str] = None
    replica_port_step: int = 1
    listen: list = field(default_factory=lambda: ["127.0.0.1:8899"])
    stepdown_fallback_model: Optional[str] = None
    liveness_check_interval_s: float = 60.0
    idle_reset_interval_s: float = 1200.0
    api_only_ports: list = field(default_factory=list)
    request_log_path: Optional[str] = None
    enable_active_alias: bool = True
    strip_history_images_for_text_models: bool = True

    @classmethod
    def from_dict(cls, d: dict) -> "Settings":
        if not isinstance(d, dict):
            raise ConfigError("settings must be an object")
        _port = d.get("port", 8899)
        port = _int(_port if _port is not None else 8899, "port")
        if not (1 <= port <= 65535):
            raise ConfigError(f"port {port} out of range")
        tier_hold = d.get("tier_hold_seconds", dict(DEFAULT_TIER_HOLD)) or {}
        if not isinstance(tier_hold, dict):
            raise ConfigError("tier_hold_seconds must be a dict")
        tier_hold = {str(k).lower(): _int(v, f"tier_hold_seconds.{k}") for k, v in tier_hold.items()}
        for k in tier_hold:
            if k not in TIERS:
                raise ConfigError(f"unknown tier {k!r} in tier_hold_seconds")
        custom_gpus = d.get("custom_gpus", []) or []
        if not isinstance(custom_gpus, list):
            raise ConfigError("custom_gpus must be a list")
        custom_gpus = _validate_gpu_list(custom_gpus)
        ignore = d.get("ignore_gpus", []) or []
        if not isinstance(ignore, list):
            raise ConfigError("ignore_gpus must be a list")
        ignore = [_int(x, "ignore_gpus[]") for x in ignore]
        listen = _parse_listen(d.get("listen"))
        raw_api_ports = d.get("api_only_ports", []) or []
        if not isinstance(raw_api_ports, list):
            raise ConfigError("api_only_ports must be a list of port ints")
        api_only_ports = []
        for p in raw_api_ports:
            pi = _int(p, "api_only_ports[]")
            if not (1 <= pi <= 65535):
                raise ConfigError(f"api_only_ports entry {pi} out of range")
            api_only_ports.append(pi)
        raw_min_ram = d.get("min_free_ram_gb", 4.0)
        min_free_ram_gb = _num(4.0 if raw_min_ram in (None, "") else raw_min_ram, "min_free_ram_gb")
        if min_free_ram_gb < 0:
            raise ConfigError("min_free_ram_gb must be >= 0")
        req_log = str(d.get("request_log_path") or "").strip() or None
        return cls(
            bind_host=str(d.get("bind_host", "127.0.0.1")),
            port=port,
            default_hold_seconds=_int(d.get("default_hold_seconds", 900) or 900, "default_hold_seconds"),
            tier_hold_seconds=tier_hold,
            sync_wait_timeout_s=_int(d.get("sync_wait_timeout_s", 900) or 900, "sync_wait_timeout_s"),
            sse_keepalive_s=_int(d.get("sse_keepalive_s", 10) or 10, "sse_keepalive_s"),
            idle_fallback_model=(str(d.get("idle_fallback_model") or "") or None),
            allow_colocation_default=bool(d.get("allow_colocation_default", False)),
            max_queue=_int(d.get("max_queue", 1000) or 1000, "max_queue"),
            log_ring=_int(d.get("log_ring", 2000) or 2000, "log_ring"),
            trash_dir=str(d.get("trash_dir", "_trash")),
            telemetry_interval_s=_num(d.get("telemetry_interval_s", 2.0) or 2.0, "telemetry_interval_s"),
            app_name=str(d.get("app_name", "Switchgear")).strip() or "Switchgear",
            ignore_gpus=ignore,
            min_vram_gb=_num(d.get("min_vram_gb", 4.0) or 4.0, "min_vram_gb"),
            min_free_ram_gb=min_free_ram_gb,
            custom_gpus=custom_gpus,
            custom_device_env_var=(str(d.get("custom_device_env_var") or "") or None),
            replica_port_step=_int(d.get("replica_port_step", 1) or 1, "replica_port_step"),
            listen=listen,
            stepdown_fallback_model=(str(d.get("stepdown_fallback_model") or "") or None),
            liveness_check_interval_s=_num(d.get("liveness_check_interval_s", 60.0) or 60.0, "liveness_check_interval_s"),
            idle_reset_interval_s=_num(d.get("idle_reset_interval_s", 1200.0) or 1200.0, "idle_reset_interval_s"),
            api_only_ports=api_only_ports,
            request_log_path=req_log,
            enable_active_alias=bool(d.get("enable_active_alias", True)),
            strip_history_images_for_text_models=bool(d.get("strip_history_images_for_text_models", True)),
        )

    def to_dict(self) -> dict:
        return asdict(self)

    def tier_hold(self, tier: str) -> int:
        return self.tier_hold_seconds.get(tier, self.default_hold_seconds)


def _parse_listen(v) -> list:
    """Parse the `listen` setting: list of "host:port" strings (or a single string)."""
    if v is None:
        return ["127.0.0.1:8899"]
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list):
        raise ConfigError("listen must be a list of host:port strings")
    out = []
    for item in v:
        s = str(item).strip()
        if not s:
            continue
        if ":" not in s:
            raise ConfigError(f"listen entry {s!r} must be host:port")
        host, port_s = s.rsplit(":", 1)
        host = host.strip() or "127.0.0.1"
        try:
            port = int(port_s)
        except ValueError:
            raise ConfigError(f"listen entry {s!r} has invalid port")
        if not (1 <= port <= 65535):
            raise ConfigError(f"listen entry {s!r} port out of range")
        out.append(f"{host}:{port}")
    if not out:
        return ["127.0.0.1:8899"]
    return out


def _validate_gpu_list(gpus: list) -> list:
    out = []
    for g in gpus:
        if not isinstance(g, dict):
            raise ConfigError("gpu entries must be objects")
        vendor = str(g.get("vendor", "generic")).lower()
        if vendor not in ("amd", "nvidia", "intel", "vulkan", "apple", "generic", "custom"):
            raise ConfigError(f"unknown gpu vendor {vendor!r}")
        name = str(g.get("name", "")).strip()
        if not name:
            raise ConfigError("gpu entry missing name")
        vram = _num(g.get("vram_gb", 0), "gpu vram_gb")
        if vram <= 0:
            raise ConfigError("gpu vram_gb must be > 0")
        out.append({"vendor": vendor, "name": name, "vram_gb": vram})
    return out


# ---------- trash archiving ----------

def archive_to_trash(path: Path, trash_dir: Path, name: str) -> Optional[Path]:
    """Copy an existing file into trash_dir with a timestamped name. Returns new path or None."""
    path = Path(path)
    if not path.exists():
        return None
    trash_dir = Path(trash_dir)
    trash_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = trash_dir / f"{name}-{ts}.json"
    # avoid collisions within the same second
    i = 1
    while dest.exists():
        dest = trash_dir / f"{name}-{ts}-{i}.json"
        i += 1
    shutil.copy2(path, dest)
    return dest


# ---------- models ----------

def load_models(path: Path) -> list:
    path = Path(path)
    if not path.exists():
        return []
    data = json.loads(path.read_text())
    if isinstance(data, dict):
        data = data.get("models", [])
    if not isinstance(data, list):
        raise ConfigError("models.json must be a list (or {models: [...]})")
    models = [ModelSpec.from_dict(d) for d in data]
    seen = set()
    for m in models:
        if m.id in seen:
            raise ConfigError(f"duplicate model id {m.id!r}")
        seen.add(m.id)
    return models


def save_models(path: Path, models: list, trash_dir: Optional[Path] = None) -> Path:
    path = Path(path)
    models = [m if isinstance(m, ModelSpec) else ModelSpec.from_dict(m) for m in models]
    seen = set()
    for m in models:
        if m.id in seen:
            raise ConfigError(f"duplicate model id {m.id!r}")
        seen.add(m.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    if trash_dir is not None:
        archive_to_trash(path, Path(trash_dir), "models")
    path.write_text(json.dumps([m.to_dict() for m in models], indent=2) + "\n")
    return path


def validate_models(models: list) -> list:
    """Validate a list of model dicts/specs; returns normalized ModelSpec list."""
    specs = [m if isinstance(m, ModelSpec) else ModelSpec.from_dict(m) for m in models]
    seen = set()
    for m in specs:
        if m.id in seen:
            raise ConfigError(f"duplicate model id {m.id!r}")
        seen.add(m.id)
    return specs


# ---------- settings ----------

def load_settings(path: Path) -> Settings:
    path = Path(path)
    if not path.exists():
        return Settings()
    data = json.loads(path.read_text())
    return Settings.from_dict(data)


def save_settings(path: Path, settings: Settings, trash_dir: Optional[Path] = None) -> Path:
    path = Path(path)
    settings = settings if isinstance(settings, Settings) else Settings.from_dict(settings)
    path.parent.mkdir(parents=True, exist_ok=True)
    if trash_dir is not None:
        archive_to_trash(path, Path(trash_dir), "settings")
    path.write_text(json.dumps(settings.to_dict(), indent=2) + "\n")
    return path
