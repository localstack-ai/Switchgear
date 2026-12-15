"""Backends: LiveProcessBackend — spawns and manages real backend processes."""
from __future__ import annotations

import asyncio
import logging
import os
import shlex
import signal
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import httpx

from .config import ModelSpec

logger = logging.getLogger(__name__)


@dataclass
class BackendHandle:
    model_id: str
    replica_n: int = 0
    gpus: list = field(default_factory=list)
    device_env: dict = field(default_factory=dict)
    port: int = 0
    pid: Optional[int] = None
    process: Optional[asyncio.subprocess.Process] = None
    log_path: Optional[Path] = None
    started_at: float = 0.0
    state: str = "loading"
    inst_uid: str = ""   # Scheduler Instance.uid this process belongs to
    health_url: str = ""


def replica_port(model: ModelSpec, replica_n: int) -> int:
    """Compute the listening port for replica `replica_n`."""
    if not model.port:
        return 0
    return int(model.port) + (int(replica_n) * int(model.replica_port_step or 1))


def replica_health_url(model: ModelSpec, port: int) -> str:
    """Compute the health check URL for a replica bound to `port`."""
    raw = str(model.health_url or "")
    if not raw:
        return ""
    if "${PORT}" in raw:
        return raw.replace("${PORT}", str(port))
    if port and model.port and int(port) != int(model.port):
        parsed = urllib.parse.urlsplit(raw)
        if parsed.port == int(model.port) and parsed.hostname:
            host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
            userinfo = ""
            if parsed.username:
                userinfo = parsed.username
                if parsed.password:
                    userinfo += f":{parsed.password}"
                userinfo += "@"
            netloc = f"{userinfo}{host}:{int(port)}"
            return urllib.parse.urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))
    return raw


