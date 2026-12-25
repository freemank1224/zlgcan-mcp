"""Real-device smoke test (READ-ONLY, no transmission).

Steps: open USBCAN-II -> device info -> init channel 0 in listen_only mode ->
capture 3 s -> status -> reset/close -> close device.  Nothing is ever sent on
the bus.  Usage: python scripts/smoke_real.py [device_type] [bitrate]
"""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from can_mcp.device_manager import DeviceManager
from can_mcp.zlgcan import load_zlgcan
from can_mcp.analysis import analyze_frames


def main():
    device_type = int(sys.argv[1]) if len(sys.argv) > 1 else 4
    bitrate = sys.argv[2] if len(sys.argv) > 2 else "500k"
    lib = load_zlgcan(os.path.join(ROOT, "sdk"))
    print(f"backend zlgcan {lib.dll_version}, dll={lib.dll_path}")
    m = DeviceManager(lib, allow_tx=False)
    dev = m.open_device(device_type, 0)
    print("device:", json.dumps(dev, ensure_ascii=False))
    ch = m.init_channel(dev["device_id"], can_index=0, bitrate=bitrate, mode="listen_only")
    print("channel (listen_only):", json.dumps(ch, ensure_ascii=False))
    print("capturing 3 s ...")
    time.sleep(3.0)
    rd = m.read_frames(ch["channel_id"], max_count=500)
    st = m.get_status(ch["channel_id"])
    print(f"captured {rd['count']} frames, total {rd['total_captured']}, "
          f"last_seq={rd['last_seq']}")
    cs = st["controller_status"]
    print("status: bus_on=%s node=%s REC=%s TEC=%s" % (
        cs.get("bus_on"), cs.get("node_state"), cs.get("rx_error_counter"),
        cs.get("tx_error_counter")))
    if rd["count"]:
        for f in rd["frames"][:10]:
            print("  ", json.dumps(f, ensure_ascii=False))
        an = analyze_frames([f for f in m._device(dev["device_id"]).channels[ch["channel_id"]].rx_buffer])
        for e in an["ids"][:12]:
            print(f"  id {e['id_hex']} x{e['count']} period~{e['mean_period_ms']}ms "
                  f"counters={e.get('rolling_counters')} crc={[c['crc_variant'][:16] for c in e.get('crc_candidates', [])]}"
                  + (f" hints={len(e.get('hints', []))}" if e.get("hints") else ""))
    else:
        print("no frames on the bus (nothing connected / no other node talking) — "
              "that is a valid result for a listen-only test")
    m.close_channel(ch["channel_id"])
    m.close_device(dev["device_id"])
    print("SMOKE_OK (closed cleanly, nothing transmitted)")


if __name__ == "__main__":
    main()
