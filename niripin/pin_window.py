"""PixPin-style floating always-on-top Pin windows powered by Gtk4LayerShell."""

from __future__ import annotations

import math
import subprocess
import threading
from typing import Any, Callable

import cairo
import gi
from PIL import Image

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk4LayerShell", "1.0")
gi.require_version("Graphene", "1.0")
gi.require_version("Pango", "1.0")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Gdk, GLib, Graphene, Gtk, Gtk4LayerShell, Pango, PangoCairo

from .annotations import (
    PALETTE_COLORS,
    STROKE_PRESETS,
    Annotation,
    AnnotationStack,
    ToolType,
    draw_annotation,
    render_annotations_to_pil,
)
from .capture import copy_image_to_clipboard, copy_text_to_clipboard, save_image, send_notification
from .config import Config
from .ui_theme import PassThroughFixed, make_icon_button
from .vision_client import VisionClient

SHADOW_PAD = 12


def _pil_to_gdk_texture(img: Image.Image) -> Gdk.MemoryTexture:
    rgba = img.convert("RGBA")
    data = rgba.tobytes()
    return Gdk.MemoryTexture.new(
        rgba.width,
        rgba.height,
        Gdk.MemoryFormat.R8G8B8A8,
        GLib.Bytes.new(data),
        rgba.width * 4,
    )


def render_text_card_pil(text: str, font_family: str = "Noto Sans CJK SC", scale: float = 2.0) -> Image.Image:
    """Render clipboard plain text into a sleek dark HiDPI sticky note card (PixPin text-pin)."""
    text = text.strip()[:4000]
    pad = 18
    max_logical_w = 540
    # Measure with temporary 1x1 cairo surface
    tmp = cairo.ImageSurface(cairo.FORMAT_ARGB32, 1, 1)
    tcr = cairo.Context(tmp)
    layout = PangoCairo.create_layout(tcr)
    layout.set_font_description(Pango.FontDescription(f"{font_family} 13"))
    layout.set_width(int((max_logical_w - pad * 2) * Pango.SCALE))
    layout.set_wrap(Pango.WrapMode.WORD_CHAR)
    layout.set_text(text, -1)
    tw, th = layout.get_pixel_size()

    lw = max(140, min(max_logical_w, tw + pad * 2))
    lh = max(56, min(720, th + pad * 2))
    pw = int(round(lw * scale))
    ph = int(round(lh * scale))

    surf = cairo.ImageSurface(cairo.FORMAT_ARGB32, pw, ph)
    cr = cairo.Context(surf)
    cr.scale(scale, scale)

    # Dark frosted card background
    cr.set_source_rgba(0.10, 0.11, 0.15, 0.96)
    cr.rectangle(0, 0, lw, lh)
    cr.fill()

    layout2 = PangoCairo.create_layout(cr)
    layout2.set_font_description(Pango.FontDescription(f"{font_family} 13"))
    layout2.set_width(int((lw - pad * 2) * Pango.SCALE))
    layout2.set_wrap(Pango.WrapMode.WORD_CHAR)
    layout2.set_text(text, -1)
    cr.set_source_rgba(0.94, 0.96, 0.99, 0.98)
    cr.move_to(pad, pad)
    PangoCairo.show_layout(cr, layout2)

    surf.flush()
    raw = bytes(surf.get_data())
    bgra = Image.frombytes("RGBA", (pw, ph), raw)
    b, g, r, a = bgra.split()
    return Image.merge("RGBA", (r, g, b, a))


class PinCanvas(Gtk.Widget):
    """GPU-rendered pinned image + drop shadow + annotations + interactive OCR overlay."""

    def __init__(self, pin: "PinWindow") -> None:
        super().__init__()
        self._pin = pin
        self.set_focusable(False)

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        w = float(self.get_width())
        h = float(self.get_height())
        if w <= 0 or h <= 0:
            return
        pin = self._pin
        pad = float(SHADOW_PAD)
        img_w = max(1.0, w - pad * 2.0)
        img_h = max(1.0, h - pad * 2.0)

        # 1. Soft shadow + frame behind image
        cr_bg = snapshot.append_cairo(Graphene.Rect().init(0.0, 0.0, w, h))
        pin.draw_frame_shadow(cr_bg, pad, img_w, img_h)

        # 2. GPU native-DPI image texture
        img_rect = Graphene.Rect().init(pad, pad, img_w, img_h)
        snapshot.append_texture(pin.texture, img_rect)

        # 3. Border, annotations, OCR highlights, transient status badge
        cr_fg = snapshot.append_cairo(Graphene.Rect().init(0.0, 0.0, w, h))
        pin.draw_foreground_overlay(cr_fg, pad, img_w, img_h)


