"""Vector annotation model, hit-testing, mosaic/blur filters, and HiDPI Cairo renderer.

Shared by both the capture overlay and pinned floating windows so secondary
annotation on pinned screenshots works identically to capture-time annotation.
"""

from __future__ import annotations

import copy
import math
from dataclasses import dataclass, field
from typing import Literal

import cairo
import gi
from PIL import Image, ImageFilter

gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Pango, PangoCairo

ToolType = Literal[
    "none",
    "rect",
    "ellipse",
    "arrow",
    "line",
    "brush",
    "highlight",
    "mosaic",
    "blur",
    "number",
    "text",
]

PALETTE_COLORS = [
    "#ff3b30",  # Red (PixPin default)
    "#ff9500",  # Orange
    "#ffcc00",  # Yellow
    "#34c759",  # Green
    "#0a84ff",  # Blue
    "#af52de",  # Purple
    "#ffffff",  # White
    "#1c1c1e",  # Charcoal
]

STROKE_PRESETS = [2.0, 4.0, 7.0]


def hex_to_rgb(hex_color: str) -> tuple[float, float, float]:
    s = hex_color.lstrip("#")
    if len(s) == 3:
        s = "".join(c * 2 for c in s)
    if len(s) != 6:
        return (1.0, 0.23, 0.19)
    return (int(s[0:2], 16) / 255.0, int(s[2:4], 16) / 255.0, int(s[4:6], 16) / 255.0)


@dataclass
class Annotation:
    kind: ToolType
    color: str = "#ff3b30"
    stroke_width: float = 3.0
    # Coordinates are in logical canvas pixels relative to the cropped selection (0,0 = top-left of selection)
    x1: float = 0.0
    y1: float = 0.0
    x2: float = 0.0
    y2: float = 0.0
    points: list[tuple[float, float]] = field(default_factory=list)
    text: str = ""
    font_family: str = "Noto Sans CJK SC"
    font_size: int = 18
    number: int = 1
    mosaic_size: int = 12
    filled: bool = False

    def normalized_rect(self) -> tuple[float, float, float, float]:
        x = min(self.x1, self.x2)
        y = min(self.y1, self.y2)
        w = abs(self.x2 - self.x1)
        h = abs(self.y2 - self.y1)
        return x, y, w, h

    def translate(self, dx: float, dy: float) -> None:
        self.x1 += dx
        self.y1 += dy
        self.x2 += dx
        self.y2 += dy
        if self.points:
            self.points = [(px + dx, py + dy) for px, py in self.points]

    def hit_test(self, px: float, py: float, tol: float = 8.0) -> bool:
        if self.kind in ("rect", "mosaic", "blur"):
            x, y, w, h = self.normalized_rect()
            if self.kind in ("mosaic", "blur") or self.filled:
                return (x - tol) <= px <= (x + w + tol) and (y - tol) <= py <= (y + h + tol)
            in_outer = (x - tol) <= px <= (x + w + tol) and (y - tol) <= py <= (y + h + tol)
            in_inner = (x + tol) < px < (x + w - tol) and (y + tol) < py < (y + h - tol)
            return in_outer and not in_inner
        if self.kind == "ellipse":
            x, y, w, h = self.normalized_rect()
            cx, cy = x + w / 2.0, y + h / 2.0
            rx, ry = max(w / 2.0, 1.0), max(h / 2.0, 1.0)
            dist = ((px - cx) / rx) ** 2 + ((py - cy) / ry) ** 2
            return 0.65 <= dist <= 1.4
        if self.kind in ("arrow", "line"):
            return _point_segment_dist(px, py, self.x1, self.y1, self.x2, self.y2) <= max(tol, self.stroke_width + 4)
        if self.kind in ("brush", "highlight"):
            for i in range(max(0, len(self.points) - 1)):
                ax, ay = self.points[i]
                bx, by = self.points[i + 1]
                if _point_segment_dist(px, py, ax, ay, bx, by) <= max(tol, self.stroke_width * 1.5):
                    return True
            return False
        if self.kind == "number":
            r = max(14.0, self.stroke_width * 3.5)
            return math.hypot(px - self.x1, py - self.y1) <= r + tol
        if self.kind == "text":
            est_w = max(40.0, len(self.text) * self.font_size * 0.72)
            est_h = max(24.0, (self.text.count("\n") + 1) * self.font_size * 1.45)
            return (self.x1 - 4) <= px <= (self.x1 + est_w + 8) and (self.y1 - 4) <= py <= (self.y1 + est_h + 8)
        return False


