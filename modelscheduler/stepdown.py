"""Step-down state: 1-GPU co-schedule.

Persisted to state/stepdown.json so it survives restarts. The state is a
plain dataclass; load/save are tolerant of missing/corrupt files.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional


@dataclass
class StepDownState:
    active: bool = False
    default_model: Optional[str] = None      # id of the model being stepped down
    fallback_model: Optional[str] = None     # id of the fallback model
    fallback_gpus: list = field(default_factory=list)
    reserve_gpus: list = field(default_factory=list)
    reason: str = ""
    created_at: float = 0.0

    def to_dict(self) -> dict:
        return {
            "active": bool(self.active),
            "default_model": self.default_model,
            "fallback_model": self.fallback_model,
            "fallback_gpus": list(self.fallback_gpus),
            "reserve_gpus": list(self.reserve_gpus),
            "reason": self.reason,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, d: Any) -> "StepDownState":
        if not isinstance(d, dict):
            return cls()
        def _gpus(v):
            try:
                return [int(x) for x in (v or [])]
            except Exception:
                return []
        return cls(
            active=bool(d.get("active", False)),
            default_model=(str(d.get("default_model") or "") or None),
            fallback_model=(str(d.get("fallback_model") or "") or None),
            fallback_gpus=_gpus(d.get("fallback_gpus")),
            reserve_gpus=_gpus(d.get("reserve_gpus")),
            reason=str(d.get("reason") or ""),
            created_at=float(d.get("created_at") or 0.0),
        )

    @classmethod
    def load(cls, path: Path) -> "StepDownState":
        path = Path(path)
        if not path.exists():
            return cls()
        try:
            data = json.loads(path.read_text())
        except Exception:
            return cls()
        return cls.from_dict(data)

    def save(self, path: Path) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), indent=2) + "\n")
        return path

    def clear(self, path: Path) -> None:
        path = Path(path)
        try:
            if path.exists():
                path.unlink()
        except Exception:
            pass

    def is_reserved(self, gid: int) -> bool:
        return bool(self.active) and gid in set(self.reserve_gpus)


def default_state_path(config_dir: Path) -> Path:
    """state/stepdown.json relative to the repo root (config_dir's parent)."""
    return Path(config_dir).parent / "state" / "stepdown.json"
