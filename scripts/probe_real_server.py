"""One-off: drive the server against the real zlgcan backend, read-only.

stderr goes to a file so pipe backpressure can never stall the server.
Usage: python scripts/probe_real_server.py [--timeout N]
"""
import json
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PY = sys.executable
ERR_LOG = os.path.join(ROOT, "scripts", "server_stderr.log")


def main():
    timeout = int(sys.argv[sys.argv.index("--timeout") + 1]) if "--timeout" in sys.argv else 60
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    errf = open(ERR_LOG, "w", encoding="utf-8")
    p = subprocess.Popen([PY, "-I", os.path.join(ROOT, "run_server.py"),
                          "--dll-dir", os.path.join(ROOT, "sdk"), "--lib", "auto"],
                         cwd=ROOT, env=env, stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=errf, text=True, encoding="utf-8")

    def kill_later():
        time.sleep(timeout)
        if p.poll() is None:
            print(f"TIMEOUT after {timeout}s -> killing server", flush=True)
            p.kill()

    threading.Thread(target=kill_later, daemon=True).start()

    def rpc(i, m, prm=None):
        msg = {"jsonrpc": "2.0", "id": i, "method": m}
        if prm is not None:
            msg["params"] = prm
        print(f"-> {m} ({i})", flush=True)
        t0 = time.time()
        p.stdin.write(json.dumps(msg) + "\n")
        p.stdin.flush()
        while True:
            line = p.stdout.readline()
            if not line:
                print("server stdout closed", flush=True)
                return None
            o = json.loads(line)
            if o.get("id") == i:
                print(f"<- {m} in {time.time()-t0:.2f}s", flush=True)
                return o

    def notify(m, prm=None):
        msg = {"jsonrpc": "2.0", "method": m}
        if prm is not None:
            msg["params"] = prm
        print(f"-> {m} (notification)", flush=True)
        p.stdin.write(json.dumps(msg) + "\n")
        p.stdin.flush()

    r = rpc(1, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {}})
    print("serverInfo:", r["result"]["serverInfo"] if r else None, flush=True)
    notify("notifications/initialized")
    r = rpc(3, "tools/call", {"name": "can_sdk_info", "arguments": {}})["result"]
    info = r["structuredContent"]
    print("backend:", info["backend"], "dll:", info["dll_path"], flush=True)
    for dt in ("3", "4"):
        print(f"kernel type{dt}:", json.dumps(info["kernel_dlls"].get(dt), ensure_ascii=False)[:180], flush=True)
    r = rpc(4, "tools/call", {"name": "can_open_device", "arguments": {"device_type": 4}})["result"]
    print("open_device isError:", r.get("isError"), "->", r["content"][0]["text"][:200], flush=True)
    p.stdin.close()
    try:
        p.wait(timeout=10)
    except subprocess.TimeoutExpired:
        p.kill()
    errf.close()
    print("--- server stderr tail ---", flush=True)
    with open(ERR_LOG, "r", encoding="utf-8", errors="replace") as fh:
        print("".join(fh.readlines()[-15:]), flush=True)


if __name__ == "__main__":
    main()
