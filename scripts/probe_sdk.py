"""One-off SDK probe: verify the vendor DLLs load and the attached device answers.

Usage: python probe_sdk.py <dir containing zlgcan.dll> [--chdir]

Only opens the device, reads its info and closes it again. Nothing is
initialised on the CAN side, so no bus traffic is generated.
"""
import ctypes
import os
import sys
from ctypes import c_uint, c_ushort, c_ubyte, c_int, c_char, Structure, byref

ZCAN_DEVICE_TYPES = {
    3: "USBCAN-I", 4: "USBCAN-II/II+/2A", 20: "USBCAN-E-U", 21: "USBCAN-2E-U",
    31: "USBCAN-4E-U", 41: "USBCANFD-200U", 42: "USBCANFD-100U", 43: "USBCANFD-MINI",
}


class ZCAN_DEVICE_INFO(Structure):
    _fields_ = [("hw_Version", c_ushort), ("fw_Version", c_ushort), ("dr_Version", c_ushort),
                ("in_Version", c_ushort), ("irq_Num", c_ushort), ("can_Num", c_ubyte),
                ("str_Serial_Num", c_ubyte * 20), ("str_hw_Type", c_ubyte * 40),
                ("reserved", c_ushort * 4)]


def ver(v):
    return ("V%02x.%02x" if v // 0xFF >= 9 else "V%d.%02x") % (v // 0xFF, v & 0xFF)


def cstr(buf):
    out = bytearray()
    for b in buf:
        if b == 0:
            break
        out.append(b)
    return out.decode("gbk", "replace")


def probe_zlgcan(dll_dir):
    print("== zlgcan.dll ==")
    dll = ctypes.WinDLL(os.path.join(dll_dir, "zlgcan.dll"))
    dll.ZCAN_OpenDevice.restype = ctypes.c_void_p
    dll.ZCAN_OpenDevice.argtypes = [c_uint, c_uint, c_uint]
    dll.ZCAN_CloseDevice.restype = c_uint
    dll.ZCAN_CloseDevice.argtypes = [ctypes.c_void_p]
    dll.ZCAN_GetDeviceInf.restype = c_uint
    dll.ZCAN_GetDeviceInf.argtypes = [ctypes.c_void_p, ctypes.POINTER(ZCAN_DEVICE_INFO)]
    dll.ZCAN_IsDeviceOnLine.restype = c_uint
    dll.ZCAN_IsDeviceOnLine.argtypes = [ctypes.c_void_p]
    for dt in (4, 3):
        h = dll.ZCAN_OpenDevice(dt, 0, 0) or 0
        print(f"ZCAN_OpenDevice({dt} {ZCAN_DEVICE_TYPES[dt]}, 0) -> handle={h:#x}")
        if h:
            info = ZCAN_DEVICE_INFO()
            ok = dll.ZCAN_GetDeviceInf(h, byref(info))
            print(f"  GetDeviceInf={ok} hw={ver(info.hw_Version)} fw={ver(info.fw_Version)} "
                  f"dr={ver(info.dr_Version)} in={ver(info.in_Version)} irq={info.irq_Num} "
                  f"can_Num={info.can_Num} serial={cstr(info.str_Serial_Num)!r} "
                  f"hw_Type={cstr(info.str_hw_Type)!r}")
            print(f"  IsDeviceOnLine={dll.ZCAN_IsDeviceOnLine(h)}")
            print(f"  CloseDevice={dll.ZCAN_CloseDevice(h)}")
            break
    # probe other indices to see how a missing device is reported
    h = dll.ZCAN_OpenDevice(41, 0, 0) or 0
    print(f"ZCAN_OpenDevice(41 USBCANFD-200U, 0) -> handle={h:#x} (expected 0: not present)")
    if h:
        dll.ZCAN_CloseDevice(h)


def probe_controlcan(dll_dir):
    print("== ControlCAN.dll ==")
    dll = ctypes.WinDLL(os.path.join(dll_dir, "ControlCAN.dll"))
    dll.VCI_OpenDevice.restype = ctypes.c_ulong
    dll.VCI_OpenDevice.argtypes = [c_uint, c_uint, c_uint]
    dll.VCI_CloseDevice.restype = c_uint
    dll.VCI_CloseDevice.argtypes = [c_uint, c_uint]
    dll.VCI_ReadBoardInfo.restype = c_uint
    dll.VCI_ReadBoardInfo.argtypes = [c_uint, c_uint, ctypes.POINTER(ZCAN_DEVICE_INFO)]
    for dt in (4, 3):
        r = dll.VCI_OpenDevice(dt, 0, 0)
        print(f"VCI_OpenDevice({dt}, 0) -> {r}")
        if r == 1:
            info = ZCAN_DEVICE_INFO()
            r2 = dll.VCI_ReadBoardInfo(dt, 0, byref(info))
            print(f"  ReadBoardInfo={r2} hw={ver(info.hw_Version)} fw={ver(info.fw_Version)} "
                  f"can_Num={info.can_Num} serial={cstr(info.str_Serial_Num)!r} "
                  f"hw_Type={cstr(info.str_hw_Type)!r}")
            print(f"  CloseDevice={dll.VCI_CloseDevice(dt, 0)}")
            break


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    zlg_dir = os.path.abspath(sys.argv[1])
    vci_dir = os.path.abspath(sys.argv[2]) if len(sys.argv) > 2 and not sys.argv[2].startswith("--") else None
    use_chdir = "--chdir" in sys.argv
    for d in (zlg_dir, vci_dir):
        if d:
            os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
            os.add_dll_directory(d)
    if use_chdir:
        os.chdir(zlg_dir)
    print("python", sys.version.split()[0], "64bit" if sys.maxsize > 2**32 else "32bit",
          "cwd=", os.getcwd())
    try:
        probe_zlgcan(zlg_dir)
    except Exception as e:  # noqa: BLE001 - probe script, we want to see everything
        print("zlgcan probe failed:", type(e).__name__, e)
    if vci_dir:
        try:
            probe_controlcan(vci_dir)
        except Exception as e:  # noqa: BLE001
            print("controlcan probe failed:", type(e).__name__, e)


if __name__ == "__main__":
    main()
