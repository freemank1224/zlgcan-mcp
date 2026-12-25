"""ctypes bindings for ZLG's unified ``zlgcan.dll`` (``ZCAN_*`` API: CAN + CAN FD).

Structures mirror ``zlgcan.h`` / ``canframe.h`` byte for byte (MSVC x64 layout,
default packing).  Only stdcall prototypes declared in the header are bound.
"""
from __future__ import annotations

import configparser
import ctypes
import logging
import os
import sys
import threading
from ctypes import (POINTER, Structure, Union, byref, c_char_p,
                    c_int, c_ubyte, c_uint, c_uint64, c_ushort, c_void_p)
from typing import Optional

if sys.platform == "win32":
    from ctypes import WinDLL
else:  # zlgcan.dll is a Windows PE library; Linux uses the VCI backend (libusbcan.so)
    WinDLL = None

from .types import (CANFD_BRS, CANFD_ESI, ChannelInitConfig, Frame, TxFrame,
                    decode_can_id, len_to_dlc, make_can_id)

log = logging.getLogger("can_mcp.zlgcan")

TYPE_CAN = 0
TYPE_CANFD = 1
STATUS_OK = 1
INVALID_DEVICE_HANDLE = 0

ERROR_TEXT = {
    0x0001: "controller receive FIFO overflow (CAN_OVERFLOW)",
    0x0002: "error alarm (CAN_ERRALARM)",
    0x0004: "error passive (CAN_PASSIVE)",
    0x0008: "arbitration lost (CAN_LOSE)",
    0x0010: "bus error (CAN_BUSERR)",
    0x0020: "bus off (CAN_BUSOFF)",
    0x0040: "controller buffer overflow (CAN_BUFFER_OVERFLOW)",
    0x0100: "device already opened (DEVICEOPENED)",
    0x0200: "open device failed (DEVICEOPEN)",
    0x0400: "device not opened (DEVICENOTOPEN)",
    0x0800: "buffer overflow (BUFFEROVERFLOW)",
    0x1000: "device does not exist (DEVICENOTEXIST)",
    0x2000: "loading kernel DLL failed (LOADKERNELDLL)",
    0x4000: "command failed (CMDFAILED)",
    0x8000: "out of memory (BUFFERCREATE)",
    0x00010000: "CANETE port already opened (CANETE_PORTOPENED)",
    0x00020000: "CANETE index in use (CANETE_INDEXUSED)",
    0x00030000: "invalid reference type (REF_TYPE_ID)",
    0x00030001: "invalid reference type (REF_TYPE_ID)",
    0x00030002: "socket creation failed (CREATE_SOCKET)",
    0x00030003: "open/connect failed (OPEN_CONNECT)",
    0x00030004: "startup missing (NO_STARTUP)",
    0x00030005: "not connected (NO_CONNECTED)",
    0x00030006: "partial send (SEND_PARTIAL)",
    0x00030007: "sending too fast (SEND_TOO_FAST)",
}


class CanError(Exception):
    """Raised for any SDK failure; ``code`` is the vendor status/error code."""

    def __init__(self, msg: str, code: int = 0, detail: Optional[str] = None):
        super().__init__(msg)
        self.msg = msg
        self.code = code
        self.detail = detail

    def to_dict(self) -> dict:
        d = {"error": self.msg, "code": self.code}
        if self.code:
            d["code_hex"] = f"0x{self.code & 0xFFFFFFFF:08X}"
            d["code_text"] = describe_error_code(self.code)
        if self.detail:
            d["detail"] = self.detail
        return d

    def __str__(self) -> str:
        s = self.msg
        if self.code:
            s += f" [code 0x{self.code & 0xFFFFFFFF:X}: {describe_error_code(self.code)}]"
        if self.detail:
            s += f" ({self.detail})"
        return s


def describe_error_code(code: int) -> str:
    code &= 0xFFFFFFFF
    if code in ERROR_TEXT:
        return ERROR_TEXT[code]
    parts = [txt for bit, txt in ERROR_TEXT.items() if bit and (code & bit) == bit and bit < 0x10000]
    return "; ".join(parts) if parts else f"unknown error code 0x{code:X}"


