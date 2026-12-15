"""Switchgear daemon entry point.

Usage: .venv/bin/python -m modelscheduler --port 8899
Multi-listen: repeatable --listen HOST:PORT (overrides settings.listen).
One process, one app, several uvicorn servers in the same event loop.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import signal
import sys
from pathlib import Path


def parse_listen(spec: str):
    """Parse a "host:port" listen spec. Returns (host, port)."""
    s = str(spec).strip()
    if ":" not in s:
        raise ValueError(f"listen entry {s!r} must be host:port")
    host, port_s = s.rsplit(":", 1)
    host = host.strip() or "127.0.0.1"
    port = int(port_s)
    if not (1 <= port <= 65535):
        raise ValueError(f"listen entry {s!r} port out of range")
    return host, port


def resolve_listen_specs(args, settings) -> list:
    """Resolve the effective listen specs (list of "host:port" strings)."""
    if args.host or args.port:
        host = args.host or settings.bind_host
        port = args.port or settings.port
        return [f"{host}:{port}"]
    if args.listen:
        return list(args.listen)
    if getattr(settings, "listen", None):
        return list(settings.listen)
    return [f"{settings.bind_host}:{settings.port}"]


# Seconds uvicorn waits for open connections (e.g. a request parked on a
# loading model) before forcing them closed on shutdown.
GRACEFUL_SHUTDOWN_S = 5


def _server_class():
    import uvicorn

    class _SharedSignalServer(uvicorn.Server):
        """uvicorn.Server that leaves signal handling to install_signal_fanout.

        Each uvicorn.Server.serve() installs its own SIGTERM/SIGINT handler,
        replacing the previous server's. With several servers in one loop only
        the last one ever saw SIGTERM; the others kept serving, so
        `systemctl --user stop switchgear` hung until TimeoutStopSec.
        """

        @contextlib.contextmanager
        def capture_signals(self):
            yield

    return _SharedSignalServer


def build_servers(app, specs, log_level="info"):
    import uvicorn
    cls = _server_class()
    servers = []
    for spec in specs:
        host, port = parse_listen(spec)
        config = uvicorn.Config(app, host=host, port=port, log_level=log_level,
                                timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_S)
        servers.append(cls(config))
    return servers


def request_exit(servers, force: bool = False) -> None:
    for s in servers:
        if force:
            s.force_exit = True
        s.should_exit = True


def install_signal_fanout(servers, loop=None) -> None:
    """SIGTERM/SIGINT -> every server exits; a second signal forces exit."""
    loop = loop or asyncio.get_running_loop()
    hits = {"n": 0}

    def _on_signal():
        hits["n"] += 1
        request_exit(servers, force=hits["n"] > 1)

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _on_signal)
        except (NotImplementedError, RuntimeError):
            signal.signal(sig, lambda *_: _on_signal())


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Switchgear — unified GPU model scheduler")
    parser.add_argument("--host", default=None, help="bind host (default: settings.bind_host)")
    parser.add_argument("--port", type=int, default=None, help="bind port (default: settings.port)")
    parser.add_argument("--listen", action="append", default=None,
                        help="repeatable HOST:PORT listen spec (overrides settings.listen)")
    parser.add_argument("--config-dir", default="config", help="config directory")
    args = parser.parse_args()

    from .app import create_app
    from .config import load_settings

    settings = load_settings(Path(args.config_dir) / "settings.json")

    try:
        app = create_app(config_dir=args.config_dir)
    except ValueError as e:
        print(f"Switchgear: {e}", file=sys.stderr)
        return 2

    try:
        specs = resolve_listen_specs(args, settings)
        servers = build_servers(app, specs)
    except ValueError as e:
        print(f"Switchgear: {e}", file=sys.stderr)
        return 2

    print(f"Switchgear {__import__('modelscheduler').__version__} "
          "listening on " + ", ".join(specs))

    async def _run():
        install_signal_fanout(servers)
        await asyncio.gather(*(s.serve() for s in servers))

    asyncio.run(_run())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
