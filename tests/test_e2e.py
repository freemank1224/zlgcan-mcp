"""End-to-end test: spawn server.py over stdio and speak JSON-RPC like an agent.

Run:  python tests/test_e2e.py
Uses the simulated backend only (no hardware, no bus writes outside loopback).
"""
import json
import os
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PY = sys.executable
SERVER = os.path.join(ROOT, "run_server.py")
SERVER_ARGS = ["-I", SERVER, "--sim"]

failures = []


def check(cond, label):
    if cond:
        print(f"  ok  {label}")
    else:
        failures.append(label)
        print(f"FAIL  {label}")


class Client:
    def __init__(self):
        env = dict(os.environ, CAN_MCP_SIM="1", PYTHONIOENCODING="utf-8")
        self.p = subprocess.Popen([PY, *SERVER_ARGS], cwd=ROOT, env=env,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True, encoding="utf-8")
        self._id = 0

    def rpc(self, method, params=None):
        self._id += 1
        msg = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            msg["params"] = params
        self.p.stdin.write(json.dumps(msg) + "\n")
        self.p.stdin.flush()
        deadline = time.time() + 30
        while time.time() < deadline:
            line = self.p.stdout.readline()
            if not line:
                break
            obj = json.loads(line)
            if obj.get("id") == self._id:
                return obj
        raise TimeoutError(f"no reply for {method}")

    def notify(self, method, params=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self.p.stdin.write(json.dumps(msg) + "\n")
        self.p.stdin.flush()

    def call(self, tool, **args):
        r = self.rpc("tools/call", {"name": tool, "arguments": args})
        body = r.get("result") or {}
        if body.get("isError"):
            return {"__tool_error__": body["content"][0]["text"]}
        return body.get("structuredContent", {})

    def close(self):
        try:
            self.p.stdin.close()
            self.p.wait(timeout=10)
        except Exception:  # noqa: BLE001
            self.p.kill()


def main():
    c = Client()
    try:
        # handshake
        r = c.rpc("initialize", {"protocolVersion": "2024-11-05",
                                 "capabilities": {},
                                 "clientInfo": {"name": "e2e-test", "version": "0"}})
        res = r["result"]
        check(res["serverInfo"]["name"] == "zlg-can-mcp", "initialize serverInfo")
        check("tools" in res["capabilities"], "initialize capabilities.tools")
        check(len(res.get("instructions", "")) > 50, "initialize instructions present")
        c.notify("notifications/initialized")

        # protocol robustness
        r = c.rpc("ping")
        check("result" in r, "ping")
        r = c.rpc("no/such/method")
        check(r.get("error", {}).get("code") == -32601, "unknown method -> -32601")
        c.p.stdin.write("{broken json\n")
        c.p.stdin.flush()
        line = c.p.stdout.readline()
        obj = json.loads(line)
        check(obj.get("error", {}).get("code") == -32700, "parse error -> -32700")

        # tools
        r = c.rpc("tools/list")
        names = [t["name"] for t in r["result"]["tools"]]
        check("can_transmit" in names and "can_analyze" in names and "can_dbc_load" in names,
              f"tools/list has key tools ({len(names)} total)")
        schemas_ok = all("inputSchema" in t and t["inputSchema"].get("type") == "object"
                         for t in r["result"]["tools"])
        check(schemas_ok, "every tool has an object inputSchema")

        # sdk info shows simulated backend + honest diagnostics
        info = c.call("can_sdk_info")
        check(info["backend"] == "simulated", "can_sdk_info backend=simulated")

        # device + channel
        dev = c.call("can_open_device", device_type=4)
        check(dev.get("device_id") == 1, f"can_open_device -> device_id {dev.get('device_id')}")
        gi = c.call("can_get_device_info", device_id=1)
        check(gi.get("channel_count") == 2, "can_get_device_info channel_count")
        br = c.call("can_get_bitrates")
        check("500k" in br.get("classic_timing_sja1000_usbcan_i_ii", {}), "can_get_bitrates 500k")

        ch = c.call("can_init_channel", device_id=1, can_index=0, bitrate="500k", mode="normal")
        check(ch.get("started") is True, "can_init_channel started")
        check(c.call("can_init_channel", device_id=1, can_index=0).get("__tool_error__", "")
              .startswith("can_index 0 is already open"), "duplicate can_index rejected")

        time.sleep(0.5)
        rd = c.call("can_read_frames", channel_id=ch["channel_id"], max_count=10)
        check(rd["count"] >= 1 and all("id_hex" in f and "data" in f for f in rd["frames"]),
              f"can_read_frames got {rd['count']} frames with json shape")
        last = rd["last_seq"]

        # guard rails: transmit without confirm / without --allow-tx
        guard = c.call("can_transmit", channel_id=ch["channel_id"],
                       frames=[{"id": "0x123", "data": "AA BB"}], confirm=True)
        check(guard.get("__tool_error__", "").startswith("transmitting is disabled"),
              "can_transmit guarded without --allow-tx")
        guard2 = c.call("can_start_periodic_tx", channel_id=ch["channel_id"],
                        frames=[{"id": "0x123", "data": "01"}], interval_ms=100)
        check(guard2.get("__tool_error__", "").startswith("transmitting is disabled"),
              "periodic tx guarded too")

        # unknown tool & unknown channel errors
        r = c.rpc("tools/call", {"name": "nope", "arguments": {}})
        check(r["error"]["code"] == -32602, "unknown tool -> -32602")
        uch = c.call("can_get_status", channel_id=999)
        check("unknown channel_id 999" in uch.get("__tool_error__", ""), "unknown channel error")

        # capture + analysis
        time.sleep(0.6)
        cap = c.call("can_capture", channel_id=ch["channel_id"], duration_ms=700)
        an = cap["analysis"]
        ids = {e["id"]: e for e in an["ids"]}
        check(an["analyzed_frames"] > 5, f"can_capture analyzed {an['analyzed_frames']} frames")
        check(0x1A0 in ids and ids[0x1A0].get("rolling_counters") == [0]
              and ids[0x1A0].get("crc_candidates"),
              "analysis: 0x1A0 counter+CRC detected")

        # status / clear / reset
        st = c.call("can_get_status", channel_id=ch["channel_id"])
        check(st["controller_status"]["bus_on"] is True, "can_get_status bus_on")
        clr = c.call("can_clear_buffer", channel_id=ch["channel_id"])
        check("cleared" in clr, f"can_clear_buffer dropped {clr.get('cleared')}")
        rs = c.call("can_reset_channel", channel_id=ch["channel_id"])
        check(rs.get("started") is True, "can_reset_channel")
        time.sleep(0.6)  # let the simulated bus produce frames again

        # logs
        tmp = os.path.join(tempfile.gettempdir(), "canmcp_e2e.log")
        sv = c.call("can_save_log", path=tmp, channel_id=ch["channel_id"], max_count=50)
        if "__tool_error__" in sv:
            print("   save_log error:", sv["__tool_error__"])
        check(sv.get("frames", 0) > 0, f"can_save_log wrote {sv.get('frames')} frames")
        ld = c.call("can_load_log", path=tmp)
        check(ld.get("frames") == sv.get("frames") and ld.get("unique_ids", 0) >= 2,
              f"can_load_log round-trip ({ld.get('frames')} frames, {ld.get('unique_ids')} ids)")
        an2 = c.call("can_analyze", path=tmp)
        check(an2.get("unique_ids", 0) >= 2, f"can_analyze from log file ({an2.get('unique_ids')} ids)")
        if os.path.exists(tmp):
            os.remove(tmp)

        # dbc without cantools: honest error, not a crash
        dbc = c.call("can_dbc_load", path="X:/nope.dbc")
        err = dbc.get("__tool_error__", "")
        check("not found" in err or "cantools is not installed" in err,
              f"can_dbc_load honest error: {err[:60]}")

        # channel close, device close
        cc = c.call("can_close_channel", channel_id=ch["channel_id"])
        check(cc.get("closed") is True, "can_close_channel")
        cd = c.call("can_close_device", device_id=1)
        check(cd.get("closed") is True, "can_close_device")
        ld_list = c.call("can_list_devices")
        check(ld_list["devices"] == [], "device list empty after close")
    finally:
        c.close()
    print()
    if failures:
        print(f"{len(failures)} FAILURES:", *failures, sep="\n  - ")
        return 1
    print("E2E: all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
