"""Simulated CAN backend: a complete fake USBCAN-II with a small virtual bus.

Lets AI agents exercise every analysis workflow (capture, statistics, counter/CRC
heuristics, log IO, DBC decode) without any hardware, and provides the test
fixture for the end-to-end suite.

The virtual bus generates a plausible vehicle-ish mix:
  * 0x1A0 ext  wheel-speed style: rolling counter in byte0, CRC8 (SAE J1850) in byte7
  * 0x2B0 muxed selector in byte0 (0/1), different payloads per mux
  * 0x3C0 std  battery voltage/current, counter in byte3
  * 0x400 muxed multiplexed status block
  * 0x7DF/0x7E8 UDS style diagnostic request/response pair
Transmitted frames are echoed back (self receive), like a loopback channel.
"""
from __future__ import annotations

import threading
import time
from dataclasses import replace
from typing import Optional

from .types import ChannelInitConfig, Frame, TxFrame


def crc8_j1850(data: bytes) -> int:
    """SAE J1850 CRC8: poly 0x1D, init 0xFF, xorout 0xFF (common automotive CRC)."""
    crc = 0xFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1D) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc ^ 0xFF


class _SimDevice:
    def __init__(self, device_type: int, device_index: int):
        self.device_type = device_type
        self.device_index = device_index
        self.serial = f"SIM{device_type:02d}{device_index:03d}0000"
        self.hw_type = b"USBCAN Simulator"
        self.online = True
        self.channels: dict[int, _SimChannel] = {}


class _SimChannel:
    def __init__(self, dev: _SimDevice, can_index: int, cfg: ChannelInitConfig):
        self.dev = dev
        self.can_index = can_index
        self.cfg = cfg
        self.started = False
        self.tx_buffer_free = True
        self.rx_buffer_full = False
        self.rx_overrun = False
        self.rx_err_counter = 0
        self.tx_err_counter = 0
        self.buffer: list[Frame] = []
        self._lock = threading.Lock()
        self._t0 = time.time()
        self._gen_thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._counters: dict[int, int] = {}
        self._phase = 0
        dev.channels[can_index] = self

    # -- traffic generator -----------------------------------------------------------
    def start_generator(self) -> None:
        if self._gen_thread is None or not self._gen_thread.is_alive():
            self._stop.clear()
            self._gen_thread = threading.Thread(target=self._run, name="can-mcp-sim-gen", daemon=True)
            self._gen_thread.start()

    def stop_generator(self) -> None:
        self._stop.set()

    def _now(self) -> float:
        return time.time()

    def _run(self) -> None:
        plan = [
            (0x1A0, 0.050, self._mk_wheel),
            (0x2B0, 0.100, self._mk_mux_basic),
            (0x3C0, 0.100, self._mk_battery),
            (0x400, 0.200, self._mk_mux_status),
            (0x7DF, 1.000, self._mk_diag_req),
            (0x7E8, 1.000, self._mk_diag_resp),
        ]
        next_t = {ident: self._now() for ident, _p, _f in plan}
        while not self._stop.is_set():
            if not self.started:        # reset_channel: idle but stay alive for restart
                time.sleep(0.02)
                for ident in next_t:
                    next_t[ident] = self._now()
                continue
            now = self._now()
            for ident, period, mk in plan:
                if now >= next_t[ident]:
                    self._push(mk(ident))
                    next_t[ident] = now + period
            time.sleep(0.005)

    def _next_counter(self, ident: int) -> int:
        c = (self._counters.get(ident, -1) + 1) & 0x0F
        self._counters[ident] = c
        return c

    def _phase_of(self) -> int:
        self._phase = (self._phase + 1) % 8
        return self._phase

    def _mk_wheel(self, _ident: int) -> tuple[int, bool, bytes]:
        # ext frame: counter byte0, FL/FR wheel speed (0.01 km/h) bytes1-4, RL/RR 5-... CRC in byte7
        cnt = self._next_counter(0x1A0)
        ph = self._phase_of()
        fl = 4200 + ph * 12          # 42.00 km/h + noise
        fr = 4200 - ph * 5
        payload = bytearray(8)
        payload[0] = cnt
        payload[1:3] = fl.to_bytes(2, "little")
        payload[3:5] = fr.to_bytes(2, "little")
        payload[5] = 0x20 + ph
        payload[6] = 0x00
        payload[7] = crc8_j1850(payload[:7])
        return 0x1A0, True, bytes(payload)

    def _mk_mux_basic(self, _ident: int) -> tuple[int, bool, bytes]:
        mux = self._next_counter(0x2B0) % 2
        if mux == 0:
            payload = bytes([0x00, 0x23, 0x45, 0x67, 0x89, 0xAB, 0xCD, 0xEF])
        else:
            payload = bytes([0x01, 0x11, 0x22, 0x33, 0x44, 0x55, 0x66, 0x77])
        return 0x2B0, False, payload

    def _mk_battery(self, _ident: int) -> tuple[int, bool, bytes]:
        cnt = self._next_counter(0x3C0)
        voltage = 1380 + self._phase_of() * 2      # 13.80 V * 100
        current = 1200 - self._phase_of() * 30     # 12.00 A * 100
        payload = bytes([voltage & 0xFF, voltage >> 8,
                         current & 0xFF, current >> 8,
                         cnt, 0x00, 0x00, 0x00])
        return 0x3C0, False, payload

    def _mk_mux_status(self, _ident: int) -> tuple[int, bool, bytes]:
        ph = self._phase_of()
        if ph % 4 == 0:
            return 0x400, False, bytes([0x02, 0x01, 0x10, 0x00, 0x00, 0x00, 0x00, 0x00])
        return 0x400, False, bytes([0x01, 0x80 + ph, 0x00, 0x3C, 0x00, 0x00, 0x00, 0x00])

    def _mk_diag_req(self, _ident: int) -> tuple[int, bool, bytes]:
        return 0x7DF, False, bytes([0x02, 0x01, 0x0D, 0x00, 0x00, 0x00, 0x00, 0x00])

    def _mk_diag_resp(self, _ident: int) -> tuple[int, bool, bytes]:
        speed = 42 + self._phase_of()
        return 0x7E8, False, bytes([0x03, 0x41, 0x0D, speed, 0x00, 0x00, 0x00, 0x00])

    def _push(self, mk_result: tuple[int, bool, bytes]) -> None:
        ident, ext, payload = mk_result
        f = Frame(t=self._now(), t_dev=int((self._now() - self._t0) * 1_000_000), id=ident, ext=ext,
                  dlc=len(payload), data=payload, channel=self.can_index, direction="rx")
        with self._lock:
            if len(self.buffer) >= 4096:
                self.buffer.pop(0)
                self.rx_overrun = True
            self.buffer.append(f)

    # -- backend interface -------------------------------------------------------------
    def enqueue(self, frames: list[Frame]) -> None:
        with self._lock:
            self.buffer.extend(frames)

    def read(self, max_count: int, _wait_ms: int) -> list[Frame]:
        with self._lock:
            out, self.buffer = self.buffer[:max_count], self.buffer[max_count:]
        self.rx_buffer_full = len(self.buffer) > 0
        return out

    def pending(self) -> int:
        with self._lock:
            return len(self.buffer)

    def clear(self) -> None:
        with self._lock:
            self.buffer.clear()
            self.rx_overrun = False

    def status(self) -> dict:
        return {"bus_on": self.started,
                "error_status": False,
                "transmitting": False,
                "receiving": False,
                "tx_complete": True,
                "tx_buffer_free": True,
                "rx_overrun": self.rx_overrun,
                "rx_buffer_full": self.rx_buffer_full,
                "listen_only_mode": self.cfg.mode == "listen_only",
                "reset_mode": not self.started,
                "error_warning_limit": 96,
                "rx_error_counter": self.rx_err_counter,
                "tx_error_counter": self.tx_err_counter,
                "arbitration_lost_capture": 0,
                "error_code_capture": 0,
                "err_interrupt": 0,
                "raw": {},
                "node_state": "error_active"}

    def err_info(self) -> dict:
        return {"error_code": 0, "error_code_hex": "0x00000000", "error_flags": [],
                "error_text": "no error", "error_passive": False, "arbitration_lost": False,
                "arbitration_lost_bit": None, "passive_err_data": [0, 0, 0]}


class SimulatedBackend:
    """Duck-typed drop-in for ZlgcanLib/ControlcanLib.  Reports itself as a
    USBCAN-II (device type 4) with 2 channels so every tool path works."""

    name = "simulated"

    def __init__(self, dll_dir: Optional[str] = None):
        self._devices: dict[int, _SimDevice] = {}
        self._channels: dict[int, _SimChannel] = {}
        self._next_dev = 0x1000
        self._next_ch = 0x2000
        self._lock = threading.RLock()

    # -- library info -------------------------------------------------------------------
    def sdk_info(self) -> dict:
        return {"backend": self.name, "dll_path": None, "dll_version": "simulated 1.0",
                "python": "", "python_bitness": 64,
                "note": "no hardware; virtual USBCAN-II with generated traffic "
                        "(0x1A0 counter+CRC8, 0x2B0 muxed, 0x3C0, 0x400 muxed, 0x7DF/0x7E8 UDS)",
                "kernel_dlls": {}}

    def version(self) -> str:
        return "sim 1.0"

    # -- device level -----------------------------------------------------------------
    def open_device(self, device_type: int = 4, device_index: int = 0) -> int:
        with self._lock:
            h = self._next_dev
            self._next_dev += 1
            self._devices[h] = _SimDevice(device_type, device_index)
            return h

    def close_device(self, handle: int) -> None:
        with self._lock:
            for ch, c in list(self._channels.items()):
                if c.dev is self._devices.get(handle):
                    c.stop_generator()
                    del self._channels[ch]
                    c.dev.channels.pop(c.can_index, None)
            self._devices.pop(handle, None)

    def get_device_info(self, handle: int) -> dict:
        dev = self._require_dev(handle)
        return {"hardware_version": "V9.99", "firmware_version": "V9.99",
                "driver_version": "V2.0.0.1", "interface_version": "V1.00",
                "irq": 0, "channel_count": 2,
                "serial_number": dev.serial, "hardware_type": dev.hw_type.decode(),
                "online": True, "simulated": True}

    def is_device_online(self, handle: int) -> bool:
        return handle in self._devices

    def channel_count(self, handle: int) -> int:
        return 2

    def device_type_of(self, handle: int) -> int:
        dev = self._require_dev(handle)
        return dev.device_type

    def set_value(self, handle: int, path: str, value) -> bool:
        return True   # accepted and ignored

    def get_value(self, handle: int, path: str) -> Optional[str]:
        return None

    # -- channel level ------------------------------------------------------------------
    def init_channel(self, handle: int, can_index: int, cfg: ChannelInitConfig) -> int:
        dev = self._require_dev(handle)
        with self._lock:
            ch = self._next_ch
            self._next_ch += 1
            self._channels[ch] = _SimChannel(dev, can_index, cfg)
            return ch

    def start_channel(self, ch: int) -> None:
        c = self._require_ch(ch)
        c.started = True
        if c.cfg.mode != "listen_only":
            c.start_generator()

    def reset_channel(self, ch: int) -> None:
        self._require_ch(ch).started = False

    def close_channel(self, ch: int) -> None:
        with self._lock:
            c = self._channels.pop(ch, None)
        if c:
            c.stop_generator()
            c.started = False

    def clear_buffer(self, ch: int) -> None:
        self._require_ch(ch).clear()

    def get_receive_num(self, ch: int) -> tuple[int, int]:
        c = self._require_ch(ch)
        return c.pending(), 0

    def receive(self, ch: int, max_count: int, wait_ms: int, channel: int = 0) -> list[Frame]:
        c = self._require_ch(ch)
        return c.read(max_count, wait_ms)

    def _emit_tx(self, ch: int, frames: list[Frame], transmit_type: int = 0) -> None:
        """Bus echo: a loopback-mode channel hears its own frames; frames sent in
        normal mode appear on every other open channel of the same virtual device,
        like on a real bus; SendType 2/3 (self-reception) loops back into the
        sending channel itself without needing the bus."""
        c = self._channels.get(ch)
        if not c:
            return
        if transmit_type in (2, 3):
            c.enqueue([replace(f, direction="rx") for f in frames])
        if c.cfg.mode == "loopback":
            c.enqueue(frames)
        for other in c.dev.channels.values():
            if other is c or other.cfg.mode != "normal" or not other.started:
                continue
            other.enqueue([replace(f, channel=other.can_index, direction="rx") for f in frames])

    def transmit(self, ch: int, frames: list[TxFrame], transmit_type: int = 0) -> int:
        c = self._require_ch(ch)
        out = []
        for f in frames:
            fr = f.to_frame(channel=c.can_index)
            out.append(fr)
        c.tx_err_counter = 0
        self._emit_tx(ch, out, transmit_type)
        return len(out)

    def channel_status(self, ch: int) -> dict:
        return self._require_ch(ch).status()

    def channel_err_info(self, ch: int) -> dict:
        return self._require_ch(ch).err_info()

    def device_supports_canfd(self, device_type: int) -> bool:
        return False

    # -- helpers ---------------------------------------------------------------------
    def _require_dev(self, handle: int) -> _SimDevice:
        dev = self._devices.get(handle)
        if dev is None:
            raise KeyError(f"no simulated device with handle {handle:#x} (was it closed?)")
        return dev

    def _require_ch(self, ch: int) -> _SimChannel:
        c = self._channels.get(ch)
        if c is None:
            raise KeyError(f"no simulated channel with handle {ch:#x} (was it closed?)")
        return c


def load_simulated(dll_dir: Optional[str] = None) -> SimulatedBackend:
    return SimulatedBackend(dll_dir)