class LiveProcessBackend:
    """Spawns a real backend process (live mode only)."""

    def __init__(self, log_dir: str = "logs", health_poll_interval_s: float = 0.5,
                 stop_timeout_s: float = 30.0):
        self.log_dir = Path(log_dir)
        self.health_poll_interval_s = health_poll_interval_s
        self.stop_timeout_s = stop_timeout_s

    async def start(self, model: ModelSpec, gpus: list, device_env: dict,
                    replica_n: int = 0) -> BackendHandle:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.log_dir / f"{model.id}-{replica_n}.log"
        env = dict(os.environ)
        env.update(model.env or {})
        env.update(device_env or {})
        # replica port offset (live mode): port + replica_n * step
        port = replica_port(model, replica_n)
        env["SWITCHGEAR_REPLICA"] = str(replica_n)
        if port:
            env["SWITCHGEAR_PORT"] = str(port)
        cmd_str = str(model.command or "")
        if port:
            cmd_str = cmd_str.replace("${PORT}", str(port))
        cmd_str = cmd_str.replace("${REPLICA}", str(replica_n))
        argv = [os.path.expanduser(part) for part in shlex.split(cmd_str)]
        if not argv:
            raise ValueError(f"model {model.id!r} has no command")
        log_file = open(log_path, "ab")
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=os.path.expanduser(model.working_dir) if model.working_dir else None,
            env=env,
            stdout=log_file,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        hurl = replica_health_url(model, port)
        handle = BackendHandle(
            model_id=model.id, replica_n=replica_n, gpus=list(gpus),
            device_env=dict(device_env), port=port, pid=proc.pid,
            process=proc, log_path=log_path, started_at=time.time(),
            state="loading", health_url=hurl,
        )
        try:
            return await self._await_ready(model, proc, handle)
        except BaseException:
            # failure OR cancellation (service shutdown mid-load): never leave
            # an orphaned, untracked backend process behind
            _kill_group(proc.pid, signal.SIGKILL)
            raise

    async def _await_ready(self, model: ModelSpec, proc, handle: BackendHandle) -> BackendHandle:
        # poll health until 200 or timeout
        deadline = time.time() + float(model.startup_timeout_s or 600)
        health_url = handle.health_url or replica_health_url(model, handle.port)
        if health_url:
            async with httpx.AsyncClient(timeout=5.0) as client:
                while time.time() < deadline:
                    if proc.returncode is not None:
                        handle.state = "failed"
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except Exception:
                            pass
                        raise RuntimeError(
                            f"backend {model.id!r} exited early (rc={proc.returncode})")
                    try:
                        r = await client.get(health_url)
                        if r.status_code == 200:
                            handle.state = "ready"
                            return handle
                    except Exception:
                        pass
                    await asyncio.sleep(self.health_poll_interval_s)
            handle.state = "failed"
            await self.stop(handle)
            raise RuntimeError(f"backend {model.id!r} did not become healthy in time")
        else:
            # no health URL: consider ready once the process is alive
            if proc.returncode is not None:
                handle.state = "failed"
                raise RuntimeError(f"backend {model.id!r} exited early")
            handle.state = "ready"
            return handle
        # unreachable
        handle.state = "failed"
        return handle

    async def stop(self, handle: BackendHandle, model: Optional[ModelSpec] = None,
                   term_grace_s: float = 30.0, stop_command_timeout_s: Optional[float] = None,
                   port_free_timeout_s: float = 15.0) -> None:
        """Stop a backend and do not return until it is really gone.

        stop_command (optional) -> SIGTERM process group -> term_grace_s ->
        SIGKILL group -> wait for every group member to exit and the port to
        be free, so a following start never overlaps the old process.
        """
        proc = handle.process
        if proc is None:
            handle.state = "stopped"
            return
        if proc.returncode is not None:
            # leader gone; still make sure no group member holds the port/GPU
            await self._reap_group(proc.pid, handle.port, port_free_timeout_s)
            handle.state = "stopped"
            return
        # 1) stop_command (if set): run via /bin/sh with ${PID} substituted,
        #    env incl. the same device env; wait up to stop_timeout_s
        stop_timeout = float(getattr(model, "stop_timeout_s", None) or 120.0) if model else 120.0
        if stop_command_timeout_s is not None:
            stop_timeout = min(stop_timeout, float(stop_command_timeout_s))
        if model is not None and model.stop_command:
            cmd = model.stop_command.replace("${PID}", str(proc.pid))
            if handle.port:
                cmd = cmd.replace("${PORT}", str(handle.port))
            cmd = cmd.replace("${REPLICA}", str(handle.replica_n))
            logger.info("stop_command: %s", cmd)
            try:
                env = dict(os.environ)
                env.update(model.env or {})
                env.update(handle.device_env or {})
                proc2 = await asyncio.create_subprocess_shell(
                    cmd, env=env,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
                try:
                    await asyncio.wait_for(proc2.communicate(), timeout=stop_timeout)
                    logger.info("stop_command finished (rc=%s)", proc2.returncode)
                except asyncio.TimeoutError:
                    logger.warning("stop_command timed out after %.1fs; killing", stop_timeout)
                    try:
                        proc2.kill()
                    except Exception:
                        pass
                    try:
                        await asyncio.wait_for(proc2.wait(), timeout=5.0)
                    except Exception:
                        pass
            except Exception as e:
                logger.warning("stop_command failed: %s", e)
        # 2) ALWAYS SIGTERM the process group, wait term_grace_s, then SIGKILL
        logger.info("SIGTERM process group %s", proc.pid)
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=float(term_grace_s))
            logger.info("process exited after SIGTERM")
        except asyncio.TimeoutError:
            logger.warning("process did not exit after SIGTERM; SIGKILL")
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except Exception:
                pass
        # 3) leader exited; wait for stragglers (TP workers) and the port
        await self._reap_group(proc.pid, handle.port, port_free_timeout_s)
        handle.state = "stopped"

    async def _reap_group(self, pgid: int, port: int, timeout_s: float) -> None:
        deadline = time.time() + max(0.0, float(timeout_s))
        killed = False
        while True:
            alive = _group_alive(pgid)
            busy = bool(port) and _port_in_use(port)
            if not alive and not busy:
                return
            if time.time() >= deadline:
                if alive and not killed:
                    logger.warning("process group %s lingering; SIGKILL", pgid)
                    _kill_group(pgid, signal.SIGKILL)
                    killed = True
                    deadline = time.time() + 5.0
                    continue
                logger.warning("stop: group %s alive=%s port %s busy=%s after timeout",
                               pgid, alive, port, busy)
                return
            if alive and not killed and time.time() >= deadline - timeout_s / 2:
                # half the budget gone with members still alive: escalate early
                _kill_group(pgid, signal.SIGKILL)
                killed = True
            await asyncio.sleep(0.1)

    async def health(self, handle: BackendHandle) -> bool:
        proc = handle.process
        if proc is not None and proc.returncode is not None:
            return False
        return handle.state == "ready"


def _kill_group(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except Exception:
        pass


def _group_alive(pgid: int) -> bool:
    """True if any non-zombie process is still in process group pgid."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # killpg(0) succeeds for zombies too; check /proc for a live member
    try:
        for d in os.listdir("/proc"):
            if not d.isdigit():
                continue
            try:
                with open(f"/proc/{d}/stat") as f:
                    st = f.read()
            except OSError:
                continue
            rest = st[st.rfind(")") + 2:].split()
            # rest[0]=state, rest[2]=pgrp
            if len(rest) > 2 and int(rest[2]) == pgid and rest[0] != "Z":
                return True
        return False
    except OSError:
        return True


def _port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.2)
    try:
        return s.connect_ex((host, int(port))) == 0
    except Exception:
        return False
    finally:
        s.close()


def make_backend(settings, model: ModelSpec, log_dir: str = "logs"):
    """Create the live-process backend for `model`."""
    stop_timeout = float(getattr(model, "stop_timeout_s", None) or 120.0)
    return LiveProcessBackend(log_dir=log_dir, stop_timeout_s=stop_timeout)
