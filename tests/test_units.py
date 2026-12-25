"""Unit tests for the pure-python parts (types, CRC, analysis, log IO, MCP framing).

Run:  python tests/test_units.py
"""
import ctypes
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from can_mcp.types import (Frame, TxFrame, ChannelInitConfig, decode_can_id, make_can_id,
                           parse_bitrate, parse_data_bytes, parse_int, dlc_to_len, len_to_dlc)
from can_mcp.simulated import crc8_j1850
from can_mcp.analysis import analyze_frames, load_frames, save_log
from can_mcp.mcp_server import McpServer
from can_mcp.controlcan import LIB_FILE, VCI_CAN_OBJ, frame_from_obj

failures = []


def check(cond, label):
    if cond:
        print(f"  ok  {label}")
    else:
        failures.append(label)
        print(f"FAIL  {label}")


def main():
    # id flags
    raw = make_can_id(0x1A0, eff=True)
    ident, eff, rtr, err = decode_can_id(raw)
    check(raw == 0x800001A0 and ident == 0x1A0 and eff and not rtr and not err, "make/decode_can_id flags")
    check(decode_can_id(0x7FF) == (0x7FF, False, False, False), "standard id decode")

    # dlc / len tables
    check(dlc_to_len(9) == 12 and dlc_to_len(15) == 64 and dlc_to_len(8) == 8, "dlc_to_len FD table")
    check(len_to_dlc(12) == 9 and len_to_dlc(64) == 15 and len_to_dlc(5) == 5, "len_to_dlc")
    check(len_to_dlc(10) == 9 and len_to_dlc(20) == 11, "len_to_dlc rounds up")

    # data parsing
    check(parse_data_bytes("AA BB 03") == b"\xaa\xbb\x03", "parse hex string spaced")
    check(parse_data_bytes("AABB03") == b"\xaa\xbb\x03", "parse hex string packed")
    check(parse_data_bytes([1, "0x2", 3]) == b"\x01\x02\x03", "parse mixed list")
    check(parse_data_bytes("AA", dlc=4) == b"\xaa\x00\x00\x00", "pad to dlc")
    for bad in ("AA B", [300], "XYZ"):
        try:
            parse_data_bytes(bad)
            check(False, f"reject bad data {bad!r}")
        except ValueError:
            check(True, f"reject bad data {bad!r}")

    # int / bitrate parsing
    check(parse_int("0x1A0", "x") == 0x1A0 and parse_int("416") == 416, "parse_int hex/dec")
    check(parse_int("1A0", "x") == 0x1A0, "parse_int bare hex with letters")
    check(parse_bitrate("500k") == 500000 and parse_bitrate("1M") == 1000000
          and parse_bitrate(250000) == 250000 and parse_bitrate("0.5M") == 500000, "parse_bitrate")
    check(ChannelInitConfig(channel=0, mode="listen_only").mode_value == 1, "mode_value")

    # TxFrame validation
    try:
        TxFrame.from_dict({"id": "0x800"})
        check(False, "TxFrame std id range")
    except ValueError:
        check(True, "TxFrame std id range")
    try:
        TxFrame.from_dict({"id": 1, "data": list(range(9))})
        check(False, "TxFrame >8 bytes classic")
    except ValueError:
        check(True, "TxFrame >8 bytes classic")
    tx = TxFrame.from_dict({"id": "0x1A0", "ext": True, "data": "0102030405060708"})
    check(tx.ext and len(tx.data) == 8, "TxFrame ext frame ok")

    # CRC8 SAE-J1850 (check value 0x4B per crccalc)
    check(crc8_j1850(b"123456789") == 0x4B, "CRC8 J1850 check value 0x4B")

    # analysis on synthetic traffic
    frames = []
    for i in range(30):
        payload = bytearray(8)
        payload[0] = i & 0xFF
        payload[1:3] = (1000 + i).to_bytes(2, "little")
        payload[7] = crc8_j1850(payload[:7])
        frames.append(Frame(seq=i + 1, t=i * 0.05, id=0x1A0, ext=True, dlc=8,
                            data=bytes(payload)))
    res = analyze_frames(frames)
    e = res["ids"][0]
    check(res["unique_ids"] == 1 and e["count"] == 30, "analyze count/ids")
    check(abs(e["mean_period_ms"] - 50) < 0.1, f"mean period {e['mean_period_ms']}")
    check(0 in (e["rolling_counters"] or []), "counter in byte0")
    check(e["crc_candidates"] and e["crc_candidates"][0]["crc_candidate_byte"] == 7,
          "CRC candidate in byte7")

    # log round trip (all formats)
    tmpdir = tempfile.mkdtemp(prefix="canmcp_unit_")
    for fmt, ext in (("candump", ".log"), ("csv", ".csv"), ("json", ".json")):
        path = os.path.join(tmpdir, "test" + ext)
        save_log(frames, path, fmt)
        back = load_frames(path)
        check(len(back) == 30 and back[0].id == 0x1A0 and bytes(back[0].data) == bytes(frames[0].data),
              f"{fmt} round-trip")
    bad = os.path.join(tmpdir, "bad.log")
    with open(bad, "w") as fh:
        fh.write("garbage line\n")
    try:
        load_frames(bad)
        check(False, "bad candump line raises")
    except ValueError:
        check(True, "bad candump line raises")

    # VCI_* backend structs — vendor ControlCAN.h (Windows x64/x86/demos) == Linux controlcan.h
    o = VCI_CAN_OBJ()
    o.ID, o.TimeStamp, o.TimeFlag, o.SendType = 0x800001A0, 0x12345678, 1, 2
    o.RemoteFlag, o.ExternFlag, o.DataLen = 0, 1, 3
    o.Data[0], o.Data[1], o.Data[2] = 0xAA, 0xBB, 0xCC
    fr = frame_from_obj(o)
    check(fr.id == 0x1A0 and fr.ext and not fr.rtr and fr.dlc == 3
          and fr.data == b"\xaa\xbb\xcc", "VCI_CAN_OBJ -> Frame decode (field offsets)")
    check((VCI_CAN_OBJ.TimeFlag.offset, VCI_CAN_OBJ.SendType.offset,
           VCI_CAN_OBJ.RemoteFlag.offset, VCI_CAN_OBJ.ExternFlag.offset,
           VCI_CAN_OBJ.DataLen.offset, VCI_CAN_OBJ.Data.offset) == (8, 9, 10, 11, 12, 13),
          "VCI_CAN_OBJ offsets match vendor header (TimeFlag/SendType present)")
    check(ctypes.sizeof(VCI_CAN_OBJ) == 24, "VCI_CAN_OBJ size 24")
    check(LIB_FILE == ("ControlCAN.dll" if sys.platform == "win32" else "libusbcan.so"),
          f"LIB_FILE per platform ({LIB_FILE})")

    # MCP framing
    tools = [{"name": "t", "description": "d", "inputSchema": {"type": "object", "properties": {}},
              "impl": lambda args: {"echo": parse_data_bytes(args["frames"][0]["data"]).hex()}}]
    s = McpServer(tools)
    r = s.handle_line('{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}')
    check(r["result"]["protocolVersion"].startswith("20"), "initialize version echoed")
    r = s.handle_line("not json")
    check(r["error"]["code"] == -32700, "parse error code")
    r = s.handle_line('{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"t","arguments":{"frames":[{"id":"0x1","data":"0102"}]}}}')
    check(r["result"]["structuredContent"] == {"echo": "0102"}, "tools/call dispatch")
    r = s.handle_line('{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"t","arguments":{"frames":[{"id":"0x1","data":"ZZ"}]}}}')
    check(r["result"]["isError"] is True, "tool arg error -> isError")
    r = s.handle_line('{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"x","arguments":{}}}')
    check(r["error"]["code"] == -32602, "unknown tool code")
    check(s.handle_line('{"jsonrpc":"2.0","method":"notifications/initialized"}') is None,
          "notification -> no reply")

    print()
    if failures:
        print(f"{len(failures)} FAILURES:", *failures, sep="\n  - ")
        return 1
    print("UNITS: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
