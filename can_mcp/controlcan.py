"""Cross-platform bindings for ZLG's legacy ``VCI_*`` API (classic CAN).

* Windows: ``ControlCAN.dll`` (stdcall, needs the VC++ 2008 runtime)
* Linux:   ``sdk/linux/libusbcan.so`` — pure libusb userspace driver, NO kernel
  module needed; requires ``libusb-1.0-0`` (``sudo apt-get install libusb-1.0-0``)
  and read access to the USB device (0471:1200), usually via a udev rule.

The API surface is identical on both systems (VCI_* functions, same signatures),
and the vendor's ``ControlCAN.h`` (Windows x64/x86 + demos) and the Linux
``controlcan.h`` agree on the ``VCI_CAN_OBJ`` layout — one struct serves both.
``SendType`` is what carries ``transmit_type`` (0 normal / 1 single-shot /
2 self-reception / 3 single-shot self-reception) on both platforms.
"""
from __future__ import annotations

import ctypes
import logging
import os
import sys
from ctypes import POINTER, Structure, byref, c_int, c_ubyte, c_uint, c_ushort, c_void_p
from typing import Optional

from .types import (ChannelInitConfig, Frame, TxFrame, CAN_EFF_FLAG, CAN_ERR_FLAG,
                    CAN_RTR_FLAG, decode_can_id)
from .zlgcan import CanError, STATUS_OK, ZCAN_DEVICE_INFO, device_info_dict, decode_err_info, decode_status

log = logging.getLogger("can_mcp.controlcan")

IS_WIN = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")


class VCI_INIT_CONFIG(Structure):
    _fields_ = [("AccCode", c_uint), ("AccMask", c_uint), ("Reserved", c_uint),
                ("Filter", c_ubyte), ("Timing0", c_ubyte), ("Timing1", c_ubyte), ("Mode", c_ubyte)]


LIB_FILE = "ControlCAN.dll" if IS_WIN else "libusbcan.so"


class VCI_CAN_OBJ(Structure):
    # vendor header layout — Windows ControlCAN.h (x64/x86/demos) and Linux controlcan.h agree
    _fields_ = [("ID", c_uint), ("TimeStamp", c_uint), ("TimeFlag", c_ubyte),
                ("SendType", c_ubyte), ("RemoteFlag", c_ubyte), ("ExternFlag", c_ubyte),
                ("DataLen", c_ubyte), ("Data", c_ubyte * 8), ("Reserved", c_ubyte * 3)]

assert ctypes.sizeof(VCI_CAN_OBJ) == 24
assert (VCI_CAN_OBJ.TimeFlag.offset, VCI_CAN_OBJ.SendType.offset,
        VCI_CAN_OBJ.RemoteFlag.offset, VCI_CAN_OBJ.ExternFlag.offset,
        VCI_CAN_OBJ.DataLen.offset, VCI_CAN_OBJ.Data.offset) == (8, 9, 10, 11, 12, 13)
assert ctypes.sizeof(VCI_INIT_CONFIG) == 16


class VCI_ERR_INFO(Structure):
    _fields_ = [("ErrCode", c_uint), ("Passive_ErrData", c_ubyte * 3), ("ArLost_ErrData", c_ubyte)]


class VCI_CAN_STATUS(Structure):
    _fields_ = [("ErrInterrupt", c_ubyte), ("regMode", c_ubyte), ("regStatus", c_ubyte),
                ("regALCapture", c_ubyte), ("regECCapture", c_ubyte), ("regEWLimit", c_ubyte),
                ("regRECounter", c_ubyte), ("regTECounter", c_ubyte), ("Reserved", c_uint)]


def frame_from_obj(obj, channel: int = 0) -> Frame:
    ident = obj.ID & (0x1FFFFFFF if obj.ExternFlag else 0x7FF)
    dlc = min(obj.DataLen, 8)
    return Frame(t_dev=int(obj.TimeStamp), id=ident, ext=bool(obj.ExternFlag),
                 rtr=bool(obj.RemoteFlag), err=bool(obj.ID & CAN_ERR_FLAG),
                 dlc=dlc, data=bytes(obj.Data[:dlc]), channel=channel, direction="rx")


