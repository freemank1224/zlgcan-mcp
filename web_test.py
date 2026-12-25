#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CAN TX/RX waveform test bench — single web page, stdlib only, multi-device.

Several USB-CAN adapters may be plugged in at once: the page scans the first N
device indexes, then lets you pick the TX and RX sides independently — loopback
on one adapter (its CAN1<->CAN2) or cross-device (adapter A CAN1 <-> adapter
B CAN1).  Wire the two used channels H/H and L/L (120 ohm termination advised),
then:

    python web_test.py [--port 8765] [--dll-dir DIR] [--lib auto|zlgcan|controlcan|sim]

and open http://127.0.0.1:<port> in a browser.

The page configures both channel bitrates independently (a mismatch warning shows
when they differ — both channels share one physical bus, so they must match for
traffic to flow), picks a data waveform (sine/square/triangle/sawtooth/pulse/
random/constant), frame params (ID, ext, DLC, RTR) and the TX interval, then
streams frames on one channel while charting what the other channel receives.
byte0 carries the waveform value; bytes1-2 carry a 16-bit sequence number so the
page can estimate frame loss.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import random
import socket
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from can_mcp.device_manager import DeviceManager
from can_mcp.server import DEFAULT_DLL_DIR, build_backend

# PyInstaller-frozen exe: look for the sdk folder next to the executable
# (PyInstaller 6 onedir puts --add-data payloads under _internal/)
if getattr(sys, "frozen", False):
    _exe_base = os.path.dirname(sys.executable)
    DEFAULT_DLL_DIR = os.path.join(_exe_base, "sdk")
    for _cand in (os.path.join(_exe_base, "sdk"),
                  os.path.join(_exe_base, "_internal", "sdk")):
        if os.path.isdir(_cand):
            DEFAULT_DLL_DIR = _cand
            break

log = logging.getLogger("can_mcp.webtest")

BITRATES = [50000, 100000, 125000, 250000, 500000, 800000, 1000000]
WAVES = ("sine", "square", "triangle", "sawtooth", "pulse", "random", "const")
WAVE_NAMES = {"sine": "正弦波", "square": "方波", "triangle": "三角波", "sawtooth": "锯齿波",
              "pulse": "脉冲", "random": "随机噪声", "const": "恒定值"}


def wave_value(p: dict, tick: int) -> int:
    """Waveform sample at frame index ``tick`` (mirrors the client-side JS)."""
    base, amp = p["base"], p["amp"]
    w, per = p["wave"], max(2, p["period_frames"])
    ph = (tick % per) / per
    if w == "const":
        v = base + amp / 2.0
    elif w == "square":
        v = base + (amp if ph < 0.5 else 0.0)
    elif w == "sine":
        v = base + amp * (0.5 + 0.5 * math.sin(2.0 * math.pi * ph))
    elif w == "triangle":
        v = base + amp * (2.0 * ph if ph <= 0.5 else 2.0 * (1.0 - ph))
    elif w == "sawtooth":
        v = base + amp * ph
    elif w == "pulse":
        v = base + (amp if ph < max(0.02, p["pulse_width"] / per) else 0.0)
    elif w == "random":
        v = base + random.random() * amp
    else:
        v = base
    return max(0, min(255, int(round(v))))


class TestState:
    """One interactive test run: open device, stream on TX, observe on RX."""

    def __init__(self, manager: DeviceManager):
        self.manager = manager
        self.lock = threading.RLock()
        self.tx_dev_id = None            # DeviceManager device id of the TX side
        self.rx_dev_id = None            # device id of the RX side (may equal tx_dev_id)
        self.tx_ch = None
        self.rx_ch = None
        self.tx_label = ""               # e.g. "0号CAN1"
        self.rx_label = ""
        self.params: dict = {}
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None
        self.sent = 0
        self.errors = 0
        self.gen_seq = 0
        self.lost = 0
        self.last_rx_seq16 = None
        self.last_error = None
        self.started_at = 0.0
        self._rate_prev = (0.0, 0)          # (monotonic ts, captured total)
        self.rx_rate = 0.0
        self._status_ts = 0.0               # status register reads are throttled
        self._tx_status = {}
        self._rx_status = {}

    # ---- lifecycle -----------------------------------------------------------------
    def start(self, p: dict) -> dict:
        with self.lock:
            if self.thread and self.thread.is_alive():
                self.stop_run()
            self.stop.clear()
            self.sent = self.errors = self.gen_seq = self.lost = 0
            self.last_rx_seq16 = None
            self.last_error = None
            self._rate_prev = (time.monotonic(), 0)
            self.rx_rate = 0.0
            self.params = p

            same_dev = (p["tx_type"], p["tx_index"]) == (p["rx_type"], p["rx_index"])
            self_loop = bool(p.get("self_loop"))
            try:
                info = self.manager.open_device(p["tx_type"], p["tx_index"])
                self.tx_dev_id = info["device_id"]
                self.rx_dev_id = self.tx_dev_id if same_dev else None
                if self_loop:
                    # one channel only; frames loop back via controller self-reception
                    ci_tx = self.manager.init_channel(self.tx_dev_id, can_index=p["tx_can"],
                                                      bitrate=p["bps_tx"], mode="normal")
                    self.tx_ch = self.rx_ch = ci_tx["channel_id"]
                else:
                    ci_tx = self.manager.init_channel(self.tx_dev_id, can_index=p["tx_can"],
                                                      bitrate=p["bps_tx"], mode="normal")
                    self.tx_ch = ci_tx["channel_id"]
                    if same_dev:
                        info_rx = info
                        ci_rx = self.manager.init_channel(self.tx_dev_id, can_index=p["rx_can"],
                                                          bitrate=p["bps_rx"], mode="normal")
                    else:
                        info_rx = self.manager.open_device(p["rx_type"], p["rx_index"])
                        self.rx_dev_id = info_rx["device_id"]
                        ci_rx = self.manager.init_channel(self.rx_dev_id, can_index=p["rx_can"],
                                                          bitrate=p["bps_rx"], mode="normal")
                    self.rx_ch = ci_rx["channel_id"]
            except Exception:
                # never leave half-open devices behind
                for did in dict.fromkeys([self.tx_dev_id, self.rx_dev_id]):
                    if did is not None:
                        try:
                            self.manager.close_device(did)
                        except Exception:  # noqa: BLE001
                            pass
                self.tx_dev_id = self.rx_dev_id = None
                self.tx_ch = self.rx_ch = None
                raise
            self.tx_label = "%d号CAN%d" % (p["tx_index"], p["tx_can"] + 1)
            self.rx_label = self.tx_label if self_loop else \
                "%d号CAN%d" % (p["rx_index"], p["rx_can"] + 1)
            self.started_at = time.time()
            self.thread = threading.Thread(target=self._gen_loop, name="can-webtest-tx",
                                           daemon=True)
            self.thread.start()
            return {"tx_device_id": self.tx_dev_id, "rx_device_id": self.rx_dev_id,
                    "tx_channel": self.tx_ch, "rx_channel": self.rx_ch,
                    "tx_label": self.tx_label, "rx_label": self.rx_label,
                    "hardware_type": info.get("hardware_type"),
                    "cross_device": not same_dev, "self_loop": self_loop}

    def stop_run(self) -> dict:
        with self.lock:
            self.stop.set()
            if self.thread and self.thread.is_alive():
                self.thread.join(timeout=3.0)
            self.thread = None
            closed = []
            for did in dict.fromkeys([self.tx_dev_id, self.rx_dev_id]):
                if did is None:
                    continue
                try:
                    self.manager.close_device(did)
                    closed.append(did)
                except Exception as e:  # noqa: BLE001
                    log.warning("close_device: %s", e)
            self.tx_dev_id = self.rx_dev_id = None
            self.tx_ch = self.rx_ch = None
            return {"stopped": True, "closed_devices": closed}

    # ---- TX generator ----------------------------------------------------------------
    def _gen_loop(self) -> None:
        p = self.params            # live reference: /api/params mutates this dict in place
        seq = 0
        next_t = time.perf_counter()
        while not self.stop.is_set():
            interval = max(0.001, p["interval_ms"] / 1000.0)
            v = wave_value(p, seq)
            dlc = p["dlc"]
            data = [v & 0xFF]
            if dlc >= 3 and not p["rtr"]:
                data += [seq & 0xFF, (seq >> 8) & 0xFF]
            data += [0] * (dlc - len(data))
            frame = {"id": p["id"], "ext": p["ext"], "rtr": p["rtr"], "dlc": dlc,
                     "data": data[:dlc]}
            ttype = 2 if p.get("self_loop") else 0   # SendType 2 = controller self-reception
            try:
                self.manager.transmit(self.tx_ch, [frame], confirm=True, transmit_type=ttype)
                self.sent += 1
            except Exception as e:  # noqa: BLE001 - keep streaming, surface on /poll
                self.errors += 1
                self.last_error = str(e)[:300]
            seq += 1
            self.gen_seq = seq
            next_t += interval
            delay = next_t - time.perf_counter()
            if delay > 0:
                self.stop.wait(delay)
            else:                      # fell behind (interval too fast for the bus)
                next_t = time.perf_counter()

    def is_running(self) -> bool:
        return bool(self.thread and self.thread.is_alive())

    def update_params(self, newvals: dict) -> None:
        """Merge runtime-changeable params into the live dict the generator reads."""
        with self.lock:
            self.params.update(newvals)
            self.last_rx_seq16 = None   # frame content changed: reset loss baseline

    # ---- RX bookkeeping ---------------------------------------------------------------
    def feed_frames(self, frames: list[dict]) -> None:
        """Count sequence gaps only on frames that match our own generator's ID —
        other bus traffic (e.g. the simulated backend's background frames) must not
        pollute the loss estimate."""
        pid = self.params.get("id")
        pext = bool(self.params.get("ext"))
        for f in frames:
            if f.get("rtr") or not f.get("data"):
                continue
            if pid is not None and (f.get("id") != pid or bool(f.get("ext")) != pext):
                continue
            try:
                b = bytes.fromhex(f["data"].replace(" ", ""))
            except ValueError:
                continue
            if len(b) < 3:
                continue
            seq16 = b[1] | (b[2] << 8)
            last = self.last_rx_seq16
            if last is not None:
                gap = (seq16 - last - 1) & 0xFFFF
                if 0 < gap <= 1000:
                    self.lost += gap
            self.last_rx_seq16 = seq16

    def snapshot(self) -> dict:
        with self.lock:
            running = bool(self.thread and self.thread.is_alive())
            out = {"running": running, "sent": self.sent, "tx_errors": self.errors,
                   "gen_seq": self.gen_seq, "lost": self.lost,
                   "rx_rate": round(self.rx_rate, 1), "last_error": self.last_error,
                   "uptime_s": round(time.time() - self.started_at, 1) if self.started_at else 0}
            if self.tx_ch is not None:
                out["tx_label"] = self.tx_label
                out["rx_label"] = self.rx_label
                # the vendor status call is relatively slow — throttle to ~2.5 Hz,
                # the UI only needs node-state changes, not every poll
                now = time.monotonic()
                if now - self._status_ts >= 0.4:
                    self._status_ts = now
                    for key, ch in (("tx_status", self.tx_ch), ("rx_status", self.rx_ch)):
                        try:
                            st = self.manager.get_status(ch)
                            setattr(self, "_" + key, st.get("controller_status", {}))
                        except Exception as e:  # noqa: BLE001
                            setattr(self, "_" + key, {"error": str(e)})
                out["tx_status"] = self._tx_status
                out["rx_status"] = self._rx_status
            return out


