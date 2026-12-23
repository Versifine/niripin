"""PixPin-inspired dark frosted-glass GTK4 styling and crisp Cairo vector icons."""

from __future__ import annotations

import math
from typing import Callable

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gtk


def build_css(accent: str = "#7aa2f7") -> str:
    return f"""
    window.niripin-overlay {{
        background-color: transparent;
    }}

    window.niripin-pin {{
        background-color: transparent;
    }}

    window.niripin-hud {{
        background-color: transparent;
    }}

    .niripin-toolbar {{
        background-color: rgba(20, 22, 29, 0.92);
        border: 1px solid rgba(255, 255, 255, 0.14);
        border-radius: 10px;
        padding: 4px 6px;
        box-shadow: 0 8px 28px rgba(0, 0, 0, 0.52);
    }}

    .niripin-subbar {{
        background-color: rgba(20, 22, 29, 0.92);
        border: 1px solid rgba(255, 255, 255, 0.12);
        border-radius: 9px;
        padding: 4px 8px;
        box-shadow: 0 6px 20px rgba(0, 0, 0, 0.45);
    }}

    .niripin-tool-btn {{
        min-width: 30px;
        min-height: 30px;
        padding: 4px;
        border-radius: 7px;
        border: none;
        background: transparent;
        color: rgba(242, 244, 248, 0.92);
        box-shadow: none;
        transition: background-color 110ms ease;
    }}

    .niripin-tool-btn:hover {{
        background-color: rgba(255, 255, 255, 0.12);
    }}

    .niripin-tool-btn.active {{
        background-color: {accent};
        color: #101218;
    }}

    .niripin-tool-btn.confirm {{
        background-color: rgba(52, 199, 89, 0.22);
        color: #5ae87b;
    }}

    .niripin-tool-btn.confirm:hover {{
        background-color: rgba(52, 199, 89, 0.38);
    }}

    .niripin-tool-btn.danger {{
        color: #ff6b6b;
    }}

    .niripin-tool-btn.danger:hover {{
        background-color: rgba(255, 82, 82, 0.22);
    }}

    .niripin-sep {{
        min-width: 1px;
        min-height: 18px;
        margin: 4px 3px;
        background-color: rgba(255, 255, 255, 0.14);
    }}

    .niripin-swatch {{
        min-width: 18px;
        min-height: 18px;
        padding: 0;
        border-radius: 999px;
        border: 2px solid rgba(255, 255, 255, 0.25);
        box-shadow: none;
    }}

    .niripin-swatch.active {{
        border: 2px solid #ffffff;
        box-shadow: 0 0 0 1.5px {accent};
    }}

    .niripin-size-btn {{
        min-width: 24px;
        min-height: 24px;
        padding: 0 5px;
        border-radius: 6px;
        border: none;
        background: transparent;
        color: rgba(235, 238, 246, 0.88);
        font-size: 11px;
        font-weight: 600;
    }}

    .niripin-size-btn:hover {{
        background-color: rgba(255, 255, 255, 0.12);
    }}

    .niripin-size-btn.active {{
        background-color: {accent};
        color: #101218;
    }}

    .niripin-text-entry {{
        background-color: rgba(16, 18, 24, 0.86);
        color: #ffffff;
        border: 1.5px solid {accent};
        border-radius: 6px;
        padding: 3px 7px;
        caret-color: {accent};
        box-shadow: 0 4px 16px rgba(0, 0, 0, 0.45);
    }}

    .niripin-ocr-panel {{
        background-color: rgba(20, 22, 29, 0.95);
        border: 1px solid rgba(255, 255, 255, 0.15);
        border-radius: 12px;
        padding: 10px 12px;
        color: #eef1f7;
        box-shadow: 0 10px 32px rgba(0, 0, 0, 0.6);
    }}

    .niripin-ocr-title {{
        font-weight: 700;
        font-size: 13px;
        color: {accent};
    }}

    .niripin-ocr-textview {{
        background-color: rgba(12, 14, 19, 0.88);
        color: #f0f3fa;
        border-radius: 8px;
        padding: 6px;
        font-size: 13px;
    }}

    .niripin-pill-btn {{
        padding: 4px 10px;
        min-height: 26px;
        border-radius: 7px;
        border: 1px solid rgba(255, 255, 255, 0.14);
        background-color: rgba(255, 255, 255, 0.08);
        color: #f0f3fa;
        font-size: 12px;
        font-weight: 600;
    }}

    .niripin-pill-btn:hover {{
        background-color: rgba(255, 255, 255, 0.16);
    }}

    .niripin-pill-btn.primary {{
        background-color: {accent};
        color: #101218;
        border-color: transparent;
    }}

    .niripin-pill-btn.danger {{
        background-color: rgba(255, 69, 58, 0.25);
        color: #ff7b72;
        border-color: rgba(255, 69, 58, 0.45);
    }}

    .niripin-hud-card {{
        background-color: rgba(18, 20, 27, 0.94);
        border: 1px solid rgba(255, 255, 255, 0.16);
        border-radius: 11px;
        padding: 7px 11px;
        color: #f2f4fa;
        box-shadow: 0 8px 28px rgba(0, 0, 0, 0.55);
    }}

    .niripin-hud-badge {{
        background-color: rgba(18, 20, 27, 0.88);
        border: 1px solid rgba(255, 255, 255, 0.15);
        border-radius: 7px;
        padding: 3px 9px;
        color: #f4f6fc;
        font-size: 12px;
        font-weight: 600;
    }}

    .niripin-pin-menu {{
        background-color: rgba(22, 24, 32, 0.96);
        border: 1px solid rgba(255, 255, 255, 0.14);
        border-radius: 10px;
        padding: 5px;
        color: #eef1f8;
    }}

    .niripin-menu-item {{
        padding: 5px 10px;
        border-radius: 6px;
        border: none;
        background: transparent;
        color: #eef1f8;
        font-size: 12.5px;
    }}

    .niripin-menu-item:hover {{
        background-color: rgba(255, 255, 255, 0.12);
    }}
    """


