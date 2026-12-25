"""Shared CAN data model, device-type tables and bitrate tables for ZLG USBCAN.

All numbers here come from the vendor SDK (zlgcan.h, ControlCAN.h, dev_info.json)
shipped with the device.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

# ---- canframe.h flag bits (bit 31..29 of can_id) --------------------------------
CAN_EFF_FLAG = 0x80000000
CAN_RTR_FLAG = 0x40000000
CAN_ERR_FLAG = 0x20000000
CAN_ID_FLAG = 0x1FFFFFFF
CANFD_BRS = 0x01
CANFD_ESI = 0x02


def make_can_id(ident: int, eff: bool = False, rtr: bool = False, err: bool = False) -> int:
    return (ident & CAN_ID_FLAG) | (CAN_EFF_FLAG if eff else 0) | (CAN_RTR_FLAG if rtr else 0) | (CAN_ERR_FLAG if err else 0)


def decode_can_id(can_id: int) -> tuple[int, bool, bool, bool]:
    """Return (id, eff, rtr, err) from a raw can_id with flag bits."""
    return (can_id & CAN_ID_FLAG, bool(can_id & CAN_EFF_FLAG), bool(can_id & CAN_RTR_FLAG), bool(can_id & CAN_ERR_FLAG))


# CAN FD DLC -> payload length (ISO 11898-1)
_FD_LEN = {9: 12, 10: 16, 11: 20, 12: 24, 13: 32, 14: 48, 15: 64}
_LEN_TO_DLC = {v: k for k, v in _FD_LEN.items()}


def dlc_to_len(dlc: int) -> int:
    dlc = max(0, min(15, int(dlc)))
    return _FD_LEN.get(dlc, dlc)


def len_to_dlc(n: int) -> int:
    """On-wire DLC for a payload length (classic frames: 0..8, FD: up to 64)."""
    n = int(n)
    if n <= 8:
        return n
    for dlc, ln in _FD_LEN.items():
        if n <= ln:
            return dlc
    return 15


def parse_data_bytes(data, dlc: Optional[int] = None) -> bytes:
    """Accept 'AA BB 03', 'AABB03', [170,187,3], b'\\xaa\\xbb' and return bytes."""
    if data is None:
        out = b""
    elif isinstance(data, (bytes, bytearray)):
        out = bytes(data)
    elif isinstance(data, str):
        s = data.strip().replace("0x", "").replace(",", " ").replace("-", " ")
        s = re.sub(r"\s+", "", s)
        if len(s) % 2:
            raise ValueError(f"data hex string has odd length: {data!r}")
        try:
            out = bytes.fromhex(s)
        except ValueError as e:
            raise ValueError(f"data is not valid hex: {data!r} ({e})") from e
    elif isinstance(data, (list, tuple)):
        try:
            out = bytes(int(x, 0) if isinstance(x, str) else int(x) for x in data)
        except (TypeError, ValueError) as e:
            raise ValueError(f"data list must contain ints 0..255: {data!r} ({e})") from e
    else:
        raise ValueError(f"unsupported data type: {type(data).__name__}")
    if dlc is not None:
        if dlc < len(out):
            raise ValueError(f"dlc={dlc} is smaller than data length {len(out)}")
        out = out + bytes(dlc - len(out))
    return out


def hexsp(data: bytes) -> str:
    return " ".join(f"{b:02X}" for b in data)


def parse_int(value, name: str = "value", default=None) -> Optional[int]:
    """Parse ints that may arrive as '0x1A0', '416', 416 or '416'."""
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        s = value.strip()
        try:
            return int(s, 0) if s.lower().startswith(("0x", "-0x", "+0x", "0b", "0o")) else int(s, 10)
        except ValueError:
            # allow "0x" prefix missing on hex strings such as "1A0"
            if re.fullmatch(r"[0-9A-Fa-f]+", s) and re.search(r"[A-Fa-f]", s):
                return int(s, 16)
            raise ValueError(f"{name} is not an integer: {value!r}") from None
    raise ValueError(f"{name} must be an integer, got {type(value).__name__}")


# ---- device types (zlgcan.h / ControlCAN.h share the numbering) -----------------
# Names exactly as in zlgcan.h (ZCAN_xxx defines); 0 and 30 are not defined.
DEVICE_TYPES = {
    1: "PCI5121", 2: "PCI9810", 3: "USBCAN1", 4: "USBCAN2", 5: "PCI9820", 6: "CAN232",
    7: "PCI5110", 8: "CANLITE", 9: "ISA9620", 10: "ISA5420", 11: "PC104CAN",
    12: "CANETUDP/CANETE", 13: "DNP9810", 14: "PCI9840", 15: "PC104CAN2", 16: "PCI9820I",
    17: "CANETTCP", 18: "PCIE_9220", 19: "PCI5010U", 20: "USBCAN_E_U", 21: "USBCAN_2E_U",
    22: "PCI5020U", 23: "EG20T_CAN", 24: "PCIE9221", 25: "WIFICAN_TCP", 26: "WIFICAN_UDP",
    27: "PCIe9120", 28: "PCIe9110", 29: "PCIe9140", 31: "USBCAN_4E_U", 32: "CANDTU_200UR",
    33: "CANDTU_MINI", 34: "USBCAN_8E_U", 35: "CANREPLAY", 36: "CANDTU_NET",
    37: "CANDTU_100UR", 38: "PCIE_CANFD_100U", 39: "PCIE_CANFD_200U", 40: "PCIE_CANFD_400U",
    41: "USBCANFD_200U", 42: "USBCANFD_100U", 43: "USBCANFD_MINI", 44: "CANFDCOM_100IE",
    45: "CANSCOPE", 46: "CLOUD", 47: "CANDTU_NET_400", 48: "CANFDNET_TCP", 49: "CANFDNET_UDP",
    50: "CANFDWIFI_TCP", 51: "CANFDWIFI_UDP", 52: "CANFDNET_400U_TCP", 53: "CANFDNET_400U_UDP",
    54: "CANFDBLUE_200U", 55: "CANFDNET_100U_TCP", 56: "CANFDNET_100U_UDP",
    98: "OFFLINE_DEVICE", 99: "VIRTUAL_DEVICE",
}
# Friendly names for the USB boxes an agent is likely to meet
DEVICE_ALIASES = {
    3: "USBCAN-I / USBCAN1 (1x classic CAN, SJA1000 timing0/timing1)",
    4: "USBCAN-II / USBCAN2 / USBCAN-II+ / USBCAN-2A (2x classic CAN, SJA1000 timing0/timing1)",
    20: "USBCAN-E-U (1x classic CAN, baud_rate property)",
    21: "USBCAN-2E-U (2x classic CAN, baud_rate property)",
    31: "USBCAN-4E-U (4x classic CAN)",
    34: "USBCAN-8E-U (8x classic CAN)",
    41: "USBCANFD-200U (2x CAN/CAN FD)",
    42: "USBCANFD-100U (1x CAN/CAN FD)",
    43: "USBCANFD-MINI (1x CAN/CAN FD)",
    35: "CAN-replay virtual device",
    99: "Virtual USBCAN",
}

# device types whose kernel DLL lives in kerneldlls and that are opened locally (probe order)
USB_DEVICE_TYPES = [4, 3, 41, 42, 43, 20, 21, 31, 34, 33, 32, 37, 35, 99]

# Types that are configured with SJA1000 timing0/timing1 (classic CAN only)
CLASSIC_TIMING_DEVICE_TYPES = {3, 4}
# Types that take a numeric baud_rate property (USBCAN-E-U family) before InitCAN
ETHERNET_STYLE_TYPES = {20, 21, 31, 34}
# CAN FD capable types (need abit/dbit timing + clock property)
CANFD_DEVICE_TYPES = {38, 39, 40, 41, 42, 43, 44, 48, 49, 50, 51, 52, 53, 54, 55, 56}

# Official table (dev_info.json): bitrate -> (timing0, timing1) for USBCAN-I/II
CLASSIC_TIMING = {
    50000: (9, 28),
    100000: (4, 28),
    125000: (3, 28),
    250000: (1, 28),
    500000: (0, 28),
    800000: (0, 22),
    1000000: (191, 255),
}

# Official table (dev_info.json) for USBCANFD-*: bitrate -> abit_timing
FD_ABIT_TIMING = {
    50000: 12696558,
    100000: 4307950,
    125000: 4304830,
    250000: 110526,
    500000: 104286,
    800000: 101946,
    1000000: 101166,
}
# data phase bitrate -> dbit_timing
FD_DBIT_TIMING = {
    1000000: 8487694,
    2000000: 4260362,
    4000000: 66058,
    5000000: 66055,
}

ETHERNET_BITRATES = [50000, 100000, 125000, 250000, 500000, 800000, 1000000]

_BITRATE_RE = re.compile(r"^\s*([0-9]*\.?[0-9]+)\s*([kmg]?)", re.I)
_MULT = {"": 1, "k": 1000, "m": 1000000, "g": 1000000000}


def parse_bitrate(value, default: Optional[int] = None) -> Optional[int]:
    """'500k', '1M', '0.5M', 500000, '500000' -> bits/s."""
    if value is None:
        return default
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        bps = int(value)
    else:
        m = _BITRATE_RE.match(str(value))
        if not m:
            raise ValueError(f"cannot parse bitrate {value!r}")
        bps = int(float(m.group(1)) * _MULT[m.group(2).lower()])
    if bps <= 0:
        raise ValueError(f"bitrate must be positive, got {value!r}")
    return bps


def format_bitrate(bps: int) -> str:
    if bps % 1000000 == 0:
        return f"{bps // 1000000}M"
    if bps % 1000 == 0:
        return f"{bps // 1000}k"
    return str(bps)


# ---- data model -------------------------------------------------------------------
@dataclass
class Frame:
    seq: int = 0
    t: float = 0.0                 # host wall clock (s, unix epoch)
    t_dev: Optional[int] = None    # device timestamp (us) when the hardware provides one
    id: int = 0
    ext: bool = False
    rtr: bool = False
    err: bool = False
    fd: bool = False
    brs: bool = False
    esi: bool = False
    dlc: int = 0
    data: bytes = b""
    channel: int = 0
    direction: str = "rx"          # "rx" | "tx"

    @property
    def id_hex(self) -> str:
        return f"0x{self.id:08X}" if self.ext else f"0x{self.id:03X}"

    def id_candump(self) -> str:
        return f"{self.id:08X}" if self.ext else f"{self.id:03X}"

    def to_dict(self) -> dict:
        d = {
            "seq": self.seq,
            "t": round(self.t, 6),
            "id": self.id,
            "id_hex": self.id_hex,
            "ext": self.ext,
            "dlc": self.dlc,
            "data": hexsp(self.data),
        }
        if self.t_dev is not None:
            d["t_dev_us"] = self.t_dev
        if self.rtr:
            d["rtr"] = True
        if self.err:
            d["err"] = True
        if self.fd:
            d["fd"] = True
        if self.brs:
            d["brs"] = True
        if self.esi:
            d["esi"] = True
        if self.direction != "rx":
            d["dir"] = self.direction
        return d

    def to_candump(self) -> str:
        """linux-can-tools candump format: (epoch) channel ID#DATA [R]"""
        s = f"({self.t:.6f}) {self.channel} {self.id_candump()}#"
        if self.rtr:
            s += f"R{self.dlc}"
        else:
            s += hexsp(self.data).replace(" ", "")
        if self.fd and self.brs:
            s += " (fd brs)"
        return s

    @classmethod
    def from_dict(cls, d: dict, seq: int = 0, t: Optional[float] = None, channel: int = 0) -> "Frame":
        ident = parse_int(d.get("id"), "id", 0) or 0
        ext = bool(d.get("ext", False))
        data = parse_data_bytes(d.get("data"))
        if ext and not 0 <= ident <= 0x1FFFFFFF:
            raise ValueError(f"extended id out of range: {ident:#x}")
        if not ext and not 0 <= ident <= 0x7FF:
            raise ValueError(f"standard id out of range: {ident:#x}")
        f = cls(
            seq=seq,
            t=float(d["t"]) if t is None and "t" in d else (time_now() if t is None else t),
            t_dev=d.get("t_dev_us"),
            id=ident,
            ext=ext,
            rtr=bool(d.get("rtr", False)),
            err=bool(d.get("err", False)),
            fd=bool(d.get("fd", False)),
            brs=bool(d.get("brs", False)),
            esi=bool(d.get("esi", False)),
            dlc=int(d.get("dlc", len(data))),
            data=data,
            channel=int(d.get("channel", channel)),
            direction=str(d.get("dir", "rx")),
        )
        if not f.rtr and f.dlc < len(data):
            f.dlc = len(data)
        return f