STATE: TestState | None = None
MANAGER: DeviceManager | None = None
BACKEND_NOTE = ""
BACKEND_INFO = {}


def api_start(args: dict) -> dict:
    p = {
        "tx_type": int(args.get("tx_type", 4)),
        "tx_index": int(args.get("tx_index", 0)),
        "rx_type": int(args.get("rx_type", args.get("tx_type", 4))),
        "rx_index": int(args.get("rx_index", 0)),
        "tx_can": int(args.get("tx_can", 0)),
        "rx_can": int(args.get("rx_can", 1)),
        "bps_tx": int(args.get("bps_tx", 500000)),
        "bps_rx": int(args.get("bps_rx", 500000)),
        "wave": args.get("wave", "sine"),
        "base": max(0, min(255, int(args.get("base", 64)))),
        "amp": max(0, min(255, int(args.get("amp", 64)))),
        "period_frames": max(2, min(65535, int(args.get("period_frames", 50)))),
        "pulse_width": max(1, min(1000, int(args.get("pulse_width", 2)))),
        "id": (int(args["id"], 16) if isinstance(args.get("id"), str)
               else int(args.get("id", 0x123))),
        "ext": bool(args.get("ext", False)),
        "rtr": bool(args.get("rtr", False)),
        "dlc": max(1, min(8, int(args.get("dlc", 8)))),
        "interval_ms": max(1, min(10000, int(args.get("interval_ms", 10)))),
    }
    if p["wave"] not in WAVES:
        raise ValueError(f"unknown waveform {p['wave']!r}")
    if p["bps_tx"] not in BITRATES or p["bps_rx"] not in BITRATES:
        raise ValueError("bitrate must be one of " + ", ".join(str(b) for b in BITRATES))
    same_ch = ((p["tx_type"], p["tx_index"]) == (p["rx_type"], p["rx_index"])
               and p["tx_can"] == p["rx_can"])
    p["self_loop"] = bool(same_ch)
    note = None
    if same_ch:
        note = ("同通道自回环模式：帧经控制器内部自发自收（SendType=2），不经过总线与收发器"
                "—— 可验证控制器与软件链路，但测试不到收发器和接线")
    elif p["bps_tx"] != p["bps_rx"]:
        note = ("两侧波特率不一致（发送=%d, 接收=%d）——同一物理总线上必须一致，"
                "否则无法通信" % (p["bps_tx"], p["bps_rx"]))
    res = STATE.start(p)
    if note:
        res["warning"] = note
    return res


def api_scan(args: dict) -> dict:
    """Probe device indexes 0..max_index-1: open -> read info -> close each."""
    if STATE.thread is not None and STATE.thread.is_alive():
        raise ValueError("测试运行中 —— 请先停止测试再扫描设备")
    dev_type = int(args.get("device_type", 4))
    max_idx = max(1, min(8, int(args.get("max_index", 4))))
    found = []
    for idx in range(max_idx):
        entry = {"index": idx, "present": False}
        try:
            info = MANAGER.open_device(dev_type, idx)
            d = MANAGER.get_device_info(info["device_id"])
            MANAGER.close_device(info["device_id"])
            entry.update(present=True, hw=d.get("hardware_type"),
                         serial=d.get("serial_number"), fw=d.get("firmware_version"),
                         channels=d.get("channel_count"))
        except Exception as e:  # noqa: BLE001 - absent / busy both land here
            # the vendor driver gives no reliable per-cause code here (open failure
            # covers both "no device at this index" and "held by another program")
            del e
            entry["reason"] = "未发现 / 被其他程序占用"
        found.append(entry)
    return {"backend": MANAGER.backend.name, "device_type": dev_type, "devices": found}


def api_stop(_args: dict) -> dict:
    return STATE.stop_run()


def api_params(args: dict) -> dict:
    """Hot-update waveform/frame/interval params while a test is running.
    Device / channel / bitrate are NOT changeable here (they need a reopen)."""
    if not STATE.is_running():
        raise ValueError("测试未运行 —— 未运行时直接在左侧修改配置，下次启动生效")
    p = dict(STATE.params)
    if "wave" in args:
        p["wave"] = args["wave"]
    if "base" in args:
        p["base"] = max(0, min(255, int(args["base"])))
    if "amp" in args:
        p["amp"] = max(0, min(255, int(args["amp"])))
    if "period_frames" in args:
        p["period_frames"] = max(2, min(65535, int(args["period_frames"])))
    if "pulse_width" in args:
        p["pulse_width"] = max(1, min(1000, int(args["pulse_width"])))
    if "id" in args:
        p["id"] = (int(args["id"], 16) if isinstance(args["id"], str)
                   else int(args["id"]))
    if "ext" in args:
        p["ext"] = bool(args["ext"])
    if "rtr" in args:
        p["rtr"] = bool(args["rtr"])
    if "dlc" in args:
        p["dlc"] = max(1, min(8, int(args["dlc"])))
    if "interval_ms" in args:
        p["interval_ms"] = max(1, min(10000, int(args["interval_ms"])))
    lim = 0x1FFFFFFF if p["ext"] else 0x7FF
    if not 0 <= p["id"] <= lim:
        raise ValueError(f"帧 ID 0x{p['id']:X} 超出当前帧类型（{'扩展' if p['ext'] else '标准'}帧）范围")
    if p["wave"] not in WAVES:
        raise ValueError(f"unknown waveform {p['wave']!r}")
    STATE.update_params(p)
    echo = {k: p[k] for k in ("wave", "base", "amp", "period_frames", "pulse_width",
                              "id", "ext", "rtr", "dlc", "interval_ms")}
    return {"params": echo, "self_loop": bool(p.get("self_loop"))}