_CSS_PROVIDER: Gtk.CssProvider | None = None


def apply_theme(accent: str = "#7aa2f7") -> None:
    global _CSS_PROVIDER
    display = Gdk.Display.get_default()
    if display is None:
        return
    if _CSS_PROVIDER is not None:
        Gtk.StyleContext.remove_provider_for_display(display, _CSS_PROVIDER)
    provider = Gtk.CssProvider()
    provider.load_from_string(build_css(accent))
    Gtk.StyleContext.add_provider_for_display(display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
    _CSS_PROVIDER = provider


# ── Crisp Cairo-drawn vector icons (HiDPI sharp at 1.75x and 1.0x) ───────────


def _draw_icon_path(cr: cairo.Context, name: str, s: float) -> None:
    cr.set_line_width(1.75)
    cr.set_line_cap(cairo.LINE_CAP_ROUND)
    cr.set_line_join(cairo.LINE_JOIN_ROUND)
    p = s * 0.18
    w = s - 2 * p

    if name == "rect":
        cr.rectangle(p, p + w * 0.12, w, w * 0.76)
        cr.stroke()
    elif name == "ellipse":
        cr.save()
        cr.translate(s / 2, s / 2)
        cr.scale(w * 0.5, w * 0.38)
        cr.arc(0, 0, 1.0, 0, math.tau)
        cr.restore()
        cr.stroke()
    elif name == "arrow":
        x1, y1 = p, s - p
        x2, y2 = s - p, p
        cr.move_to(x1, y1)
        cr.line_to(x2, y2)
        cr.stroke()
        ang = math.atan2(y2 - y1, x2 - x1)
        hl = s * 0.28
        cr.move_to(x2 - hl * math.cos(ang - 0.45), y2 - hl * math.sin(ang - 0.45))
        cr.line_to(x2, y2)
        cr.line_to(x2 - hl * math.cos(ang + 0.45), y2 - hl * math.sin(ang + 0.45))
        cr.stroke()
    elif name == "line":
        cr.move_to(p, s - p)
        cr.line_to(s - p, p)
        cr.stroke()
    elif name == "brush":
        cr.move_to(p, s - p)
        cr.curve_to(s * 0.35, s * 0.2, s * 0.65, s * 0.8, s - p, p)
        cr.stroke()
    elif name == "highlight":
        cr.set_line_width(4.2)
        cr.move_to(p + 1, s * 0.55)
        cr.line_to(s - p - 1, s * 0.55)
        cr.stroke()
        cr.set_line_width(1.4)
        cr.move_to(p, s * 0.8)
        cr.line_to(s - p, s * 0.8)
        cr.stroke()
    elif name == "mosaic":
        cell = w / 3.0
        for r in range(3):
            for c in range(3):
                if (r + c) % 2 == 0:
                    cr.rectangle(p + c * cell, p + r * cell, cell, cell)
                    cr.fill()
        cr.set_line_width(1.2)
        cr.rectangle(p, p, w, w)
        cr.stroke()
    elif name == "blur":
        cx, cy = s / 2, s / 2
        cr.arc(cx, cy, w * 0.44, 0, math.tau)
        cr.stroke()
        cr.arc(cx, cy, w * 0.22, 0, math.tau)
        cr.stroke()
        cr.arc(cx, cy, 1.5, 0, math.tau)
        cr.fill()
    elif name == "text":
        cr.move_to(p + 1, p + 1)
        cr.line_to(s - p - 1, p + 1)
        cr.move_to(s / 2, p + 1)
        cr.line_to(s / 2, s - p)
        cr.move_to(s * 0.36, s - p)
        cr.line_to(s * 0.64, s - p)
        cr.stroke()
    elif name == "number":
        cr.arc(s / 2, s / 2, w * 0.48, 0, math.tau)
        cr.stroke()
        cr.move_to(s * 0.44, s * 0.38)
        cr.line_to(s * 0.52, s * 0.30)
        cr.line_to(s * 0.52, s * 0.68)
        cr.stroke()
    elif name == "undo":
        cr.arc(s * 0.54, s * 0.56, w * 0.34, -math.pi * 0.78, math.pi * 0.42)
        cr.stroke()
        ax, ay = s * 0.28, s * 0.36
        cr.move_to(ax, ay - 3.5)
        cr.line_to(ax - 1.5, ay + 1.5)
        cr.line_to(ax + 4.0, ay + 1.5)
        cr.stroke()
    elif name == "redo":
        cr.arc(s * 0.46, s * 0.56, w * 0.34, math.pi * 0.58, -math.pi * 0.22)
        cr.stroke()
        ax, ay = s * 0.72, s * 0.36
        cr.move_to(ax, ay - 3.5)
        cr.line_to(ax + 1.5, ay + 1.5)
        cr.line_to(ax - 4.0, ay + 1.5)
        cr.stroke()
    elif name == "ocr":
        # Four scan corners + center text bars
        d = w * 0.26
        for cx, cy, dx, dy in [
            (p, p, d, d),
            (s - p, p, -d, d),
            (p, s - p, d, -d),
            (s - p, s - p, -d, -d),
        ]:
            cr.move_to(cx, cy + dy)
            cr.line_to(cx, cy)
            cr.line_to(cx + dx, cy)
        cr.move_to(s * 0.34, s * 0.42)
        cr.line_to(s * 0.66, s * 0.42)
        cr.move_to(s * 0.34, s * 0.58)
        cr.line_to(s * 0.58, s * 0.58)
        cr.stroke()
    elif name == "pin":
        # Diagonal pushpin
        cr.move_to(s * 0.58, s * 0.20)
        cr.line_to(s * 0.80, s * 0.42)
        cr.line_to(s * 0.62, s * 0.56)
        cr.line_to(s * 0.44, s * 0.38)
        cr.close_path()
        cr.stroke()
        cr.move_to(s * 0.49, s * 0.51)
        cr.line_to(s * 0.22, s * 0.78)
        cr.stroke()
    elif name == "scroll":
        # Vertical film/scroll arrows
        cr.rectangle(s * 0.30, p, s * 0.40, w)
        cr.stroke()
        cr.move_to(s * 0.50, s * 0.34)
        cr.line_to(s * 0.50, s * 0.66)
        cr.move_to(s * 0.40, s * 0.56)
        cr.line_to(s * 0.50, s * 0.67)
        cr.line_to(s * 0.60, s * 0.56)
        cr.stroke()
    elif name == "record":
        cr.arc(s / 2, s / 2, w * 0.46, 0, math.tau)
        cr.stroke()
        cr.arc(s / 2, s / 2, w * 0.22, 0, math.tau)
        cr.fill()
    elif name == "gif":
        cr.rectangle(p, p + w * 0.14, w, w * 0.72)
        cr.stroke()
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(s * 0.34)
        ext = cr.text_extents("GIF")
        cr.move_to(s / 2 - ext.width / 2 - ext.x_bearing, s / 2 - ext.height / 2 - ext.y_bearing)
        cr.show_text("GIF")
    elif name == "save":
        cr.rectangle(p, p, w, w)
        cr.stroke()
        cr.rectangle(p + w * 0.22, p, w * 0.52, w * 0.34)
        cr.stroke()
        cr.rectangle(p + w * 0.22, p + w * 0.56, w * 0.56, w * 0.44)
        cr.stroke()
    elif name == "copy":
        cr.rectangle(p + w * 0.24, p + w * 0.24, w * 0.76, w * 0.76)
        cr.stroke()
        cr.move_to(p + w * 0.24, p + w * 0.76)
        cr.line_to(p, p + w * 0.76)
        cr.line_to(p, p)
        cr.line_to(p + w * 0.76, p)
        cr.line_to(p + w * 0.76, p + w * 0.24)
        cr.stroke()
    elif name == "check":
        cr.set_line_width(2.2)
        cr.move_to(p, s * 0.52)
        cr.line_to(s * 0.43, s - p - 1)
        cr.line_to(s - p, p + 1)
        cr.stroke()
    elif name == "close":
        cr.move_to(p + 1, p + 1)
        cr.line_to(s - p - 1, s - p - 1)
        cr.move_to(s - p - 1, p + 1)
        cr.line_to(p + 1, s - p - 1)
        cr.stroke()


def make_icon_button(
    icon_name: str,
    tooltip: str,
    on_click: Callable[[Gtk.Button], None],
    size: int = 18,
    extra_class: str | None = None,
) -> Gtk.Button:
    btn = Gtk.Button()
    btn.add_css_class("niripin-tool-btn")
    if extra_class:
        btn.add_css_class(extra_class)
    btn.set_tooltip_text(tooltip)
    btn.set_can_focus(False)

    da = Gtk.DrawingArea()
    da.set_content_width(size)
    da.set_content_height(size)

    def _draw(_area: Gtk.DrawingArea, cr: cairo.Context, width: int, height: int) -> None:
        rgba = btn.get_color()
        cr.set_source_rgba(rgba.red, rgba.green, rgba.blue, rgba.alpha)
        _draw_icon_path(cr, icon_name, float(min(width, height)))

    da.set_draw_func(_draw)
    btn.set_child(da)
    btn.connect("clicked", on_click)
    return btn


class PassThroughFixed(Gtk.Fixed):
    """Gtk.Fixed overlay that passes pointer hit-tests through empty space to widgets underneath."""

    def do_contains(self, x: float, y: float) -> bool:
        child = self.get_first_child()
        while child is not None:
            if child.get_visible() and child.get_can_target():
                ok, rect = child.compute_bounds(self)
                if ok:
                    rx = rect.origin.x
                    ry = rect.origin.y
                    rw = rect.size.width
                    rh = rect.size.height
                    if rx <= x <= rx + rw and ry <= y <= ry + rh:
                        return True
            child = child.get_next_sibling()
        return False
