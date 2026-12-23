#!/usr/bin/env python3
"""NiriPin CLI entrypoint (instant Unix-socket client + auto-preloaded GTK4 daemon)."""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

from . import __version__

COMMANDS = (
    "region",
    "screen",
    "window",
    "ocr",
    "scroll",
    "record",
    "gif",
    "pin-clipboard",
    "toggle-pins",
    "unghost",
    "center-pins",
    "clear-pins",
    "stop-active",
    "status",
    "quit",
    "daemon",
)


def _send_socket_cmd(sock_path: Path, payload: dict, timeout: float = 3.0) -> dict | None:
    if not sock_path.exists():
        return None
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect(str(sock_path))
        s.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        data = b""
        while not data.endswith(b"\n") and len(data) < 65536:
            chunk = s.recv(4096)
            if not chunk:
                break
            data += chunk
        s.close()
        return json.loads(data.decode("utf-8").strip()) if data else None
    except Exception:
        return None


def _spawn_daemon_background() -> None:
    env = os.environ.copy()
    subprocess.Popen(
        [sys.executable, "-m", "niripin", "daemon"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        env=env,
    )


def _runtime_socket_path() -> Path:
    rt = Path(os.environ.get("XDG_RUNTIME_DIR", f"/tmp/niripin-{os.getuid()}"))
    return rt / "niripin.sock"


def _ensure_daemon_and_send(sock_path: Path, cmd: str) -> dict:
    payload = {"cmd": cmd}
    resp = _send_socket_cmd(sock_path, payload)
    if resp is not None:
        return resp
    if cmd in ("quit", "status", "stop-active"):
        return {"ok": False, "error": "daemon not running"}

    _spawn_daemon_background()
    deadline = time.monotonic() + 3.5
    while time.monotonic() < deadline:
        time.sleep(0.06)
        resp = _send_socket_cmd(sock_path, payload)
        if resp is not None:
            return resp
    return {"ok": False, "error": "failed to connect to niripin daemon"}


def _preload_layer_shell() -> None:
    """Load libgtk4-layer-shell globally BEFORE libwayland-client so GTK4 layer-shell works cleanly."""
    for lib_name in ("libgtk4-layer-shell.so.0", "libgtk4-layer-shell.so"):
        try:
            ctypes.CDLL(lib_name, mode=ctypes.RTLD_GLOBAL)
            return
        except OSError:
            continue


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="niripin",
        description="NiriPin - Native Wayland / Niri PixPin-like screenshot, annotation, pin, OCR & recording suite.",
    )
    parser.add_argument(
        "command",
        nargs="?",
        default="region",
        choices=COMMANDS,
        help="Action to perform (default: region)",
    )
    parser.add_argument("--version", action="version", version=f"niripin {__version__}")
    args = parser.parse_args(argv)

    sock_path = _runtime_socket_path()
    cmd = args.command

    if cmd == "daemon":
        # Avoid launching a duplicate daemon if one is already responsive
        if _send_socket_cmd(sock_path, {"cmd": "ping"}, timeout=0.4):
            return 0
        _preload_layer_shell()
        from .daemon import run_daemon

        return run_daemon()

    resp = _ensure_daemon_and_send(sock_path, cmd)
    if cmd in ("status",):
        print(json.dumps(resp, ensure_ascii=False, indent=2))
    elif not resp.get("ok"):
        print(f"niripin: {resp.get('error', 'unknown error')}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