class ControlcanLib:
    """Backend on the legacy VCI_* API (Windows ControlCAN.dll / Linux libusbcan.so).

    "Handles" are packed ints: device = (type<<16)|index, channel =
    (device<<8)|can_index — the VCI API takes (device_type, device_index,
    can_index) everywhere, so we pack them into the same opaque-handle style as
    the other backends."""

    name = "controlcan"

    def __init__(self, dll_dir: str):
        self.dll_dir = os.path.abspath(dll_dir)
        if IS_WIN:
            self.dll_path = os.path.join(self.dll_dir, LIB_FILE)
            if not os.path.isfile(self.dll_path):
                raise CanError(f"ControlCAN.dll not found in {self.dll_dir}",
                               detail="expected at sdk\\")
            if sys.maxsize <= 2 ** 32:
                raise CanError("this Python is 32-bit; use a 64-bit Python with the x64 SDK")
        else:
            env = os.environ.get("CAN_MCP_LIBUSBCAN")
            candidates = ([env] if env else []) + [
                os.path.join(self.dll_dir, "linux", LIB_FILE),
                os.path.join(self.dll_dir, LIB_FILE)]
            # last resort: the bare name — the system loader then searches LD_LIBRARY_PATH
            # (the vendor recipe copies libusbcan.so into /lib)
            self.dll_path = next((c for c in candidates if os.path.isfile(c)), LIB_FILE)
            if sys.maxsize <= 2 ** 32:
                raise CanError("this Python is 32-bit; the shipped libusbcan.so is 64-bit "
                               "(use a 64-bit Python, or point CAN_MCP_LIBUSBCAN at an x86 "
                               "build together with a 32-bit Python)")
        if IS_WIN:
            try:
                os.add_dll_directory(self.dll_dir)
            except (OSError, AttributeError):
                pass
            os.environ["PATH"] = self.dll_dir + os.pathsep + os.environ.get("PATH", "")
        loader = ctypes.WinDLL if IS_WIN else ctypes.CDLL
        try:
            self.dll = loader(self.dll_path)
        except OSError as e:
            if IS_LINUX and LIB_FILE in str(e):
                hint = ("; fix: ship sdk/linux/libusbcan.so next to run_server.py, export "
                        "CAN_MCP_LIBUSBCAN=/path/to/libusbcan.so, or copy it to /lib "
                        "(LD_LIBRARY_PATH)")
            elif IS_LINUX and "ELF" in str(e):
                hint = ("; fix: the .so bitness must match the Python (64-bit Python + x64 "
                        "libusbcan.so, or CAN_MCP_LIBUSBCAN pointing at the x86 build)")
            elif IS_LINUX:
                hint = ("; fix: sudo apt-get install libusb-1.0-0  (libusbcan.so is a pure "
                        "libusb-1.0 userspace driver)")
            elif getattr(e, "winerror", None) == 14001:
                hint = ("; fix: install 'Microsoft Visual C++ 2008 SP1 Redistributable Package "
                        "(x64)' and retry, or start the server with --sim / --lib zlgcan")
            else:
                hint = ""
            raise CanError(f"cannot load {LIB_FILE}: {e}{hint}", detail=self.dll_path) from e
        self._bind()
        self._devices: dict[int, dict] = {}

    def _bind(self) -> None:
        d = self.dll
        u = c_uint
        d.VCI_OpenDevice.restype = u
        d.VCI_OpenDevice.argtypes = [u, u, u]
        d.VCI_CloseDevice.restype = u
        d.VCI_CloseDevice.argtypes = [u, u]
        d.VCI_ReadBoardInfo.restype = u
        d.VCI_ReadBoardInfo.argtypes = [u, u, POINTER(ZCAN_DEVICE_INFO)]
        d.VCI_InitCAN.restype = u
        d.VCI_InitCAN.argtypes = [u, u, u, POINTER(VCI_INIT_CONFIG)]
        d.VCI_StartCAN.restype = u
        d.VCI_StartCAN.argtypes = [u, u, u]
        d.VCI_ResetCAN.restype = u
        d.VCI_ResetCAN.argtypes = [u, u, u]
        d.VCI_Receive.restype = u
        d.VCI_Receive.argtypes = [u, u, u, POINTER(VCI_CAN_OBJ), u, c_int]
        d.VCI_GetReceiveNum.restype = u
        d.VCI_GetReceiveNum.argtypes = [u, u, u]
        d.VCI_ClearBuffer.restype = u
        d.VCI_ClearBuffer.argtypes = [u, u, u]
        d.VCI_ReadErrInfo.restype = u
        d.VCI_ReadErrInfo.argtypes = [u, u, u, POINTER(VCI_ERR_INFO)]
        d.VCI_ReadCANStatus.restype = u
        d.VCI_ReadCANStatus.argtypes = [u, u, u, POINTER(VCI_CAN_STATUS)]
        d.VCI_Transmit.restype = u
        d.VCI_Transmit.argtypes = [u, u, u, POINTER(VCI_CAN_OBJ), u]

    # the VCI API takes (device_type, device_index) everywhere; we wrap them into one int
    @staticmethod
    def _mk_dev(device_type: int, device_index: int) -> int:
        return (int(device_type) << 16) | (int(device_index) & 0xFFFF)

    @staticmethod
    def _split_dev(dev: int) -> tuple[int, int]:
        return dev >> 16, dev & 0xFFFF

    def sdk_info(self) -> dict:
        return {"backend": self.name,
                "dll_path": self.dll_path,
                "platform": sys.platform,
                "lib_file": LIB_FILE,
                "python": sys.version.split()[0],
                "python_bitness": 64 if sys.maxsize > 2 ** 32 else 32,
                "note": "legacy VCI_* API, classic CAN only"
                        + ("; libusb-1.0 userspace driver (no kernel module needed)"
                           if IS_LINUX else "")}

    # -- device level ----------------------------------------------------------------
    def open_device(self, device_type: int, device_index: int = 0) -> int:
        dev = self._mk_dev(device_type, device_index)
        r = self.dll.VCI_OpenDevice(device_type, device_index, 0)
        if r != STATUS_OK:
            if IS_LINUX:
                detail = ("check: lsusb shows 0471:1200; device node permissions "
                          "(udev rule 50-usbcan.rules or chmod 666 /dev/bus/usb/BBB/DDD); "
                          "libusb-1.0-0 installed")
            else:
                detail = ("device absent, in use by another program, or ControlCAN.dll needs "
                          "the VC++ 2008 runtime")
            raise CanError(f"VCI_OpenDevice(type={device_type}, index={device_index}) failed ({r})",
                           r, detail)
        dt, di = self._split_dev(dev)
        self._devices[dev] = {"device_type": dt, "device_index": di}
        return dev

    def close_device(self, handle: int) -> None:
        dt, di = self._split_dev(handle)
        r = self.dll.VCI_CloseDevice(dt, di)
        self._devices.pop(handle, None)
        if r != STATUS_OK:
            raise CanError("VCI_CloseDevice failed", r)

    def get_device_info(self, handle: int) -> dict:
        dt, di = self._split_dev(handle)
        info = ZCAN_DEVICE_INFO()
        r = self.dll.VCI_ReadBoardInfo(dt, di, byref(info))
        if r != STATUS_OK:
            raise CanError("VCI_ReadBoardInfo failed", r)
        return device_info_dict(info)

    def is_device_online(self, handle: int) -> bool:
        dt, di = self._split_dev(handle)
        info = ZCAN_DEVICE_INFO()
        return self.dll.VCI_ReadBoardInfo(dt, di, byref(info)) == STATUS_OK

    def channel_count(self, handle: int) -> int:
        info = ZCAN_DEVICE_INFO()
        dt, di = self._split_dev(handle)
        if self.dll.VCI_ReadBoardInfo(dt, di, byref(info)) == STATUS_OK:
            return int(info.can_Num)
        return 0

    def device_type_of(self, handle: int) -> int:
        return self._split_dev(handle)[0]

    def set_value(self, handle: int, path: str, value) -> bool:
        raise CanError("the VCI_* API has no property service (set_value unsupported)")

    def get_value(self, handle: int, path: str) -> Optional[str]:
        return None

    # -- channel level ------------------------------------------------------------------
    def init_channel(self, handle: int, can_index: int, cfg: ChannelInitConfig) -> int:
        if cfg.canfd:
            raise CanError("the VCI_* API does not support CAN FD")
        dt, di = self._split_dev(handle)
        c = VCI_INIT_CONFIG()
        c.AccCode = cfg.acc_code & 0xFFFFFFFF
        c.AccMask = cfg.acc_mask & 0xFFFFFFFF
        c.Filter = cfg.filter
        c.Mode = cfg.mode_value
        if cfg.timing0 is not None and cfg.timing1 is not None:
            c.Timing0, c.Timing1 = cfg.timing0 & 0xFF, cfg.timing1 & 0xFF
        else:
            from .types import CLASSIC_TIMING
            if cfg.bitrate not in CLASSIC_TIMING:
                raise CanError(f"no timing0/timing1 for bitrate {cfg.bitrate}; pass timing0/timing1")
            c.Timing0, c.Timing1 = CLASSIC_TIMING[cfg.bitrate]
        r = self.dll.VCI_InitCAN(dt, di, can_index, byref(c))
        if r != STATUS_OK:
            raise CanError("VCI_InitCAN failed", r,
                           f"device_type={dt} can_index={can_index} bitrate={cfg.bitrate}")
        return self._mk_ch(handle, can_index)

    @staticmethod
    def _mk_ch(dev: int, can_index: int) -> int:
        return (dev << 8) | (int(can_index) & 0xFF)

    @staticmethod
    def _split_ch(ch: int) -> tuple[int, int, int]:
        dev = ch >> 8
        return dev >> 16, dev & 0xFFFF, ch & 0xFF

    def start_channel(self, ch: int) -> None:
        dt, di, ci = self._split_ch(ch)
        if self.dll.VCI_StartCAN(dt, di, ci) != STATUS_OK:
            raise CanError("VCI_StartCAN failed")

    def reset_channel(self, ch: int) -> None:
        dt, di, ci = self._split_ch(ch)
        if self.dll.VCI_ResetCAN(dt, di, ci) != STATUS_OK:
            raise CanError("VCI_ResetCAN failed")

    def close_channel(self, ch: int) -> None:
        try:
            self.reset_channel(ch)
        except CanError:
            log.warning("VCI_ResetCAN failed while closing channel %s", ch)

    def clear_buffer(self, ch: int) -> None:
        dt, di, ci = self._split_ch(ch)
        if self.dll.VCI_ClearBuffer(dt, di, ci) != STATUS_OK:
            raise CanError("VCI_ClearBuffer failed")

    def get_receive_num(self, ch: int) -> tuple[int, int]:
        dt, di, ci = self._split_ch(ch)
        return int(self.dll.VCI_GetReceiveNum(dt, di, ci)), 0

    def receive(self, ch: int, max_count: int, wait_ms: int, channel: int = 0) -> list[Frame]:
        dt, di, ci = self._split_ch(ch)
        n = min(max_count, max(self.get_receive_num(ch)[0], 1))
        buf = (VCI_CAN_OBJ * n)()
        got = int(self.dll.VCI_Receive(dt, di, ci, buf, n, int(wait_ms)))
        if got <= 0:
            return []
        return [frame_from_obj(buf[i], channel) for i in range(min(got, n))]

    def transmit(self, ch: int, frames: list[TxFrame], transmit_type: int = 0) -> int:
        dt, di, ci = self._split_ch(ch)
        arr = (VCI_CAN_OBJ * len(frames))()
        for i, f in enumerate(frames):
            if f.fd:
                raise CanError("the VCI_* API does not support CAN FD frames")
            obj = arr[i]
            obj.ID = (f.id & 0x1FFFFFFF) | (CAN_EFF_FLAG if f.ext else 0) | (CAN_RTR_FLAG if f.rtr else 0)
            # SendType: 0 normal, 1 single-shot, 2 self-reception, 3 single-shot self-reception
            obj.SendType = int(transmit_type) & 0xFF
            obj.RemoteFlag = 1 if f.rtr else 0
            obj.ExternFlag = 1 if f.ext else 0
            obj.DataLen = min(f.dlc if f.dlc is not None else len(f.data), 8)
            for j, b in enumerate(f.data[:8]):
                obj.Data[j] = b
        sent = int(self.dll.VCI_Transmit(dt, di, ci, arr, len(frames)))
        return max(sent, 0)

    def channel_status(self, ch: int) -> dict:
        dt, di, ci = self._split_ch(ch)
        st = VCI_CAN_STATUS()
        if self.dll.VCI_ReadCANStatus(dt, di, ci, byref(st)) != STATUS_OK:
            raise CanError("VCI_ReadCANStatus failed")
        return decode_status(st)  # same register layout as the ZCAN struct

    def channel_err_info(self, ch: int) -> dict:
        dt, di, ci = self._split_ch(ch)
        err = VCI_ERR_INFO()
        if self.dll.VCI_ReadErrInfo(dt, di, ci, byref(err)) != STATUS_OK:
            raise CanError("VCI_ReadErrInfo failed")
        zerr = type("E", (), {})()  # field-name shim for zlgcan.decode_err_info
        zerr.error_code = err.ErrCode
        zerr.passive_ErrData = err.Passive_ErrData
        zerr.arLost_ErrData = err.ArLost_ErrData
        return decode_err_info(zerr)

    def device_supports_canfd(self, device_type: int) -> bool:
        return False


def load_controlcan(dll_dir: str) -> ControlcanLib:
    return ControlcanLib(dll_dir)