def _point_segment_dist(px: float, py: float, x1: float, y1: float, x2: float, y2: float) -> float:
    dx, dy = x2 - x1, y2 - y1
    l2 = dx * dx + dy * dy
    if l2 <= 1e-6:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / l2))
    return math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))


class AnnotationStack:
    """Undo/redo manager for a list of annotations."""

    def __init__(self) -> None:
        self.items: list[Annotation] = []
        self._undo_stack: list[list[Annotation]] = []
        self._redo_stack: list[list[Annotation]] = []
        self.active: Annotation | None = None
        self.selected_idx: int | None = None

    def snapshot(self) -> None:
        self._undo_stack.append(copy.deepcopy(self.items))
        if len(self._undo_stack) > 60:
            self._undo_stack.pop(0)
        self._redo_stack.clear()

    def push(self, item: Annotation) -> None:
        self.snapshot()
        self.items.append(item)

    def delete_selected(self) -> bool:
        if self.selected_idx is not None and 0 <= self.selected_idx < len(self.items):
            self.snapshot()
            self.items.pop(self.selected_idx)
            self.selected_idx = None
            return True
        return False

    def undo(self) -> bool:
        if not self._undo_stack:
            return False
        self._redo_stack.append(copy.deepcopy(self.items))
        self.items = self._undo_stack.pop()
        self.selected_idx = None
        return True

    def redo(self) -> bool:
        if not self._redo_stack:
            return False
        self._undo_stack.append(copy.deepcopy(self.items))
        self.items = self._redo_stack.pop()
        self.selected_idx = None
        return True

    def clear(self) -> None:
        if self.items:
            self.snapshot()
            self.items.clear()
            self.selected_idx = None

    def next_number(self) -> int:
        nums = [it.number for it in self.items if it.kind == "number"]
        return (max(nums) + 1) if nums else 1

    def all_drawable(self) -> list[Annotation]:
        if self.active is not None:
            return [*self.items, self.active]
        return list(self.items)


def _pil_to_cairo_surface(pil_img: Image.Image) -> cairo.ImageSurface:
    """Convert PIL Image to Cairo ARGB32 surface (BGRA byte order on little-endian)."""
    rgba = pil_img.convert("RGBA")
    r, g, b, a = rgba.split()
    bgra = Image.merge("RGBA", (b, g, r, a))
    buf = bytearray(bgra.tobytes())
    stride = cairo.ImageSurface.format_stride_for_width(cairo.FORMAT_ARGB32, rgba.width)
    return cairo.ImageSurface.create_for_data(buf, cairo.FORMAT_ARGB32, rgba.width, rgba.height, stride)


def _cairo_surface_to_pil(surface: cairo.ImageSurface) -> Image.Image:
    surface.flush()
    w, h = surface.get_width(), surface.get_height()
    data = bytes(surface.get_data())
    bgra = Image.frombytes("RGBA", (w, h), data)
    b, g, r, a = bgra.split()
    return Image.merge("RGBA", (r, g, b, a))


def _draw_rounded_rect(cr: cairo.Context, x: float, y: float, w: float, h: float, radius: float) -> None:
    r = max(0.0, min(radius, w / 2.0, h / 2.0))
    if r <= 0.5:
        cr.rectangle(x, y, w, h)
        return
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, math.tau * 0.75)
    cr.close_path()