class PinWindow(Gtk.Window):
    """Always-on-top frameless pinned screenshot window (supports zoom, opacity, OCR, edit, fold, click-through)."""

    def __init__(
        self,
        app: Gtk.Application,
        cfg: Config,
        vision: VisionClient,
        image: Image.Image,
        monitor: Gdk.Monitor | None,
        pos_x: int,
        pos_y: int,
        logical_w: int,
        logical_h: int,
        ocr_data: dict[str, Any] | None = None,
        source_text: str | None = None,
        on_closed: Callable[["PinWindow"], None] | None = None,
        on_hide_all: Callable[[], None] | None = None,
        on_close_all: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(application=app)
        self.cfg = cfg
        self.vision = vision
        self.monitor = monitor
        self.on_closed_cb = on_closed
        self.on_hide_all_cb = on_hide_all
        self.on_close_all_cb = on_close_all

        self.base_image: Image.Image = image.convert("RGBA")
        self.texture: Gdk.MemoryTexture = _pil_to_gdk_texture(self.base_image)
        self.base_logical_w: float = float(max(32, logical_w))
        self.base_logical_h: float = float(max(32, logical_h))
        self.zoom: float = 1.0
        self.pin_opacity: float = max(0.15, min(1.0, cfg.pin_default_opacity))
        self.folded: bool = False
        self.click_through: bool = False
        self.source_text: str | None = source_text

        self.pos_x: int = max(0, pos_x - SHADOW_PAD)
        self.pos_y: int = max(0, pos_y - SHADOW_PAD)
        self._last_drag_us: int = 0

        # Secondary annotation state
        self.edit_mode: bool = False
        self.ann_stack = AnnotationStack()
        self.active_tool: ToolType = "arrow"
        self.active_color: str = cfg.default_color
        self.active_stroke: float = cfg.default_stroke_width
        self.active_mosaic: int = cfg.default_mosaic_size
        self.active_font_size: int = cfg.font_size
        self._filter_cache: dict[int, tuple[tuple[int, int, int, int, int], cairo.ImageSurface]] = {}
        self._text_entry: Gtk.Entry | None = None
        self._text_pos: tuple[float, float] | None = None

        # Interactive OCR overlay state
        self.ocr_data: dict[str, Any] | None = ocr_data
        self.ocr_active: bool = bool(ocr_data and (ocr_data.get("lines") or ocr_data.get("codes")))
        self.ocr_loading: bool = False
        self.ocr_selected: set[int] = set()
        self._ocr_drag_rect: tuple[float, float, float, float] | None = None

        # Transient HUD badge text (zoom / opacity / toast)
        self._badge_text: str | None = None
        self._badge_timer: int = 0
        self._hovered: bool = False

        # Configure window as LayerShell LAYER_TOP sticky floating pin
        self.add_css_class("niripin-pin")
        self.set_decorated(False)
        self.set_resizable(False)

        Gtk4LayerShell.init_for_window(self)
        Gtk4LayerShell.set_layer(self, Gtk4LayerShell.Layer.TOP)
        Gtk4LayerShell.set_namespace(self, "niripin-pin")
        if monitor is not None:
            Gtk4LayerShell.set_monitor(self, monitor)
        Gtk4LayerShell.set_anchor(self, Gtk4LayerShell.Edge.TOP, True)
        Gtk4LayerShell.set_anchor(self, Gtk4LayerShell.Edge.LEFT, True)
        Gtk4LayerShell.set_exclusive_zone(self, 0)
        Gtk4LayerShell.set_keyboard_mode(self, Gtk4LayerShell.KeyboardMode.ON_DEMAND)
        self._apply_margins()

        # Layout: vertical box -> Overlay(PinCanvas + Fixed for inline text) + optional edit bar
        self.outer_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.canvas_overlay = Gtk.Overlay()
        self.canvas = PinCanvas(self)
        self.canvas_overlay.set_child(self.canvas)

        self.text_fixed = PassThroughFixed()
        self.canvas_overlay.add_overlay(self.text_fixed)
        self.outer_box.append(self.canvas_overlay)

        self._tool_buttons: dict[str, Gtk.Button] = {}
        self._swatch_buttons: dict[str, Gtk.Button] = {}
        self.edit_bar = self._build_edit_bar()
        self.edit_bar.set_visible(False)
        self.outer_box.append(self.edit_bar)

        self.set_child(self.outer_box)
        self._menu_popover: Gtk.Popover | None = None

        self._update_size()
        self._connect_events()

    def _build_edit_bar(self) -> Gtk.Box:
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=3)
        bar.add_css_class("niripin-toolbar")
        bar.set_halign(Gtk.Align.CENTER)
        bar.set_margin_start(SHADOW_PAD)
        bar.set_margin_end(SHADOW_PAD)
        bar.set_margin_bottom(4)

        for tid, icon, tip in [
            ("rect", "rect", "矩形"),
            ("ellipse", "ellipse", "椭圆"),
            ("arrow", "arrow", "箭头"),
            ("brush", "brush", "画笔"),
            ("highlight", "highlight", "荧光笔"),
            ("mosaic", "mosaic", "马赛克"),
            ("blur", "blur", "模糊"),
            ("number", "number", "序号"),
            ("text", "text", "文字"),
        ]:
            btn = make_icon_button(icon, tip, lambda _b, t=tid: self._select_edit_tool(t), size=16)
            self._tool_buttons[tid] = btn
            bar.append(btn)

        sep = Gtk.Box()
        sep.add_css_class("niripin-sep")
        bar.append(sep)

        for col in PALETTE_COLORS[:6]:
            sw = Gtk.Button()
            sw.add_css_class("niripin-swatch")
            sw.set_can_focus(False)
            prov = Gtk.CssProvider()
            prov.load_from_string(f"button {{ background-color: {col}; }}")
            sw.get_style_context().add_provider(prov, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
            sw.connect("clicked", lambda _b, c=col: self._set_edit_color(c))
            self._swatch_buttons[col] = sw
            bar.append(sw)

        sep2 = Gtk.Box()
        sep2.add_css_class("niripin-sep")
        bar.append(sep2)
        bar.append(make_icon_button("undo", "撤销 (Ctrl+Z)", lambda _b: self._do_undo(), size=16))
        bar.append(make_icon_button("copy", "复制结果 (Ctrl+C)", lambda _b: self.copy_image(), size=16))
        bar.append(make_icon_button("check", "完成标注 (E)", lambda _b: self.toggle_edit_mode(), size=16, extra_class="confirm"))

        self._sync_edit_bar()
        return bar

    def _sync_edit_bar(self) -> None:
        for tid, btn in self._tool_buttons.items():
            if tid == self.active_tool:
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")
        for col, btn in self._swatch_buttons.items():
            if col.lower() == self.active_color.lower():
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")

    def _select_edit_tool(self, tool: ToolType) -> None:
        self._commit_text_entry()
        self.active_tool = tool
        self._sync_edit_bar()

    def _set_edit_color(self, color: str) -> None:
        self.active_color = color
        self._sync_edit_bar()

    # ── Geometry, margins, and multi-monitor handoff ──────────────────────────

    def _current_img_size(self) -> tuple[int, int]:
        if self.folded:
            return 96, 96
        w = max(36, int(round(self.base_logical_w * self.zoom)))
        h = max(36, int(round(self.base_logical_h * self.zoom)))
        return w, h

    def _update_size(self) -> None:
        iw, ih = self._current_img_size()
        cw = iw + SHADOW_PAD * 2
        ch = ih + SHADOW_PAD * 2
        self.canvas.set_size_request(cw, ch)
        total_h = ch + (44 if self.edit_mode and not self.folded else 0)
        total_w = max(cw, 450 if self.edit_mode and not self.folded else cw)
        self.set_default_size(total_w, total_h)
        self.canvas.queue_draw()

    def _apply_margins(self) -> None:
        Gtk4LayerShell.set_margin(self, Gtk4LayerShell.Edge.LEFT, int(self.pos_x))
        Gtk4LayerShell.set_margin(self, Gtk4LayerShell.Edge.TOP, int(self.pos_y))

    def _maybe_transfer_monitor(self) -> None:
        """Seamlessly hand off pin to adjacent monitor when dragged past screen border."""
        if self.monitor is None:
            return
        disp = Gdk.Display.get_default()
        if disp is None:
            return
        cur_g = self.monitor.get_geometry()
        iw, ih = self._current_img_size()
        cx_global = cur_g.x + self.pos_x + iw // 2
        cy_global = cur_g.y + self.pos_y + ih // 2

        mlist = disp.get_monitors()
        for i in range(mlist.get_n_items()):
            m = mlist.get_item(i)
            if m is self.monitor:
                continue
            mg = m.get_geometry()
            if mg.x <= cx_global < mg.x + mg.width and mg.y <= cy_global < mg.y + mg.height:
                self.monitor = m
                Gtk4LayerShell.set_monitor(self, m)
                self.pos_x = cx_global - mg.x - iw // 2
                self.pos_y = cy_global - mg.y - ih // 2
                self._apply_margins()
                return

    # ── Event handling ────────────────────────────────────────────────────────

    def _connect_events(self) -> None:
        motion = Gtk.EventControllerMotion()
        motion.connect("enter", self._on_enter)
        motion.connect("leave", self._on_leave)
        self.canvas.add_controller(motion)

        scroll = Gtk.EventControllerScroll()
        scroll.set_flags(Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.connect("scroll", self._on_scroll)
        self.canvas.add_controller(scroll)

        click_left = Gtk.GestureClick()
        click_left.set_button(1)
        click_left.connect("pressed", self._on_left_press)
        self.canvas.add_controller(click_left)

        click_mid = Gtk.GestureClick()
        click_mid.set_button(2)
        click_mid.connect("pressed", lambda *_a: self.close_pin())
        self.canvas.add_controller(click_mid)

        click_right = Gtk.GestureClick()
        click_right.set_button(3)
        click_right.connect("pressed", self._on_right_press)
        self.canvas.add_controller(click_right)

        drag = Gtk.GestureDrag()
        drag.set_button(1)
        drag.connect("drag-begin", self._on_drag_begin)
        drag.connect("drag-update", self._on_drag_update)
        drag.connect("drag-end", self._on_drag_end)
        self.canvas.add_controller(drag)

        key = Gtk.EventControllerKey()
        key.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key)

    def _on_enter(self, *_a: Any) -> None:
        self._hovered = True
        self.canvas.queue_draw()

    def _on_leave(self, *_a: Any) -> None:
        self._hovered = False
        self.canvas.queue_draw()

    def _on_scroll(self, ctrl: Gtk.EventControllerScroll, _dx: float, dy: float) -> bool:
        state = ctrl.get_current_event_state()
        ctrl_down = bool(state & Gdk.ModifierType.CONTROL_MASK)
        if ctrl_down:
            step = -0.06 if dy > 0 else 0.06
            self.pin_opacity = max(0.15, min(1.0, self.pin_opacity + step))
            self.set_opacity(self.pin_opacity)
            self._show_badge(f"透明度 {int(round(self.pin_opacity * 100))}%")
            return True

        if self.folded:
            return True

        factor = 0.91 if dy > 0 else 1.10
        new_zoom = max(0.15, min(5.0, self.zoom * factor))
        if abs(new_zoom - self.zoom) > 1e-4:
            old_w, old_h = self._current_img_size()
            self.zoom = new_zoom
            new_w, new_h = self._current_img_size()
            # Keep center roughly anchored while zooming
            self.pos_x += (old_w - new_w) // 2
            self.pos_y += (old_h - new_h) // 2
            self._apply_margins()
            self._update_size()
            self._show_badge(f"{int(round(self.zoom * 100))}%")
        return True

    def _on_left_press(self, _gesture: Gtk.GestureClick, n_press: int, x: float, y: float) -> None:
        if self.folded:
            if n_press >= 2:
                self.toggle_fold()
            return

        if self.ocr_active and not self.edit_mode:
            if self._try_click_ocr(x, y):
                return

        if n_press == 2 and not self.edit_mode:
            # PixPin double-click closes pin (or unfolds)
            self.close_pin()

    def _on_right_press(self, _gesture: Gtk.GestureClick, _n_press: int, x: float, y: float) -> None:
        self._show_context_menu(x, y)

    def _on_drag_begin(self, _gesture: Gtk.GestureDrag, x: float, y: float) -> None:
        self._commit_text_entry()
        self._drag_mode = "move"
        self._drag_start = (x, y)

        if self.folded:
            return

        # Convert widget coords to base-logical image coordinates (zoom-independent!)
        ix = (x - SHADOW_PAD) / max(self.zoom, 0.05)
        iy = (y - SHADOW_PAD) / max(self.zoom, 0.05)
        in_img = 0.0 <= ix <= self.base_logical_w and 0.0 <= iy <= self.base_logical_h

        if self.edit_mode and in_img:
            if self.active_tool == "text":
                self._open_text_entry(x, y, ix, iy)
                self._drag_mode = "none"
                return
            self._drag_mode = "draw"
            self.ann_stack.active = Annotation(
                kind=self.active_tool,
                color=self.active_color,
                stroke_width=self.active_stroke,
                x1=ix,
                y1=iy,
                x2=ix,
                y2=iy,
                points=[(ix, iy)] if self.active_tool in ("brush", "highlight") else [],
                font_family=self.cfg.font_family,
                font_size=self.active_font_size,
                number=self.ann_stack.next_number() if self.active_tool == "number" else 1,
                mosaic_size=self.active_mosaic,
            )
            self.canvas.queue_draw()
            return

        if self.ocr_active and in_img and self._hit_ocr_index(x, y) is not None:
            # Drag-select across OCR lines directly on the pinned image!
            self._drag_mode = "ocr_select"
            self._ocr_drag_rect = (x, y, 0.0, 0.0)
            self.canvas.queue_draw()
            return

        self._last_drag_us = 0

    def _on_drag_update(self, _gesture: Gtk.GestureDrag, ox: float, oy: float) -> None:
        if self._drag_mode == "move":
            # Guard against multiple motion events arriving before Wayland commits the margin shift
            now_us = GLib.get_monotonic_time()
            if now_us - self._last_drag_us < 14_000:
                return
            dx = int(round(ox))
            dy = int(round(oy))
            if dx == 0 and dy == 0:
                return
            self._last_drag_us = now_us
            self.pos_x += dx
            self.pos_y += dy
            self._apply_margins()
        elif self._drag_mode == "draw" and self.ann_stack.active is not None:
            sx0, sy0 = self._drag_start
            cx, cy = sx0 + ox, sy0 + oy
            ix = max(0.0, min(self.base_logical_w, (cx - SHADOW_PAD) / max(self.zoom, 0.05)))
            iy = max(0.0, min(self.base_logical_h, (cy - SHADOW_PAD) / max(self.zoom, 0.05)))
            ann = self.ann_stack.active
            if ann.kind in ("brush", "highlight"):
                if not ann.points or math.hypot(ix - ann.points[-1][0], iy - ann.points[-1][1]) >= 2.0:
                    ann.points.append((ix, iy))
            else:
                ann.x2, ann.y2 = ix, iy
            self.canvas.queue_draw()
        elif self._drag_mode == "ocr_select":
            sx0, sy0 = self._drag_start
            cx, cy = sx0 + ox, sy0 + oy
            rx, ry = min(sx0, cx), min(sy0, cy)
            rw, rh = abs(cx - sx0), abs(cy - sy0)
            self._ocr_drag_rect = (rx, ry, rw, rh)
            self._select_ocr_in_rect(rx, ry, rw, rh)
            self.canvas.queue_draw()

    def _on_drag_end(self, _gesture: Gtk.GestureDrag, _ox: float, _oy: float) -> None:
        mode = self._drag_mode
        self._drag_mode = "none"
        if mode == "move":
            self._maybe_transfer_monitor()
        elif mode == "draw" and self.ann_stack.active is not None:
            ann = self.ann_stack.active
            self.ann_stack.active = None
            self.ann_stack.push(ann)
            self.canvas.queue_draw()
        elif mode == "ocr_select":
            self._ocr_drag_rect = None
            if self.ocr_selected:
                txt = self._selected_ocr_text()
                if txt:
                    copy_text_to_clipboard(txt)
                    self._show_badge(f"已复制选中 {len(txt)} 字")
            self.canvas.queue_draw()

    def _on_key_pressed(self, _ctrl: Gtk.EventControllerKey, keyval: int, _keycode: int, state: Gdk.ModifierType) -> bool:
        if self._text_entry is not None and self._text_entry.has_focus():
            if keyval == Gdk.KEY_Escape:
                self._cancel_text_entry()
                return True
            return False

        ctrl_down = bool(state & Gdk.ModifierType.CONTROL_MASK)
        shift_down = bool(state & Gdk.ModifierType.SHIFT_MASK)

        if keyval == Gdk.KEY_Escape:
            if self.edit_mode:
                self.toggle_edit_mode()
                return True
            if self.ocr_active:
                self.ocr_active = False
                self.ocr_selected.clear()
                self.canvas.queue_draw()
                return True
            self.close_pin()
            return True

        if ctrl_down and keyval in (Gdk.KEY_c, Gdk.KEY_C):
            if self.ocr_active and self.ocr_selected:
                txt = self._selected_ocr_text()
                if txt:
                    copy_text_to_clipboard(txt)
                    self._show_badge(f"已复制 {len(txt)} 字")
                    return True
            self.copy_image()
            return True

        if ctrl_down and keyval in (Gdk.KEY_s, Gdk.KEY_S):
            self.save_pin_image()
            return True

        if ctrl_down and keyval in (Gdk.KEY_z, Gdk.KEY_Z):
            if shift_down:
                self.ann_stack.redo()
            else:
                self.ann_stack.undo()
            self.canvas.queue_draw()
            return True

        if not ctrl_down and keyval in (Gdk.KEY_o, Gdk.KEY_O):
            self.toggle_ocr()
            return True
        if not ctrl_down and keyval in (Gdk.KEY_e, Gdk.KEY_E):
            self.toggle_edit_mode()
            return True
        if not ctrl_down and keyval == Gdk.KEY_space:
            self.toggle_fold()
            return True
        if not ctrl_down and keyval in (Gdk.KEY_h, Gdk.KEY_H):
            self.set_click_through(True)
            return True
        if not ctrl_down and keyval in (Gdk.KEY_r, Gdk.KEY_R):
            if shift_down:
                self.flip_horizontal()
            else:
                self.rotate_90()
            return True
        if not ctrl_down and keyval == Gdk.KEY_1:
            self.zoom = 1.0
            self._update_size()
            self._show_badge("100%")
            return True
        if not ctrl_down and keyval in (Gdk.KEY_plus, Gdk.KEY_equal):
            self.zoom = min(5.0, self.zoom * 1.15)
            self._update_size()
            self._show_badge(f"{int(round(self.zoom * 100))}%")
            return True
        if not ctrl_down and keyval == Gdk.KEY_minus:
            self.zoom = max(0.15, self.zoom * 0.87)
            self._update_size()
            self._show_badge(f"{int(round(self.zoom * 100))}%")
            return True

        return False

    # ── Inline text annotation inside pin ─────────────────────────────────────

    def _open_text_entry(self, wx: float, wy: float, ix: float, iy: float) -> None:
        self._commit_text_entry()
        entry = Gtk.Entry()
        entry.add_css_class("niripin-text-entry")
        entry.set_placeholder_text("输入文字，Enter 确认…")
        entry.set_width_chars(14)
        entry.connect("activate", lambda _e: self._commit_text_entry())
        self._text_entry = entry
        self._text_pos = (ix, iy)
        self.text_fixed.put(entry, max(SHADOW_PAD, wx), max(SHADOW_PAD, wy - 10))
        entry.grab_focus()

    def _commit_text_entry(self) -> None:
        if self._text_entry is None or self._text_pos is None:
            return
        txt = self._text_entry.get_text().strip()
        ix, iy = self._text_pos
        self.text_fixed.remove(self._text_entry)
        self._text_entry = None
        self._text_pos = None
        if txt:
            self.ann_stack.push(
                Annotation(
                    kind="text",
                    color=self.active_color,
                    x1=ix,
                    y1=iy,
                    text=txt,
                    font_family=self.cfg.font_family,
                    font_size=self.active_font_size,
                )
            )
            self.canvas.queue_draw()

    def _cancel_text_entry(self) -> None:
        if self._text_entry is not None:
            self.text_fixed.remove(self._text_entry)
            self._text_entry = None
            self._text_pos = None

    # ── Pin Actions ───────────────────────────────────────────────────────────

    def _flattened_image(self) -> Image.Image:
        self._commit_text_entry()
        return render_annotations_to_pil(
            self.base_image, self.ann_stack.items, self.base_logical_w, self.base_logical_h
        )

    def copy_image(self) -> None:
        img = self._flattened_image()
        copy_image_to_clipboard(img)
        self._show_badge("已复制图片")

    def save_pin_image(self) -> None:
        img = self._flattened_image()
        path = save_image(img, self.cfg)
        self._show_badge(f"已保存 {path.name}")
        send_notification("NiriPin 贴图已保存", str(path), icon_path=path, enabled=self.cfg.show_notifications)

    def toggle_edit_mode(self) -> None:
        if self.folded:
            self.folded = False
        self._commit_text_entry()
        self.edit_mode = not self.edit_mode
        self.edit_bar.set_visible(self.edit_mode)
        self._update_size()
        self._show_badge("标注模式" if self.edit_mode else "浏览模式")

    def toggle_fold(self) -> None:
        self._commit_text_entry()
        if self.edit_mode:
            self.edit_mode = False
            self.edit_bar.set_visible(False)
        self.folded = not self.folded
        self._update_size()

    def rotate_90(self) -> None:
        self.base_image = self._flattened_image().rotate(-90, expand=True)
        self.ann_stack = AnnotationStack()
        self._filter_cache.clear()
        self.base_logical_w, self.base_logical_h = self.base_logical_h, self.base_logical_w
        self.texture = _pil_to_gdk_texture(self.base_image)
        self.ocr_data = None
        self.ocr_active = False
        self.ocr_selected.clear()
        self._update_size()
        self._show_badge("已旋转 90°")

    def flip_horizontal(self) -> None:
        self.base_image = self._flattened_image().transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        self.ann_stack = AnnotationStack()
        self._filter_cache.clear()
        self.texture = _pil_to_gdk_texture(self.base_image)
        self.ocr_data = None
        self.ocr_active = False
        self.ocr_selected.clear()
        self._update_size()
        self._show_badge("已水平翻转")

    def set_click_through(self, enabled: bool) -> None:
        self.click_through = enabled
        surf = self.get_surface()
        if surf is not None:
            if enabled:
                surf.set_input_region(cairo.Region())
                if self.pin_opacity > 0.7:
                    self.set_opacity(0.60)
                send_notification(
                    "NiriPin 鼠标穿透已开启",
                    "运行 `niripin unghost` 或按恢复快捷键可取消穿透",
                    enabled=self.cfg.show_notifications,
                )
            else:
                # None resets input region to full surface
                surf.set_input_region(None)
                self.set_opacity(self.pin_opacity)
                self._show_badge("已取消鼠标穿透")
        self.canvas.queue_draw()

    def _do_undo(self) -> None:
        if self.ann_stack.undo():
            self.canvas.queue_draw()

    # ── Direct OCR on Pinned Image ────────────────────────────────────────────

    def toggle_ocr(self) -> None:
        if self.folded:
            self.toggle_fold()
        if self.ocr_active:
            self.ocr_active = False
            self.ocr_selected.clear()
            self.canvas.queue_draw()
            return
        if self.ocr_data is not None:
            self.ocr_active = True
            self._show_badge("点击或框选图中文字复制")
            self.canvas.queue_draw()
            return
        if self.ocr_loading:
            return
        self.ocr_loading = True
        self._show_badge("OCR 识别中…")
        img = self._flattened_image()

        def _run() -> None:
            try:
                res = self.vision.ocr(img)
            except Exception as exc:
                res = {"ok": False, "error": str(exc)}
            GLib.idle_add(self._on_ocr_ready, res)

        threading.Thread(target=_run, daemon=True).start()

    def _on_ocr_ready(self, res: dict[str, Any]) -> bool:
        self.ocr_loading = False
        if not res.get("ok"):
            self._show_badge("识别失败")
            return False
        lines = res.get("lines") or []
        codes = res.get("codes") or []
        if not lines and not codes:
            self._show_badge("未识别到文字或二维码")
            return False
        self.ocr_data = res
        self.ocr_active = True
        self.ocr_selected.clear()
        self._show_badge(f"识别到 {len(lines)} 段文字 · 点击/框选复制")
        self.canvas.queue_draw()
        return False

    def _hit_ocr_index(self, wx: float, wy: float) -> int | None:
        if not self.ocr_data:
            return None
        iw, ih = self._current_img_size()
        img_w = max(1.0, float(self.ocr_data.get("width", self.base_image.width)))
        img_h = max(1.0, float(self.ocr_data.get("height", self.base_image.height)))
        rx = (wx - SHADOW_PAD) * img_w / float(iw)
        ry = (wy - SHADOW_PAD) * img_h / float(ih)
        for idx, item in enumerate(self.ocr_data.get("lines") or []):
            bx, by, bw, bh = item["rect"]
            if bx - 4 <= rx <= bx + bw + 4 and by - 4 <= ry <= by + bh + 4:
                return idx
        return None

    def _try_click_ocr(self, wx: float, wy: float) -> bool:
        idx = self._hit_ocr_index(wx, wy)
        if idx is None:
            return False
        if idx in self.ocr_selected:
            self.ocr_selected.remove(idx)
        else:
            self.ocr_selected.add(idx)
        txt = self._selected_ocr_text()
        if txt:
            copy_text_to_clipboard(txt)
            self._show_badge(f"已复制 {len(txt)} 字")
        self.canvas.queue_draw()
        return True

    def _select_ocr_in_rect(self, rx: float, ry: float, rw: float, rh: float) -> None:
        if not self.ocr_data:
            return
        iw, ih = self._current_img_size()
        img_w = max(1.0, float(self.ocr_data.get("width", self.base_image.width)))
        img_h = max(1.0, float(self.ocr_data.get("height", self.base_image.height)))
        sx1 = (rx - SHADOW_PAD) * img_w / float(iw)
        sy1 = (ry - SHADOW_PAD) * img_h / float(ih)
        sx2 = (rx + rw - SHADOW_PAD) * img_w / float(iw)
        sy2 = (ry + rh - SHADOW_PAD) * img_h / float(ih)
        picked: set[int] = set()
        for idx, item in enumerate(self.ocr_data.get("lines") or []):
            bx, by, bw, bh = item["rect"]
            if not (bx + bw < sx1 or bx > sx2 or by + bh < sy1 or by > sy2):
                picked.add(idx)
        self.ocr_selected = picked

    def _selected_ocr_text(self) -> str:
        if not self.ocr_data:
            return ""
        lines = self.ocr_data.get("lines") or []
        return "\n".join(lines[i]["text"] for i in sorted(self.ocr_selected) if i < len(lines))

    def copy_all_ocr(self) -> None:
        if self.source_text:
            copy_text_to_clipboard(self.source_text)
            self._show_badge("已复制文本")
            return
        if self.ocr_data and self.ocr_data.get("full_text"):
            txt = str(self.ocr_data["full_text"])
            copy_text_to_clipboard(txt)
            self._show_badge(f"已复制全部 {len(txt)} 字")
            return
        self.toggle_ocr()

    # ── Context Menu ──────────────────────────────────────────────────────────

    def _show_context_menu(self, x: float, y: float) -> None:
        if self._menu_popover is not None:
            self._menu_popover.popdown()
            self._menu_popover.unparent()
            self._menu_popover = None

        pop = Gtk.Popover()
        pop.set_parent(self.canvas)
        pop.set_has_arrow(False)
        rect = Gdk.Rectangle()
        rect.x, rect.y, rect.width, rect.height = int(x), int(y), 1, 1
        pop.set_pointing_to(rect)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.add_css_class("niripin-pin-menu")

        def add_item(label: str, cb: Callable[[], None]) -> None:
            btn = Gtk.Button(label=label)
            btn.add_css_class("niripin-menu-item")
            btn.set_halign(Gtk.Align.FILL)
            child = btn.get_child()
            if isinstance(child, Gtk.Label):
                child.set_xalign(0.0)
            btn.connect("clicked", lambda _b: (pop.popdown(), cb()))
            box.append(btn)

        add_item("复制图片 (Ctrl+C)", self.copy_image)
        add_item("保存图片 (Ctrl+S)", self.save_pin_image)
        if self.source_text:
            add_item("复制源文本", self.copy_all_ocr)
        add_item("关闭 OCR 选字 (O)" if self.ocr_active else "识别文字 / 二维码 (O)", self.toggle_ocr)
        if self.ocr_data and self.ocr_data.get("full_text"):
            add_item("复制全部识别文字", self.copy_all_ocr)
        if self.ocr_data and self.ocr_data.get("codes"):
            for code in self.ocr_data["codes"][:2]:
                ctext = str(code.get("text", ""))
                add_item(f"复制二维码：{ctext[:22]}", lambda t=ctext: (copy_text_to_clipboard(t), self._show_badge("已复制二维码")))
                if ctext.startswith(("http://", "https://")):
                    add_item("打开二维码链接", lambda u=ctext: subprocess.Popen(["xdg-open", u], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        add_item("退出二次标注 (E)" if self.edit_mode else "二次标注 (E)", self.toggle_edit_mode)
        add_item("还原大小 (Space)" if self.folded else "折叠为缩略图 (Space)", self.toggle_fold)
        add_item("恢复 100% 比例 (1)", lambda: (setattr(self, "zoom", 1.0), self._update_size(), self._show_badge("100%")))
        add_item("向右旋转 90° (R)", self.rotate_90)
        add_item("水平翻转 (Shift+R)", self.flip_horizontal)
        add_item("开启鼠标穿透 (H)", lambda: self.set_click_through(True))
        if self.on_hide_all_cb:
            add_item("隐藏全部贴图", self.on_hide_all_cb)
        if self.on_close_all_cb:
            add_item("关闭全部贴图", self.on_close_all_cb)
        add_item("关闭当前贴图 (Esc)", self.close_pin)

        pop.set_child(box)
        self._menu_popover = pop
        pop.popup()

    def close_pin(self) -> None:
        if self._menu_popover is not None:
            try:
                self._menu_popover.popdown()
                self._menu_popover.unparent()
            except Exception:
                pass
            self._menu_popover = None
        if self.on_closed_cb:
            self.on_closed_cb(self)
        try:
            self.close()
            self.destroy()
        except Exception:
            pass

    def _show_badge(self, text: str) -> None:
        self._badge_text = text
        if self._badge_timer:
            GLib.source_remove(self._badge_timer)
        self._badge_timer = GLib.timeout_add(1400, self._clear_badge)
        self.canvas.queue_draw()

    def _clear_badge(self) -> bool:
        self._badge_text = None
        self._badge_timer = 0
        self.canvas.queue_draw()
        return False

    # ── Rendering helpers ─────────────────────────────────────────────────────

    def draw_frame_shadow(self, cr: cairo.Context, pad: float, iw: float, ih: float) -> None:
        # Layered soft shadow around the pinned image
        for i in range(4, 0, -1):
            spread = i * 2.2
            alpha = 0.09 * (5 - i) * 0.45
            cr.set_source_rgba(0.0, 0.0, 0.0, alpha)
            cr.rectangle(pad - spread * 0.5, pad - spread * 0.3 + 2.0, iw + spread, ih + spread)
            cr.fill()

    def draw_foreground_overlay(self, cr: cairo.Context, pad: float, iw: float, ih: float) -> None:
        ar, ag, ab, _ = self.cfg.hex_to_rgba(self.cfg.accent_color, 1.0)

        # Secondary annotations (scaled cleanly to current zoom!)
        if not self.folded and (self.ann_stack.items or self.ann_stack.active):
            cr.save()
            cr.rectangle(pad, pad, iw, ih)
            cr.clip()
            cr.translate(pad, pad)
            cr.scale(self.zoom, self.zoom)
            rx = self.base_image.width / max(self.base_logical_w, 1.0)
            ry = self.base_image.height / max(self.base_logical_h, 1.0)
            for ann in self.ann_stack.all_drawable():
                draw_annotation(
                    cr,
                    ann,
                    base_pil=self.base_image,
                    sx=rx,
                    sy=ry,
                    filter_cache=self._filter_cache,
                )
            cr.restore()

        # Interactive OCR boxes right on top of pinned image!
        if not self.folded and self.ocr_active and self.ocr_data:
            img_w = max(1.0, float(self.ocr_data.get("width", self.base_image.width)))
            img_h = max(1.0, float(self.ocr_data.get("height", self.base_image.height)))
            ox = iw / img_w
            oy = ih / img_h
            cr.save()
            cr.rectangle(pad, pad, iw, ih)
            cr.clip()
            for idx, item in enumerate(self.ocr_data.get("lines") or []):
                bx, by, bw, bh = item["rect"]
                x0, y0, w0, h0 = pad + bx * ox, pad + by * oy, bw * ox, bh * oy
                picked = idx in self.ocr_selected
                cr.set_source_rgba(ar, ag, ab, 0.40 if picked else 0.16)
                cr.rectangle(x0, y0, w0, h0)
                cr.fill()
                cr.set_source_rgba(ar, ag, ab, 0.96 if picked else 0.65)
                cr.set_line_width(1.4 if picked else 0.9)
                cr.rectangle(x0, y0, w0, h0)
                cr.stroke()
            if self._ocr_drag_rect is not None:
                dx, dy, dw, dh = self._ocr_drag_rect
                cr.set_source_rgba(ar, ag, ab, 0.22)
                cr.rectangle(dx, dy, dw, dh)
                cr.fill()
                cr.set_source_rgba(ar, ag, ab, 0.95)
                cr.set_line_width(1.2)
                cr.rectangle(dx, dy, dw, dh)
                cr.stroke()
            cr.restore()

        # Crisp PixPin hairline border (accent glow when hovered/editing/OCR)
        cr.save()
        if self.edit_mode or self.ocr_active or self._hovered:
            cr.set_source_rgba(ar, ag, ab, 0.92)
            cr.set_line_width(1.8)
        else:
            cr.set_source_rgba(1.0, 1.0, 1.0, 0.26)
            cr.set_line_width(1.1)
        cr.rectangle(pad - 0.5, pad - 0.5, iw + 1.0, ih + 1.0)
        cr.stroke()
        cr.restore()

        # Transient badge (zoom %, opacity %, OCR status)
        if self._badge_text:
            cr.save()
            layout = PangoCairo.create_layout(cr)
            layout.set_font_description(Pango.FontDescription("Sans Bold 10"))
            layout.set_text(self._badge_text, -1)
            tw, th = layout.get_pixel_size()
            bw, bh = tw + 16.0, th + 10.0
            bx = pad + max(4.0, (iw - bw) * 0.5)
            by = pad + 8.0
            cr.set_source_rgba(0.08, 0.09, 0.13, 0.88)
            self._rounded_rect(cr, bx, by, bw, bh, 6.0)
            cr.fill()
            cr.set_source_rgba(0.96, 0.97, 1.0, 0.98)
            cr.move_to(bx + 8.0, by + 5.0)
            PangoCairo.show_layout(cr, layout)
            cr.restore()

    @staticmethod
    def _rounded_rect(cr: cairo.Context, x: float, y: float, w: float, h: float, r: float) -> None:
        r = min(r, w * 0.5, h * 0.5)
        cr.new_sub_path()
        cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
        cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
        cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
        cr.arc(x + r, y + r, r, math.pi, math.tau * 0.75)
        cr.close_path()
