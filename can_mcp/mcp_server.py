"""Zero-dependency MCP stdio server: newline-delimited JSON-RPC 2.0.

Implements exactly what AI-agent clients need: ``initialize``,
``notifications/initialized``, ``ping``, ``tools/list``, ``tools/call``.
stdout carries protocol messages only; all logging goes to stderr, so the
transport stays clean even when vendor DLLs print to the console.
"""
from __future__ import annotations

import json
import logging
import sys
import traceback
from typing import Any, Optional

from .device_manager import ManagerError
from . import __version__

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "zlg-can-mcp"
SERVER_VERSION = __version__

log = logging.getLogger("can_mcp.server")


class McpServer:
    def __init__(self, tools: list[dict], instructions: str = "",
                 backend_note: str = ""):
        self.tools = {t["name"]: t for t in tools}
        self.tool_list = tools
        self.instructions = instructions or _default_instructions(tools, backend_note)
        self._running = True

    # ---- protocol -----------------------------------------------------------------
    def handle(self, msg: dict) -> Optional[dict]:
        method = msg.get("method", "")
        mid = msg.get("id")
        if method.startswith("notifications/"):
            log.debug("notification %s", method)
            return None
        try:
            result = self._dispatch(method, msg.get("params") or {})
            return {"jsonrpc": "2.0", "id": mid, "result": result}
        except RpcError as e:
            return {"jsonrpc": "2.0", "id": mid,
                    "error": {"code": e.code, "message": e.message, "data": e.data}}
        except Exception as e:  # noqa: BLE001 - last-resort error mapping
            log.error("internal error in %s: %s\n%s", method, e, traceback.format_exc())
            return {"jsonrpc": "2.0", "id": mid,
                    "error": {"code": -32603, "message": f"internal error: {e}"}}

    def _dispatch(self, method: str, params: dict) -> dict:
        if method == "initialize":
            return {
                "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": self.instructions,
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": [_public_tool(t) for t in self.tool_list]}
        if method == "tools/call":
            return self._call_tool(params)
        if method in ("resources/list", "prompts/list"):
            return {}
        if method == "shutdown":
            self._running = False
            return {}
        raise RpcError(-32601, f"method not found: {method}")

    def _call_tool(self, params: dict) -> dict:
        name = params.get("name")
        tool = self.tools.get(name)
        if tool is None:
            raise RpcError(-32602, f"unknown tool: {name!r}; call tools/list for the list",
                           data={"available": sorted(self.tools)})
        args = params.get("arguments") or {}
        log.info("tool %s args=%s", name, json.dumps(args, ensure_ascii=False)[:400])
        try:
            result = tool["impl"](args)
        except ManagerError as e:
            return _error_result(str(e))
        except KeyError as e:
            return _error_result(f"missing required argument: {e.args[0]!r} (see the tool's "
                                 "inputSchema in tools/list)")
        except (ValueError, TypeError) as e:
            return _error_result(f"invalid argument: {e}")
        except Exception as e:  # noqa: BLE001 - vendor/OS errors surface as tool results
            detail = getattr(e, "detail", None)
            text = str(e) + (f" — {detail}" if detail else "")
            log.warning("tool %s failed: %s", name, text)
            return _error_result(text)
        return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False,
                                                               indent=1)}],
                "structuredContent": result,
                "isError": False}

    # ---- stdio loop ------------------------------------------------------------------
    def serve(self, stdin=sys.stdin, stdout=sys.stdout) -> None:
        try:
            stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001
            pass
        while self._running:
            line = stdin.readline()
            if not line:
                break
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as e:
                self._send({"jsonrpc": "2.0", "id": None,
                            "error": {"code": -32700, "message": f"parse error: {e}"}},
                           stdout)
                continue
            reply = self.handle(msg)
            if reply is not None:
                self._send(reply, stdout)

    @staticmethod
    def _send(obj: dict, stdout) -> None:
        # ensure_ascii keeps the wire ASCII-only, so the protocol survives even if
        # a console/pipe forces a non-UTF-8 codec (observed: GBK on zh-Windows)
        stdout.write(json.dumps(obj, ensure_ascii=True) + "\n")
        stdout.flush()

    def handle_line(self, line: str) -> Optional[dict]:
        """For tests: parse one line, return the reply object (not sent anywhere)."""
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as e:
            return {"jsonrpc": "2.0", "id": None,
                    "error": {"code": -32700, "message": f"parse error: {e}"}}
        return self.handle(msg)


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def _error_result(message: str) -> dict:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _public_tool(t: dict) -> dict:
    out = {"name": t["name"], "description": t["description"], "inputSchema": t["inputSchema"]}
    if t.get("annotations"):
        out["annotations"] = t["annotations"]
    return out


def _default_instructions(tools: list[dict], backend_note: str) -> str:
    names = ", ".join(t["name"] for t in tools)
    return (
        "ZLG USB-CAN MCP server for automated CAN protocol analysis and development.\n"
        f"Available tools: {names}.\n"
        "Typical reverse-engineering workflow:\n"
        "1) can_sdk_info — check the backend, DLL health and Python bitness;\n"
        "2) can_open_device (device_type 4 = USBCAN-II by default) then can_init_channel "
        "with mode='listen_only' first, so you never disturb the bus you are observing;\n"
        "3) can_capture or repeated can_read_frames to collect frames;\n"
        "4) can_analyze for per-ID periods, byte change masks, rolling-counter and CRC-8 "
        "candidates, multiplexer/UDS hints;\n"
        "5) can_save_log to persist evidence (candump/csv/json), can_dbc_load+can_dbc_decode "
        "if a DBC exists;\n"
        "6) can_transmit / can_start_periodic_tx only when allowed and confirmed — they are "
        "guarded (server must run with --allow-tx and calls need confirm=true).\n"
        + (f"Backend note: {backend_note}" if backend_note else "")
    )