def api_poll(q: dict) -> dict:
    after = int(q.get("after", ["0"])[0])
    out = STATE.snapshot()
    if STATE.rx_ch is not None:
        try:
            res = STATE.manager.read_frames(STATE.rx_ch, after_seq=after, max_count=2000)
            frames = res["frames"]
            STATE.feed_frames(frames)
            now, prev = time.monotonic(), STATE._rate_prev[1]
            dt = now - STATE._rate_prev[0]
            if dt >= 0.5:
                STATE.rx_rate = (res["total_captured"] - prev) / dt
                STATE._rate_prev = (now, res["total_captured"])
            out["frames"] = frames
            out["last_seq"] = res["last_seq"]
            out["total_captured"] = res["total_captured"]
            out["frames_in_ring"] = res["frames_in_ring"]
        except Exception as e:  # noqa: BLE001
            out["frames"] = []
            out["poll_error"] = str(e)
    else:
        out["frames"] = []
        out["last_seq"] = 0
    return out


def api_health(_args: dict) -> dict:
    return {"backend": MANAGER.backend.name, "note": BACKEND_NOTE, "sdk": BACKEND_INFO,
            "bitrates": BITRATES, "waves": WAVE_NAMES}


class Handler(BaseHTTPRequestHandler):
    server_version = "can-webtest/1.0"

    def log_message(self, fmt, *args):  # keep console clean
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj: dict, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/" or u.path == "/index.html":
            self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
        elif u.path == "/api/health":
            self._json(api_health({}))
        elif u.path == "/api/poll":
            self._json(api_poll(parse_qs(u.query)))
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        try:
            args = json.loads(self.rfile.read(n) or b"{}")
        except json.JSONDecodeError as e:
            self._json({"ok": False, "error": f"bad JSON: {e}"}, 400)
            return
        try:
            if u.path == "/api/start":
                self._json({"ok": True, **api_start(args)})
            elif u.path == "/api/stop":
                self._json({"ok": True, **api_stop(args)})
            elif u.path == "/api/scan":
                self._json({"ok": True, **api_scan(args)})
            elif u.path == "/api/params":
                self._json({"ok": True, **api_params(args)})
            else:
                self._json({"ok": False, "error": "not found"}, 404)
        except Exception as e:  # noqa: BLE001 - surfaced to the page
            self._json({"ok": False, "error": str(e)}, 400)


PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CAN 多设备收发测试台</title>
<style>
:root{--bg:#0f1420;--panel:#1a2130;--line:#2a3346;--tx:#4da3ff;--rx:#2fd08c;--warn:#ffb44d;
      --err:#ff6b6b;--txt:#dde4f0;--dim:#8a94a8;
      --select-bg:#111827;--chip-bg:#26304a;--btn2-bg:#2b3a5c;--btn2-fg:#cfe0ff;
      --c-canvas-bg:#0b101b;--c-grid:#1d2637;--c-axis:#66708a;--c-expect:#5b6478;
      --c-bezel:#2a3550;--c-center:#33425e;--c-glow:rgba(47,208,140,.07);
      --c-hint:#4a5568;--c-dragfill:rgba(77,163,255,.16);--c-dragline:rgba(77,163,255,.65);
      --ok-bg:#123d2c;--warn-bg:#443014;--err-bg:#4a1f26;--stop-bg:#3a2430;--run-bg:#123d2c;
      --banner-bg:#4a1f26;--banner-fg:#ffd7db;--warntop-bg:#443014;--warntop-fg:#ffe2b8;
      --sim-bg:#7a5b12;--sim-fg:#fff3cd;--c-inspect:#4da3ff}
:root[data-theme="light"]{--bg:#eef1f6;--panel:#ffffff;--line:#d8dfe9;--tx:#1668d8;--rx:#0d9d63;
      --warn:#a97200;--err:#d64545;--txt:#1d2530;--dim:#68748a;
      --select-bg:#f2f5fa;--chip-bg:#e4eaf2;--btn2-bg:#dbe6f7;--btn2-fg:#1d4a8f;
      --c-canvas-bg:#fbfcfe;--c-grid:#e3e8ef;--c-axis:#8391a3;--c-expect:#9aa4b4;
      --c-bezel:#ccd4e0;--c-center:#e2e8f0;--c-glow:rgba(13,157,99,.05);
      --c-hint:#9aa4b4;--c-dragfill:rgba(22,104,216,.14);--c-dragline:rgba(22,104,216,.55);
      --ok-bg:#dcf3e8;--warn-bg:#fff0cf;--err-bg:#fde3e3;--stop-bg:#fde3e3;--run-bg:#dcf3e8;
      --banner-bg:#fde3e3;--banner-fg:#933434;--warntop-bg:#fff0cf;--warntop-fg:#7a5b00;
      --sim-bg:#fff3cd;--sim-fg:#7a5b00;--c-inspect:#1668d8}
@media (prefers-color-scheme: light){
  :root:not([data-theme]){--bg:#eef1f6;--panel:#ffffff;--line:#d8dfe9;--tx:#1668d8;--rx:#0d9d63;
      --warn:#a97200;--err:#d64545;--txt:#1d2530;--dim:#68748a;
      --select-bg:#f2f5fa;--chip-bg:#e4eaf2;--btn2-bg:#dbe6f7;--btn2-fg:#1d4a8f;
      --c-canvas-bg:#fbfcfe;--c-grid:#e3e8ef;--c-axis:#8391a3;--c-expect:#9aa4b4;
      --c-bezel:#ccd4e0;--c-center:#e2e8f0;--c-glow:rgba(13,157,99,.05);
      --c-hint:#9aa4b4;--c-dragfill:rgba(22,104,216,.14);--c-dragline:rgba(22,104,216,.55);
      --ok-bg:#dcf3e8;--warn-bg:#fff0cf;--err-bg:#fde3e3;--stop-bg:#fde3e3;--run-bg:#dcf3e8;
      --banner-bg:#fde3e3;--banner-fg:#933434;--warntop-bg:#fff0cf;--warntop-fg:#7a5b00;
      --sim-bg:#fff3cd;--sim-fg:#7a5b00;--c-inspect:#1668d8}
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);font:14px/1.5 "Segoe UI","Microsoft YaHei",sans-serif}
header{display:flex;align-items:center;gap:12px;padding:10px 18px;border-bottom:1px solid var(--line)}
header h1{font-size:17px;margin:0}
.badge{padding:2px 10px;border-radius:10px;font-size:12px;background:var(--chip-bg)}
.badge.run{background:var(--run-bg);color:var(--rx)}
.badge.stop{background:var(--stop-bg);color:var(--err)}
#backend{color:var(--dim);font-size:12px}
#btnTheme{background:var(--chip-bg);color:var(--txt);border:0;border-radius:8px;
          padding:4px 10px;font-size:12px;cursor:pointer;margin-left:auto}
#btnTheme:hover{filter:brightness(1.08)}
main{display:grid;grid-template-columns:340px minmax(0,1fr);gap:14px;padding:14px;
     max-width:1400px;margin:0 auto;align-items:stretch}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.rightcol{display:flex;flex-direction:column;gap:10px;min-width:0}
.scope{background:var(--panel);border:1px solid var(--line);border-radius:10px;
       padding:8px 10px 10px;display:flex;flex-direction:column;flex:1;min-height:330px}
.scope-head{display:flex;align-items:center;gap:8px;padding:0 2px 8px;flex-wrap:wrap}
.scope-title{font-weight:700;font-size:13px;letter-spacing:1px}
.scope-tag{font:11px Consolas,monospace;padding:1px 8px;border-radius:4px;
           background:var(--chip-bg);color:var(--dim);border:1px solid var(--line)}
.scope-tag.run{color:var(--rx);border-color:var(--rx)}
.scope-tag.hold{color:var(--warn);border-color:var(--warn)}
.scope-tag.stop{color:var(--err);border-color:var(--err)}
.scope-ctl{color:var(--dim);font-size:12px;cursor:pointer;display:flex;align-items:center;gap:4px}
.scope-sel{width:110px}
.scope-btn{background:var(--btn2-bg);color:var(--btn2-fg);border-radius:6px;
           padding:4px 10px;font-size:12px;border:0;cursor:pointer}
.chartbox{flex:1;min-height:260px;border:1px solid var(--c-bezel);border-radius:8px;
          overflow:hidden;box-shadow:inset 0 0 0 1px var(--c-bezel), inset 0 0 26px var(--c-glow)}
.scope-foot{display:flex;gap:12px;align-items:center;padding:7px 2px 0;
            font-size:12px;color:var(--dim);flex-wrap:wrap}
.panel h2{font-size:13px;margin:0 0 10px;color:var(--dim);letter-spacing:1px}
.row{display:flex;align-items:center;justify-content:space-between;margin:7px 0;gap:8px}
.row label{color:var(--dim);font-size:13px;white-space:nowrap}
select,input[type=number],input[type=text]{
  background:var(--select-bg);border:1px solid var(--line);color:var(--txt);border-radius:6px;
  padding:4px 8px;font-size:13px;width:150px}
input[type=checkbox]{accent-color:var(--tx)}
select:disabled,input:disabled,button:disabled{opacity:.45;cursor:not-allowed}
button{border:0;border-radius:8px;padding:9px 16px;font-size:14px;cursor:pointer;font-weight:600}
#btnStart{background:#1d6f4c;color:#eafff5;width:100%}
#btnStart:hover{filter:brightness(1.15)}
#btnScan{width:100%;background:var(--btn2-bg);color:var(--btn2-fg);border-radius:6px;padding:7px;font-size:13px}
#btnScan:hover{filter:brightness(1.2)}
#devList{margin-top:8px;font-size:12px;color:var(--dim);line-height:1.7}
#btnStop{background:#7c2d3a;color:#ffe9ec;width:100%;display:none}
#btnStop:hover{filter:brightness(1.15)}
#warnBps{display:none;color:var(--warn);font-size:12px;margin-top:4px}
#warnRtr{display:none;color:var(--warn);font-size:12px;margin-top:4px}
#banner{display:none;margin:0 14px;padding:8px 14px;border-radius:8px;background:var(--banner-bg);
        color:var(--banner-fg);font-size:13px;max-width:1372px}
