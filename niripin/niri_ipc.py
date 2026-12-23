"""Niri compositor IPC helpers with graceful fallback for other wlroots compositors."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class OutputInfo:
    name: str
    logical_x: int
    logical_y: int
    logical_w: int
    logical_h: int
    physical_w: int
    physical_h: int
    scale: float
    transform: str = "Normal"


def _niri_json(*args: str) -> Any | None:
    try:
        out = subprocess.check_output(
            ["niri", "msg", "--json", *args],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=1.5,
        )
        return json.loads(out)
    except Exception:
        return None


def get_outputs() -> dict[str, OutputInfo]:
    """Query exact logical + physical output geometry & scale from Niri."""
    data = _niri_json("outputs")
    if not isinstance(data, dict):
        return {}
    result: dict[str, OutputInfo] = {}
    for name, info in data.items():
        logical = info.get("logical") or {}
        modes = info.get("modes") or []
        cur_idx = info.get("current_mode")
        phys_w = int(logical.get("width", 1920))
        phys_h = int(logical.get("height", 1080))
        if isinstance(cur_idx, int) and 0 <= cur_idx < len(modes):
            mode = modes[cur_idx]
            phys_w = int(mode.get("width", phys_w))
            phys_h = int(mode.get("height", phys_h))
        transform = str(logical.get("transform", "Normal"))
        if "90" in transform or "270" in transform:
            phys_w, phys_h = phys_h, phys_w
        result[name] = OutputInfo(
            name=name,
            logical_x=int(logical.get("x", 0)),
            logical_y=int(logical.get("y", 0)),
            logical_w=int(logical.get("width", phys_w)),
            logical_h=int(logical.get("height", phys_h)),
            physical_w=phys_w,
            physical_h=phys_h,
            scale=float(logical.get("scale", 1.0)),
            transform=transform,
        )
    return result


def get_focused_output_name() -> str | None:
    data = _niri_json("focused-output")
    if isinstance(data, dict):
        name = data.get("name")
        return str(name) if name else None
    return None


def get_focused_window() -> dict[str, Any] | None:
    data = _niri_json("focused-window")
    return data if isinstance(data, dict) else None


def get_visible_window_rects_by_output(
    outputs: dict[str, OutputInfo] | None = None,
) -> dict[str, list[tuple[int, int, int, int]]]:
    """Return best-effort logical rects for visible windows on each output's active workspace."""
    workspaces = _niri_json("workspaces")
    windows = _niri_json("windows")
    if outputs is None:
        outputs = get_outputs()
    if not isinstance(workspaces, list) or not isinstance(windows, list):
        return {}

    active_ws_to_output: dict[int, str] = {}
    for ws in workspaces:
        if ws.get("is_active") and ws.get("output"):
            active_ws_to_output[int(ws["id"])] = str(ws["output"])

    by_output: dict[str, list[tuple[int, int, int, int]]] = {}
    for win in windows:
        ws_id = win.get("workspace_id")
        if ws_id not in active_ws_to_output:
            continue
        out_name = active_ws_to_output[ws_id]
        out_info = outputs.get(out_name)
        layout = win.get("layout") or {}
        pos = layout.get("tile_pos_in_workspace_view")
        tile_size = layout.get("tile_size")
        win_size = layout.get("window_size")
        offset = layout.get("window_offset_in_tile") or [0.0, 0.0]

        if pos is not None and win_size is not None:
            x = int(round(pos[0] + offset[0]))
            y = int(round(pos[1] + offset[1]))
            w = int(round(win_size[0]))
            h = int(round(win_size[1]))
            if out_info:
                x = max(0, min(out_info.logical_w - 1, x))
                y = max(0, min(out_info.logical_h - 1, y))
                w = min(w, out_info.logical_w - x)
                h = min(h, out_info.logical_h - y)
            if w > 30 and h > 30:
                by_output.setdefault(out_name, []).append((x, y, w, h))
        elif win.get("is_focused") and out_info and tile_size:
            # Even when Niri omits tile_pos_in_workspace_view, focused window centered hint is useful
            tw = int(round(tile_size[0]))
            th = int(round(tile_size[1]))
            if 30 < tw <= out_info.logical_w and 30 < th <= out_info.logical_h:
                cx = max(0, (out_info.logical_w - tw) // 2)
                cy = max(0, (out_info.logical_h - th) // 2)
                by_output.setdefault(out_name, []).append((cx, cy, tw, th))
    return by_output


def screenshot_focused_window_path(out_path: str) -> bool:
    """Ask Niri to capture the focused window natively (if supported) or return False."""
    try:
        res = subprocess.run(
            ["niri", "msg", "action", "screenshot-window", "--path", out_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3.0,
        )
        return res.returncode == 0
    except Exception:
        return False
