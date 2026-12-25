"""Launcher for the ZLG USB-CAN MCP server (stdio).

  python run_server.py [--dll-dir DIR] [--lib auto|zlgcan|controlcan|sim]
                       [--sim] [--allow-tx] [--ring-size N] [--log-file F] [-v]

Agent config example:
  {"command": "C:\\path\\to\\python.exe",
   "args": ["C:\\path\\to\\zlgcan-mcp\\run_server.py", "--dll-dir",
            "C:\\path\\to\\zlgcan-mcp\\sdk"]}
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from can_mcp.server import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