#warnTop{display:none;margin:10px 14px 0;padding:8px 14px;border-radius:8px;background:var(--warntop-bg);
         color:var(--warntop-fg);font-size:13px;max-width:1372px}
#simBanner{display:none;margin:10px 14px 0;padding:10px 14px;border-radius:8px;background:var(--sim-bg);
           color:var(--sim-fg);font-size:14px;font-weight:600;max-width:1372px;border:1px solid var(--warn)}
.stats{display:grid;grid-template-columns:repeat(6,1fr);gap:10px;margin-bottom:10px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:8px 12px}
.card .k{color:var(--dim);font-size:12px}
.card .v{font-size:20px;font-weight:700;margin-top:2px}
.card .v small{font-size:12px;color:var(--dim);font-weight:400}
.chip{display:inline-block;padding:1px 9px;border-radius:9px;font-size:12px;background:var(--chip-bg)}
.chip.ok{background:var(--ok-bg);color:var(--rx)}.chip.warn{background:var(--warn-bg);color:var(--warn)}
.chip.bad{background:var(--err-bg);color:var(--err)}
.chartbox canvas{width:100%;height:100%;display:block;cursor:crosshair}
#log{height:130px;overflow-y:auto;background:var(--panel);border:1px solid var(--line);
     border-radius:10px;padding:8px 12px;font-size:12px;color:var(--dim);margin-top:10px}
#log .e{color:var(--err)}#log .w{color:var(--warn)}
.legend{display:flex;gap:16px;margin:6px 2px;font-size:12px;color:var(--dim)}
.legend i{display:inline-block;width:18px;height:3px;border-radius:2px;vertical-align:middle;margin-right:5px}
.fp{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:8px 12px;margin-top:10px}
.fp-head{display:flex;align-items:center;gap:10px;font-size:13px;margin-bottom:6px}
.fp-cols{font-size:11px;color:var(--dim);font-family:Consolas,monospace;
         border-bottom:1px solid var(--line);padding-bottom:3px;white-space:nowrap}
.fp-list{height:150px;overflow-y:auto;font:12px/1.7 Consolas,"Courier New",monospace}
.fp-list .fr{white-space:nowrap;color:var(--txt)}
.fp-list .fr.dim{color:var(--dim)}
.fp-list .fr .t{color:var(--dim);margin-right:12px}
.fp-list .fr .id{color:var(--tx);margin-right:12px}
@media (max-width:900px){main{grid-template-columns:1fr}.stats{grid-template-columns:repeat(3,1fr)}}
</style>
</head>
<body>
<header>
  <h1>CAN 多设备收发测试台</h1>
  <span class="badge stop" id="stateBadge">未启动</span>
  <span id="backend"></span>
  <button id="btnTheme" title="切换浅色 / 深色界面">☀️ 浅色</button>
</header>
<div id="warnTop"></div>
<div id="simBanner"></div>
<div id="banner"></div>
<main>
  <div class="panel">
    <h2>设备管理（多设备）</h2>
    <div class="row"><label>设备类型</label>
      <select id="deviceType">
        <option value="4">4 — USBCAN-II（默认）</option>
        <option value="3">3 — USBCAN-I</option>
      </select></div>
    <div class="row"><label>扫描序号范围</label><input type="number" id="scanMax" value="4" min="1" max="8"></div>
    <button id="btnScan">🔍 扫描设备</button>
    <div id="devList">尚未扫描 —— 点击上方按钮，或插入设备后重扫</div>

    <h2 style="margin-top:14px">发送侧</h2>
    <div class="row"><label>设备</label><select id="txDev"></select></div>
    <div class="row"><label>通道</label><select id="txCan">
      <option value="0">CAN1</option><option value="1">CAN2</option></select></div>
    <div class="row"><label>波特率</label><select id="bpsTx"></select></div>

    <h2 style="margin-top:14px">接收侧</h2>
    <div class="row"><label>设备</label><select id="rxDev"></select></div>
    <div class="row"><label>通道</label><select id="rxCan">
      <option value="0">CAN1</option><option value="1" selected>CAN2</option></select></div>
    <div class="row"><label>波特率</label><select id="bpsRx"></select></div>
    <div id="warnBps">⚠ 两侧波特率不一致：同一总线必须一致才能通信</div>

    <h2 style="margin-top:14px">波形</h2>
    <div class="row"><label>波形类型</label><select id="wave">
      <option value="sine">正弦波</option><option value="square">方波</option>
      <option value="triangle">三角波</option><option value="sawtooth">锯齿波</option>
      <option value="pulse">脉冲</option><option value="random">随机噪声</option>
      <option value="const">恒定值</option></select></div>
    <div class="row"><label>基线 (0-255)</label><input type="number" id="base" value="64" min="0" max="255"></div>
    <div class="row"><label>幅值 (0-255)</label><input type="number" id="amp" value="64" min="0" max="255"></div>
    <div class="row"><label>周期（帧数）</label><input type="number" id="period" value="50" min="2" max="65535"></div>
    <div class="row"><label>脉宽（帧，脉冲用）</label><input type="number" id="pulseWidth" value="2" min="1" max="1000"></div>

    <h2 style="margin-top:14px">帧参数</h2>
    <div class="row"><label>帧 ID (hex)</label><input type="text" id="fid" value="123"></div>
    <div class="row"><label>扩展帧 (29位)</label><input type="checkbox" id="fext"></div>
    <div class="row"><label>DLC（数据长度）</label><select id="fdlc"></select></div>
    <div class="row"><label>RTR 远程帧</label><input type="checkbox" id="frtr"></div>
    <div id="warnRtr">⚠ RTR 帧不含数据段：无波形图、无丢帧统计</div>
    <div class="row"><label>发送间隔 (ms)</label><input type="number" id="interval" value="10" min="1" max="10000"></div>

    <div style="margin-top:14px;display:grid;gap:8px">
      <button id="btnStart">▶ 启动测试</button>
      <button id="btnStop">■ 停止测试</button>
    </div>
  </div>

  <div class="rightcol">
    <div class="stats">
      <div class="card"><div class="k">已发送</div><div class="v" id="vSent">—</div></div>
      <div class="card"><div class="k">已接收</div><div class="v" id="vRecv">—</div></div>
      <div class="card"><div class="k">接收速率</div><div class="v" id="vRate">—</div></div>
      <div class="card"><div class="k">丢帧（估计）</div><div class="v" id="vLost">—</div></div>
      <div class="card"><div class="k">发送错误</div><div class="v" id="vTxErr">—</div></div>
      <div class="card"><div class="k">运行时间</div><div class="v" id="vUp">—</div></div>
    </div>
    <div class="card" style="display:flex;gap:14px;align-items:center">
      <span class="k" style="color:var(--dim)">总线状态：</span>
      <span id="stTx" class="chip">发送侧 —</span>
      <span id="stRx" class="chip">接收侧 —</span>
    </div>
    <div class="scope">
      <div class="scope-head">
        <span class="scope-title">📟 示波器</span>
        <span class="scope-tag stop" id="scopeMode">STOP ■</span>
        <span class="scope-tag" id="scopeCh">—</span>
        <span style="flex:1"></span>
        <button id="btnLive" class="scope-btn" style="display:none">⟳ 回到实时</button>
        <label class="scope-ctl"><input type="checkbox" id="autoY" checked> Y自动缩放</label>
        <span class="scope-ctl">显示字节</span>
        <select id="byteIdx" class="scope-sel"></select>
      </div>
      <div class="chartbox"><canvas id="chart"></canvas></div>
      <div class="scope-foot">
        <span>拖拽框选区间 · 滚轮缩放 · 双击回到实时</span>
        <span style="flex:1"></span>
        <span><i style="display:inline-block;width:14px;height:3px;background:var(--rx);border-radius:2px;vertical-align:middle;margin-right:4px"></i>实测</span>
        <span><i style="display:inline-block;width:14px;height:2px;background:var(--c-expect);border-radius:2px;vertical-align:middle;margin-right:4px"></i>理论</span>
      </div>
    </div>
    <div class="fp">
      <div class="fp-head">
        <b>接收帧</b>
        <span style="color:var(--dim);font-size:12px">最新 200 帧，新帧在顶部；灰色 = 非本测试 ID 的总线帧</span>
        <span style="flex:1"></span>
        <label style="color:var(--dim);font-size:12px;cursor:pointer">
          <input type="checkbox" id="fpPause"> 暂停滚动</label>
      </div>
      <div class="fp-cols">时间&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;ID&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;DLC&nbsp;&nbsp;DATA[0..7] (HEX)</div>
      <div id="frameList" class="fp-list"></div>
    </div>
    <div id="log"></div>
  </div>