def time_now() -> float:
    import time
    return time.time()


@dataclass
class ChannelInitConfig:
    """Everything the backends need to bring a channel up."""
    channel: int
    bitrate: int = 500000
    data_bitrate: Optional[int] = None
    canfd: bool = False
    mode: str = "normal"            # normal | listen_only | loopback
    acc_code: int = 0
    acc_mask: int = 0xFFFFFFFF
    filter: int = 0                 # 0 double filter, 1 single filter
    timing0: Optional[int] = None   # override for classic devices
    timing1: Optional[int] = None
    resistance: bool = True         # FD devices: internal 120 ohm termination
    set_baud_property: bool = True  # E-U family: write "baud_rate" property before InitCAN

    @property
    def mode_value(self) -> int:
        return {"normal": 0, "listen_only": 1, "loopback": 2}[self.mode]


@dataclass
class TxFrame:
    id: int
    data: bytes = b""
    ext: bool = False
    rtr: bool = False
    fd: bool = False
    brs: bool = False
    esi: bool = False
    dlc: Optional[int] = None

    def to_frame(self, channel: int = 0, seq: int = 0) -> Frame:
        dlc = len(self.data) if self.dlc is None else self.dlc
        return Frame(seq=seq, t=time_now(), id=self.id, ext=self.ext, rtr=self.rtr, fd=self.fd,
                     brs=self.brs, esi=self.esi, dlc=dlc, data=self.data, channel=channel, direction="tx")

    @classmethod
    def from_dict(cls, d: dict, defaults: Optional[dict] = None) -> "TxFrame":
        defaults = defaults or {}
        ident = parse_int(d.get("id", defaults.get("id")), "id")
        if ident is None:
            raise ValueError("frame needs an 'id'")
        ext = bool(d.get("ext", defaults.get("ext", False)))
        limit = 0x1FFFFFFF if ext else 0x7FF
        if not 0 <= ident <= limit:
            raise ValueError(f"id {ident:#x} out of range for {'extended' if ext else 'standard'} frame")
        rtr = bool(d.get("rtr", defaults.get("rtr", False)))
        data = parse_data_bytes(d.get("data", defaults.get("data", b"")))
        fd = bool(d.get("fd", defaults.get("fd", False)))
        maxlen = 64 if fd else 8
        if len(data) > maxlen:
            raise ValueError(f"data length {len(data)} exceeds {maxlen} bytes ({'CAN FD' if fd else 'classic CAN'})")
        dlc = parse_int(d.get("dlc", defaults.get("dlc")), "dlc")
        if dlc is not None:
            if rtr or fd:
                if dlc < len(data) or dlc > (15 if fd else 8):
                    raise ValueError(f"invalid dlc {dlc}")
            elif dlc < len(data) or dlc > 8:
                raise ValueError(f"invalid dlc {dlc}")
        return cls(id=ident, data=data, ext=ext, rtr=rtr, fd=fd,
                   brs=bool(d.get("brs", defaults.get("brs", False))),
                   esi=bool(d.get("esi", False)), dlc=dlc)
