"""Reverse-engineering helpers for captured CAN traffic.

Everything here works on plain :class:`can_mcp.types.Frame` lists, so the same
functions run on live captures and on loaded log files.

Heuristics implemented:
  * per-ID statistics: count, mean/min/max period, standard deviation, Hz
  * per-byte change masks: which bits ever change, how many distinct values
  * rolling-counter detection: strict +1 (mod 256 or mod 16) sequences
  * CRC candidate detection: CRC-8 (SAE J1850 / standard / Maxim) over the
    remaining bytes with common start/end rules
  * ASCII payload detection, UDS/diagnostic and multiplexer hints
"""
from __future__ import annotations

import csv
import json
import math
import os
import re
import statistics
import time
from typing import Optional

from .simulated import crc8_j1850
from .types import Frame, parse_data_bytes, parse_int, hexsp


# ---- CRC-8 candidates ------------------------------------------------------------
def crc8_std(data: bytes, poly: int = 0x07, init: int = 0x00, xorout: int = 0x00) -> int:
    crc = init
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc << 1) ^ poly) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc ^ xorout


def _crc8_refl(data: bytes, poly_refl: int, init: int, xorout: int) -> int:
    crc = init
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ poly_refl if crc & 0x01 else crc >> 1
    return crc ^ xorout


CRC8_VARIANTS = [
    ("CRC8_SAE_J1850(poly=0x1D,init=0xFF,xor=0xFF)", crc8_j1850),
    ("CRC8(poly=0x07,init=0x00,xor=0x00)", lambda d: crc8_std(d, 0x07, 0x00, 0x00)),
    ("CRC8(poly=0x07,init=0xFF,xor=0x00)", lambda d: crc8_std(d, 0x07, 0xFF, 0x00)),
    ("CRC8_MAXIM(poly=0x31 reflected,init=0x00,xor=0x00)", lambda d: _crc8_refl(d, 0x8C, 0x00, 0x00)),
    ("CRC8_MAXIM(poly=0x31 reflected,init=0xFF,xor=0xFF)", lambda d: _crc8_refl(d, 0x8C, 0xFF, 0xFF)),
    ("CRC8(poly=0x2F,init=0xFF,xor=0xFF)", lambda d: crc8_std(d, 0x2F, 0xFF, 0xFF)),
]


# ---- payload-level hints ---------------------------------------------------------
_ASCII_RE = re.compile(r"^[\x20-\x7E]+$")


def _byte_table(vals: list[int]) -> dict:
    if not vals:
        return {"changed_bits": 0, "distinct": 0}
    changed = 0
    for bit in range(8):
        if len({v & (1 << bit) for v in vals}) > 1:
            changed += 1
    return {"changed_bits": changed, "distinct": len(set(vals)),
            "min": min(vals), "max": max(vals),
            "last": vals[-1], "values_sample": sorted(set(vals))[:16]}


def _counter_check(vals: list[int], modulus: int) -> Optional[dict]:
    """True rolling counter: whenever the value changes it must be exactly +1 mod m."""
    prev = None
    misses = wraps = 0
    steps = 0
    for v in vals:
        if prev is not None and v != prev:
            expect = (prev + 1) % modulus
            if v == expect:
                steps += 1
            elif (prev + 1) % modulus == v % modulus:
                steps += 1
            elif v == prev % modulus:      # repeated frame, not a change
                pass
            else:
                misses += 1
            if v < prev:
                wraps += 1
        prev = v
    if steps and misses == 0 and (steps + wraps) > 0:
        return {"counter_byte": True, "modulus": modulus, "wraps": wraps, "steps": steps,
                "last": vals[-1] if vals else None}
    return None


def _crc_check(payloads: list[bytes], pos: int) -> Optional[dict]:
    """Does payload[pos] look like a CRC-8 over the remaining (other) bytes?"""
    if len(payloads) < 6 or pos >= len(payloads[0]):
        return None
    others = [i for i in range(len(payloads[0])) if i != pos]
    best = None
    for name, fn in CRC8_VARIANTS:
        matches = 0
        for p in payloads:
            try:
                if p[pos] == fn(bytes(p[i] for i in others)):
                    matches += 1
            except IndexError:
                break
        ratio = matches / len(payloads)
        if ratio >= 0.9 and (best is None or ratio > best["match_ratio"]):
            best = {"crc_candidate_byte": pos, "crc_variant": name,
                    "crc_over": "all other bytes (ascending)",
                    "match_ratio": round(ratio, 4), "matches": matches, "of": len(payloads)}
    return best