</main>
<script>
"use strict";
const $ = id => document.getElementById(id);
let bitrates = [50000,100000,125000,250000,500000,800000,1000000];
const running = {v:false};
let SIM = false;
let afterSeq = 0;
const testStart = {t: 0};       // Date.now() at start click, for relative frame times
let lastListTs = 0;             // frame-list DOM update throttle
const samples = [];             // {ai: absolute index, s: seq16, v: byte value}
const MAXHIST = 20000;          // frames kept for back-scrolling / inspect
let aiCounter = 0;
let viewW = 1200;               // live-mode window width in frames (wheel to zoom)
let view = {mode: "live", a: 0, b: 0};   // inspect: frozen [a,b] absolute-index range
let drag = null;                // active drag-select {x0,x1} in canvas CSS px
let lastGeom = null;            // {a0,a1,px,pw} of the last drawn view          // {s:seq16, v:value}
const MAXS = 1200;
let pollTimer = null;

function logLine(msg, cls){
  const d = document.createElement("div");
  if(cls) d.className = cls;
  d.textContent = new Date().toLocaleTimeString() + "  " + msg;
  $("log").appendChild(d);
  while($("log").children.length > 60) $("log").removeChild($("log").firstChild);
  $("log").scrollTop = $("log").scrollHeight;
}
function banner(msg){
  const b = $("banner");
  if(!msg){ b.style.display="none"; return; }
  b.style.display="block"; b.textContent = msg;
}
function warnTop(msg){
  const w = $("warnTop");
  if(!msg){ w.style.display="none"; return; }
  w.style.display="block"; w.textContent = msg;
}
function chip(el, name, st){
  el.textContent = name + " " + (st || "—");
  el.className = "chip " + (st==="error_active"?"ok":st?"warn":"");
}
function fmtBps(b){ return (b/1000) + "k"; }

// ---- theme (follow system by default, click to toggle) ----
let TC = {};                     // theme colors for canvas drawing
function readTheme(){
  const cs = getComputedStyle(document.documentElement);
  const g = n => (cs.getPropertyValue(n) || "").trim();
  TC = { grid: g("--c-grid"), axis: g("--c-axis"), expect: g("--c-expect"),
         hint: g("--c-hint"), dragfill: g("--c-dragfill"), dragline: g("--c-dragline"),
         inspect: g("--c-inspect"), rx: g("--rx"), wm: g("--warn"),
         frame: g("--c-bezel"), center: g("--c-center") };
}
const themePref = {v: localStorage.getItem("canwt-theme")};   // null = follow system
function applyTheme(){
  let t = themePref.v;
  if(!t) t = matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
  document.documentElement.dataset.theme = t;
  $("btnTheme").textContent = t === "light" ? "🌙 深色" : "☀️ 浅色";
  readTheme();
}
$("btnTheme").onclick = () => {
  themePref.v = document.documentElement.dataset.theme === "light" ? "dark" : "light";
  localStorage.setItem("canwt-theme", themePref.v);
  applyTheme();
};
matchMedia("(prefers-color-scheme: light)").addEventListener("change", () => {
  if(themePref.v === null) applyTheme();
});
applyTheme();

// ---- init selects ----
fetch("/api/health").then(r=>r.json()).then(h=>{
  if(h.bitrates) bitrates = h.bitrates;
  $("backend").textContent = "后端: " + h.backend + (h.note? " · "+h.note : "");
  if(h.backend === "simulated"){
    SIM = true;
    const sb = $("simBanner");
    sb.style.display = "block";
    sb.textContent = "⚠ 模拟后端：本页所有波形与统计都是虚拟仿真数据，不经过真实 USBCAN 设备，" +
                     "与接线好坏无关。真实设备测试请打开 http://127.0.0.1:8765 —— 那个页面会如实反映接线状态。";
    document.querySelector("header h1").textContent += "（模拟）";
  }
  for(const id of ["bpsTx","bpsRx"]){
    const s = $(id); s.innerHTML = "";
    for(const b of bitrates){
      const o = document.createElement("option");
      o.value = b; o.textContent = fmtBps(b) + (b===500000?"（默认）":"");
      s.appendChild(o);
    }
    s.value = 500000;
    s.onchange = checkBps;
  }
  $("fdlc").innerHTML = [1,2,3,4,5,6,7,8].map(n=>`<option ${n===8?"selected":""}>${n}</option>`).join("");
  $("byteIdx").innerHTML = [0,1,2,3,4,5,6,7].map(n=>`<option value="${n}">DATA[${n}]</option>`).join("");
  if(h.sdk && h.sdk.note) logLine(h.sdk.note);
  doScan();
}).catch(e=>logLine("无法连接测试台服务: "+e, "e"));

function checkBps(){
  $("warnBps").style.display = ($("bpsTx").value !== $("bpsRx").value) ? "block" : "none";
}
$("frtr").onchange = ()=>{ $("warnRtr").style.display = $("frtr").checked ? "block":"none"; };

