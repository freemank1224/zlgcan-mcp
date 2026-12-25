"""Command-line entry point: pick a backend, wire the managers, run the stdio loop.

Usage:
  python server.py [--dll-dir DIR] [--lib auto|zlgcan|controlcan|sim] [--sim]
                   [--allow-tx] [--ring-size N] [--log-file FILE] [-v]

Environment equivalents: CAN_MCP_SIM=1, CAN_MCP_ALLOW_TX=1.
Exit code 3 = SDK could not be loaded (stderr explains why) — useful for agents
that need to diagnose instead of silently getting no tools.
"""
from __future__ import annotations

import argparse
import logging
import os
import sys

from .dbc import DbcRegistry
from .device_manager import DeviceManager
from .mcp_server import McpServer
from .tools import build_tools

DEFAULT_DLL_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sdk")

log = logging.getLogger("can_mcp.launch")


def _setup_logging(verbose: bool, log_file: str | None) -> None:
    fmt = "%(asctime)s %(name)s %(levelname)s %(message)s"
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if log_file:
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format=fmt, handlers=handlers)


def build_backend(lib: str, dll_dir: str):
    """Load the requested backend; 'auto' tries zlgcan (Windows), then
    controlcan (Windows ControlCAN.dll / Linux libusbcan.so), then sim."""
    errors = []
    if lib in ("auto", "zlgcan"):
        try:
            from .zlgcan import ZlgcanLib
            return ZlgcanLib(dll_dir)
        except Exception as e:  # noqa: BLE001
            errors.append(f"zlgcan: {e}")
    if lib in ("auto", "controlcan"):
        try:
            from .controlcan import ControlcanLib
            return ControlcanLib(dll_dir)
        except Exception as e:  # noqa: BLE001
            errors.append(f"controlcan: {e}")
    if lib in ("auto", "sim"):
        from .simulated import SimulatedBackend
        backend = SimulatedBackend()
        if errors:
            backend.fallback_reason = "; ".join(errors)
        return backend
    raise SystemExit("cannot load any backend:\n  " + "\n  ".join(errors))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="ZLG USB-CAN MCP server (stdio)")
    p.add_argument("--dll-dir", default=DEFAULT_DLL_DIR,
                   help=f"directory containing zlgcan.dll + kerneldlls (Windows) or "
                        f"sdk/linux/libusbcan.so (Linux) [default: {DEFAULT_DLL_DIR}]")
    p.add_argument("--lib", choices=["auto", "zlgcan", "controlcan", "sim"], default="auto")
    p.add_argument("--sim", action="store_true", help="force the simulated backend (no hardware)")
    p.add_argument("--allow-tx", action="store_true",
                   help="enable transmitting (can_transmit/can_start_periodic_tx still need confirm=true)")
    p.add_argument("--ring-size", type=int, default=10000, help="frames kept per channel (default 10000)")
    p.add_argument("--log-file", help="also log to this file (protocol traffic stays on stdout)")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args(argv)

    _setup_logging(args.verbose, args.log_file)
    if os.environ.get("CAN_MCP_SIM") == "1" or args.sim:
        args.lib = "sim"
    if os.environ.get("CAN_MCP_ALLOW_TX") == "1":
        args.allow_tx = True
    if args.lib == "sim":
        from .simulated import SimulatedBackend
        backend = SimulatedBackend()
    else:
        backend = build_backend(args.lib, args.dll_dir)

    manager = DeviceManager(backend, ring_size=args.ring_size, allow_tx=args.allow_tx)
    tools = build_tools(manager, DbcRegistry(), backend.sdk_info)
    note = getattr(backend, "fallback_reason", "") or (
        "simulated backend, virtual USBCAN-II with generated traffic" if backend.name == "simulated" else "")
    if backend.name == "simulated" and not args.sim and os.environ.get("CAN_MCP_SIM") != "1":
        note = ("hardware backend unavailable — running SIMULATED; " + note) if note else \
               "hardware backend unavailable — running SIMULATED"
    server = McpServer(tools, backend_note=note)
    log.info("can-mcp ready: backend=%s allow_tx=%s ring=%d", backend.name,
             args.allow_tx, args.ring_size)
    try:
        server.serve()
    except KeyboardInterrupt:
        pass
    finally:
        manager.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
