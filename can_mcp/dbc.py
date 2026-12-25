"""Optional DBC support (uses ``cantools`` when installed).

``can_dbc_load`` parses a .dbc file and keeps it in a registry under a numeric
dbc_id; ``can_dbc_decode``/``can_dbc_encode`` and ``can_dbc_messages`` operate
on that id.  cantools is imported lazily so the server works without it.
"""
from __future__ import annotations

import binascii
import os
import threading
from typing import Optional

from .types import Frame, TxFrame, parse_data_bytes, hexsp

try:  # keep the whole module importable without cantools
    import cantools  # type: ignore
    _CANTOOLS_ERR: Optional[str] = None
except Exception as e:  # noqa: BLE001 - optional dependency
    cantools = None
    _CANTOOLS_ERR = f"{type(e).__name__}: {e}"


class DbcError(Exception):
    pass


class DbcRegistry:
    def __init__(self) -> None:
        self._dbcs: dict[int, dict] = {}
        self._next = 1
        self._lock = threading.Lock()

    def require(self):
        if cantools is None:
            raise DbcError("cantools is not installed: run "
                           f"'pip install cantools' (import error: {_CANTOOLS_ERR})")

    def load(self, path: str, strict: bool = False) -> dict:
        self.require()
        path = os.path.abspath(path)
        if not os.path.isfile(path):
            raise DbcError(f"DBC file not found: {path}")
        db = cantools.database.load_file(path, strict=strict)
        with self._lock:
            dbc_id = self._next
            self._next += 1
            self._dbcs[dbc_id] = {"db": db, "path": path}
        msgs = []
        for m in db.messages:
            msgs.append({"name": m.name, "frame_id": m.frame_id,
                         "frame_id_hex": f"0x{m.frame_id:X}",
                         "length": m.length, "is_extended_frame": bool(m.is_extended_frame),
                         "cycle_ms": m.cycle_time, "senders": list(m.senders),
                         "signals": [{"name": s.name, "start": s.start, "length": s.length,
                                      "byte_order": s.byte_order, "is_signed": s.is_signed,
                                      "scale": s.scale, "offset": s.offset,
                                      "unit": s.unit, "choices": s.choices}
                                     for s in m.signals[:40]]})
        return {"dbc_id": dbc_id, "path": path, "messages": len(msgs), "nodes": len(db.nodes),
                "version": db.version, "message_list": msgs}

    def get(self, dbc_id) -> dict:
        rec = self._dbcs.get(int(dbc_id))
        if rec is None:
            raise DbcError(f"unknown dbc_id {dbc_id}; load a DBC first with can_dbc_load")
        return rec

    def messages(self, dbc_id) -> dict:
        rec = self.get(dbc_id)
        db = rec["db"]
        return [{"name": m.name, "frame_id": m.frame_id, "length": m.length,
                 "is_extended_frame": bool(m.is_extended_frame), "cycle_ms": m.cycle_time,
                 "comment": (m.comment or "")[:200]}
                for m in db.messages]

    def decode(self, dbc_id, data, frame_id=None, decode_choices=True) -> list[dict]:
        rec = self.get(dbc_id)
        db = rec["db"]
        payload = parse_data_bytes(data)
        out = []
        if frame_id is not None:
            msg = db.get_message_by_frame_id(int(frame_id))
            decoded = msg.decode(bytes(payload), decode_choices=decode_choices)
            out.append({"message": msg.name, "frame_id_hex": f"0x{msg.frame_id:X}",
                        "signals": self._fmt(decoded)})
            return out
        for msg in db.messages:
            if msg.length != len(payload):
                continue
            try:
                decoded = msg.decode(bytes(payload), decode_choices=decode_choices)
            except Exception:  # noqa: BLE001 - try other messages
                continue
            out.append({"message": msg.name, "frame_id_hex": f"0x{msg.frame_id:X}",
                        "signals": self._fmt(decoded)})
        if not out:
            raise DbcError("no DBC message with matching length decodes this payload; "
                           "pass frame_id explicitly")
        return out

    def encode(self, dbc_id, message, signals: dict, padding: bool = True) -> dict:
        rec = self.get(dbc_id)
        db = rec["db"]
        try:
            msg = db.get_message_by_name(message)
        except KeyError:
            msg = db.get_message_by_frame_id(int(message))
        payload = msg.encode(signals, strict=False, padding=padding)
        return {"message": msg.name, "frame_id": msg.frame_id,
                "frame_id_hex": f"0x{msg.frame_id:X}", "ext": bool(msg.is_extended_frame),
                "dlc": msg.length, "data": hexsp(payload),
                "tx_frame": {"id": msg.frame_id, "ext": bool(msg.is_extended_frame),
                             "data": hexsp(payload), "dlc": msg.length}}

    def encode_status(self, dbc_id, message, signals: dict) -> dict:
        """Report which signals failed/needed choices without encoding."""
        rec = self.get(dbc_id)
        db = rec["db"]
        msg = (db.get_message_by_name(message) if isinstance(message, str)
               else db.get_message_by_frame_id(int(message)))
        known = {s.name: s for s in msg.signals}
        unknown = [k for k in signals if k not in known]
        missing = [s.name for s in msg.signals if s.name not in signals]
        return {"message": msg.name, "unknown_signals": unknown,
                "missing_signals": missing,
                "signal_units": {s.name: s.unit or "" for s in msg.signals}}

    @staticmethod
    def _fmt(decoded: dict, limit: int = 64) -> dict:
        out = {}
        for k, v in list(decoded.items())[:limit]:
            if isinstance(v, bytes):
                v = v.hex().upper()
            elif isinstance(v, float):
                v = round(v, 6)
            out[k] = v
        return out

    def status_of(self, dbc_id) -> dict:
        rec = self.get(dbc_id)
        return {"dbc_id": int(dbc_id), "path": rec["path"]}
