"""Parallel native-DPI Wayland screen capture, cropping, clipboard, and notifications."""

from __future__ import annotations

import datetime
import io
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from PIL import Image

from .config import Config
from .niri_ipc import OutputInfo


def parse_ppm_p6(data: bytes) -> tuple[int, int, bytes]:
    """Fast zero-copy binary PPM (P6) parser matching `grim -t ppm -` output."""
    if not data.startswith(b"P6"):
        raise ValueError("Not a P6 PPM stream")
    i = 2
    n = len(data)
    tokens: list[bytes] = []
    while len(tokens) < 3 and i < n:
        c = data[i : i + 1]
        if c in b" \t\r\n":
            i += 1
            continue
        if c == b"#":
            nl = data.find(b"\n", i)
            i = n if nl == -1 else nl + 1
            continue
        start = i
        while i < n and data[i : i + 1] not in b" \t\r\n#":
            i += 1
        tokens.append(data[start:i])
    # Skip exactly one whitespace byte after maxval
    if i < n and data[i : i + 1] in b" \t\r\n":
        i += 1
    w, h, maxval = int(tokens[0]), int(tokens[1]), int(tokens[2])
    if maxval != 255:
        raise ValueError(f"Unsupported PPM maxval: {maxval}")
    expected = w * h * 3
    rgb = data[i : i + expected]
    if len(rgb) < expected:
        raise ValueError(f"Truncated PPM payload: {len(rgb)} < {expected}")
    return w, h, rgb


@dataclass
class MonitorSnapshot:
    """Lossless 1:1 physical-pixel capture of a single output."""

    output_name: str
    phys_w: int
    phys_h: int
    logical_x: int
    logical_y: int
    logical_w: int
    logical_h: int
    scale: float
    rgb_bytes: bytes
    _pil_cache: Image.Image | None = None

    @property
    def sx(self) -> float:
        return self.phys_w / float(max(self.logical_w, 1))

    @property
    def sy(self) -> float:
        return self.phys_h / float(max(self.logical_h, 1))

    def to_pil(self) -> Image.Image:
        if self._pil_cache is None:
            self._pil_cache = Image.frombytes("RGB", (self.phys_w, self.phys_h), self.rgb_bytes)
        return self._pil_cache

    def logical_to_physical_rect(
        self, lx: float, ly: float, lw: float, lh: float, widget_w: float | None = None, widget_h: float | None = None
    ) -> tuple[int, int, int, int]:
        """Map logical overlay rect to exact clamped physical pixels on this monitor."""
        base_w = float(widget_w if widget_w and widget_w > 0 else self.logical_w)
        base_h = float(widget_h if widget_h and widget_h > 0 else self.logical_h)
        rx = self.phys_w / base_w
        ry = self.phys_h / base_h

        px1 = max(0, min(self.phys_w - 1, int(round(lx * rx))))
        py1 = max(0, min(self.phys_h - 1, int(round(ly * ry))))
        px2 = max(px1 + 1, min(self.phys_w, int(round((lx + lw) * rx))))
        py2 = max(py1 + 1, min(self.phys_h, int(round((ly + lh) * ry))))
        return px1, py1, px2 - px1, py2 - py1

    def crop_logical(
        self, lx: float, ly: float, lw: float, lh: float, widget_w: float | None = None, widget_h: float | None = None
    ) -> Image.Image:
        px, py, pw, ph = self.logical_to_physical_rect(lx, ly, lw, lh, widget_w, widget_h)
        return self.to_pil().crop((px, py, px + pw, py + ph)).copy()

    def pixel_rgb_at_logical(
        self, lx: float, ly: float, widget_w: float | None = None, widget_h: float | None = None
    ) -> tuple[int, int, int]:
        base_w = float(widget_w if widget_w and widget_w > 0 else self.logical_w)
        base_h = float(widget_h if widget_h and widget_h > 0 else self.logical_h)
        px = max(0, min(self.phys_w - 1, int(lx * self.phys_w / base_w)))
        py = max(0, min(self.phys_h - 1, int(ly * self.phys_h / base_h)))
        idx = (py * self.phys_w + px) * 3
        b = self.rgb_bytes
        return b[idx], b[idx + 1], b[idx + 2]