def _uds_hint(p: bytes) -> Optional[str]:
    if len(p) >= 4 and p[0] == 0x02 and 0x10 <= p[1] <= 0x3F and p[1] in (0x10, 0x11, 0x22, 0x2E, 0x3E, 0x01):
        return "UDS request layout (PCI=02, SID=0x%02X)" % p[1]
    if len(p) >= 3 and p[0] == 0x03 and p[1] in (0x41, 0x50, 0x62, 0x7E, 0x7F):
        return "UDS positive response layout (SID=0x%02X)" % p[1]
    return None


def analyze_frames(frames: list[Frame], top: int = 64) -> dict:
    by_id: dict[tuple[int, bool], list[Frame]] = {}
    for f in frames:
        if f.err:
            continue
        by_id.setdefault((f.id, f.ext), []).append(f)
    ids = []
    for (ident, ext), fl in sorted(by_id.items(), key=lambda kv: -len(kv[1]))[:top]:
        ts = [f.t for f in fl]
        periods = [b - a for a, b in zip(ts, ts[1:]) if b > a]
        entry: dict = {
            "id": ident,
            "id_hex": f"0x{ident:08X}" if ext else f"0x{ident:03X}",
            "ext": ext,
            "count": len(fl),
            "first_t": round(ts[0], 6),
            "last_t": round(ts[-1], 6),
            "mean_period_ms": round(statistics.mean(periods) * 1000, 3) if periods else None,
            "min_period_ms": round(min(periods) * 1000, 3) if periods else None,
            "max_period_ms": round(max(periods) * 1000, 3) if periods else None,
            "period_stddev_ms": round(statistics.stdev(periods) * 1000, 3) if len(periods) > 1 else None,
            "mean_hz": round(1.0 / statistics.mean(periods), 2) if periods and statistics.mean(periods) > 0 else None,
        }
        dlc = max(f.dlc for f in fl)
        entry["dlc"] = dlc
        entry["rtr_only"] = all(f.rtr for f in fl)
        if any(f.fd for f in fl):
            entry["canfd"] = True
            entry["brs_ratio"] = round(sum(1 for f in fl if f.brs) / len(fl), 3)
        if not entry["rtr_only"]:
            payloads = [bytes(f.data[:f.dlc]) for f in fl if not f.rtr and f.dlc]
            width = max(len(p) for p in payloads) if payloads else 0
            cols = []
            counters, crcs = [], []
            for pos in range(width):
                vals = [p[pos] for p in payloads if pos < len(p)]
                tbl = _byte_table(vals)
                tbl["byte"] = pos
                cnt = _counter_check(vals, 256) or _counter_check(vals, 16)
                if cnt:
                    tbl["counter"] = cnt
                    counters.append(pos)
                if vals and _ASCII_RE.match(bytes(vals).decode("latin1")):
                    tbl["ascii"] = True
                cols.append(tbl)
                c = _crc_check(payloads, pos)
                if c:
                    crcs.append(c)
            entry["bytes"] = cols
            entry["changed_byte_positions"] = [c["byte"] for c in cols if c["distinct"] > 1]
            entry["static_byte_positions"] = [c["byte"] for c in cols if c["distinct"] == 1]
            if counters:
                entry["rolling_counters"] = counters
            if crcs:
                entry["crc_candidates"] = crcs
            hints = []
            for p in payloads[-20:]:
                h = _uds_hint(p)
                if h and h not in hints:
                    hints.append(h)
            # multiplexer hint: first byte takes few distinct small values, rest follows it
            if payloads and width >= 3:
                mux_vals = sorted({p[0] for p in payloads})
                if 2 <= len(mux_vals) <= 8 and mux_vals == list(range(mux_vals[0], mux_vals[0] + len(mux_vals))):
                    per_mux = {v: len([p for p in payloads if p[0] == v]) for v in mux_vals}
                    lens = {tuple(sorted({len(p) for p in payloads if p[0] == v})) for v in mux_vals}
                    hints.append(f"possible multiplexer in byte0: values {mux_vals}, counts {per_mux}"
                                 + (", varying payload lengths" if len(lens) > 1 else ""))
            if hints:
                entry["hints"] = hints
            if payloads:
                entry["last_payload_hex"] = hexsp(payloads[-1])
        ids.append(entry)
    total = len([f for f in frames if not f.err])
    dur = (frames[-1].t - frames[0].t) if len(frames) > 1 and frames[-1].t > frames[0].t else 0.0
    return {"analyzed_frames": total,
            "error_frames": len([f for f in frames if f.err]),
            "unique_ids": len(by_id),
            "duration_s": round(dur, 3),
            "mean_busload_frames_per_s": round(total / dur, 1) if dur > 0 else None,
            "ids": ids}