def _draw_tapered_arrow(cr: cairo.Context, x1: float, y1: float, x2: float, y2: float, stroke: float) -> None:
    """PixPin-style sleek tapered solid arrow."""
    dx, dy = x2 - x1, y2 - y1
    length = math.hypot(dx, dy)
    if length < 2.0:
        return
    ux, uy = dx / length, dy / length
    nx, ny = -uy, ux

    head_len = min(length * 0.65, max(13.0, stroke * 4.4))
    head_half_w = max(5.5, stroke * 2.15)
    neck_half_w = max(1.6, stroke * 0.68)
    tail_half_w = max(0.9, stroke * 0.28)

    bx = x2 - ux * head_len
    by = y2 - uy * head_len
    # Slight inward tuck at arrowhead base for crisp PixPin geometry
    nx_pt = x2 - ux * (head_len * 0.82)
    ny_pt = y2 - uy * (head_len * 0.82)

    cr.move_to(x1 + nx * tail_half_w, y1 + ny * tail_half_w)
    cr.line_to(nx_pt + nx * neck_half_w, ny_pt + ny * neck_half_w)
    cr.line_to(bx + nx * head_half_w, by + ny * head_half_w)
    cr.line_to(x2, y2)
    cr.line_to(bx - nx * head_half_w, by - ny * head_half_w)
    cr.line_to(nx_pt - nx * neck_half_w, ny_pt - ny * neck_half_w)
    cr.line_to(x1 - nx * tail_half_w, y1 - ny * tail_half_w)
    cr.close_path()
    cr.fill()


def _draw_smooth_polyline(cr: cairo.Context, pts: list[tuple[float, float]]) -> None:
    if len(pts) < 2:
        return
    cr.move_to(pts[0][0], pts[0][1])
    if len(pts) == 2:
        cr.line_to(pts[1][0], pts[1][1])
        return
    for i in range(1, len(pts) - 1):
        mx = (pts[i][0] + pts[i + 1][0]) * 0.5
        my = (pts[i][1] + pts[i + 1][1]) * 0.5
        cr.curve_to(pts[i][0], pts[i][1], pts[i][0], pts[i][1], mx, my)
    cr.line_to(pts[-1][0], pts[-1][1])