// ---- multi-device scan ----
let scanDevices = [];
function devLabel(d){
  if(!d.present) return d.index + "号 — " + (d.reason || "未发现");
  return d.index + "号 · " + (d.hw || "?") + " · SN " + (d.serial || "?") +
         " · " + (d.channels || "?") + "路";
}
function fillDevSelects(){
  for(const id of ["txDev","rxDev"]){
    const s = $(id); s.innerHTML = "";
    let first = null;
    if(!scanDevices.length){
      const o = document.createElement("option");
      o.value = 0; o.textContent = "0号（未扫描，默认）";
      s.appendChild(o);
      continue;
    }
    for(const d of scanDevices){
      const o = document.createElement("option");
      o.value = d.index;
      o.textContent = devLabel(d);
      o.disabled = !d.present;
      if(d.present && first === null) first = d.index;
      s.appendChild(o);
    }
    if(first !== null) s.value = first;
  }
}
async function doScan(isRetry){
  const btn = $("btnScan");
  btn.disabled = true; btn.textContent = "扫描中…";
  try{
    const r = await fetch("/api/scan", {method:"POST", headers:{"Content-Type":"application/json"},
                                        body: JSON.stringify({device_type: parseInt($("deviceType").value),
                                                              max_index: parseInt($("scanMax").value)||4})});
    const d = await r.json();
    if(!d.ok){ banner("扫描失败：" + d.error); return; }
    scanDevices = d.devices;
    const n = scanDevices.filter(x=>x.present).length;
    $("devList").innerHTML = scanDevices.map(x =>
      x.present ? "✅ " + devLabel(x) + " · fw " + (x.fw || "?")
                : "➖ " + devLabel(x)).join("<br>");
    fillDevSelects();
    logLine("扫描完成：发现 " + n + " 台设备（序号 " +
            (scanDevices.filter(x=>x.present).map(x=>x.index).join(",") || "无") + "）");
    if(!n && !isRetry){
      logLine("首次扫描未发现设备，1.5 秒后自动重试一次（驱动可能尚未就绪）", "w");
      setTimeout(()=>doScan(true), 1500);
    }else if(!n){
      logLine("仍未发现设备 —— 检查 USB / 驱动 / 是否被 CANPro 占用", "w");
    }
  }catch(e){ banner("扫描请求失败：" + e); }
  finally{ btn.disabled = false; btn.textContent = "🔍 扫描设备"; }
}
$("btnScan").onclick = doScan;

// ---- waveform math (mirrors the server) ----
function waveValue(p, tick){
  const per = Math.max(2, p.period_frames);
  const ph = (tick % per) / per;
  let v;
  switch(p.wave){
    case "const": v = p.base + p.amp/2; break;
    case "square": v = p.base + (ph < 0.5 ? p.amp : 0); break;
    case "sine": v = p.base + p.amp*(0.5 + 0.5*Math.sin(2*Math.PI*ph)); break;
    case "triangle": v = p.base + p.amp*(ph<=0.5 ? 2*ph : 2*(1-ph)); break;
    case "sawtooth": v = p.base + p.amp*ph; break;
    case "pulse": v = p.base + (ph < Math.max(0.02, p.pulse_width/per) ? p.amp : 0); break;
    case "random": v = p.base; break;   // expected line not meaningful for noise
    default: v = p.base;
  }
  return Math.max(0, Math.min(255, Math.round(v)));
}

// ---- chart ----
const cv = $("chart"), ctx = cv.getContext("2d");
let yLo = 0, yHi = 255;      // eased Y range for the auto-scale
function fitCanvas(){
  const w = cv.clientWidth || 1000, h = cv.clientHeight || 360;
  const W = Math.round(w*devicePixelRatio), H = Math.round(h*devicePixelRatio);
  if(cv.width !== W || cv.height !== H){ cv.width = W; cv.height = H; }
  ctx.setTransform(devicePixelRatio,0,0,devicePixelRatio,0,0);
}
function draw(){
  fitCanvas();
  const W = cv.width/devicePixelRatio, H = cv.height/devicePixelRatio;
  const padL = 40, padR = 10, padT = 12, padB = 22;
  ctx.clearRect(0,0,W,H);
  if(SIM){
    ctx.save();
    ctx.globalAlpha = 0.16; ctx.fillStyle = TC.wm;
    ctx.font = "bold 30px sans-serif"; ctx.textAlign = "center";
    ctx.fillText("SIMULATED · 模拟数据", W/2, H/2);
    ctx.restore();
  }
  // ---- visible window (live: newest viewW frames / inspect: frozen [a,b]) ----
  const end = samples.length ? samples[samples.length-1].ai : -1;
  let a0, a1;
  if(view.mode === "live"){
    a1 = Math.max(0, end); a0 = Math.max(0, a1 - viewW + 1);
    if(a1 === 0){ a0 = 0; }
  }else{
    a0 = Math.min(view.a, view.b); a1 = Math.max(view.a, view.b);
    if(a1 - a0 < 1) a1 = a0 + 1;
  }
  lastGeom = {a0, a1, px: padL, pw: W-padL-padR};
  // first/last buffer positions inside the window (samples sorted by ai)
  function idxGE(x){
    let lo = 0, hi = samples.length;
    while(lo < hi){ const m = (lo+hi)>>1; if(samples[m].ai < x) lo = m+1; else hi = m; }
    return lo;
  }
  const from = idxGE(a0), to = idxGE(a1 + 1);
  // ---- Y range: eased auto-scale over the visible window (or fixed 0..255) ----
  let tLo = 0, tHi = 255;
  if($("autoY").checked && to > from){
    let lo = Infinity, hi = -Infinity;
    for(let i = from; i < to; i++){
      if(samples[i].v < lo) lo = samples[i].v;
      if(samples[i].v > hi) hi = samples[i].v;
    }
    const pad = Math.max(8, (hi - lo) * 0.18);
    lo = Math.floor((lo - pad) / 8) * 8; hi = Math.ceil((hi + pad) / 8) * 8;
    if(hi - lo < 16){ const m = (hi + lo) / 2; lo = m - 16; hi = m + 16; }
    tLo = Math.max(0, Math.min(255, lo)); tHi = Math.max(0, Math.min(255, hi));
  }
  yLo += (tLo - yLo) * 0.25; yHi += (tHi - yHi) * 0.25;
  if(yHi - yLo < 8){ const m = (yHi + yLo) / 2; yLo = m - 4; yHi = m + 4; }
  const Y = v => padT + Math.max(0, Math.min(1, (yHi - v) / (yHi - yLo))) * (H - padT - padB);
  // ---- grid ----
  ctx.strokeStyle = TC.grid; ctx.fillStyle = TC.axis;
  ctx.font = "11px sans-serif"; ctx.lineWidth = 1;
  for(let i = 0; i <= 4; i++){
    const v = yLo + (yHi - yLo) * i / 4;
    const py = padT + (1 - i/4) * (H - padT - padB);
    ctx.beginPath(); ctx.moveTo(padL, py); ctx.lineTo(W-padR, py); ctx.stroke();
    ctx.fillText(String(Math.round(v)), 6, py+4);
  }
  // ---- scope bezel frame + centre graticule crosshair ----
  ctx.strokeStyle = TC.frame; ctx.lineWidth = 1;
  ctx.strokeRect(padL+.5, padT+.5, W-padL-padR-1, H-padT-padB-1);
  ctx.setLineDash([2,4]); ctx.strokeStyle = TC.center;
  const midX = padL + (W-padL-padR)/2, midY = padT + (H-padT-padB)/2;
  ctx.beginPath();
  ctx.moveTo(padL, midY); ctx.lineTo(W-padR, midY);
  ctx.moveTo(midX, padT); ctx.lineTo(midX, H-padB);
  ctx.stroke(); ctx.setLineDash([]);
  // channel badge (top-left, oscilloscope style)
  ctx.fillStyle = TC.rx; ctx.font = "bold 11px Consolas,monospace";
  ctx.fillText(running.v ? (view.mode === "inspect" ? "CH1 HOLD ▮▮" : "CH1 RUN ▶") : "CH1 STOP ■",
               padL+8, padT+16);
  // ---- drag-selection overlay ----
  if(drag){
    const xL = Math.max(padL, Math.min(drag.x0, drag.x1));
    const xR = Math.min(W-padR, Math.max(drag.x0, drag.x1));
    ctx.fillStyle = TC.dragfill;
    ctx.fillRect(xL, padT, Math.max(0, xR-xL), H-padT-padB);
    ctx.strokeStyle = TC.dragline;
    ctx.strokeRect(xL+.5, padT+.5, Math.max(0, xR-xL), H-padT-padB);
  }
  if(to - from < 2){
    ctx.fillStyle = TC.axis; ctx.font = "13px sans-serif";
    ctx.fillText(running.v ? "等待接收帧…" : "未启动 —— 配置参数后点击「启动测试」", padL+20, H/2);
    return;
  }
  const X = ai => padL + (ai - a0)/(a1 - a0)*(W-padL-padR);
  // ---- expected line ----
  if(running.v && P && P.wave !== "random"){
    ctx.strokeStyle = TC.expect; ctx.setLineDash([5,4]); ctx.lineWidth = 1.2;
    ctx.beginPath();
    for(let i = from; i < to; i++){
      const x = X(samples[i].ai), y = Y(waveValue(P, samples[i].s));
      i > from ? ctx.lineTo(x,y) : ctx.moveTo(x,y);
    }
    ctx.stroke(); ctx.setLineDash([]);
  }
  // ---- actual line ----
  ctx.strokeStyle = TC.rx; ctx.lineWidth = 1.6;
  ctx.beginPath();
  for(let i = from; i < to; i++){
    const x = X(samples[i].ai), y = Y(samples[i].v);
    i > from ? ctx.lineTo(x,y) : ctx.moveTo(x,y);
  }
  ctx.stroke();
  // ---- axis / mode labels ----
  ctx.fillStyle = TC.axis;
  ctx.fillText("帧序号 " + samples[from].s + " → " + samples[to-1].s + " · Y轴 " +
               Math.round(yLo) + ".." + Math.round(yHi) +
               ($("autoY").checked ? "（自动）" : ""), padL, H-6);
  ctx.textAlign = "right";
  if(view.mode === "inspect"){
    ctx.fillStyle = TC.inspect; ctx.font = "12px sans-serif";
    ctx.fillText("检视模式（已冻结）· 双击或点「⟳ 回到实时」返回滚动", W-padR-4, padT+14);
  }else{
    ctx.fillStyle = TC.hint; ctx.font = "11px sans-serif";
    ctx.fillText("拖拽框选 · 滚轮缩放 · 双击回实时", W-padR-4, padT+14);
  }
  ctx.textAlign = "left";
}