# ---- structures -------------------------------------------------------------------
class ZCAN_DEVICE_INFO(Structure):
    _fields_ = [("hw_Version", c_ushort), ("fw_Version", c_ushort), ("dr_Version", c_ushort),
                ("in_Version", c_ushort), ("irq_Num", c_ushort), ("can_Num", c_ubyte),
                ("str_Serial_Num", c_ubyte * 20), ("str_hw_Type", c_ubyte * 40),
                ("reserved", c_ushort * 4)]


class _CAN_CFG(Structure):
    _fields_ = [("acc_code", c_uint), ("acc_mask", c_uint), ("reserved", c_uint),
                ("filter", c_ubyte), ("timing0", c_ubyte), ("timing1", c_ubyte), ("mode", c_ubyte)]


class _CANFD_CFG(Structure):
    _fields_ = [("acc_code", c_uint), ("acc_mask", c_uint), ("abit_timing", c_uint),
                ("dbit_timing", c_uint), ("brp", c_uint), ("filter", c_ubyte), ("mode", c_ubyte),
                ("pad", c_ushort), ("reserved", c_uint)]


class _CFG_UNION(Union):
    _fields_ = [("can", _CAN_CFG), ("canfd", _CANFD_CFG)]


class ZCAN_CHANNEL_INIT_CONFIG(Structure):
    _fields_ = [("can_type", c_uint), ("u", _CFG_UNION)]


class ZCAN_CHANNEL_ERR_INFO(Structure):
    _fields_ = [("error_code", c_uint), ("passive_ErrData", c_ubyte * 3), ("arLost_ErrData", c_ubyte)]


class ZCAN_CHANNEL_STATUS(Structure):
    _fields_ = [("errInterrupt", c_ubyte), ("regMode", c_ubyte), ("regStatus", c_ubyte),
                ("regALCapture", c_ubyte), ("regECCapture", c_ubyte), ("regEWLimit", c_ubyte),
                ("regRECounter", c_ubyte), ("regTECounter", c_ubyte), ("Reserved", c_uint)]


class CanFrame(Structure):
    _fields_ = [("can_id", c_uint), ("can_dlc", c_ubyte), ("__pad", c_ubyte), ("__res0", c_ubyte),
                ("__res1", c_ubyte), ("data", c_ubyte * 8)]


class CanfdFrame(Structure):
    _fields_ = [("can_id", c_uint), ("len", c_ubyte), ("flags", c_ubyte), ("__res0", c_ubyte),
                ("__res1", c_ubyte), ("data", c_ubyte * 64)]


class ZCAN_Transmit_Data(Structure):
    _fields_ = [("frame", CanFrame), ("transmit_type", c_uint)]


class ZCAN_Receive_Data(Structure):
    _fields_ = [("frame", CanFrame), ("timestamp", c_uint64)]


class ZCAN_TransmitFD_Data(Structure):
    _fields_ = [("frame", CanfdFrame), ("transmit_type", c_uint)]


class ZCAN_ReceiveFD_Data(Structure):
    _fields_ = [("frame", CanfdFrame), ("timestamp", c_uint64)]


assert ctypes.sizeof(ZCAN_DEVICE_INFO) == 80
assert ctypes.sizeof(ZCAN_CHANNEL_INIT_CONFIG) == 32
assert ctypes.sizeof(ZCAN_Transmit_Data) == 20
assert ctypes.sizeof(ZCAN_Receive_Data) == 24
assert ctypes.sizeof(ZCAN_TransmitFD_Data) == 76   # canfd_frame(72, align 4) + UINT
assert ctypes.sizeof(ZCAN_ReceiveFD_Data) == 80    # canfd_frame(72) + UINT64 (align 8)

ECC_TYPES = {0: "bit error", 1: "form error", 2: "stuff error", 3: "other error"}
ECC_BIT_POS = {
    0: "start of frame", 1: "ID bits 28..21", 2: "ID bits 20..18", 3: "not used / RTR in SFF",
    4: "IDE bit", 5: "reserved bit 0 / ID bits 17..13", 6: "DLC", 7: "data field", 8: "CRC sequence",
    9: "CRC delimiter", 10: "acknowledge slot", 11: "acknowledge delimiter", 12: "end of frame",
    13: "intermission", 14: "active error flag / overload flag", 15: "dominant bits after error flag",
}