# ---- log IO ----------------------------------------------------------------------
def save_log(frames: list[Frame], path: str, fmt: str = "auto") -> dict:
    if fmt == "auto":
        ext = os.path.splitext(path)[1].lower()
        fmt = {".log": "candump", ".csv": "csv"}.get(ext, "json")
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    if fmt == "candump":
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            for f in frames:
                fh.write(f.to_candump() + "\n")
    elif fmt == "csv":
        with open(path, "w", encoding="utf-8", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["seq", "t", "id", "ext", "rtr", "fd", "brs", "dlc", "data_hex",
                        "channel", "dir", "t_dev_us"])
            for f in frames:
                w.writerow([f.seq, f"{f.t:.6f}", f"0x{f.id:X}" if f.ext else f"0x{f.id:03X}",
                            int(f.ext), int(f.rtr), int(f.fd), int(f.brs), f.dlc,
                            f.data.hex().upper(), f.channel, f.direction,
                            "" if f.t_dev is None else f.t_dev])
    elif fmt == "json":
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            json.dump({"saved_at": time.time(), "format_version": 1,
                       "count": len(frames),
                       "frames": [f.to_dict() for f in frames]}, fh, indent=1)
    else:
        raise ValueError(f"unsupported log format {fmt!r} (candump|csv|json)")
    return {"path": os.path.abspath(path), "format": fmt, "frames": len(frames),
            "bytes": os.path.getsize(path)}


_CANDUMP_RE = re.compile(
    r"^\((?P<t>[0-9.]+)\)\s+(?P<ch>\S+)\s+(?P<id>[0-9A-Fa-f]+)#(?P<payload>.+)$")


def load_frames(path: str, fmt: str = "auto") -> list[Frame]:
    """Parse a candump/.log, .csv or .json frame log into Frames (raises ValueError)."""
    if fmt == "auto":
        ext = os.path.splitext(path)[1].lower()
        fmt = {".log": "candump", ".csv": "csv", ".json": "json"}.get(ext, None)
        if fmt is None:
            with open(path, "rb") as fh:
                head = fh.read(64)
            fmt = "json" if head.lstrip()[:1] in (b"{", b"[") else "candump"
    frames: list[Frame] = []
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        if fmt == "candump":
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                m = _CANDUMP_RE.match(line)
                if not m:
                    raise ValueError(f"candump line not understood: {line[:120]!r}")
                payload = m.group("payload")
                rtr = False
                data = b""
                ident = int(m.group("id"), 16)
                ext = len(m.group("id")) > 3
                if payload.upper().startswith("R"):
                    rtr = True
                    dlc = parse_int(payload[1:].split("#")[0], "dlc", 0) or 0
                else:
                    data = parse_data_bytes(payload)
                    dlc = len(data)
                frames.append(Frame(t=float(m.group("t")), id=ident, ext=ext, rtr=rtr, dlc=dlc,
                                    data=data, channel=parse_int(m.group("ch"), "ch", 0) or 0,
                                    direction="rx"))
        elif fmt == "csv":
            reader = csv.DictReader(fh)
            for row in reader:
                ident = parse_int(row.get("id") or None, "id", 0) or 0
                data = parse_data_bytes(row.get("data_hex") or "")
                frames.append(Frame(t=float(row.get("t") or 0), id=ident,
                                    ext=bool(parse_int(row.get("ext") or None, "ext", 0)),
                                    rtr=bool(parse_int(row.get("rtr") or None, "rtr", 0)),
                                    fd=bool(parse_int(row.get("fd") or None, "fd", 0)),
                                    brs=bool(parse_int(row.get("brs") or None, "brs", 0)),
                                    dlc=parse_int(row.get("dlc") or None, "dlc", len(data)) or len(data),
                                    data=data,
                                    channel=parse_int(row.get("channel") or None, "channel", 0) or 0,
                                    direction=row.get("dir") or "rx",
                                    t_dev=parse_int(row.get("t_dev_us") or None, "t_dev_us")))
        elif fmt == "json":
            obj = json.load(fh)
            rows = obj.get("frames", obj) if isinstance(obj, dict) else obj
            for i, d in enumerate(rows):
                frames.append(Frame.from_dict(d, seq=parse_int(d.get("seq"), "seq", i) or i))
        else:
            raise ValueError(f"unsupported log format {fmt!r}")
    for i, f in enumerate(frames):
        f.seq = i + 1
    return frames


def load_log(path: str, fmt: str = "auto") -> dict:
    frames = load_frames(path, fmt)
    return {"path": os.path.abspath(path), "format": fmt, "frames": len(frames),
            "unique_ids": len({(f.id, f.ext) for f in frames})}