// ---- poll loop ----
let P = null;   // current run params
async function poll(){
  if(!running.v) return;
  try{
    const r = await fetch("/api/poll?after=" + afterSeq);
    const d = await r.json();
    if(!running.v) return;
    const bi = parseInt($("byteIdx").value);
    for(const f of (d.frames||[])){
      if(f.rtr) continue;
      if(P && (f.id !== P.id || !!f.ext !== !!P.ext)) continue;   // our generator's frames only
      const bytes = (f.data||"").replace(/ /g,"");
      if(bytes.length < 2*(bi+1)) continue;
      const v = parseInt(bytes.substr(2*bi, 2), 16);
      let s = null;
      if(bytes.length >= 6) s = parseInt(bytes.substr(2,2),16) | (parseInt(bytes.substr(4,2),16)<<8);
      samples.push({ai: aiCounter++, s: (s===null? afterSeq+1 : s), v});
      const trimBelow = aiCounter - MAXHIST;
      let drop = 0;
      while(drop < samples.length && samples[drop].ai < trimBelow) drop++;
      if(drop) samples.splice(0, drop);
    }
    if(d.last_seq !== undefined) afterSeq = d.last_seq;
    $("vSent").textContent = d.sent !== undefined ? d.sent : "—";
    $("vRecv").textContent = d.total_captured !== undefined ? d.total_captured : "—";
    $("vRate").innerHTML = (d.rx_rate !== undefined ? d.rx_rate : "—") + " <small>帧/s</small>";
    $("vLost").textContent = d.lost !== undefined ? d.lost : "—";
    $("vTxErr").textContent = d.tx_errors !== undefined ? d.tx_errors : "—";
    $("vUp").innerHTML = (d.uptime_s !== undefined ? d.uptime_s : "—") + " <small>s</small>";
    if(d.tx_status && d.tx_status.node_state !== undefined) chip($("stTx"), d.tx_label || "发送侧", d.tx_status.node_state);
    if(d.rx_status && d.rx_status.node_state !== undefined) chip($("stRx"), d.rx_label || "接收侧", d.rx_status.node_state);
    setScopeMode(view.mode === "inspect" ? "hold" : "run");
    setScopeCh(d.rx_label || "接收侧");
    // ---- received-frame list (newest on top, pauseable, DOM-throttled) ----
    const nowMs = performance.now();
    if(!$("fpPause").checked && d.frames && d.frames.length && nowMs - lastListTs > 150){
      lastListTs = nowMs;
      const fl = $("frameList");
      let html = "";
      for(const f of d.frames.slice(-80).reverse()){   // newest first
        const rel = Math.max(0, (f.t || 0) - testStart.t / 1000).toFixed(2);
        const dim = P && (f.id !== P.id || !!f.ext !== !!P.ext) ? " dim" : "";
        const data = f.data || (f.rtr ? "RTR" : "");
        html += '<div class="fr' + dim + '"><span class="t">+' + rel + 's</span><span class="id">' +
                (f.id_hex || "") + (f.ext ? "(x)" : "") + '</span>' + f.dlc + "&nbsp;&nbsp;" + data + '</div>';
      }
      fl.insertAdjacentHTML("afterbegin", html);
      while(fl.children.length > 200) fl.removeChild(fl.lastChild);
    }
    if(d.poll_error) logLine("采集错误: " + d.poll_error, "e");
    if(d.last_error) logLine("发送错误: " + d.last_error, "e");
  }catch(e){ /* transient */ }
  pollTimer = setTimeout(poll, 60);
}

// ---- start / stop ----
function readParams(){
  return {
    tx_type: parseInt($("deviceType").value),
    tx_index: parseInt($("txDev").value)||0,
    rx_type: parseInt($("deviceType").value),
    rx_index: parseInt($("rxDev").value)||0,
    tx_can: parseInt($("txCan").value), rx_can: parseInt($("rxCan").value),
    bps_tx: parseInt($("bpsTx").value), bps_rx: parseInt($("bpsRx").value),
    wave: $("wave").value,
    base: parseInt($("base").value)||0, amp: parseInt($("amp").value)||0,
    period_frames: parseInt($("period").value)||50,
    pulse_width: parseInt($("pulseWidth").value)||2,
    id: parseInt($("fid").value, 16)||0,
    ext: $("fext").checked, rtr: $("frtr").checked,
    dlc: parseInt($("fdlc").value), interval_ms: parseInt($("interval").value)||10,
  };
}
$("btnStart").onclick = async ()=>{
  banner(null); warnTop(null);
  const p = readParams();
  if(p.bps_tx !== p.bps_rx){
    warnTop("提示：发送侧与接收侧波特率不同 —— 同一物理总线上必须一致，否则收不到帧。当前仍按你的选择启动（可用于波特率失配实验）。");
  }
  try{
    const r = await fetch("/api/start", {method:"POST", headers:{"Content-Type":"application/json"},
                                         body: JSON.stringify(p)});
    const d = await r.json();
    if(!d.ok){ banner("启动失败：" + d.error); logLine("启动失败: "+d.error, "e"); return; }
    P = p; samples.length = 0; afterSeq = 0; aiCounter = 0; running.v = true;
    testStart.t = Date.now(); $("frameList").innerHTML = "";
    view = {mode: "live", a: 0, b: 0}; $("btnLive").style.display = "none";
    setLocked(true);            // 总线拓扑类配置运行中锁定
    setScopeMode("run"); setScopeCh(d.rx_label || "接收侧");
    $("stateBadge").textContent = "运行中"; $("stateBadge").className = "badge run";
    $("btnStart").style.display = "none"; $("btnStop").style.display = "block";
    logLine(`测试启动：${d.tx_label} → ${d.rx_label}` +
            (d.cross_device ? "（跨设备）" : "") + (d.self_loop ? "【自回环·芯片内部】" : "") + "，" +
            `波形=${$("wave").selectedOptions[0].text}，波特率 ${fmtBps(p.bps_tx)}/${fmtBps(p.bps_rx)}，` +
            `间隔=${p.interval_ms}ms，ID=0x${p.id.toString(16).toUpperCase()}${p.ext?"(ext)":""}${p.rtr?"(rtr)":""}`);
    if(d.warning) warnTop(d.warning);
    poll();
  }catch(e){ banner("请求失败：" + e); }
};
$("btnStop").onclick = async ()=>{
  running.v = false; clearTimeout(pollTimer);
  try{ await fetch("/api/stop", {method:"POST", headers:{"Content-Type":"application/json"}, body:"{}"}); }catch(e){}
  $("stateBadge").textContent = "已停止"; $("stateBadge").className = "badge stop";
  $("btnStart").style.display = "block"; $("btnStop").style.display = "none";
  setLocked(false); backToLive();
  setScopeMode("stop");
  chip($("stTx"), "发送侧", null); chip($("stRx"), "接收侧", null);
  logLine("测试已停止，设备已关闭");
  draw();
};
// ---- time-axis interaction: drag-select inspect, wheel zoom, dblclick back ----
function backToLive(){
  view.mode = "live";
  $("btnLive").style.display = "none";
}
$("btnLive").onclick = backToLive;
function setScopeMode(m){
  const el = $("scopeMode");
  el.textContent = m === "run" ? "RUN ▶" : m === "hold" ? "HOLD ▮▮" : "STOP ■";
  el.className = "scope-tag " + (m === "run" ? "run" : m === "hold" ? "hold" : "stop");
}
function setScopeCh(label){
  $("scopeCh").textContent = (label || "接收侧") + " · DATA[" + $("byteIdx").value + "]";
}
$("byteIdx").addEventListener("change", () => setScopeCh(P ? "接收" : null));
cv.addEventListener("mousedown", e=>{
  if(e.button !== 0) return;
  drag = {x0: e.offsetX, x1: e.offsetX};
});
cv.addEventListener("mousemove", e=>{ if(drag) drag.x1 = e.offsetX; });
window.addEventListener("mouseup", ()=>{
  if(!drag) return;
  const d = drag; drag = null;
  const g = lastGeom;
  if(!g || Math.abs(d.x1 - d.x0) < 6) return;
  const toAI = x => Math.round(g.a0 + (x - g.px)/(g.pw)*(g.a1 - g.a0));
  let a = Math.max(g.a0, Math.min(g.a1, toAI(Math.min(d.x0, d.x1))));
  let b = Math.max(g.a0, Math.min(g.a1, toAI(Math.max(d.x0, d.x1))));
  if(b - a < 1) return;
  view = {mode: "inspect", a, b};
  $("btnLive").style.display = "inline-block";
});
cv.addEventListener("dblclick", backToLive);
cv.addEventListener("wheel", e=>{
  e.preventDefault();
  const f = e.deltaY < 0 ? 0.8 : 1.25;
  if(view.mode === "live"){
    viewW = Math.max(100, Math.min(12000, Math.round(viewW * f)));
  }else{
    const c = (view.a + view.b) / 2;
    const half = Math.max(5, (view.b - view.a) / 2 * f);
    view.a = Math.max(0, Math.round(c - half));
    view.b = Math.round(c + half);
  }
}, {passive: false});