def decode_status(st: ZCAN_CHANNEL_STATUS) -> dict:
    """Human/SJA1000 decoding of ZCAN_ReadChannelStatus."""
    s, m = st.regStatus, st.regMode
    ecc_type = (st.regECCapture >> 4) & 0x7 if st.regECCapture & 0x80 else None
    d = {
        "bus_on": bool(s & 0x80),
        "error_status": bool(s & 0x40),
        "transmitting": bool(s & 0x20),
        "receiving": bool(s & 0x10),
        "tx_complete": bool(s & 0x08),
        "tx_buffer_free": bool(s & 0x04),
        "rx_overrun": bool(s & 0x02),
        "rx_buffer_full": bool(s & 0x01),
        "listen_only_mode": bool(m & 0x01),
        "reset_mode": bool(m & 0x02),
        "error_warning_limit": st.regEWLimit,
        "rx_error_counter": st.regRECounter,
        "tx_error_counter": st.regTECounter,
        "arbitration_lost_capture": st.regALCapture,
        "error_code_capture": st.regECCapture,
        "err_interrupt": st.errInterrupt,
        "raw": {"errInterrupt": st.errInterrupt, "regMode": m, "regStatus": s,
                "regALCapture": st.regALCapture, "regECCapture": st.regECCapture,
                "regEWLimit": st.regEWLimit, "regRECounter": st.regRECounter,
                "regTECounter": st.regTECounter},
    }
    if st.regECCapture & 0x80:
        d["last_error_dir"] = "rx" if st.regECCapture & 0x40 else "tx"
        d["last_error_type"] = ECC_TYPES.get(ecc_type, f"type {ecc_type}")
        d["last_error_position"] = ECC_BIT_POS.get(st.regECCapture & 0x0F, str(st.regECCapture & 0x0F))
    if st.regALCapture & 0x80:
        d["arbitration_lost_bit"] = st.regALCapture & 0x3F
    d["node_state"] = ("bus_off" if not d["bus_on"] else
                       "error_passive" if max(d["rx_error_counter"], d["tx_error_counter"]) >= 128 else
                       "error_warning" if max(d["rx_error_counter"], d["tx_error_counter"]) >= d["error_warning_limit"] or d["error_status"]
                       else "error_active")
    return d


def decode_err_info(err: ZCAN_CHANNEL_ERR_INFO) -> dict:
    code = err.error_code
    flags = []
    for bit, txt in ((0x01, "rx_fifo_overflow"), (0x02, "error_alarm"), (0x04, "error_passive"),
                     (0x08, "arbitration_lost"), (0x10, "bus_error"), (0x20, "bus_off"),
                     (0x40, "buffer_overflow")):
        if code & bit:
            flags.append(txt)
    passive = bytes(err.passive_ErrData)
    return {
        "error_code": code,
        "error_code_hex": f"0x{code:08X}",
        "error_flags": flags,
        "error_text": describe_error_code(code),
        "error_passive": bool(passive[0] & 0x80),
        "arbitration_lost": bool(err.arLost_ErrData & 0x80),
        "arbitration_lost_bit": err.arLost_ErrData & 0x3F if err.arLost_ErrData & 0x80 else None,
        "passive_err_data": list(passive),
    }


def _cstr(buf) -> str:
    out = bytearray()
    for b in buf:
        if b == 0:
            break
        out.append(b)
    return out.decode("gbk", "replace")