def capture_outputs_parallel(outputs: Iterable[OutputInfo]) -> dict[str, MonitorSnapshot]:
    """Capture all Wayland outputs in parallel at 1:1 native resolution via `grim -o`."""
    out_list = list(outputs)
    procs: list[tuple[OutputInfo, subprocess.Popen[bytes]]] = []
    for info in out_list:
        p = subprocess.Popen(
            ["grim", "-o", info.name, "-t", "ppm", "-"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        procs.append((info, p))

    snapshots: dict[str, MonitorSnapshot] = {}
    for info, p in procs:
        raw, _ = p.communicate(timeout=4.0)
        if p.returncode != 0 or not raw:
            continue
        pw, ph, rgb = parse_ppm_p6(raw)
        snapshots[info.name] = MonitorSnapshot(
            output_name=info.name,
            phys_w=pw,
            phys_h=ph,
            logical_x=info.logical_x,
            logical_y=info.logical_y,
            logical_w=info.logical_w,
            logical_h=info.logical_h,
            scale=info.scale,
            rgb_bytes=rgb,
        )
    return snapshots


def capture_single_output_region(
    output: OutputInfo, lx: int, ly: int, lw: int, lh: int, widget_w: int | None = None, widget_h: int | None = None
) -> Image.Image | None:
    """Capture one monitor natively and crop a logical sub-region (for scroll stitching)."""
    p = subprocess.Popen(
        ["grim", "-o", output.name, "-t", "ppm", "-"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    raw, _ = p.communicate(timeout=3.0)
    if p.returncode != 0 or not raw:
        return None
    pw, ph, rgb = parse_ppm_p6(raw)
    snap = MonitorSnapshot(
        output_name=output.name,
        phys_w=pw,
        phys_h=ph,
        logical_x=output.logical_x,
        logical_y=output.logical_y,
        logical_w=output.logical_w,
        logical_h=output.logical_h,
        scale=output.scale,
        rgb_bytes=rgb,
    )
    return snap.crop_logical(lx, ly, lw, lh, widget_w, widget_h)


def copy_image_to_clipboard(img: Image.Image) -> bool:
    """Copy PIL Image as lossless PNG into Wayland clipboard via wl-copy."""
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    data = buf.getvalue()
    try:
        # Run wl-copy detached in background (wl-copy forks itself to serve clipboard)
        proc = subprocess.Popen(
            ["wl-copy", "--type", "image/png"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        assert proc.stdin is not None
        proc.stdin.write(data)
        proc.stdin.close()
        proc.wait(timeout=2.0)
        return proc.returncode == 0
    except Exception:
        return False


def copy_text_to_clipboard(text: str) -> bool:
    try:
        proc = subprocess.Popen(
            ["wl-copy", "--type", "text/plain;charset=utf-8"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        assert proc.stdin is not None
        proc.stdin.write(text.encode("utf-8"))
        proc.stdin.close()
        proc.wait(timeout=2.0)
        return proc.returncode == 0
    except Exception:
        return False


def read_clipboard_image_or_text() -> tuple[str | None, Image.Image | str | None]:
    """Read current Wayland clipboard content: returns ('image', PIL.Image) or ('text', str)."""
    try:
        types = subprocess.check_output(
            ["wl-paste", "--list-types"], text=True, stderr=subprocess.DEVNULL, timeout=1.5
        ).splitlines()
    except Exception:
        return None, None

    img_types = [t for t in types if t.startswith("image/")]
    for preferred in ("image/png", "image/bmp", "image/jpeg", "image/webp"):
        if preferred in img_types:
            try:
                raw = subprocess.check_output(
                    ["wl-paste", "--type", preferred], stderr=subprocess.DEVNULL, timeout=2.5
                )
                return "image", Image.open(io.BytesIO(raw)).convert("RGBA")
            except Exception:
                pass
    if img_types:
        try:
            raw = subprocess.check_output(
                ["wl-paste", "--type", img_types[0]], stderr=subprocess.DEVNULL, timeout=2.5
            )
            return "image", Image.open(io.BytesIO(raw)).convert("RGBA")
        except Exception:
            pass

    for preferred in ("text/plain;charset=utf-8", "UTF8_STRING", "text/plain"):
        if preferred in types:
            try:
                txt = subprocess.check_output(
                    ["wl-paste", "--no-newline", "--type", preferred],
                    text=True,
                    stderr=subprocess.DEVNULL,
                    timeout=1.5,
                )
                if txt.strip():
                    return "text", txt
            except Exception:
                pass
    return None, None


def save_image(img: Image.Image, cfg: Config, custom_path: Path | None = None) -> Path:
    cfg.ensure_dirs()
    if custom_path is not None:
        target = custom_path
        target.parent.mkdir(parents=True, exist_ok=True)
    else:
        now = datetime.datetime.now()
        name = now.strftime(cfg.filename_pattern)
        target = cfg.save_dir / name
    img.save(target, format="PNG")
    return target


def send_notification(title: str, body: str, icon_path: Path | None = None, enabled: bool = True) -> None:
    if not enabled:
        return
    cmd = ["notify-send", "-a", "NiriPin", "-t", "2600"]
    if icon_path and icon_path.is_file():
        cmd.extend(["-i", str(icon_path)])
    cmd.extend([title, body])
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass
