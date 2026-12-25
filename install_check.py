"""Environment self-check for the ZLG USB-CAN MCP server distribution.

Run on any target machine BEFORE configuring the AI agent:

    python install_check.py              # environment + SDK + kernel DLLs
    python install_check.py --device     # additionally open the real device (READ-ONLY)
    python install_check.py --device-type 42   # probe a specific device type

It never initialises a CAN channel and never transmits.  On success it prints
a ready-to-paste MCP configuration JSON with absolute paths for this machine.
Exit codes: 0 ready, 1 environment problem, 2 SDK problem, 3 device problem.
"""
import argparse
import ctypes
import json
import os
import platform
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

FAIL = []


def section(title):
    print(f"\n=== {title} ===")


def check(cond, ok, bad, hint=""):
    if cond:
        print(f"  [OK]   {ok}")
    else:
        print(f"  [FAIL] {bad}")
        if hint:
            print(f"         fix: {hint}")
        FAIL.append(bad)
    return cond


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--device", action="store_true", help="also open the real device (read-only)")
    ap.add_argument("--device-type", type=int, default=4, help="device type for --device (default 4 = USBCAN-II)")
    ap.add_argument("--device-index", type=int, default=0)
    ap.add_argument("--json", action="store_true", help="print only the MCP config JSON")
    args = ap.parse_args()

    sdk_dir = os.path.join(HERE, "sdk")
    launcher = os.path.join(HERE, "run_server.py")
    on_linux = sys.platform.startswith("linux")

    if not args.json:
        section("1. Python 环境")
        v = sys.version_info
        check(v >= (3, 10), f"Python {v.major}.{v.minor}.{v.micro}",
              f"Python {v.major}.{v.minor}.{v.micro} too old", "install Python 3.10+ (64-bit)")
        bits = struct.calcsize("P") * 8
        check(bits == 64, "64-bit Python", f"{bits}-bit Python",
              "the vendor libraries are 64-bit; use a 64-bit Python (python.org AMD64 "
              "installer on Windows, default python3 on Ubuntu x86-64)")
        check(sys.executable and os.path.isfile(sys.executable), f"interpreter: {sys.executable}",
              "cannot locate python.exe", "use the full path in the agent config, not a store alias")
        if on_linux:
            print("  [INFO] Linux: the zlgcan.dll backend is skipped automatically; the VCI "
                  "backend (sdk/linux/libusbcan.so, pure libusb userspace driver) is used")
        elif platform.system() != "Windows":
            print("  [WARN] neither Windows nor Linux: only the simulated backend will work")

        section("2. SDK 运行库 (sdk/linux)" if on_linux else "2. SDK 运行库 (sdk\\)")
        if on_linux:
            so = os.path.join(sdk_dir, "linux", "libusbcan.so")
            check(os.path.isfile(so), "sdk/linux/libusbcan.so present (x86-64)",
                  "sdk/linux/libusbcan.so missing", "keep the package folder layout intact")
            try:
                ctypes.CDLL("libusb-1.0.so.0")
                print("  [OK]   libusb-1.0 found")
            except OSError:
                print("  [FAIL] libusb-1.0 not found")
                print("         fix: sudo apt-get install libusb-1.0-0")
                FAIL.append("libusb-1.0 missing")
            if os.path.isfile(so):
                try:
                    ctypes.CDLL(so)
                    print("  [OK]   libusbcan.so loads (bitness + libusb OK)")
                except OSError as e:
                    msg = str(e)
                    print(f"  [FAIL] libusbcan.so cannot load: {msg}")
                    if "ELF" in msg:
                        print("         fix: the .so bitness must match the Python "
                              "(64-bit Python + x86-64 libusbcan.so; an x86 build needs a "
                              "32-bit Python via CAN_MCP_LIBUSBCAN)")
                    elif "libusbcan" in msg:
                        print("         fix: export CAN_MCP_LIBUSBCAN=/path/to/libusbcan.so, "
                              "or copy the library to /lib (LD_LIBRARY_PATH)")
                    else:
                        print("         fix: sudo apt-get install libusb-1.0-0")
                    FAIL.append("libusbcan.so load failed")
            rules = "/etc/udev/rules.d/50-usbcan.rules"
            if os.path.isfile(rules):
                print("  [OK]   udev rule present (/etc/udev/rules.d/50-usbcan.rules)")
            else:
                print("  [WARN] udev rule missing (/etc/udev/rules.d/50-usbcan.rules) — "
                      "without it only root can open the device")
                print("         fix: sudo cp sdk/linux/50-usbcan.rules /etc/udev/rules.d/ && "
                      "sudo udevadm control --reload  then replug the adapter")
        else:
            check(os.path.isfile(os.path.join(sdk_dir, "zlgcan.dll")),
                  "sdk\\zlgcan.dll present", "sdk\\zlgcan.dll missing",
                  "the sdk\\ folder must be shipped next to run_server.py")
            check(os.path.isdir(os.path.join(sdk_dir, "kerneldlls")),
                  "sdk\\kerneldlls\\ present", "sdk\\kerneldlls\\ missing",
                  "kernel DLLs + dll_cfg.ini must ship with the package")
        check(os.path.isfile(launcher), f"launcher: {launcher}", "run_server.py missing")

    # backend load (zlgcan -> controlcan -> simulated), exactly like the server does
    from can_mcp.server import build_backend
    try:
        backend = build_backend("auto", sdk_dir)
    except SystemExit as e:
        print(f"\n  [FAIL] no backend could be loaded: {e}")
        print("         fix: install 'Microsoft Visual C++ 2008 SP1 Redistributable"
              " Package (x64)' or use --sim")
        return 2
    if not args.json:
        section("3. 后端")
        print(f"  [OK]   backend = {backend.name}"
              + (" (SIMULATED fallback — hardware backend failed to load on this machine)"
                 if backend.name == "simulated" else ""))
        if backend.name == "simulated" and getattr(backend, "fallback_reason", None):
            print("         reason: " + backend.fallback_reason)
            if "14001" in backend.fallback_reason:
                print("         fix: run  winget install Microsoft.VCRedist.2008.x64   "
                      "(or download 'Microsoft Visual C++ 2008 SP1 Redistributable Package "
                      "(x64)' from Microsoft), then re-run this check")
            if on_linux and ("libusb" in backend.fallback_reason or "libusbcan" in backend.fallback_reason):
                print("         fix: sudo apt-get install libusb-1.0-0  then re-run this check")
        try:
            info = backend.sdk_info()
            kernels = info.get("kernel_dlls") or {}
            for dt in (3, 4, 41, 42, 43):
                k = kernels.get(dt)
                if k:
                    state = "loadable" if k.get("loadable") else "NOT loadable"
                    extra = "" if k.get("loadable") else f"  ({str(k.get('error'))[:60]})"
                    print(f"         device type {dt}: {k.get('dll')}  {state}{extra}")
        except Exception as e:  # noqa: BLE001
            print(f"  [WARN] sdk_info diagnostics failed: {e}")

    exit_code = 0
    if args.device:
        section("4. 真机（只读探测：open → info → close，不建通道、不发送）")
        if backend.name == "simulated":
            print("  [FAIL] hardware backend unavailable; cannot probe a real device")
            FAIL.append("device probe: no hardware backend")
            exit_code = 3
        else:
            if on_linux:
                enumerated = False
                try:
                    for dev in os.listdir("/sys/bus/usb/devices"):
                        try:
                            with open(os.path.join("/sys/bus/usb/devices", dev,
                                                   "idVendor")) as f:
                                if f.read().strip() == "0471":
                                    enumerated = True
                                    break
                        except OSError:
                            continue
                except OSError:
                    pass
                print("  [INFO] USBCAN enumerated on USB (VID 0471): "
                      + ("yes" if enumerated else "NO — is the adapter plugged in?"))
            try:
                h = backend.open_device(args.device_type, args.device_index)
                d = backend.get_device_info(h)
                backend.close_device(h)
                print(f"  [OK]   device type {args.device_type} opened: "
                      f"{d.get('hardware_type')} serial={d.get('serial_number')} "
                      f"fw={d.get('firmware_version')} channels={d.get('channel_count')} "
                      f"online={d.get('online')}")
            except Exception as e:  # noqa: BLE001
                print(f"  [FAIL] device type {args.device_type}: {e}")
                if on_linux:
                    print("         fix: 1) lsusb | grep 0471:1200   (device enumerated?)")
                    print("              2) sudo apt-get install libusb-1.0-0")
                    print("              3) give the device node read/write access — create "
                          "/etc/udev/rules.d/50-usbcan.rules with:")
                    print('                 SUBSYSTEMS=="usb", ATTRS{idVendor}=="0471", '
                          'ATTRS{idProduct}=="1200", MODE="0666"')
                    print("              4) sudo udevadm control --reload  then replug the device")
                else:
                    print("         fix: plug the device in, close ZCANPRO/CANTest, "
                          "install the vendor driver, install the VC++ 2008 runtime")
                exit_code = 3

    if args.json:
        cfg = {"mcpServers": {"zlg-can": {
            "command": sys.executable,
            "args": ["-I", launcher, "--dll-dir", sdk_dir],
        }}}
        print(json.dumps(cfg, indent=2))
        return 0

    section("5. AI Agent 配置（把下面 JSON 合并进你的 MCP 配置文件）")
    cfg = {"mcpServers": {"zlg-can": {
        "command": sys.executable,
        "args": ["-I", launcher, "--dll-dir", sdk_dir],
    }}}
    print(json.dumps(cfg, indent=2))
    if backend.name == "simulated":
        print('\n  (hardware backend unavailable here — add ", "--sim" to "args" for a '
              "demo without hardware)")

    print("\n" + ("=" * 60))
    if FAIL:
        print(f"RESULT: {len(FAIL)} problem(s) found:")
        for f in FAIL:
            print("  - " + f)
        return max(exit_code, 1)
    print("RESULT: READY — paste the config above into your MCP client and restart it.")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
