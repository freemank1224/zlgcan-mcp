"""MCP tool definitions: schemas, doc text and dispatch onto DeviceManager.

Each tool is a dict with ``name``, ``description``, ``inputSchema``, optional
``annotations`` and an ``impl(args)`` callable returning a JSON-serialisable
dict.  ``tools.py`` keeps no state itself; everything lives in the managers
passed to :func:`build_tools`.
"""
from __future__ import annotations

import os
from typing import Callable

from .analysis import analyze_frames, load_frames, load_log, save_log
from .device_manager import DeviceManager, ManagerError
from .dbc import DbcError, DbcRegistry
from .types import CLASSIC_TIMING, FD_ABIT_TIMING, FD_DBIT_TIMING, Frame

_MODE_DESC = "normal | listen_only (receive only, never transmits) | loopback"


def _schema(*required: str, **props) -> dict:
    return {"type": "object", "properties": props, "required": list(required),
            "additionalProperties": False}


def build_tools(manager: DeviceManager, dbc_registry: DbcRegistry,
                sdk_info_provider: Callable[[], dict]) -> list[dict]:
    """Build the full tool list for the running server."""

    def collect_frames(args, min_frames: int = 1) -> list[Frame]:
        # priority: inline frames > live channel > existing log file
        # (can_save_log passes both path=destination and channel_id=source)
        if "frames" in args:
            rows = args["frames"]
            if isinstance(rows, dict):          # frames as {id: [data,...]}
                rows = [{"id": k, "data": v} for k, v in rows.items()]
            frames = [Frame.from_dict(d) for d in rows]
        elif "channel_id" in args:
            res = manager.read_frames(args["channel_id"], after_seq=args.get("after_seq", 0),
                                      max_count=args.get("max_count", 1000),
                                      wait_ms=args.get("wait_ms", 0))
            frames = [Frame.from_dict(d) for d in res["frames"]]
        elif "path" in args and os.path.isfile(args["path"]):
            frames = load_frames(args["path"])
        else:
            raise ManagerError("give one of: channel_id (live capture), path (existing log "
                               "file), or frames (inline list)")
        if len(frames) < min_frames:
            raise ManagerError(f"need at least {min_frames} frames, got {len(frames)}; "
                               "capture longer or pass more frames")
        return frames

    # ---- diagnostics ---------------------------------------------------------------
    def can_sdk_info(args):
        info = sdk_info_provider()
        info.update({"allow_tx": manager.allow_tx, "ring_size": manager.ring_size})
        return info

    def can_list_devices(args):
        return manager.list_devices()

    def can_open_device(args):
        return manager.open_device(args.get("device_type", 4), args.get("device_index", 0))

    def can_get_device_info(args):
        return manager.get_device_info(args["device_id"])

    def can_close_device(args):
        return manager.close_device(args["device_id"])

    def can_get_bitrates(args):
        return {"classic_timing_sja1000_usbcan_i_ii": {f"{b // 1000}k": {"timing0": t0, "timing1": t1}
                                                       for b, (t0, t1) in CLASSIC_TIMING.items()},
                "canfd_abit_timing": {f"{b // 1000}k": v for b, v in FD_ABIT_TIMING.items()},
                "canfd_dbit_timing": {f"{b // 1000}k": v for b, v in FD_DBIT_TIMING.items()},
                "notes": "USBCAN-I/II use SJA1000 timing0/timing1; USBCANFD-* use abit/dbit "
                         "registers; USBCAN-E-U family takes a numeric baud_rate property "
                         "(handled automatically by can_init_channel)"}

    # ---- channels --------------------------------------------------------------------
    def can_init_channel(args):
        return manager.init_channel(
            args["device_id"], can_index=args.get("can_index", 0),
            bitrate=args.get("bitrate", "500k"), canfd=args.get("canfd", False),
            data_bitrate=args.get("data_bitrate", "2M"), mode=args.get("mode", "normal"),
            acc_code=args.get("acc_code", 0), acc_mask=args.get("acc_mask", "FFFFFFFF"),
            filter=args.get("filter", 0), timing0=args.get("timing0"),
            timing1=args.get("timing1"), resistance=args.get("resistance", True))

    def can_list_channels(args):
        return manager.list_channels()

    def can_read_frames(args):
        return manager.read_frames(args["channel_id"], after_seq=args.get("after_seq", 0),
                                   max_count=args.get("max_count", 100),
                                   wait_ms=args.get("wait_ms", 0),
                                   fmt=args.get("format", "json"))

    def can_capture(args):
        res = manager.read_frames(args["channel_id"], after_seq=args.get("after_seq", 0),
                                  max_count=args.get("max_count", 1000),
                                  wait_ms=args.get("duration_ms", 1000), fmt="json")
        analysis = analyze_frames([Frame.from_dict(d) for d in res["frames"]])
        return {"channel_id": res["channel_id"], "captured": res["count"],
                "duration_ms": args.get("duration_ms", 1000),
                "frames": res["frames"][:200], "truncated": res["count"] > 200,
                "analysis": analysis}

    def can_get_status(args):
        return manager.get_status(args["channel_id"])

    def can_clear_buffer(args):
        return manager.clear_buffer(args["channel_id"])

    def can_reset_channel(args):
        return manager.reset_channel(args["channel_id"])

    def can_close_channel(args):
        return manager.close_channel(args["channel_id"])

    # ---- transmit --------------------------------------------------------------------
    def can_transmit(args):
        return manager.transmit(args["channel_id"], args["frames"],
                                confirm=bool(args.get("confirm", False)),
                                transmit_type=args.get("transmit_type", 0),
                                defaults=args.get("defaults"))

    def can_start_periodic_tx(args):
        return manager.start_periodic_tx(args["channel_id"], args["frames"],
                                         args["interval_ms"], task_id=args.get("task_id"),
                                         confirm=bool(args.get("confirm", False)),
                                         transmit_type=args.get("transmit_type", 0),
                                         defaults=args.get("defaults"))

    def can_stop_periodic_tx(args):
        return manager.stop_periodic_tx(args["task_id"])

    def can_list_periodic_tx(args):
        return manager.list_periodic_tx()

    # ---- analysis --------------------------------------------------------------------
    def can_analyze(args):
        frames = collect_frames(args, min_frames=2)
        return analyze_frames(frames, top=args.get("top", 64))

    def can_save_log(args):
        frames = collect_frames(args, min_frames=1)
        return save_log(frames, args["path"], fmt=args.get("format", "auto"))

    def can_load_log(args):
        return load_log(args["path"], fmt=args.get("format", "auto"))

    # ---- DBC -------------------------------------------------------------------------
    def can_dbc_load(args):
        try:
            return dbc_registry.load(args["path"], strict=bool(args.get("strict", False)))
        except DbcError as e:
            raise ManagerError(str(e)) from e
        except Exception as e:  # noqa: BLE001 - cantools parse errors
            raise ManagerError(f"cannot parse DBC {args['path']}: {type(e).__name__}: {e}") from e

    def can_dbc_messages(args):
        try:
            return {"dbc_id": args["dbc_id"], "messages": dbc_registry.messages(args["dbc_id"])}
        except DbcError as e:
            raise ManagerError(str(e)) from e

    def can_dbc_decode(args):
        try:
            if "channel_id" in args and "data" not in args and "frames" not in args:
                res = manager.read_frames(args["channel_id"], after_seq=args.get("after_seq", 0),
                                          max_count=args.get("max_count", 200))
                rows = []
                for f in res["frames"]:
                    try:
                        dec = dbc_registry.decode(args["dbc_id"], f["data"], frame_id=f["id"],
                                                  decode_choices=args.get("decode_choices", True))
                    except Exception:  # noqa: BLE001
                        dec = [{"message": None, "signals": None, "error": "no matching DBC message"}]
                    first = dec[0] if dec else {}
                    row = {"id_hex": f["id_hex"], "message": first.get("message"),
                           "signals": first.get("signals")}
                    if row["message"] is None:
                        row["error"] = first.get("error", "no matching DBC message")
                    rows.append(row)
                return {"channel_id": args["channel_id"], "decoded": rows, "count": len(rows)}
            data = args.get("data", args.get("frames"))
            return {"decoded": dbc_registry.decode(args["dbc_id"], data,
                                                   frame_id=args.get("frame_id"),
                                                   decode_choices=args.get("decode_choices", True))}
        except DbcError as e:
            raise ManagerError(str(e)) from e

    def can_dbc_encode(args):
        try:
            return dbc_registry.encode(args["dbc_id"], args["message"], args["signals"],
                                       padding=bool(args.get("padding", True)))
        except DbcError as e:
            raise ManagerError(str(e)) from e
        except Exception as e:  # noqa: BLE001 - encode constraint errors
            raise ManagerError(f"encode failed: {type(e).__name__}: {e}") from e

    # ---- registry --------------------------------------------------------------------
    tools: list[dict] = [
        {
            "name": "can_sdk_info",
            "description": "Diagnose the SDK backend: loaded DLL path/version, Python bitness and "
                           "whether every vendor kernel DLL can load on this machine (reports the "
                           "exact Windows error, e.g. missing VC++ 2008 runtime). Call this first "
                           "when a device won't open.",
            "inputSchema": _schema(),
            "impl": can_sdk_info,
        },
        {
            "name": "can_list_devices",
            "description": "List supported ZLG device types and currently open devices/channels.",
            "inputSchema": _schema(),
            "impl": can_list_devices,
        },
        {
            "name": "can_open_device",
            "description": "Open a ZLG USB-CAN device. device_type: 4=USBCAN-II (default), 3=USBCAN-I, "
                           "20/21=USBCAN-E-U/2E-U, 31=4E-U, 41/42/43=USBCANFD-200U/100U/MINI, 99=virtual. "
                           "Returns device_id plus hardware/firmware/serial info.",
            "inputSchema": _schema(**{
                "device_type": {"type": "integer", "description": "ZLG device type (default 4 = USBCAN-II)"},
                "device_index": {"type": "integer", "description": "0, 1, ... for multiple identical devices (default 0)"}}),
            "impl": can_open_device,
        },
        {
            "name": "can_get_device_info",
            "description": "Read hardware version, firmware, driver, serial number, channel count "
                           "and online flag of an open device.",
            "inputSchema": _schema("device_id", **{
                "device_id": {"type": "integer", "description": "device_id from can_open_device"}}),
            "impl": can_get_device_info,
        },
        {
            "name": "can_close_device",
            "description": "Close a device and all its channels (stops capture and periodic TX).",
            "inputSchema": _schema("device_id", **{
                "device_id": {"type": "integer"}}),
            "impl": can_close_device,
        },
        {
            "name": "can_get_bitrates",
            "description": "Official ZLG bitrate tables: SJA1000 timing0/timing1 for USBCAN-I/II, "
                           "abit/dbit registers for USBCANFD-*, E-U baud_rate values.",
            "inputSchema": _schema(),
            "impl": can_get_bitrates,
        },
        {
            "name": "can_init_channel",
            "description": f"Bring a channel of an open device onto the bus and start background "
                           f"capture. mode: {_MODE_DESC}. bitrate like '500k'/'1M'/250000. For USBCAN-I/II "
                           "the SJA1000 timing is chosen automatically from the official table "
                           "(or override with timing0/timing1); CAN FD devices get abit/dbit + 60 MHz "
                           "clock automatically. acc_code/acc_mask set a receive filter (0/FFFFFFFF = accept all).",
            "inputSchema": _schema("device_id", **{
                "device_id": {"type": "integer"},
                "can_index": {"type": "integer", "description": "channel number on the device, 0-based (default 0)"},
                "bitrate": {"type": ["string", "integer"], "description": "'500k','1M','250k',500000 (default 500k)"},
                "canfd": {"type": "boolean", "description": "true for CAN FD capable devices (USBCANFD-*)"},
                "data_bitrate": {"type": ["string", "integer"], "description": "CAN FD data phase rate (default '2M')"},
                "mode": {"type": "string", "enum": ["normal", "listen_only", "loopback"]},
                "acc_code": {"type": ["string", "integer"], "description": "acceptance code (hex string or int)"},
                "acc_mask": {"type": ["string", "integer"], "description": "acceptance mask (default FFFFFFFF = accept all)"},
                "filter": {"type": "integer", "description": "0 double filter, 1 single filter"},
                "timing0": {"type": "integer", "description": "override SJA1000 BTR0"},
                "timing1": {"type": "integer", "description": "override SJA1000 BTR1"},
                "resistance": {"type": "boolean", "description": "CAN FD devices: enable internal 120 ohm termination (default true)"}}),
            "impl": can_init_channel,
        },
        {
            "name": "can_list_channels",
            "description": "List every open channel with bitrate, mode, ring buffer fill and capture counts.",
            "inputSchema": _schema(),
            "impl": can_list_channels,
        },
        {
            "name": "can_read_frames",
            "description": "Read frames captured since after_seq (0 = from the beginning) from a "
                           "channel's ring buffer. Frame JSON: {seq,t,id,id_hex,ext,dlc,data(hex),"
                           "t_dev_us,rtr,fd,brs,dir}. Poll repeatedly while increasing after_seq to "
                           "stream; use wait_ms to block until frames arrive.",
            "inputSchema": _schema("channel_id", **{
                "channel_id": {"type": "integer"},
                "after_seq": {"type": "integer", "description": "return frames with seq > this (default 0)"},
                "max_count": {"type": "integer", "description": "max frames per call (default 100, max 5000)"},
                "wait_ms": {"type": "integer", "description": "wait up to this many ms for at least one frame"},
                "format": {"type": "string", "enum": ["json", "candump"]}}),
            "impl": can_read_frames,
        },
        {
            "name": "can_capture",
            "description": "Capture frames for duration_ms and return raw frames (first 200) plus an "
                           "instant per-ID analysis (periods, counters, CRC candidates, hints) in one call.",
            "inputSchema": _schema("channel_id", **{
                "channel_id": {"type": "integer"},
                "duration_ms": {"type": "integer", "description": "capture window (default 1000)"},
                "max_count": {"type": "integer", "description": "max frames (default 1000)"},
                "after_seq": {"type": "integer", "description": "start after this seq (default 0 = now)"}}),
            "impl": can_capture,
        },
        {
            "name": "can_get_status",
            "description": "Controller status of a channel: bus_on, error counters (REC/TEC), "
                           "node_state (error_active/error_passive/bus_off), last error code capture "
                           "decoded per SJA1000 datasheet, plus ring buffer statistics.",
            "inputSchema": _schema("channel_id", **{"channel_id": {"type": "integer"}}),
            "impl": can_get_status,
        },
        {
            "name": "can_clear_buffer",
            "description": "Drop buffered frames (ring buffer + hardware receive buffer).",
            "inputSchema": _schema("channel_id", **{"channel_id": {"type": "integer"}}),
            "impl": can_clear_buffer,
        },
        {
            "name": "can_reset_channel",
            "description": "Reset the CAN controller (software reset, buffer cleared) and restart it.",
            "inputSchema": _schema("channel_id", **{"channel_id": {"type": "integer"}}),
            "impl": can_reset_channel,
        },
        {
            "name": "can_close_channel",
            "description": "Close a channel (controller reset; frees can_index for re-init).",
            "inputSchema": _schema("channel_id", **{"channel_id": {"type": "integer"}}),
            "impl": can_close_channel,
        },
        {
            "name": "can_transmit",
            "description": "Transmit frames on a channel. SAFETY: the server must run with --allow-tx "
                           "AND each call needs confirm=true, and the channel must not be listen_only. "
                           "Frame: {id:'0x1A0'|416, data:'AA BB 03', ext:false, rtr:false, fd:false, "
                           "brs:false, dlc?}. transmit_type: 0 normal, 1 single-shot, 2 self-send/"
                           "self-receive, 3 single self-receive.",
            "inputSchema": _schema("channel_id", "frames", **{
                "channel_id": {"type": "integer"},
                "frames": {"type": "array", "items": {"type": "object"}, "minItems": 1, "maxItems": 200},
                "confirm": {"type": "boolean", "description": "must be true to actually transmit"},
                "transmit_type": {"type": "integer", "enum": [0, 1, 2, 3]},
                "defaults": {"type": "object", "description": "defaults merged into every frame, e.g. {ext:true}"}}),
            "impl": can_transmit,
            "annotations": {"destructiveHint": True, "readOnlyHint": False},
        },
        {
            "name": "can_start_periodic_tx",
            "description": "Start a background task transmitting the same frames every interval_ms. "
                           "Requires --allow-tx and confirm=true. Returns a task_id for can_stop_periodic_tx.",
            "inputSchema": _schema("channel_id", "frames", "interval_ms", **{
                "channel_id": {"type": "integer"},
                "frames": {"type": "array", "items": {"type": "object"}, "minItems": 1},
                "interval_ms": {"type": "integer", "description": "period in ms (>=1)"},
                "task_id": {"type": "string", "description": "optional stable id"},
                "confirm": {"type": "boolean"},
                "transmit_type": {"type": "integer", "enum": [0, 1, 2, 3]},
                "defaults": {"type": "object"}}),
            "impl": can_start_periodic_tx,
            "annotations": {"destructiveHint": True, "readOnlyHint": False},
        },
        {
            "name": "can_stop_periodic_tx",
            "description": "Stop a periodic transmit task and report how many frames it sent.",
            "inputSchema": _schema("task_id", **{"task_id": {"type": "string"}}),
            "impl": can_stop_periodic_tx,
        },
        {
            "name": "can_list_periodic_tx",
            "description": "List running periodic transmit tasks with sent/error counters.",
            "inputSchema": _schema(),
            "impl": can_list_periodic_tx,
        },
        {
            "name": "can_analyze",
            "description": "Reverse-engineering statistics over live capture (channel_id), a log file "
                           "(path) or inline frames: per-ID count/period/Hz/jitter, per-byte change "
                           "masks, rolling-counter detection (+1 mod 256/16), CRC-8 candidate "
                           "detection (SAE J1850 and 5 more variants), multiplexer and UDS hints, "
                           "ASCII payload detection.",
            "inputSchema": _schema(**{
                "channel_id": {"type": "integer"},
                "after_seq": {"type": "integer"},
                "max_count": {"type": "integer", "description": "frames from the channel ring (default 1000)"},
                "wait_ms": {"type": "integer"},
                "path": {"type": "string", "description": "analyse a saved log file instead"},
                "frames": {"description": "inline frames list"},
                "top": {"type": "integer", "description": "max IDs returned (default 64)"}}),
            "impl": can_analyze,
        },
        {
            "name": "can_save_log",
            "description": "Save frames (from channel_id, or inline) to a file. Format from extension: "
                           ".log=candump, .csv=csv, else JSON. candump lines look like "
                           "(1700000000.123456) 0 1A0#AABBCC.",
            "inputSchema": _schema("path", **{
                "path": {"type": "string", "description": "absolute output path"},
                "format": {"type": "string", "enum": ["auto", "candump", "csv", "json"]},
                "channel_id": {"type": "integer"},
                "after_seq": {"type": "integer"},
                "max_count": {"type": "integer"},
                "frames": {"description": "inline frames"}}),
            "impl": can_save_log,
        },
        {
            "name": "can_load_log",
            "description": "Load a candump/.log, .csv or .json frame log for analysis; returns count, "
                           "format, skipped lines and unique ID count.",
            "inputSchema": _schema("path", **{
                "path": {"type": "string"},
                "format": {"type": "string", "enum": ["auto", "candump", "csv", "json"]}}),
            "impl": can_load_log,
        },
        {
            "name": "can_dbc_load",
            "description": "Parse a .dbc file (needs optional Python package cantools; the tool says so "
                           "if missing). Returns dbc_id and a summary of all messages/signals "
                           "(start bit, length, scale/offset, choices).",
            "inputSchema": _schema("path", **{
                "path": {"type": "string", "description": "absolute path to .dbc"},
                "strict": {"type": "boolean"}}),
            "impl": can_dbc_load,
        },
        {
            "name": "can_dbc_messages",
            "description": "List messages of a loaded DBC (id, length, cycle time, comment).",
            "inputSchema": _schema("dbc_id", **{"dbc_id": {"type": "integer"}}),
            "impl": can_dbc_messages,
        },
        {
            "name": "can_dbc_decode",
            "description": "Decode payloads with a loaded DBC: either live frames of a channel, or "
                           "one payload ({data:'AA BB', frame_id?}). Returns physical signal values "
                           "with choices/scales applied.",
            "inputSchema": _schema("dbc_id", **{
                "dbc_id": {"type": "integer"},
                "channel_id": {"type": "integer", "description": "decode live frames from this channel"},
                "data": {"type": ["string", "array"], "description": "payload hex when decoding one frame"},
                "frame_id": {"type": ["integer", "string"], "description": "explicit message id"},
                "decode_choices": {"type": "boolean"},
                "after_seq": {"type": "integer"},
                "max_count": {"type": "integer"}}),
            "impl": can_dbc_decode,
        },
        {
            "name": "can_dbc_encode",
            "description": "Encode physical signals into a frame payload with a DBC message; returns "
                           "the ready-to-send tx_frame for can_transmit.",
            "inputSchema": _schema("dbc_id", "message", "signals", **{
                "dbc_id": {"type": "integer"},
                "message": {"type": ["string", "integer"], "description": "message name or frame id"},
                "signals": {"type": "object", "description": "{signal_name: physical_value}"},
                "padding": {"type": "boolean", "description": "zero-fill unused bits (default true)"}}),
            "impl": can_dbc_encode,
        },
    ]
    return tools
