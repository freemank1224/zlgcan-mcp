"""Build the distributable ZIP of the ZLG USB-CAN MCP server.

Usage: python scripts/make_dist.py
Output: dist/zlgcan-mcp-<version>.zip  (always rebuilt from scratch)
"""
import os
import sys
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
from can_mcp import __version__  # noqa: E402

DIST = os.path.join(ROOT, "dist")
EXCLUDE_DIRS = {"__pycache__", "dist", ".git"}
EXCLUDE_FILES = {"server_stderr.log"}
TOP = ["run_server.py", "install_check.py", "config-example.json", "README.md", "INSTALL.md"]


def include(rel_dir):
    parts = rel_dir.replace("\\", "/").split("/")
    return not (set(parts) & EXCLUDE_DIRS)


def main():
    os.makedirs(DIST, exist_ok=True)
    out = os.path.join(DIST, f"zlgcan-mcp-{__version__}.zip")
    if os.path.exists(out):
        os.remove(out)
    n = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for f in TOP:
            p = os.path.join(ROOT, f)
            if os.path.isfile(p):
                z.write(p, f"zlgcan-mcp-{__version__}/{f}")
                n += 1
        for base, _dirs, files in os.walk(ROOT):
            rel = os.path.relpath(base, ROOT)
            if rel == "." or not include(rel):
                continue
            for fn in sorted(files):
                if fn in EXCLUDE_FILES or fn.endswith((".pyc", ".log", ".zip")):
                    continue
                p = os.path.join(base, fn)
                arc = f"zlgcan-mcp-{__version__}/{rel.replace(os.sep, '/')}/{fn}"
                z.write(p, arc)
                n += 1
    print(f"packed {n} files -> {out} ({os.path.getsize(out)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
