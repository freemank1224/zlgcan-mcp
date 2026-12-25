"""Diagnose which vendor DLLs load and what they import.

Usage: python probe_dlls.py <dir with zlgcan.dll> [more dirs...]
Tries to LoadLibrary every DLL directly with ctypes and prints the Windows error for failures.
Also dumps the PE import table (DLL names only) with a tiny pure-python parser.
"""
import ctypes
import os
import struct
import sys


def pe_imports(path):
    """Return (imported dll names, delay-loaded dll names) from a PE file."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError as e:
        return [f"<{e}>"], []
    if data[:2] != b"MZ":
        return ["<not PE>"], []
    pe = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe:pe + 4] != b"PE\0\0":
        return ["<bad PE>"], []
    nsec = struct.unpack_from("<H", data, pe + 6)[0]
    opt = pe + 24
    magic = struct.unpack_from("<H", data, opt)[0]
    pe32plus = magic == 0x20B
    dd = opt + (112 if pe32plus else 96)
    imp_rva, imp_sz = struct.unpack_from("<II", data, dd + 8)
    dly_rva, dly_sz = struct.unpack_from("<II", data, dd + 13 * 8)
    # section table
    secs = []
    so = opt + struct.unpack_from("<H", data, pe + 20)[0]
    for i in range(nsec):
        s = so + i * 40
        va, vsz, raw = struct.unpack_from("<II", data, s + 12)[0], struct.unpack_from("<I", data, s + 8)[0], struct.unpack_from("<I", data, s + 20)[0]
        secs.append((va, max(vsz, 1), raw))

    def rva2off(rva):
        for va, sz, raw in secs:
            if va <= rva < va + sz:
                return rva - va + raw
        return None

    def cstr(off):
        end = data.index(b"\0", off)
        return data[off:end].decode("latin1")

    imports, delays = [], []
    if imp_rva:
        off = rva2off(imp_rva)
        while off is not None:
            ilt, _, _, name, iat = struct.unpack_from("<IIIII", data, off)
            if not name:
                break
            imports.append(cstr(rva2off(name)))
            off += 20
    if dly_rva:
        off = rva2off(dly_rva)
        while off is not None:
            attrs, name, _, _, _, _, _ = struct.unpack_from("<IIIIIII", data, off)
            if not name:
                break
            delays.append(cstr(rva2off(name)))
            off += 32
    return imports, delays


def main():
    for d in sys.argv[1:]:
        d = os.path.abspath(d)
        os.add_dll_directory(d)
        os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
        print("=" * 70)
        print("DIR", d)
        for root, _dirs, files in os.walk(d):
            for fn in sorted(files):
                if not fn.lower().endswith(".dll"):
                    continue
                p = os.path.join(root, fn)
                try:
                    ctypes.WinDLL(p)
                    status = "LOAD OK  "
                except OSError as e:
                    status = f"LOAD FAIL {e}"
                try:
                    ctypes.WinDLL(p).FreeLibrary = None  # noqa - keep handle alive is fine
                except Exception:  # noqa: BLE001
                    pass
                imports, delays = pe_imports(p)
                rel = os.path.relpath(p, d)
                print(f"{status} | {rel}")
                if "FAIL" in status or fn.lower() in ("zlgcan.dll", "usbcand.dll", "usbcane_64.dll", "usbc.dll"):
                    print("    imports:", ", ".join(imports) or "-")
                    if delays:
                        print("    delay  :", ", ".join(delays))


if __name__ == "__main__":
    main()