def _apply_region_filter_on_cairo(
    cr: cairo.Context,
    ann: Annotation,
    base_pil: Image.Image | None,
    sx: float,
    sy: float,
    origin_px: int = 0,
    origin_py: int = 0,
    filter_cache: dict[int, tuple[tuple[int, int, int, int, int], cairo.ImageSurface]] | None = None,
) -> None:
    """Render true pixelation mosaic or Gaussian blur using the underlying native PIL image."""
    x, y, w, h = ann.normalized_rect()
    if w < 2 or h < 2:
        return

    if base_pil is None:
        # Lightweight checkerboard preview fallback if no base image provided
        cr.save()
        cr.set_source_rgba(0.18, 0.2, 0.24, 0.78)
        cr.rectangle(x, y, w, h)
        cr.fill()
        cr.restore()
        return

    img_w, img_h = base_pil.size
    px1 = max(0, min(img_w - 1, int(round(origin_px + x * sx))))
    py1 = max(0, min(img_h - 1, int(round(origin_py + y * sy))))
    px2 = max(px1 + 1, min(img_w, int(round(origin_px + (x + w) * sx))))
    py2 = max(py1 + 1, min(img_h, int(round(origin_py + (y + h) * sy))))
    pw, ph = px2 - px1, py2 - py1
    if pw < 2 or ph < 2:
        return

    cache_key = (px1, py1, pw, ph, ann.mosaic_size)
    surf: cairo.ImageSurface | None = None
    aid = id(ann)
    if filter_cache is not None and aid in filter_cache and filter_cache[aid][0] == cache_key:
        surf = filter_cache[aid][1]
    else:
        patch = base_pil.crop((px1, py1, px2, py2))
        if ann.kind == "mosaic":
            block = max(4, int(round(ann.mosaic_size * max(sx, 1.0))))
            dw = max(1, pw // block)
            dh = max(1, ph // block)
            filtered = patch.resize((dw, dh), Image.Resampling.BILINEAR).resize(
                (pw, ph), Image.Resampling.NEAREST
            )
        else:
            radius = max(4.0, ann.mosaic_size * 0.9 * max(sx, 1.0))
            filtered = patch.filter(ImageFilter.GaussianBlur(radius=radius))
        surf = _pil_to_cairo_surface(filtered)
        if filter_cache is not None:
            filter_cache[aid] = (cache_key, surf)

    cr.save()
    cr.translate(x, y)
    cr.scale(w / float(pw), h / float(ph))
    cr.set_source_surface(surf, 0, 0)
    cr.paint()
    cr.restore()


def draw_annotation(
    cr: cairo.Context,
    ann: Annotation,
    base_pil: Image.Image | None = None,
    sx: float = 1.0,
    sy: float = 1.0,
    origin_px: int = 0,
    origin_py: int = 0,
    selected: bool = False,
    filter_cache: dict[int, tuple[tuple[int, int, int, int, int], cairo.ImageSurface]] | None = None,
) -> None:
    cr.save()
    r, g, b = hex_to_rgb(ann.color)
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    cr.set_line_join(cairo.LINE_JOIN_ROUND)

    if ann.kind in ("mosaic", "blur"):
        _apply_region_filter_on_cairo(cr, ann, base_pil, sx, sy, origin_px, origin_py, filter_cache)
        if selected:
            x, y, w, h = ann.normalized_rect()
            cr.set_source_rgba(0.48, 0.64, 0.97, 0.9)
            cr.set_dash([5, 4])
            cr.set_line_width(1.5)
            cr.rectangle(x, y, w, h)
            cr.stroke()
    elif ann.kind == "rect":
        x, y, w, h = ann.normalized_rect()
        if w >= 1 and h >= 1:
            _draw_rounded_rect(cr, x, y, w, h, radius=min(6.0, w * 0.12, h * 0.12))
            if ann.filled:
                cr.set_source_rgba(r, g, b, 0.22)
                cr.fill_preserve()
            cr.set_source_rgba(r, g, b, 1.0)
            cr.set_line_width(ann.stroke_width)
            cr.stroke()
    elif ann.kind == "ellipse":
        x, y, w, h = ann.normalized_rect()
        if w >= 2 and h >= 2:
            cr.save()
            cr.translate(x + w / 2.0, y + h / 2.0)
            cr.scale(w / 2.0, h / 2.0)
            cr.arc(0, 0, 1.0, 0, math.tau)
            cr.restore()
            if ann.filled:
                cr.set_source_rgba(r, g, b, 0.22)
                cr.fill_preserve()
            cr.set_source_rgba(r, g, b, 1.0)
            cr.set_line_width(ann.stroke_width)
            cr.stroke()
    elif ann.kind == "line":
        cr.set_source_rgba(r, g, b, 1.0)
        cr.set_line_width(ann.stroke_width)
        cr.move_to(ann.x1, ann.y1)
        cr.line_to(ann.x2, ann.y2)
        cr.stroke()
    elif ann.kind == "arrow":
        cr.set_source_rgba(r, g, b, 1.0)
        _draw_tapered_arrow(cr, ann.x1, ann.y1, ann.x2, ann.y2, ann.stroke_width)
    elif ann.kind == "brush":
        if len(ann.points) >= 2:
            cr.set_source_rgba(r, g, b, 1.0)
            cr.set_line_width(ann.stroke_width)
            _draw_smooth_polyline(cr, ann.points)
            cr.stroke()
    elif ann.kind == "highlight":
        if len(ann.points) >= 2:
            cr.set_source_rgba(r, g, b, 0.38)
            cr.set_line_width(max(12.0, ann.stroke_width * 4.2))
            cr.set_line_cap(cairo.LINE_CAP_SQUARE)
            _draw_smooth_polyline(cr, ann.points)
            cr.stroke()
    elif ann.kind == "number":
        rad = max(13.0, ann.stroke_width * 3.4)
        # Optional callout pointer if user dragged out a tail
        tail_dist = math.hypot(ann.x2 - ann.x1, ann.y2 - ann.y1)
        if tail_dist > rad + 6:
            ux = (ann.x2 - ann.x1) / tail_dist
            uy = (ann.y2 - ann.y1) / tail_dist
            nx, ny = -uy, ux
            cr.set_source_rgba(r, g, b, 0.96)
            cr.move_to(ann.x1 + nx * (rad * 0.45), ann.y1 + ny * (rad * 0.45))
            cr.line_to(ann.x2, ann.y2)
            cr.line_to(ann.x1 - nx * (rad * 0.45), ann.y1 - ny * (rad * 0.45))
            cr.close_path()
            cr.fill()
        # Shadow
        cr.set_source_rgba(0, 0, 0, 0.35)
        cr.arc(ann.x1 + 1.0, ann.y1 + 2.0, rad, 0, math.tau)
        cr.fill()
        # Badge circle + crisp white ring
        cr.set_source_rgba(r, g, b, 1.0)
        cr.arc(ann.x1, ann.y1, rad, 0, math.tau)
        cr.fill()
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.95)
        cr.set_line_width(2.0)
        cr.arc(ann.x1, ann.y1, rad, 0, math.tau)
        cr.stroke()
        # Number text
        layout = PangoCairo.create_layout(cr)
        desc = Pango.FontDescription(f"Sans Bold {max(10, int(rad * 0.92))}")
        layout.set_font_description(desc)
        layout.set_text(str(ann.number), -1)
        lw, lh = layout.get_pixel_size()
        cr.set_source_rgba(1.0, 1.0, 1.0, 1.0)
        cr.move_to(ann.x1 - lw / 2.0, ann.y1 - lh / 2.0)
        PangoCairo.show_layout(cr, layout)
    elif ann.kind == "text" and ann.text.strip():
        layout = PangoCairo.create_layout(cr)
        desc = Pango.FontDescription(f"{ann.font_family} Bold {ann.font_size}")
        layout.set_font_description(desc)
        layout.set_text(ann.text, -1)
        # Subtle contrasting shadow for legibility on any background
        lum = 0.299 * r + 0.587 * g + 0.114 * b
        if lum > 0.55:
            cr.set_source_rgba(0.0, 0.0, 0.0, 0.55)
        else:
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.55)
        cr.move_to(ann.x1 + 1.2, ann.y1 + 1.2)
        PangoCairo.show_layout(cr, layout)
        cr.set_source_rgba(r, g, b, 1.0)
        cr.move_to(ann.x1, ann.y1)
        PangoCairo.show_layout(cr, layout)
        if selected:
            lw, lh = layout.get_pixel_size()
            cr.set_source_rgba(0.48, 0.64, 0.97, 0.9)
            cr.set_dash([4, 3])
            cr.set_line_width(1.2)
            cr.rectangle(ann.x1 - 4, ann.y1 - 3, lw + 8, lh + 6)
            cr.stroke()

    if selected and ann.kind not in ("mosaic", "blur", "text"):
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.95)
        cr.set_line_width(1.5)
        cr.arc(ann.x1, ann.y1, 4.5, 0, math.tau)
        cr.stroke()
        if ann.kind in ("rect", "ellipse", "arrow", "line"):
            cr.arc(ann.x2, ann.y2, 4.5, 0, math.tau)
            cr.stroke()

    cr.restore()


def render_annotations_to_pil(
    cropped_pil: Image.Image,
    annotations: list[Annotation],
    logical_w: float,
    logical_h: float,
) -> Image.Image:
    """Flatten all annotations onto a native-resolution PIL image in exact z-order."""
    if not annotations:
        return cropped_pil.copy()

    phys_w, phys_h = cropped_pil.size
    sx = phys_w / float(max(logical_w, 1.0))
    sy = phys_h / float(max(logical_h, 1.0))

    surface = _pil_to_cairo_surface(cropped_pil)
    cr = cairo.Context(surface)

    for ann in annotations:
        if ann.kind in ("mosaic", "blur"):
            # Snapshot current flattened pixels so z-order blur/mosaic covers prior drawings too!
            current_pil = _cairo_surface_to_pil(surface)
            cr.save()
            cr.scale(sx, sy)
            draw_annotation(cr, ann, base_pil=current_pil, sx=sx, sy=sy, origin_px=0, origin_py=0)
            cr.restore()
        else:
            cr.save()
            cr.scale(sx, sy)
            draw_annotation(cr, ann, base_pil=None, sx=sx, sy=sy)
            cr.restore()

    return _cairo_surface_to_pil(surface)
