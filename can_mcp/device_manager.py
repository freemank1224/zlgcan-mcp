"""Device/channel registry, background capture threads, ring buffers and periodic TX.

One :class:`DeviceManager` owns exactly one backend.  Every MCP tool operates on
the manager, so the agent-facing handles stay stable while the underlying
backend is zlgcan / controlcan / simulated.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Optional

from .types import (ChannelInitConfig, Frame, TxFrame, DEVICE_ALIASES, DEVICE_TYPES,
                    USB_DEVICE_TYPES, parse_bitrate, parse_int)

log = logging.getLogger("can_mcp.manager")


class ManagerError(Exception):
    """User-visible error; the MCP layer turns this into a tool error result."""

    def to_dict(self) -> dict:
        return {"error": str(self)}


@dataclass
class ChannelRecord:
    id: int
    device_id: int
    can_index: int
    handle: int                      # backend channel handle
    bitrate: int
    canfd: bool
    mode: str
    config: ChannelInitConfig
    started: bool = False
    rx_buffer: "deque[Frame]" = field(default_factory=lambda: deque(maxlen=10000))
    rx_lock: threading.Lock = field(default_factory=threading.Lock)
    seq: int = 0                     # monotonically increasing per channel
    capture_thread: Optional[threading.Thread] = None
    stop_event: threading.Event = field(default_factory=threading.Event)
    frames_captured: int = 0
    last_rx_time: float = 0.0
    periodic: dict = field(default_factory=dict)   # task_id -> {...}


@dataclass
class DeviceRecord:
    id: int
    device_type: int
    device_index: int
    handle: int                      # backend device handle
    opened_at: float
    channels: dict[int, ChannelRecord] = field(default_factory=dict)
    next_channel_id: int = 1


class DeviceManager:
    def __init__(self, backend, ring_size: int = 10000, allow_tx: bool = False):
        self.backend = backend
        self.ring_size = ring_size
        self.allow_tx = allow_tx
        self._devices: dict[int, DeviceRecord] = {}
        self._next_device_id = 1
        self._periodic_tasks: dict[str, dict] = {}
        self._periodic_lock = threading.Lock()
        self._next_task_no = 1
        self._tx_lock = threading.Lock()

    # ---- helpers --------------------------------------------------------------------
    @staticmethod
    def _be_err(e: Exception) -> ManagerError:
        if isinstance(e, ManagerError):
            return e
        # zlgcan.CanError / KeyError / OSError get flattened into tool results
        detail = getattr(e, "detail", None)
        msg = str(e)
        if detail:
            msg += f" — {detail}"
        return ManagerError(msg)

    def _device(self, device_id) -> DeviceRecord:
        rec = self._devices.get(parse_int(device_id, "device_id"))
        if rec is None:
            known = ", ".join(str(d) for d in self._devices) or "none"
            raise ManagerError(f"unknown device_id {device_id}; open devices: {known}")
        return rec

    def _channel(self, channel_id) -> tuple[DeviceRecord, ChannelRecord]:
        cid = parse_int(channel_id, "channel_id")
        for rec in self._devices.values():
            cr = rec.channels.get(cid)
            if cr:
                return rec, cr
        raise ManagerError(f"unknown channel_id {cid}; open a device first with can_open_device + can_init_channel")

    # ---- devices --------------------------------------------------------------------
    def list_devices(self) -> dict:
        out = []
        for rec in self._devices.values():
            out.append({"device_id": rec.id, "device_type": rec.device_type,
                        "type_name": DEVICE_TYPES.get(rec.device_type, str(rec.device_type)),
                        "alias": DEVICE_ALIASES.get(rec.device_type, ""),
                        "device_index": rec.device_index,
                        "channels": [{"channel_id": c.id, "can_index": c.can_index,
                                      "bitrate": c.bitrate, "canfd": c.canfd,
                                      "mode": c.mode, "started": c.started,
                                      "frames_captured": c.frames_captured}
                                     for c in rec.channels.values()],
                        "opened_at": rec.opened_at})
        return {"backend": self.backend.name, "allow_tx": self.allow_tx,
                "supported_device_types": {str(t): DEVICE_ALIASES.get(t, DEVICE_TYPES.get(t, ""))
                                           for t in USB_DEVICE_TYPES},
                "devices": out}

    def open_device(self, device_type=None, device_index: int = 0) -> dict:
        if device_type is None:
            device_type = 4
        device_type = parse_int(device_type, "device_type")
        device_index = parse_int(device_index, "device_index", 0)
        try:
            h = self.backend.open_device(device_type, device_index)
        except Exception as e:  # noqa: BLE001
            raise self._be_err(e) from e
        rec = DeviceRecord(id=self._next_device_id, device_type=device_type,
                           device_index=device_index, handle=h, opened_at=time.time())
        self._next_device_id += 1
        self._devices[rec.id] = rec
        info = {"device_id": rec.id, "device_type": device_type,
                "type_name": DEVICE_TYPES.get(device_type, str(device_type)),
                "device_index": device_index}
        try:
            info.update(self.backend.get_device_info(h))
        except Exception:  # noqa: BLE001 - info is best effort
            pass
        return info

    def get_device_info(self, device_id) -> dict:
        rec = self._device(device_id)
        try:
            info = self.backend.get_device_info(rec.handle)
        except Exception as e:  # noqa: BLE001
            raise self._be_err(e) from e
        info.update({"device_id": rec.id, "device_type": rec.device_type,
                     "type_name": DEVICE_TYPES.get(rec.device_type, ""),
                     "device_index": rec.device_index,
                     "channels": list(rec.channels)})
        return info

    def close_device(self, device_id) -> dict:
        rec = self._device(device_id)
        for cr in list(rec.channels.values()):
            self._stop_capture(cr)
            for task in list(cr.periodic):
                self._periodic_tasks.pop(task, None)
            try:
                self.backend.close_channel(cr.handle)
            except Exception:  # noqa: BLE001
                pass
        try:
            self.backend.close_device(rec.handle)
        except Exception as e:  # noqa: BLE001
            raise self._be_err(e) from e
        del self._devices[rec.id]
        return {"closed": True, "device_id": rec.id}

    # ---- channels -------------------------------------------------------------------
    def init_channel(self, device_id, can_index: int = 0, bitrate="500k", canfd: bool = False,
                     data_bitrate="2M", mode: str = "normal", acc_code=0, acc_mask="FFFFFFFF",
                     filter: int = 0, timing0=None, timing1=None, resistance: bool = True) -> dict:
        rec = self._device(device_id)
        can_index = parse_int(can_index, "can_index", 0)
        bps = parse_bitrate(bitrate, 500000)
        dbps = parse_bitrate(data_bitrate, 2000000) if canfd else None
        if mode not in ("normal", "listen_only", "loopback"):
            raise ManagerError(f"mode must be normal|listen_only|loopback, got {mode!r}")
        cfg = ChannelInitConfig(
            channel=can_index, bitrate=bps, data_bitrate=dbps, canfd=bool(canfd), mode=mode,
            acc_code=parse_int(acc_code, "acc_code", 0) & 0xFFFFFFFF,
            acc_mask=parse_int(acc_mask, "acc_mask", 0xFFFFFFFF) & 0xFFFFFFFF,
            filter=parse_int(filter, "filter", 0),
            timing0=parse_int(timing0, "timing0"), timing1=parse_int(timing1, "timing1"),
            resistance=bool(resistance))
        for cr in rec.channels.values():
            if cr.can_index == can_index:
                raise ManagerError(f"can_index {can_index} is already open as channel_id {cr.id}; "
                                   "close it first")
        try:
            ch_handle = self.backend.init_channel(rec.handle, can_index, cfg)
            self.backend.start_channel(ch_handle)
        except Exception as e:  # noqa: BLE001
            raise self._be_err(e) from e
        cr = ChannelRecord(id=rec.next_channel_id, device_id=rec.id, can_index=can_index,
                           handle=ch_handle, bitrate=bps, canfd=bool(canfd), mode=mode,
                           config=cfg, started=True, rx_buffer=deque(maxlen=self.ring_size))
        rec.next_channel_id += 1
        rec.channels[cr.id] = cr
        self._start_capture(cr)
        return self._channel_info(cr)

    def _channel_info(self, cr: ChannelRecord) -> dict:
        return {"channel_id": cr.id, "device_id": cr.device_id, "can_index": cr.can_index,
                "bitrate": cr.bitrate, "canfd": cr.canfd,
                "data_bitrate": cr.config.data_bitrate, "mode": cr.mode,
                "started": cr.started, "frames_captured": cr.frames_captured,
                "ring_size": cr.rx_buffer.maxlen,
                "frames_in_ring": len(cr.rx_buffer)}

    def list_channels(self) -> dict:
        chans = []
        for rec in self._devices.values():
            for cr in rec.channels.values():
                d = self._channel_info(cr)
                d["device_type"] = rec.device_type
                chans.append(d)
        return {"backend": self.backend.name, "channels": chans}

    def close_channel(self, channel_id) -> dict:
        _rec, cr = self._channel(channel_id)
        for task in list(cr.periodic):
            self._periodic_tasks.pop(task, None)
        self._stop_capture(cr)
        try:
            self.backend.close_channel(cr.handle)
        except Exception as e:  # noqa: BLE001
            log.warning("close_channel backend error (ignored): %s", e)
        dev = self._devices[cr.device_id]
        del dev.channels[cr.id]
        return {"closed": True, "channel_id": cr.id}

    # ---- capture --------------------------------------------------------------------
    def _start_capture(self, cr: ChannelRecord) -> None:
        t = threading.Thread(target=self._capture_loop, args=(cr,),
                             name=f"can-mcp-cap-{cr.id}", daemon=True)
        cr.capture_thread = t
        cr.stop_event.clear()
        t.start()

    def _stop_capture(self, cr: ChannelRecord) -> None:
        cr.stop_event.set()
        if cr.capture_thread and cr.capture_thread.is_alive():
            cr.capture_thread.join(timeout=2.0)
        cr.capture_thread = None

    def _capture_loop(self, cr: ChannelRecord) -> None:
        """Read the backend into the ring buffer; seq numbers make reads resumable."""
        while not cr.stop_event.is_set():
            try:
                n_can, n_fd = self.backend.get_receive_num(cr.handle)
                n = n_can + n_fd
                if n <= 0:
                    time.sleep(0.01)
                    continue
                frames = self.backend.receive(cr.handle, min(n, 200), 0, channel=cr.can_index)
                if frames:
                    with cr.rx_lock:
                        for f in frames:
                            cr.seq += 1
                            f.seq = cr.seq
                            cr.rx_buffer.append(f)
                        cr.frames_captured += len(frames)
                        cr.last_rx_time = time.time()
            except Exception as e:  # noqa: BLE001 - keep the thread alive
                if cr.stop_event.is_set():
                    break
                log.warning("capture channel %s error: %s", cr.id, e)
                time.sleep(0.2)

    def read_frames(self, channel_id, after_seq: int = 0, max_count: int = 100,
                    wait_ms: int = 0, fmt: str = "json") -> dict:
        _rec, cr = self._channel(channel_id)
        after_seq = parse_int(after_seq, "after_seq", 0)
        max_count = max(1, min(parse_int(max_count, "max_count", 100), 5000))
        deadline = time.time() + max(0, parse_int(wait_ms, "wait_ms", 0)) / 1000.0
        while True:
            with cr.rx_lock:
                frames = [f for f in cr.rx_buffer if f.seq > after_seq]
            if frames or time.time() >= deadline:
                break
            time.sleep(0.02)
        frames = frames[:max_count]
        out = {
            "channel_id": cr.id,
            "after_seq": after_seq,
            "count": len(frames),
            "last_seq": frames[-1].seq if frames else after_seq,
            "total_captured": cr.frames_captured,
            "frames_in_ring": len(cr.rx_buffer),
            "format": fmt,
        }
        if fmt == "candump":
            out["frames"] = [f.to_candump() for f in frames]
        else:
            out["frames"] = [f.to_dict() for f in frames]
        return out

    def get_status(self, channel_id) -> dict:
        _rec, cr = self._channel(channel_id)
        base = self._channel_info(cr)
        try:
            base["controller_status"] = self.backend.channel_status(cr.handle)
        except Exception as e:  # noqa: BLE001
            base["controller_status"] = {"error": str(e)}
        try:
            base["error_info"] = self.backend.channel_err_info(cr.handle)
        except Exception as e:  # noqa: BLE001
            base["error_info"] = {"error": str(e)}
        base["seconds_since_last_rx"] = (round(time.time() - cr.last_rx_time, 3)
                                         if cr.last_rx_time else None)
        return base

    def clear_buffer(self, channel_id) -> dict:
        _rec, cr = self._channel(channel_id)
        with cr.rx_lock:
            dropped = len(cr.rx_buffer)
            cr.rx_buffer.clear()
        try:
            self.backend.clear_buffer(cr.handle)
        except Exception as e:  # noqa: BLE001
            log.warning("backend clear_buffer: %s", e)
        return {"channel_id": cr.id, "cleared": dropped}

    def reset_channel(self, channel_id) -> dict:
        _rec, cr = self._channel(channel_id)
        try:
            self.backend.reset_channel(cr.handle)
            self.backend.start_channel(cr.handle)
            cr.started = True
        except Exception as e:  # noqa: BLE001
            raise self._be_err(e) from e
        return self._channel_info(cr)

    # ---- transmit -------------------------------------------------------------------
    def transmit(self, channel_id, frames: list[dict], confirm: bool = False,
                 transmit_type: int = 0, defaults: Optional[dict] = None) -> dict:
        _rec, cr = self._channel(channel_id)
        if not self.allow_tx:
            raise ManagerError(
                "transmitting is disabled: start the server with --allow-tx (or env CAN_MCP_ALLOW_TX=1) "
                "to enable can_transmit")
        if not confirm:
            raise ManagerError(
                "safety confirmation missing: repeat the call with confirm=true to actually put "
                f"{len(frames)} frame(s) on the bus of channel {cr.id}")
        if cr.mode == "listen_only":
            raise ManagerError("channel is in listen_only mode; reopen it with mode=normal to transmit")
        parsed = []
        for i, d in enumerate(frames):
            try:
                parsed.append(TxFrame.from_dict(d, defaults or {}))
            except ValueError as e:
                raise ManagerError(f"frames[{i}]: {e}") from e
        ttype = parse_int(transmit_type, "transmit_type", 0)
        if ttype not in (0, 1, 2, 3):
            raise ManagerError(f"transmit_type must be 0..3, got {ttype}")
        with self._tx_lock:
            try:
                sent = self.backend.transmit(cr.handle, parsed, ttype)
            except Exception as e:  # noqa: BLE001
                raise self._be_err(e) from e
        if sent != len(parsed):
            raise ManagerError(f"backend accepted only {sent}/{len(parsed)} frames "
                               "(TX buffer full or bus off)")
        return {"channel_id": cr.id, "sent": sent,
                "frames": [f.to_frame(cr.can_index).to_dict() for f in parsed]}

    def start_periodic_tx(self, channel_id, frames: list[dict], interval_ms: int,
                          task_id: Optional[str] = None, confirm: bool = False,
                          transmit_type: int = 0, defaults: Optional[dict] = None) -> dict:
        _rec, cr = self._channel(channel_id)
        if not self.allow_tx:
            raise ManagerError("transmitting is disabled: restart the server with --allow-tx")
        if not confirm:
            raise ManagerError("safety confirmation missing: repeat with confirm=true to start "
                               f"a periodic transmit of {len(frames)} frame(s) every {interval_ms} ms")
        if cr.mode == "listen_only":
            raise ManagerError("channel is in listen_only mode")
        parsed = []
        for i, d in enumerate(frames):
            try:
                parsed.append(TxFrame.from_dict(d, defaults or {}))
            except ValueError as e:
                raise ManagerError(f"frames[{i}]: {e}") from e
        interval_ms = parse_int(interval_ms, "interval_ms", 100)
        if interval_ms < 1:
            raise ManagerError("interval_ms must be >= 1")
        ttype = parse_int(transmit_type, "transmit_type", 0)
        if ttype not in (0, 1, 2, 3):
            raise ManagerError(f"transmit_type must be 0..3, got {ttype}")
        task_id = task_id or f"ptx{self._next_task_no}"
        self._next_task_no += 1
        stop = threading.Event()
        entry = {"task_id": task_id, "channel_id": cr.id, "interval_ms": interval_ms,
                 "frames": [f.to_frame(cr.can_index).to_dict() for f in parsed],
                 "transmit_type": ttype,
                 "stop": stop, "sent": 0, "errors": 0,
                 "thread": threading.Thread(target=self._periodic_loop,
                                            args=(cr, parsed, interval_ms, ttype, stop, task_id),
                                            name=f"can-mcp-ptx-{task_id}", daemon=True)}
        with self._periodic_lock:
            self._periodic_tasks[task_id] = entry
            cr.periodic[task_id] = entry
        entry["thread"].start()
        return {"task_id": task_id, "channel_id": cr.id, "interval_ms": interval_ms,
                "frames": entry["frames"], "running": True}

    def _periodic_loop(self, cr: ChannelRecord, parsed: list[TxFrame], interval_ms: int,
                       ttype: int, stop: threading.Event, task_id: str) -> None:
        entry = self._periodic_tasks.get(task_id)
        while not stop.is_set():
            with self._tx_lock:
                try:
                    n = self.backend.transmit(cr.handle, parsed, ttype)
                    if entry is not None:
                        entry["sent"] += n
                except Exception as e:  # noqa: BLE001
                    log.warning("periodic tx %s: %s", task_id, e)
                    if entry is not None:
                        entry["errors"] += 1
            stop.wait(interval_ms / 1000.0)

    def stop_periodic_tx(self, task_id: str) -> dict:
        with self._periodic_lock:
            entry = self._periodic_tasks.pop(task_id, None)
        if entry is None:
            raise ManagerError(f"unknown periodic task {task_id!r}; active: "
                               f"{list(self._periodic_tasks) or 'none'}")
        entry["stop"].set()
        entry["thread"].join(timeout=2.0)
        dev = self._devices.get(entry["channel_id"])
        if dev:
            for c in dev.channels.values():
                c.periodic.pop(task_id, None)
        return {"task_id": task_id, "stopped": True, "sent": entry["sent"], "errors": entry["errors"]}

    def list_periodic_tx(self) -> dict:
        out = []
        with self._periodic_lock:
            for t in self._periodic_tasks.values():
                out.append({"task_id": t["task_id"], "channel_id": t["channel_id"],
                            "interval_ms": t["interval_ms"], "frames": t["frames"],
                            "sent": t["sent"], "errors": t["errors"]})
        return {"tasks": out, "count": len(out)}

    # ---- shutdown -------------------------------------------------------------------
    def shutdown(self) -> None:
        for rec in list(self._devices.values()):
            try:
                self.close_device(rec.id)
            except Exception as e:  # noqa: BLE001
                log.warning("shutdown: %s", e)
        with self._periodic_lock:
            for t in self._periodic_tasks.values():
                t["stop"].set()