def _ver(v: int) -> str:
    return ("V%02x.%02x" if v // 0xFF >= 9 else "V%d.%02x") % (v // 0xFF, v & 0xFF)


def device_info_dict(info: ZCAN_DEVICE_INFO) -> dict:
    return {
        "hardware_version": _ver(info.hw_Version),
        "firmware_version": _ver(info.fw_Version),
        "driver_version": _ver(info.dr_Version),
        "interface_version": _ver(info.in_Version),
        "irq": info.irq_Num,
        "channel_count": info.can_Num,
        "serial_number": _cstr(info.str_Serial_Num),
        "hardware_type": _cstr(info.str_hw_Type),
    }


def frame_from_can(rd: ZCAN_Receive_Data, channel: int = 0) -> Frame:
    ident, eff, rtr, err = decode_can_id(rd.frame.can_id)
    dlc = min(rd.frame.can_dlc, 8)
    return Frame(t_dev=int(rd.timestamp), id=ident, ext=eff, rtr=rtr, err=err, dlc=dlc,
                 data=bytes(rd.frame.data[:dlc]), channel=channel, direction="rx")


def frame_from_canfd(rd: ZCAN_ReceiveFD_Data, channel: int = 0) -> Frame:
    ident, eff, rtr, err = decode_can_id(rd.frame.can_id)
    n = min(rd.frame.len, 64)
    return Frame(t_dev=int(rd.timestamp), id=ident, ext=eff, rtr=rtr, err=err, fd=True,
                 brs=bool(rd.frame.flags & CANFD_BRS), esi=bool(rd.frame.flags & CANFD_ESI),
                 dlc=len_to_dlc(n), data=bytes(rd.frame.data[:n]), channel=channel, direction="rx")


def kernel_dll_map(dll_dir: str) -> dict[int, str]:
    """device_type -> kernel DLL name from kerneldlls/dll_cfg.ini."""
    path = os.path.join(dll_dir, "kerneldlls", "dll_cfg.ini")
    mapping: dict[int, str] = {}
    try:
        with open(path, "rb") as f:
            text = f.read().decode("gbk", "replace")
        cp = configparser.ConfigParser(strict=False, interpolation=None)
        cp.optionxform = str
        cp.read_string(text)
        for section in cp.sections():
            for _key, val in cp.items(section):
                parts = val.split()
                if len(parts) >= 2 and parts[0].lower().endswith(".dll"):
                    try:
                        mapping[int(parts[1])] = parts[0]
                    except ValueError:
                        pass
    except OSError as e:
        log.debug("cannot read %s: %s", path, e)
    return mapping


def probe_kernel_dlls(dll_dir: str, types: Optional[list[int]] = None) -> dict[int, dict]:
    """Try to LoadLibrary the kernel DLL of each device type (Windows only).
    Reports exactly why a device type cannot work on this machine (e.g. missing
    VC++ 2008 MFC runtime)."""
    if WinDLL is None:
        return {}
    mapping = kernel_dll_map(dll_dir)
    out: dict[int, dict] = {}
    kdir = os.path.join(dll_dir, "kerneldlls")
    for dt in (types or sorted(mapping)):
        name = mapping.get(dt)
        if not name:
            out[dt] = {"dll": None, "loadable": False, "error": "no kernel DLL mapping in dll_cfg.ini"}
            continue
        path = os.path.join(kdir, name)
        entry = {"dll": name}
        if not os.path.isfile(path):
            entry.update(loadable=False, error=f"file not found: {path}")
        else:
            try:
                h = WinDLL(path)
                entry.update(loadable=True)
                _ = h  # keep the module loaded for the lifetime of the process
            except OSError as e:
                entry.update(loadable=False, error=str(e), winerror=getattr(e, "winerror", None))
                if getattr(e, "winerror", None) == 14001:
                    entry["hint"] = ("Side-by-side configuration is missing a dependency (usually "
                                     "Microsoft.VC90.MFC / MSVCR90). Install the 'Microsoft Visual C++ 2008 SP1 "
                                     "Redistributable Package (x64)' (and the x86 one for 32-bit tools), then "
                                     "restart the MCP server.")
                elif getattr(e, "winerror", None) == 126:
                    entry["hint"] = "A dependent DLL could not be found."
                elif getattr(e, "winerror", None) == 193:
                    entry["hint"] = "The DLL has a different bitness than this Python."
        out[dt] = entry
    return out


class ZlgcanLib:
    """Backend implementation on top of zlgcan.dll.

    Device handles and channel handles are the vendor's integer handles.  The
    device type of every open handle is remembered so that ``init_channel`` can
    pick the right configuration style (SJA1000 timing, baud_rate property, FD).
    """

    name = "zlgcan"

    def __init__(self, dll_dir: str):
        if WinDLL is None:
            raise CanError("the zlgcan.dll backend is Windows-only; on Linux the server "
                           "automatically uses the VCI backend (libusbcan.so) instead")
        self.dll_dir = os.path.abspath(dll_dir)
        self.dll_path = os.path.join(self.dll_dir, "zlgcan.dll")
        self._device_types: dict[int, int] = {}
        self._channel_devices: dict[int, int] = {}
        self._lock = threading.RLock()
        if not os.path.isfile(self.dll_path):
            raise CanError(f"zlgcan.dll not found in {self.dll_dir}", detail="check --dll-dir")
        if sys.maxsize <= 2 ** 32:
            raise CanError("this Python is 32-bit; use a 64-bit Python with the x64 SDK", detail=sys.version)
        try:
            os.add_dll_directory(self.dll_dir)
            os.add_dll_directory(os.path.join(self.dll_dir, "kerneldlls"))
        except (OSError, AttributeError):
            pass
        os.environ["PATH"] = (os.path.join(self.dll_dir, "kerneldlls") + os.pathsep + self.dll_dir
                              + os.pathsep + os.environ.get("PATH", ""))
        try:
            self.dll = WinDLL(self.dll_path)
        except OSError as e:
            hint = ""
            if getattr(e, "winerror", None) == 14001:
                hint = ("; fix: install 'Microsoft Visual C++ 2008 SP1 Redistributable Package "
                        "(x64)' (missing VC90 runtime), restart the server, or run with --sim "
                        "for the simulated backend")
            raise CanError(f"cannot load zlgcan.dll: {e}{hint}", detail=self.dll_path) from e
        self._bind()
        d = self.dll
        try:
            d.ZCAN_GetVersion.restype = c_uint
            d.ZCAN_GetVersion.argtypes = []
            self.dll_version = self.version()
        except AttributeError:
            self.dll_version = "unknown (no ZCAN_GetVersion export in this SDK build)"

    # -- prototypes -----------------------------------------------------------------
    def _bind(self) -> None:
        d = self.dll
        hp = c_void_p
        d.ZCAN_OpenDevice.restype = hp
        d.ZCAN_OpenDevice.argtypes = [c_uint, c_uint, c_uint]
        d.ZCAN_CloseDevice.restype = c_uint
        d.ZCAN_CloseDevice.argtypes = [hp]
        d.ZCAN_GetDeviceInf.restype = c_uint
        d.ZCAN_GetDeviceInf.argtypes = [hp, POINTER(ZCAN_DEVICE_INFO)]
        d.ZCAN_IsDeviceOnLine.restype = c_uint
        d.ZCAN_IsDeviceOnLine.argtypes = [hp]
        d.ZCAN_InitCAN.restype = hp
        d.ZCAN_InitCAN.argtypes = [hp, c_uint, POINTER(ZCAN_CHANNEL_INIT_CONFIG)]
        for fn in ("ZCAN_StartCAN", "ZCAN_ResetCAN", "ZCAN_ClearBuffer"):
            getattr(d, fn).restype = c_uint
            getattr(d, fn).argtypes = [hp]
        d.ZCAN_ReadChannelErrInfo.restype = c_uint
        d.ZCAN_ReadChannelErrInfo.argtypes = [hp, POINTER(ZCAN_CHANNEL_ERR_INFO)]
        d.ZCAN_ReadChannelStatus.restype = c_uint
        d.ZCAN_ReadChannelStatus.argtypes = [hp, POINTER(ZCAN_CHANNEL_STATUS)]
        d.ZCAN_GetReceiveNum.restype = c_uint
        d.ZCAN_GetReceiveNum.argtypes = [hp, c_ubyte]
        d.ZCAN_Transmit.restype = c_uint
        d.ZCAN_Transmit.argtypes = [hp, POINTER(ZCAN_Transmit_Data), c_uint]
        d.ZCAN_Receive.restype = c_uint
        d.ZCAN_Receive.argtypes = [hp, POINTER(ZCAN_Receive_Data), c_uint, c_int]
        d.ZCAN_TransmitFD.restype = c_uint
        d.ZCAN_TransmitFD.argtypes = [hp, POINTER(ZCAN_TransmitFD_Data), c_uint]
        d.ZCAN_ReceiveFD.restype = c_uint
        d.ZCAN_ReceiveFD.argtypes = [hp, POINTER(ZCAN_ReceiveFD_Data), c_uint, c_int]
        d.ZCAN_SetValue.restype = c_uint
        d.ZCAN_SetValue.argtypes = [hp, c_char_p, c_void_p]
        d.ZCAN_GetValue.restype = c_void_p
        d.ZCAN_GetValue.argtypes = [hp, c_char_p]

    # -- library / diagnostics -----------------------------------------------------
    def version(self) -> str:
        try:
            v = int(self.dll.ZCAN_GetVersion()) & 0xFFFFFFFF
            return ("V%02x.%02x" if v // 0xFF >= 9 else "V%d.%02x") % (v >> 8, v & 0xFF)
        except AttributeError:
            return self.dll_version

    def sdk_info(self) -> dict:
        return {
            "backend": self.name,
            "dll_path": self.dll_path,
            "dll_version": self.version(),
            "python": sys.version.split()[0],
            "python_bitness": 64 if sys.maxsize > 2 ** 32 else 32,
            "kernel_dlls": probe_kernel_dlls(self.dll_dir),
        }

    # -- device level -----------------------------------------------------------------
    def open_device(self, device_type: int, device_index: int = 0) -> int:
        h = self.dll.ZCAN_OpenDevice(int(device_type), int(device_index), 0)
        if not h:
            raise CanError(f"ZCAN_OpenDevice(type={device_type}, index={device_index}) failed",
                           detail=self._open_hint(device_type))
        self._device_types[int(h)] = int(device_type)
        return int(h)

    def _open_hint(self, device_type: int) -> str:
        hints = []
        k = probe_kernel_dlls(self.dll_dir, [device_type]).get(device_type, {})
        if k.get("error"):
            hints.append(f"kernel DLL {k.get('dll')}: {k['error']}")
            if k.get("hint"):
                hints.append(k["hint"])
        hints.append("device may be absent, already opened by another program (ZCANPRO/CANTest), "
                     "or the driver is not installed")
        return "; ".join(hints)

    def close_device(self, handle: int) -> None:
        r = self.dll.ZCAN_CloseDevice(c_void_p(handle))
        self._device_types.pop(handle, None)
        for ch, dev in list(self._channel_devices.items()):
            if dev == handle:
                del self._channel_devices[ch]
        if r != STATUS_OK:
            raise CanError("ZCAN_CloseDevice failed", r)

    def get_device_info(self, handle: int) -> dict:
        info = ZCAN_DEVICE_INFO()
        r = self.dll.ZCAN_GetDeviceInf(c_void_p(handle), byref(info))
        if r != STATUS_OK:
            raise CanError("ZCAN_GetDeviceInf failed", r)
        d = device_info_dict(info)
        d["online"] = self.is_device_online(handle)
        return d

    def is_device_online(self, handle: int) -> bool:
        # documented: 1 online / 0 offline; treat any non-zero as online
        return int(self.dll.ZCAN_IsDeviceOnLine(c_void_p(handle))) != 0

    def channel_count(self, handle: int) -> int:
        info = ZCAN_DEVICE_INFO()
        if self.dll.ZCAN_GetDeviceInf(c_void_p(handle), byref(info)) == STATUS_OK:
            return int(info.can_Num)
        return 0

    def device_type_of(self, handle: int) -> int:
        return self._device_types.get(handle, 0)

    # properties: the official demo passes every property value as a C string,
    # so "60000000" for <ch>/clock and str(bitrate) for <ch>/baud_rate are correct.
    def set_value(self, handle: int, path: str, value) -> bool:
        if isinstance(value, bytes):
            raw = value + b"\x00"
        else:
            raw = str(int(value) if isinstance(value, bool) else value).encode("ascii") + b"\x00"
        r = self.dll.ZCAN_SetValue(c_void_p(handle), path.encode("ascii"), raw)
        if r != STATUS_OK:
            raise CanError(f"ZCAN_SetValue('{path}') failed", r)
        return True

    def get_value(self, handle: int, path: str) -> Optional[str]:
        p = self.dll.ZCAN_GetValue(c_void_p(handle), path.encode("ascii"))
        if not p:
            return None
        return ctypes.cast(p, c_char_p).value.decode("gbk", "replace")

    # -- channel level ------------------------------------------------------------------
    def init_channel(self, handle: int, can_index: int, cfg: ChannelInitConfig) -> int:
        from .types import (CANFD_DEVICE_TYPES, CLASSIC_TIMING, ETHERNET_STYLE_TYPES,
                            FD_ABIT_TIMING, FD_DBIT_TIMING)
        device_type = self._device_types.get(handle, 4)
        c = ZCAN_CHANNEL_INIT_CONFIG()
        c.can_type = TYPE_CANFD if cfg.canfd else TYPE_CAN
        c.u.can.acc_code = cfg.acc_code & 0xFFFFFFFF
        c.u.can.acc_mask = cfg.acc_mask & 0xFFFFFFFF
        c.u.can.filter = cfg.filter
        c.u.can.mode = cfg.mode_value
        if cfg.canfd:
            if device_type not in CANFD_DEVICE_TYPES:
                raise CanError(f"device type {device_type} does not support CAN FD")
            if cfg.bitrate not in FD_ABIT_TIMING:
                raise CanError(f"bitrate {cfg.bitrate} is not in the FD table {sorted(FD_ABIT_TIMING)}")
            dbt = cfg.data_bitrate or 2000000
            if dbt not in FD_DBIT_TIMING:
                raise CanError(f"data_bitrate {dbt} is not in the FD table {sorted(FD_DBIT_TIMING)}")
            # official USBCANFD initialisation sequence (zlgcan_demo.py)
            self.set_value(handle, f"{can_index}/clock", "60000000")
            self.set_value(handle, f"{can_index}/canfd_standard", "0")
            self.set_value(handle, f"{can_index}/initenal_resistance", "1" if cfg.resistance else "0")
            c.u.canfd.abit_timing = FD_ABIT_TIMING[cfg.bitrate]
            c.u.canfd.dbit_timing = dbt
        else:
            t0, t1 = self._classic_timing(cfg, device_type)
            c.u.can.timing0 = t0
            c.u.can.timing1 = t1
        if device_type in ETHERNET_STYLE_TYPES:
            self.set_value(handle, f"{can_index}/baud_rate", str(cfg.bitrate))
            if cfg.mode == "listen_only":
                self.set_value(handle, f"{can_index}/work_mode", "1")
        ch = self.dll.ZCAN_InitCAN(c_void_p(handle), int(can_index), byref(c))
        if not ch:
            raise CanError("ZCAN_InitCAN failed (check bitrate/timing, or another program using the device)",
                           detail=f"device_type={device_type} can_index={can_index} bitrate={cfg.bitrate} "
                                  f"canfd={cfg.canfd}")
        self._channel_devices[int(ch)] = handle
        return int(ch)

    def _classic_timing(self, cfg: ChannelInitConfig, device_type: int) -> tuple[int, int]:
        from .types import CLASSIC_TIMING, ETHERNET_STYLE_TYPES
        if cfg.timing0 is not None and cfg.timing1 is not None:
            return cfg.timing0 & 0xFF, cfg.timing1 & 0xFF
        if device_type in ETHERNET_STYLE_TYPES:
            return 0, 0
        if cfg.bitrate in CLASSIC_TIMING:
            return CLASSIC_TIMING[cfg.bitrate]
        raise CanError(f"no timing0/timing1 for bitrate {cfg.bitrate}; pass timing0/timing1 explicitly")

    def start_channel(self, ch: int) -> None:
        r = self.dll.ZCAN_StartCAN(c_void_p(ch))
        if r != STATUS_OK:
            raise CanError("ZCAN_StartCAN failed", r)

    def reset_channel(self, ch: int) -> None:
        r = self.dll.ZCAN_ResetCAN(c_void_p(ch))
        if r != STATUS_OK:
            raise CanError("ZCAN_ResetCAN failed", r)

    def close_channel(self, ch: int) -> None:
        """Reset the channel and forget it (matches the demo's channel close path)."""
        try:
            self.dll.ZCAN_ResetCAN(c_void_p(ch))
        finally:
            self._channel_devices.pop(int(ch), None)

    def clear_buffer(self, ch: int) -> None:
        r = self.dll.ZCAN_ClearBuffer(c_void_p(ch))
        if r != STATUS_OK:
            raise CanError("ZCAN_ClearBuffer failed", r)

    def get_receive_num(self, ch: int) -> tuple[int, int]:
        return (int(self.dll.ZCAN_GetReceiveNum(c_void_p(ch), TYPE_CAN)),
                int(self.dll.ZCAN_GetReceiveNum(c_void_p(ch), TYPE_CANFD)))

    def receive(self, ch: int, max_count: int, wait_ms: int, channel: int = 0) -> list[Frame]:
        frames: list[Frame] = []
        n_can, n_fd = self.get_receive_num(ch)
        if n_can:
            cnt = min(n_can, max_count)
            buf = (ZCAN_Receive_Data * cnt)()
            got = int(self.dll.ZCAN_Receive(c_void_p(ch), buf, cnt, int(wait_ms)))
            for i in range(min(got, cnt)):
                frames.append(frame_from_can(buf[i], channel))
        if n_fd and len(frames) < max_count:
            cnt = min(n_fd, max_count - len(frames))
            buf = (ZCAN_ReceiveFD_Data * cnt)()
            got = int(self.dll.ZCAN_ReceiveFD(c_void_p(ch), buf, cnt, int(wait_ms)))
            for i in range(min(got, cnt)):
                frames.append(frame_from_canfd(buf[i], channel))
        return frames

    def transmit(self, ch: int, frames: list[TxFrame], transmit_type: int = 0) -> int:
        classic = [f for f in frames if not f.fd]
        fd = [f for f in frames if f.fd]
        sent = 0
        if classic:
            arr = (ZCAN_Transmit_Data * len(classic))()
            for i, f in enumerate(classic):
                fr = arr[i].frame
                fr.can_id = make_can_id(f.id, f.ext, f.rtr)
                dlc = f.dlc if f.dlc is not None else len(f.data)
                fr.can_dlc = dlc
                for j, b in enumerate(f.data[:8]):
                    fr.data[j] = b
                arr[i].transmit_type = transmit_type
            sent += int(self.dll.ZCAN_Transmit(c_void_p(ch), arr, len(classic)))
        if fd:
            arr = (ZCAN_TransmitFD_Data * len(fd))()
            for i, f in enumerate(fd):
                fr = arr[i].frame
                fr.can_id = make_can_id(f.id, f.ext, f.rtr)
                fr.len = len(f.data)
                fr.flags = (CANFD_BRS if f.brs else 0) | (CANFD_ESI if f.esi else 0)
                for j, b in enumerate(f.data[:64]):
                    fr.data[j] = b
                arr[i].transmit_type = transmit_type
            sent += int(self.dll.ZCAN_TransmitFD(c_void_p(ch), arr, len(fd)))
        return sent

    def channel_status(self, ch: int) -> dict:
        st = ZCAN_CHANNEL_STATUS()
        r = self.dll.ZCAN_ReadChannelStatus(c_void_p(ch), byref(st))
        if r != STATUS_OK:
            raise CanError("ZCAN_ReadChannelStatus failed", r)
        return decode_status(st)

    def channel_err_info(self, ch: int) -> dict:
        err = ZCAN_CHANNEL_ERR_INFO()
        r = self.dll.ZCAN_ReadChannelErrInfo(c_void_p(ch), byref(err))
        if r != STATUS_OK:
            raise CanError("ZCAN_ReadChannelErrInfo failed", r)
        return decode_err_info(err)

    def device_supports_canfd(self, device_type: int) -> bool:
        from .types import CANFD_DEVICE_TYPES
        return device_type in CANFD_DEVICE_TYPES


def load_zlgcan(dll_dir: str) -> ZlgcanLib:
    return ZlgcanLib(dll_dir)