// ---- run-time param locking / hot update ----
const LOCKED_IDS = ["deviceType","scanMax","btnScan","txDev","txCan","rxDev","rxCan","bpsTx","bpsRx"];
const LIVE_IDS = ["wave","base","amp","period","pulseWidth","fid","fext","frtr","fdlc","interval"];
function setLocked(lock){
  for(const id of LOCKED_IDS) $(id).disabled = lock;
}
let liveTimer = null;
function queueLive(){
  if(!running.v) return;
  clearTimeout(liveTimer);
  liveTimer = setTimeout(applyLive, 250);
}
for(const id of LIVE_IDS) $(id).addEventListener("change", queueLive);
async function applyLive(){
  if(!running.v) return;
  const body = {
    wave: $("wave").value,
    base: parseInt($("base").value)||0, amp: parseInt($("amp").value)||0,
    period_frames: parseInt($("period").value)||50,
    pulse_width: parseInt($("pulseWidth").value)||2,
    id: parseInt($("fid").value,16)||0,
    ext: $("fext").checked, rtr: $("frtr").checked,
    dlc: parseInt($("fdlc").value), interval_ms: parseInt($("interval").value)||10,
  };
  try{
    const r = await fetch("/api/params", {method:"POST", headers:{"Content-Type":"application/json"},
                                          body: JSON.stringify(body)});
    const d = await r.json();
    if(!d.ok){ banner("参数修改失败：" + d.error); logLine("参数修改失败: " + d.error, "e"); return; }
    P = Object.assign({}, P, d.params);
    logLine("参数已实时更新：波形=" + d.params.wave + " 基线=" + d.params.base +
            " 幅值=" + d.params.amp + " 间隔=" + d.params.interval_ms + "ms ID=0x" +
            d.params.id.toString(16).toUpperCase());
  }catch(e){ banner("参数下发失败：" + e); }
}

window.addEventListener("resize", draw);
// continuous render loop (~60fps), decoupled from polling so the chart never stalls
requestAnimationFrame(function raf(){ draw(); requestAnimationFrame(raf); });
// continuous render loop (~60fps), decoupled from polling so the chart never stalls
requestAnimationFrame(function raf(){ draw(); requestAnimationFrame(raf); });
</script>
</body>
</html>
"""


def _port_has_listener(port: int) -> bool:
    """True when something is actually accepting connections on 127.0.0.1:port.
    Windows allows double-binding with SO_REUSEADDR, so the bind() result alone
    cannot be trusted when another server (e.g. a previous instance) holds the port."""
    s = socket.socket()
    s.settimeout(0.3)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    finally:
        s.close()


def main() -> int:
    global STATE, MANAGER, BACKEND_NOTE, BACKEND_INFO
    ap = argparse.ArgumentParser(description="CAN loopback waveform test bench (web / desktop app)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--dll-dir", default=DEFAULT_DLL_DIR)
    ap.add_argument("--lib", choices=["auto", "zlgcan", "controlcan", "sim"], default="auto")
    ap.add_argument("--sim", action="store_true", help="force the simulated backend (no hardware)")
    ap.add_argument("--no-app", action="store_true",
                    help="console mode: serve and open the default browser instead of a desktop window")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if args.sim:
        args.lib = "sim"
    backend = build_backend(args.lib, args.dll_dir)
    MANAGER = DeviceManager(backend, ring_size=50000, allow_tx=True)
    STATE = TestState(MANAGER)
    try:
        info = backend.sdk_info()
        BACKEND_INFO = {k: info.get(k) for k in ("dll_path", "lib_file", "platform", "note")}
        BACKEND_NOTE = info.get("note") or ""
    except Exception:  # noqa: BLE001
        pass
    if MANAGER.backend.name == "simulated":
        BACKEND_NOTE = ("SIMULATED backend (virtual USBCAN-II) — page works end-to-end without "
                        "hardware" + ("; " + BACKEND_NOTE if BACKEND_NOTE else ""))

    srv = None
    for p in range(args.port, args.port + 20):
        if _port_has_listener(p):
            continue          # a live server holds this port — try the next one
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", p), Handler)
            args.port = p
            break
        except OSError:
            continue          # port busy (another instance/server) — try the next one
    if srv is None:
        msg = f"端口 {args.port}..{args.port + 19} 全部被占用，无法启动\n（先关闭占用端口的程序，或用 --port 指定其他端口）"
        if getattr(sys, "frozen", False):
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, msg, "CANTestBench 启动失败", 0x10)
        print(msg)
        return 1
    url = f"http://127.0.0.1:{args.port}"

    use_app = not args.no_app
    if use_app:
        try:
            import webview  # noqa: F401
        except ImportError:
            print("未安装 pywebview（pip install pywebview）—— 回退到浏览器模式")
            use_app = False

    print(f"can-webtest ready: backend={MANAGER.backend.name} {url}"
          + ("（桌面窗口模式）" if use_app else ""))
    server_thread = None
    try:
        if use_app:
            try:
                import webview
                webview.create_window("CAN 多设备收发测试台", url, width=1480, height=960)
                server_thread = threading.Thread(target=srv.serve_forever, daemon=True)
                server_thread.start()
                webview.start()      # blocks until the window is closed
            except Exception as e:   # noqa: BLE001 - e.g. WebView2 runtime missing
                print(f"独立窗口不可用（{e}）—— 回退到浏览器模式")
                webbrowser.open(url)
                if server_thread is not None and server_thread.is_alive():
                    while True:      # server already serving; idle until Ctrl+C
                        time.sleep(3600)
                srv.serve_forever()
        else:
            if sys.stdout.isatty():     # only auto-open in an interactive console
                webbrowser.open(url)
                print("页面已在默认浏览器打开；Ctrl+C 退出")
            else:
                print(f"页面已在 {url} 提供（后台模式，不自动开浏览器）")
            srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        STATE.stop_run()
        MANAGER.shutdown()
        srv.server_close()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # noqa: BLE001 - windowed exe has no console: show a dialog
        if getattr(sys, "frozen", False):
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, f"启动失败：\n{e}", "CANTestBench", 0x10)
        raise
