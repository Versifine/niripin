"""Fullscreen per-monitor Gtk4LayerShell capture & in-place PixPin annotation overlay."""

from __future__ import annotations

import math
import subprocess
import threading
from dataclasses import dataclass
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
from .capture import (
    MonitorSnapshot,
    capture_outputs_parallel,
    copy_image_to_clipboard,
    copy_text_to_clipboard,
    save_image,
    send_notification,
)
from .config import Config
from .niri_ipc import OutputInfo, get_focused_output_name, get_outputs, get_visible_window_rects_by_output
from .ui_theme import PassThroughFixed, make_icon_button
from .vision_client import VisionClient

HANDLE_SIZE = 8
HANDLE_HIT = 11
MIN_SEL_SIZE = 6


@dataclass
class SelectionResult:
    """Payload returned when the overlay transitions to Pin / Scroll / Record."""

    output: OutputInfo
    monitor: Gdk.Monitor
    logical_rect: tuple[int, int, int, int]  # (x, y, w, h) relative to output
    widget_size: tuple[int, int]
    image: Image.Image  # Native physical-resolution image (with annotations flattened)
    ocr_data: dict[str, Any] | None = None


def _build_monitor_map() -> tuple[dict[str, Gdk.Monitor], dict[str, OutputInfo]]:
    display = Gdk.Display.get_default()
    gdk_mons: dict[str, Gdk.Monitor] = {}
    if display is not None:
        mlist = display.get_monitors()
        for i in range(mlist.get_n_items()):
            m = mlist.get_item(i)
            conn = m.get_connector() or f"monitor-{i}"
            gdk_mons[conn] = m

    outputs = get_outputs()
    # Fallback for non-Niri compositors where niri msg isn't available
    if not outputs:
        for name, m in gdk_mons.items():
            g = m.get_geometry()
            sc = float(m.get_scale() or m.get_scale_factor() or 1.0)
            outputs[name] = OutputInfo(
                name=name,
                logical_x=g.x,
                logical_y=g.y,
                logical_w=g.width,
                logical_h=g.height,
                physical_w=int(round(g.width * sc)),
                physical_h=int(round(g.height * sc)),
                scale=sc,
            )
    return gdk_mons, outputs


class CaptureCanvas(Gtk.Widget):
    """GPU-textured 1:1 native-DPI background + Cairo selection/annotation/magnifier canvas."""

    def __init__(self, overlay: "MonitorOverlay") -> None:
        super().__init__()
        self._overlay = overlay
        self.set_hexpand(True)
        self.set_vexpand(True)
        self.set_focusable(False)

    def do_snapshot(self, snapshot: Gtk.Snapshot) -> None:
        w = float(self.get_width())
        h = float(self.get_height())
        if w <= 0 or h <= 0:
            return
        ov = self._overlay

        # 1. GPU-accelerated native-DPI frozen screen texture (zero blur at 1.75x!)
        rect = Graphene.Rect().init(0.0, 0.0, w, h)
        snapshot.append_texture(ov.bg_texture, rect)

        # 2. Vector overlay layer (dim mask, smart snap box, selection, annotations, OCR boxes, magnifier)
        cr = snapshot.append_cairo(rect)
        ov.draw_canvas_overlay(cr, w, h)


class MonitorOverlay(Gtk.Window):
    """Fullscreen frozen capture & inline annotation window bound to one physical monitor."""

    def __init__(
        self,
        session: "CaptureSession",
        app: Gtk.Application,
        gdk_monitor: Gdk.Monitor,
        output: OutputInfo,
        snap: MonitorSnapshot,
        initial_boxes: list[tuple[int, int, int, int]],
        is_primary_focus: bool,
    ) -> None:
        super().__init__(application=app)
        self.session = session
        self.gdk_monitor = gdk_monitor
        self.output = output
        self.snap = snap
        self.cfg = session.cfg

        self.add_css_class("niripin-overlay")
        self.set_decorated(False)
        # Must remain resizable so gtk4-layer-shell stretches across all 4 anchored monitor edges!
        self.set_resizable(True)
        self.set_default_size(output.logical_w, output.logical_h)

        # Configure Gtk4LayerShell to cover the entire output (including bars)
        Gtk4LayerShell.init_for_window(self)
        Gtk4LayerShell.set_layer(self, Gtk4LayerShell.Layer.OVERLAY)
        Gtk4LayerShell.set_namespace(self, "niripin-overlay")
        Gtk4LayerShell.set_monitor(self, gdk_monitor)
        Gtk4LayerShell.set_exclusive_zone(self, -1)
        for edge in (
            Gtk4LayerShell.Edge.TOP,
            Gtk4LayerShell.Edge.BOTTOM,
            Gtk4LayerShell.Edge.LEFT,
            Gtk4LayerShell.Edge.RIGHT,
        ):
            Gtk4LayerShell.set_anchor(self, edge, True)
        Gtk4LayerShell.set_keyboard_mode(
            self,
            Gtk4LayerShell.KeyboardMode.EXCLUSIVE if is_primary_focus else Gtk4LayerShell.KeyboardMode.ON_DEMAND,
        )

        # Zero-copy native-DPI GPU texture from grim PPM RGB bytes
        gbytes = GLib.Bytes.new(snap.rgb_bytes)
        self.bg_texture = Gdk.MemoryTexture.new(
            snap.phys_w,
            snap.phys_h,
            Gdk.MemoryFormat.R8G8B8,
            gbytes,
            snap.phys_w * 3,
        )

        # State
        self.pointer_x: float = output.logical_w * 0.5
        self.pointer_y: float = output.logical_h * 0.5
        self.pointer_inside: bool = is_primary_focus

        self.smart_boxes: list[tuple[int, int, int, int]] = list(initial_boxes)
        self.hover_boxes_stack: list[tuple[int, int, int, int]] = []
        self.hover_box_idx: int = 0
        self.hover_rect: tuple[int, int, int, int] | None = None

        self.sel_rect: list[float] | None = None  # [x, y, w, h] in widget logical coords
        self.drag_mode: str | None = None  # 'create' | 'move' | 'resize_*' | 'draw' | 'move_ann'
        self.drag_start: tuple[float, float] = (0.0, 0.0)
        self.drag_orig_sel: list[float] = [0.0, 0.0, 0.0, 0.0]
        self.drag_moved: bool = False
        self.last_drag_pt: tuple[float, float] = (0.0, 0.0)

        # Annotation state
        self.ann_stack = AnnotationStack()
        self.active_tool: ToolType = "none"
        self.active_color: str = self.cfg.default_color
        self.active_stroke: float = self.cfg.default_stroke_width
        self.active_mosaic: int = self.cfg.default_mosaic_size
        self.active_font_size: int = self.cfg.font_size
        self.active_filled: bool = False
        self._filter_cache: dict[int, tuple[tuple[int, int, int, int, int], cairo.ImageSurface]] = {}

        # Inline text input state
        self._text_entry: Gtk.Entry | None = None
        self._text_pos: tuple[float, float] | None = None

        # Inline OCR state
        self.ocr_loading: bool = False
        self.ocr_result: dict[str, Any] | None = None
        self.ocr_selected_indices: set[int] = set()
        self._ocr_panel: Gtk.Widget | None = None

        # Toast message shown briefly on canvas
        self._toast_text: str | None = None
        self._toast_timer: int = 0

        # Build widget tree: Gtk.Overlay -> CaptureCanvas + Gtk.Fixed (floating toolbars / text entry / OCR panel)
        self.root_overlay = Gtk.Overlay()
        self.canvas = CaptureCanvas(self)
        self.root_overlay.set_child(self.canvas)

        self.hud_fixed = PassThroughFixed()
        self.hud_fixed.set_hexpand(True)
        self.hud_fixed.set_vexpand(True)
        self.root_overlay.add_overlay(self.hud_fixed)
        self.set_child(self.root_overlay)

        # Build floating toolbars (hidden until selection exists)
        self._tool_buttons: dict[str, Gtk.Button] = {}
        self._swatch_buttons: dict[str, Gtk.Button] = {}
        self._size_buttons: list[tuple[float, Gtk.Button]] = []
        self._fill_btn: Gtk.Button | None = None
        self._build_toolbars()
        self._connect_events()

    # ── Toolbar construction ──────────────────────────────────────────────────

    def _build_toolbars(self) -> None:
        self.toolbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=2)
        self.toolbar.add_css_class("niripin-toolbar")
        self.toolbar.set_visible(False)

        draw_tools: list[tuple[ToolType, str, str]] = [
            ("rect", "rect", "矩形 (1)"),
            ("ellipse", "ellipse", "椭圆 (2)"),
            ("arrow", "arrow", "箭头 (3)"),
            ("line", "line", "直线 (4)"),
            ("brush", "brush", "画笔 (5)"),
            ("highlight", "highlight", "高亮荧光笔 (6)"),
            ("mosaic", "mosaic", "马赛克 (7)"),
            ("blur", "blur", "高斯模糊 (8)"),
            ("number", "number", "序号标注 (9)"),
            ("text", "text", "文字标注 (T)"),
        ]
        for tool_id, icon, tip in draw_tools:
            btn = make_icon_button(icon, tip, lambda _b, t=tool_id: self.select_tool(t))
            self._tool_buttons[tool_id] = btn
            self.toolbar.append(btn)

        self._append_sep(self.toolbar)
        self.toolbar.append(make_icon_button("undo", "撤销 (Ctrl+Z)", lambda _b: self._do_undo()))
        self.toolbar.append(make_icon_button("redo", "重做 (Ctrl+Shift+Z)", lambda _b: self._do_redo()))

        self._append_sep(self.toolbar)
        self.toolbar.append(make_icon_button("ocr", "文字 / 二维码识别 (O)", lambda _b: self.run_ocr()))
        self.toolbar.append(make_icon_button("scroll", "长截图 / 滚动拼接 (L)", lambda _b: self.finish_scroll()))
        self.toolbar.append(make_icon_button("record", "录屏 MP4 (V)", lambda _b: self.finish_record("mp4")))
        self.toolbar.append(make_icon_button("gif", "录制 GIF (G)", lambda _b: self.finish_record("gif")))

        self._append_sep(self.toolbar)
        self.toolbar.append(make_icon_button("pin", "贴图到屏幕置顶 (P / F3)", lambda _b: self.finish_pin()))
        self.toolbar.append(make_icon_button("save", "保存图片 (Ctrl+S)", lambda _b: self.finish_save()))
        self.toolbar.append(
            make_icon_button("check", "复制到剪贴板并完成 (Enter / 双击)", lambda _b: self.finish_copy(), extra_class="confirm")
        )
        self.toolbar.append(make_icon_button("close", "取消 (Esc)", lambda _b: self.session.cancel(), extra_class="danger"))

        self.hud_fixed.put(self.toolbar, 0, 0)

        # Secondary option bar (color swatches, stroke/font/mosaic size, fill toggle)
        self.subbar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)
        self.subbar.add_css_class("niripin-subbar")
        self.subbar.set_visible(False)

        for idx, (label, val) in enumerate([("细", STROKE_PRESETS[0]), ("中", STROKE_PRESETS[1]), ("粗", STROKE_PRESETS[2])]):
            sb = Gtk.Button(label=label)
            sb.add_css_class("niripin-size-btn")
            sb.set_can_focus(False)
            sb.connect("clicked", lambda _b, v=val: self._set_stroke(v))
            self._size_buttons.append((val, sb))
            self.subbar.append(sb)

        self._append_sep(self.subbar)

        for col in PALETTE_COLORS:
            sw = Gtk.Button()
            sw.add_css_class("niripin-swatch")
            sw.set_can_focus(False)
            sw.set_tooltip_text(col.upper())
            prov = Gtk.CssProvider()
            prov.load_from_string(f"button {{ background-color: {col}; }}")
            sw.get_style_context().add_provider(prov, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
            sw.connect("clicked", lambda _b, c=col: self._set_color(c))
            self._swatch_buttons[col] = sw
            self.subbar.append(sw)

        self._append_sep(self.subbar)
        fill_btn = Gtk.Button(label="填充")
        fill_btn.add_css_class("niripin-size-btn")
        fill_btn.set_can_focus(False)
        fill_btn.connect("clicked", lambda _b: self._toggle_fill())
        self._fill_btn = fill_btn
        self.subbar.append(fill_btn)

        self.hud_fixed.put(self.subbar, 0, 0)
        self._sync_subbar_state()

    @staticmethod
    def _append_sep(box: Gtk.Box) -> None:
        sep = Gtk.Box()
        sep.add_css_class("niripin-sep")
        box.append(sep)

    def _sync_subbar_state(self) -> None:
        for col, btn in self._swatch_buttons.items():
            if col.lower() == self.active_color.lower():
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")
        for val, btn in self._size_buttons:
            if abs(val - self.active_stroke) < 0.6:
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")
        if self._fill_btn is not None:
            self._fill_btn.set_visible(self.active_tool in ("rect", "ellipse"))
            if self.active_filled:
                self._fill_btn.add_css_class("active")
            else:
                self._fill_btn.remove_css_class("active")

    def select_tool(self, tool: ToolType) -> None:
        self._commit_text_entry()
        if self.active_tool == tool:
            self.active_tool = "none"
        else:
            self.active_tool = tool
        self.ann_stack.selected_idx = None
        for tid, btn in self._tool_buttons.items():
            if tid == self.active_tool:
                btn.add_css_class("active")
            else:
                btn.remove_css_class("active")
        self._sync_subbar_state()
        self._position_toolbars()
        self.canvas.queue_draw()

    def _set_color(self, color: str) -> None:
        self.active_color = color
        self._sync_subbar_state()
        if self._text_entry is not None:
            self._apply_text_entry_style()

    def _set_stroke(self, width: float) -> None:
        self.active_stroke = width
        if width <= 2.5:
            self.active_mosaic = 8
            self.active_font_size = 15
        elif width <= 5.0:
            self.active_mosaic = 13
            self.active_font_size = 20
        else:
            self.active_mosaic = 20
            self.active_font_size = 28
        self._sync_subbar_state()

    def _toggle_fill(self) -> None:
        self.active_filled = not self.active_filled
        self._sync_subbar_state()

    # ── Event controllers ─────────────────────────────────────────────────────

    def _connect_events(self) -> None:
        motion = Gtk.EventControllerMotion()
        motion.connect("enter", self._on_motion_enter)
        motion.connect("leave", self._on_motion_leave)
        motion.connect("motion", self._on_motion)
        self.canvas.add_controller(motion)

        click_left = Gtk.GestureClick()
        click_left.set_button(1)
        click_left.connect("pressed", self._on_left_press)
        click_left.connect("released", self._on_left_release)
        self.canvas.add_controller(click_left)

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
        key.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        key.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key)

    def _on_motion_enter(self, _ctrl: Gtk.EventControllerMotion, x: float, y: float) -> None:
        self.pointer_inside = True
        self.pointer_x, self.pointer_y = x, y
        self.session.focus_overlay(self)
        self._update_hover_box()
        self.canvas.queue_draw()

    def _on_motion_leave(self, _ctrl: Gtk.EventControllerMotion) -> None:
        self.pointer_inside = False
        if self.sel_rect is None:
            self.hover_rect = None
        self.canvas.queue_draw()

    def _on_motion(self, _ctrl: Gtk.EventControllerMotion, x: float, y: float) -> None:
        self.pointer_inside = True
        self.pointer_x, self.pointer_y = x, y
        if self.sel_rect is None:
            self._update_hover_box()
            self.canvas.set_cursor_from_name("crosshair")
        elif self.drag_mode is None:
            self._update_cursor_for_pos(x, y)
        self.canvas.queue_draw()

    def _update_hover_box(self) -> None:
        if not self.cfg.smart_snap or self.sel_rect is not None:
            self.hover_rect = None
            return
        mx, my = self.pointer_x, self.pointer_y
        enclosing = [
            b for b in self.smart_boxes if b[0] <= mx <= b[0] + b[2] and b[1] <= my <= b[1] + b[3]
        ]
        # Append full monitor rect as outermost fallback
        w = max(1, self.canvas.get_width() or self.output.logical_w)
        h = max(1, self.canvas.get_height() or self.output.logical_h)
        full = (0, 0, w, h)
        if full not in enclosing:
            enclosing.append(full)
        enclosing.sort(key=lambda r: r[2] * r[3])
        if enclosing != self.hover_boxes_stack:
            self.hover_boxes_stack = enclosing
            self.hover_box_idx = 0
        self.hover_rect = self.hover_boxes_stack[min(self.hover_box_idx, len(self.hover_boxes_stack) - 1)]

    def _hit_handle(self, x: float, y: float) -> str | None:
        if self.sel_rect is None:
            return None
        sx, sy, sw, sh = self.sel_rect
        pts = {
            "nw": (sx, sy),
            "n": (sx + sw / 2, sy),
            "ne": (sx + sw, sy),
            "e": (sx + sw, sy + sh / 2),
            "se": (sx + sw, sy + sh),
            "s": (sx + sw / 2, sy + sh),
            "sw": (sx, sy + sh),
            "w": (sx, sy + sh / 2),
        }
        for name, (hx, hy) in pts.items():
            if abs(x - hx) <= HANDLE_HIT and abs(y - hy) <= HANDLE_HIT:
                return name
        return None

    def _in_selection(self, x: float, y: float) -> bool:
        if self.sel_rect is None:
            return False
        sx, sy, sw, sh = self.sel_rect
        return sx <= x <= sx + sw and sy <= y <= sy + sh

    def _update_cursor_for_pos(self, x: float, y: float) -> None:
        h = self._hit_handle(x, y)
        if h in ("nw", "se"):
            self.canvas.set_cursor_from_name("nwse-resize")
        elif h in ("ne", "sw"):
            self.canvas.set_cursor_from_name("nesw-resize")
        elif h in ("n", "s"):
            self.canvas.set_cursor_from_name("ns-resize")
        elif h in ("e", "w"):
            self.canvas.set_cursor_from_name("ew-resize")
        elif self._in_selection(x, y):
            if self.active_tool == "text":
                self.canvas.set_cursor_from_name("text")
            elif self.active_tool != "none":
                self.canvas.set_cursor_from_name("crosshair")
            else:
                self.canvas.set_cursor_from_name("grab")
        else:
            self.canvas.set_cursor_from_name("default")

    def _on_left_press(self, _gesture: Gtk.GestureClick, n_press: int, x: float, y: float) -> None:
        self.session.focus_overlay(self)
        # Check OCR box click toggle first if OCR results are active
        if self.ocr_result and self.sel_rect and self._in_selection(x, y) and self.active_tool == "none":
            if self._try_click_ocr_box(x, y):
                return

        if n_press == 2 and self.sel_rect is not None and self.active_tool == "none" and self._in_selection(x, y):
            # Double-click inside selection -> instant copy & exit (PixPin muscle memory!)
            self.finish_copy()

    def _on_left_release(self, _gesture: Gtk.GestureClick, _n_press: int, _x: float, _y: float) -> None:
        pass

    def _on_right_press(self, _gesture: Gtk.GestureClick, _n_press: int, _x: float, _y: float) -> None:
        if self._text_entry is not None:
            self._cancel_text_entry()
            return
        if self.active_tool != "none":
            self.select_tool(self.active_tool)
            return
        if self.sel_rect is not None:
            # Right-click resets selection back to hover-snap mode (PixPin behavior!)
            self.clear_selection()
        else:
            self.session.cancel()

    def _on_drag_begin(self, _gesture: Gtk.GestureDrag, x: float, y: float) -> None:
        self.session.focus_overlay(self)
        self._commit_text_entry()
        self.pointer_x, self.pointer_y = x, y
        self.drag_start = (x, y)
        self.last_drag_pt = (x, y)
        self.drag_moved = False

        # Clear selection on any sibling monitor
        self.session.clear_other_selections(self)

        if self.sel_rect is None:
            self._update_hover_box()
            self.drag_mode = "create"
            return

        handle = self._hit_handle(x, y)
        if handle is not None:
            self.drag_mode = f"resize_{handle}"
            self.drag_orig_sel = list(self.sel_rect)
            return

        if self._in_selection(x, y):
            rel_x = x - self.sel_rect[0]
            rel_y = y - self.sel_rect[1]

            if self.active_tool == "text":
                self._open_text_entry(x, y)
                self.drag_mode = None
                return

            if self.active_tool != "none":
                self.drag_mode = "draw"
                ann = Annotation(
                    kind=self.active_tool,
                    color=self.active_color,
                    stroke_width=self.active_stroke,
                    x1=rel_x,
                    y1=rel_y,
                    x2=rel_x,
                    y2=rel_y,
                    points=[(rel_x, rel_y)] if self.active_tool in ("brush", "highlight") else [],
                    font_family=self.cfg.font_family,
                    font_size=self.active_font_size,
                    number=self.ann_stack.next_number() if self.active_tool == "number" else 1,
                    mosaic_size=self.active_mosaic,
                    filled=self.active_filled,
                )
                self.ann_stack.active = ann
                self.canvas.queue_draw()
                return

            # If clicking directly on an OCR text box, let _on_left_press toggle selection instead of dragging
            if self.ocr_result and self._hit_ocr_box_index(x, y) is not None:
                self.drag_mode = None
                return

            # Pointer mode: check if clicking an existing annotation to drag it
            hit_idx = None
            for idx in range(len(self.ann_stack.items) - 1, -1, -1):
                if self.ann_stack.items[idx].hit_test(rel_x, rel_y):
                    hit_idx = idx
                    break
            if hit_idx is not None:
                self.ann_stack.selected_idx = hit_idx
                self.ann_stack.snapshot()
                self.drag_mode = "move_ann"
                self.canvas.queue_draw()
                return

            self.ann_stack.selected_idx = None
            self.drag_mode = "move"
            self.drag_orig_sel = list(self.sel_rect)
            return

        # Clicked outside existing selection with no active tool -> start new selection
        if self.active_tool == "none":
            self.clear_selection()
            self.drag_mode = "create"

    def _on_drag_update(self, _gesture: Gtk.GestureDrag, ox: float, oy: float) -> None:
        sx0, sy0 = self.drag_start
        cx, cy = sx0 + ox, sy0 + oy
        cw = float(max(1, self.canvas.get_width() or self.output.logical_w))
        ch = float(max(1, self.canvas.get_height() or self.output.logical_h))
        cx = max(0.0, min(cw, cx))
        cy = max(0.0, min(ch, cy))
        self.pointer_x, self.pointer_y = cx, cy

        if math.hypot(ox, oy) >= 4.0:
            self.drag_moved = True

        mode = self.drag_mode
        if mode == "create":
            if self.drag_moved:
                x = min(sx0, cx)
                y = min(sy0, cy)
                w = abs(cx - sx0)
                h = abs(cy - sy0)
                self.sel_rect = [x, y, max(1.0, w), max(1.0, h)]
                self.toolbar.set_visible(False)
                self.subbar.set_visible(False)
        elif mode == "move" and self.sel_rect is not None:
            if self.drag_moved and self._ocr_panel is not None:
                self._dismiss_ocr_panel()
            ox0, oy0, ow, oh = self.drag_orig_sel
            nx = max(0.0, min(cw - ow, ox0 + ox))
            ny = max(0.0, min(ch - oh, oy0 + oy))
            self.sel_rect = [nx, ny, ow, oh]
            self._position_toolbars()
        elif mode and mode.startswith("resize_") and self.sel_rect is not None:
            if self.drag_moved and self._ocr_panel is not None:
                self._dismiss_ocr_panel()
            handle = mode.split("_", 1)[1]
            ox0, oy0, ow, oh = self.drag_orig_sel
            x1, y1, x2, y2 = ox0, oy0, ox0 + ow, oy0 + oh
            if "w" in handle:
                x1 = min(x2 - MIN_SEL_SIZE, max(0.0, ox0 + ox))
            if "e" in handle:
                x2 = max(x1 + MIN_SEL_SIZE, min(cw, ox0 + ow + ox))
            if "n" in handle:
                y1 = min(y2 - MIN_SEL_SIZE, max(0.0, oy0 + oy))
            if "s" in handle:
                y2 = max(y1 + MIN_SEL_SIZE, min(ch, oy0 + oh + oy))
            self.sel_rect = [x1, y1, x2 - x1, y2 - y1]
            self._position_toolbars()
        elif mode == "draw" and self.sel_rect is not None and self.ann_stack.active is not None:
            rel_x = max(0.0, min(self.sel_rect[2], cx - self.sel_rect[0]))
            rel_y = max(0.0, min(self.sel_rect[3], cy - self.sel_rect[1]))
            ann = self.ann_stack.active
            if ann.kind in ("brush", "highlight"):
                if not ann.points or math.hypot(rel_x - ann.points[-1][0], rel_y - ann.points[-1][1]) >= 2.0:
                    ann.points.append((rel_x, rel_y))
            else:
                ann.x2, ann.y2 = rel_x, rel_y
        elif mode == "move_ann" and self.ann_stack.selected_idx is not None:
            dx = cx - self.last_drag_pt[0]
            dy = cy - self.last_drag_pt[1]
            self.ann_stack.items[self.ann_stack.selected_idx].translate(dx, dy)
            self.last_drag_pt = (cx, cy)

        self.canvas.queue_draw()

    def _on_drag_end(self, _gesture: Gtk.GestureDrag, _ox: float, _oy: float) -> None:
        mode = self.drag_mode
        self.drag_mode = None

        if mode == "create":
            if not self.drag_moved and self.hover_rect is not None:
                # Smart single-click snap!
                self.sel_rect = [float(v) for v in self.hover_rect]
            elif self.sel_rect is not None and (self.sel_rect[2] < MIN_SEL_SIZE or self.sel_rect[3] < MIN_SEL_SIZE):
                self.sel_rect = None
            if self.sel_rect is not None:
                self._on_selection_ready()
        elif mode == "draw" and self.ann_stack.active is not None:
            ann = self.ann_stack.active
            self.ann_stack.active = None
            valid = True
            if ann.kind in ("rect", "ellipse", "mosaic", "blur"):
                _, _, rw, rh = ann.normalized_rect()
                valid = rw >= 3 and rh >= 3
            elif ann.kind in ("arrow", "line"):
                valid = math.hypot(ann.x2 - ann.x1, ann.y2 - ann.y1) >= 4
            elif ann.kind in ("brush", "highlight"):
                valid = len(ann.points) >= 2
            if valid:
                self.ann_stack.push(ann)
        elif mode in ("move",) or (mode and mode.startswith("resize_")):
            self._position_toolbars()

        self.canvas.queue_draw()

    def _on_selection_ready(self) -> None:
        self._position_toolbars()
        # Handle instant workflow modes triggered by dedicated hotkeys
        if self.session.mode == "ocr":
            self.session.mode = "region"
            self.run_ocr()
        elif self.session.mode == "scroll":
            self.session.mode = "region"
            self.finish_scroll()
        elif self.session.mode == "record_mp4":
            self.session.mode = "region"
            self.finish_record("mp4")
        elif self.session.mode == "record_gif":
            self.session.mode = "region"
            self.finish_record("gif")

    def select_fullscreen(self) -> None:
        cw = float(max(1, self.canvas.get_width() or self.output.logical_w))
        ch = float(max(1, self.canvas.get_height() or self.output.logical_h))
        self.sel_rect = [0.0, 0.0, cw, ch]
        self._position_toolbars()
        self.canvas.queue_draw()

    def clear_selection(self) -> None:
        self._commit_text_entry()
        self._dismiss_ocr_panel()
        self.sel_rect = None
        self.ann_stack = AnnotationStack()
        self._filter_cache.clear()
        self.active_tool = "none"
        for btn in self._tool_buttons.values():
            btn.remove_css_class("active")
        self.toolbar.set_visible(False)
        self.subbar.set_visible(False)
        self._update_hover_box()
        self.canvas.queue_draw()

    # ── Inline text entry (native GTK4 -> Fcitx5 Chinese IME works!) ──────────

    def _open_text_entry(self, x: float, y: float) -> None:
        self._commit_text_entry()
        if self.sel_rect is None:
            return
        entry = Gtk.Entry()
        entry.add_css_class("niripin-text-entry")
        entry.set_placeholder_text("输入文字，Enter 确认…")
        entry.set_width_chars(18)
        entry.connect("activate", lambda _e: self._commit_text_entry())
        self._text_entry = entry
        self._text_pos = (x - self.sel_rect[0], y - self.sel_rect[1])
        self._apply_text_entry_style()
        self.hud_fixed.put(entry, x, max(4.0, y - 10.0))
        entry.grab_focus()

    def _apply_text_entry_style(self) -> None:
        if self._text_entry is None:
            return
        prov = Gtk.CssProvider()
        prov.load_from_string(
            f"entry {{ color: {self.active_color}; font-family: '{self.cfg.font_family}', Sans; "
            f"font-size: {self.active_font_size}px; font-weight: bold; }}"
        )
        self._text_entry.get_style_context().add_provider(prov, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 2)

    def _commit_text_entry(self) -> None:
        if self._text_entry is None or self._text_pos is None:
            return
        txt = self._text_entry.get_text().strip()
        px, py = self._text_pos
        self.hud_fixed.remove(self._text_entry)
        self._text_entry = None
        self._text_pos = None
        if txt:
            self.ann_stack.push(
                Annotation(
                    kind="text",
                    color=self.active_color,
                    x1=px,
                    y1=py,
                    text=txt,
                    font_family=self.cfg.font_family,
                    font_size=self.active_font_size,
                )
            )
            self.canvas.queue_draw()

    def _cancel_text_entry(self) -> None:
        if self._text_entry is not None:
            self.hud_fixed.remove(self._text_entry)
            self._text_entry = None
            self._text_pos = None

    # ── Keyboard shortcuts ────────────────────────────────────────────────────

    def _on_key_pressed(self, _ctrl: Gtk.EventControllerKey, keyval: int, _keycode: int, state: Gdk.ModifierType) -> bool:
        # When typing inside inline text entry, only intercept Escape
        if self._text_entry is not None and self._text_entry.has_focus():
            if keyval == Gdk.KEY_Escape:
                self._cancel_text_entry()
                return True
            return False

        # When interacting inside OCR text view, only intercept Escape
        if self._ocr_panel is not None and keyval != Gdk.KEY_Escape:
            focus_w = self.get_focus()
            if isinstance(focus_w, Gtk.TextView):
                return False

        ctrl_down = bool(state & Gdk.ModifierType.CONTROL_MASK)
        shift_down = bool(state & Gdk.ModifierType.SHIFT_MASK)

        if keyval == Gdk.KEY_Escape:
            if self._ocr_panel is not None:
                self._dismiss_ocr_panel()
                return True
            self.session.cancel()
            return True

        # Color picker copy with 'C' (before selection or without Ctrl)
        if keyval in (Gdk.KEY_c, Gdk.KEY_C) and not ctrl_down and self.sel_rect is None:
            r, g, b = self.snap.pixel_rgb_at_logical(
                self.pointer_x, self.pointer_y, self.canvas.get_width(), self.canvas.get_height()
            )
            color_str = f"rgb({r}, {g}, {b})" if shift_down else f"#{r:02X}{g:02X}{b:02X}"
            copy_text_to_clipboard(color_str)
            send_notification("NiriPin 取色器", f"已复制色值：{color_str}", enabled=self.cfg.show_notifications)
            self.session.cancel()
            return True

        # Tab cycles nested smart-snap boxes while hovering
        if keyval == Gdk.KEY_Tab and self.sel_rect is None and self.hover_boxes_stack:
            self.hover_box_idx = (self.hover_box_idx + 1) % len(self.hover_boxes_stack)
            self.hover_rect = self.hover_boxes_stack[self.hover_box_idx]
            self.canvas.queue_draw()
            return True

        # 'F' selects entire monitor
        if keyval in (Gdk.KEY_f, Gdk.KEY_F) and not ctrl_down:
            self.select_fullscreen()
            return True

        if self.sel_rect is None:
            if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and self.hover_rect is not None:
                self.sel_rect = [float(v) for v in self.hover_rect]
                self._on_selection_ready()
                self.canvas.queue_draw()
                return True
            return False

        # Shortcuts when selection exists
        if ctrl_down and keyval in (Gdk.KEY_z, Gdk.KEY_Z):
            if shift_down:
                self._do_redo()
            else:
                self._do_undo()
            return True
        if ctrl_down and keyval in (Gdk.KEY_y, Gdk.KEY_Y):
            self._do_redo()
            return True
        if ctrl_down and keyval in (Gdk.KEY_c, Gdk.KEY_C):
            self.finish_copy()
            return True
        if ctrl_down and keyval in (Gdk.KEY_s, Gdk.KEY_S):
            self.finish_save()
            return True
        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            self.finish_copy()
            return True
        if keyval in (Gdk.KEY_Delete, Gdk.KEY_BackSpace):
            if self.ann_stack.delete_selected():
                self.canvas.queue_draw()
                return True

        # Tool hotkeys
        tool_keys: dict[int, ToolType] = {
            Gdk.KEY_1: "rect",
            Gdk.KEY_2: "ellipse",
            Gdk.KEY_3: "arrow",
            Gdk.KEY_4: "line",
            Gdk.KEY_5: "brush",
            Gdk.KEY_6: "highlight",
            Gdk.KEY_7: "mosaic",
            Gdk.KEY_8: "blur",
            Gdk.KEY_9: "number",
            Gdk.KEY_t: "text",
            Gdk.KEY_T: "text",
        }
        if not ctrl_down and keyval in tool_keys:
            self.select_tool(tool_keys[keyval])
            return True

        if not ctrl_down and keyval in (Gdk.KEY_p, Gdk.KEY_P, Gdk.KEY_F3):
            self.finish_pin()
            return True
        if not ctrl_down and keyval in (Gdk.KEY_o, Gdk.KEY_O):
            self.run_ocr()
            return True
        if not ctrl_down and keyval in (Gdk.KEY_l, Gdk.KEY_L):
            self.finish_scroll()
            return True
        if not ctrl_down and keyval in (Gdk.KEY_v, Gdk.KEY_V):
            self.finish_record("mp4")
            return True
        if not ctrl_down and keyval in (Gdk.KEY_g, Gdk.KEY_G):
            self.finish_record("gif")
            return True

        # Precision 1px / 10px keyboard nudge & resize
        step = 10.0 if ctrl_down else 1.0
        dx = (-step if keyval == Gdk.KEY_Left else step if keyval == Gdk.KEY_Right else 0.0)
        dy = (-step if keyval == Gdk.KEY_Up else step if keyval == Gdk.KEY_Down else 0.0)
        if dx != 0.0 or dy != 0.0:
            cw = float(max(1, self.canvas.get_width() or self.output.logical_w))
            ch = float(max(1, self.canvas.get_height() or self.output.logical_h))
            sx, sy, sw, sh = self.sel_rect
            if shift_down:
                sw = max(MIN_SEL_SIZE, min(cw - sx, sw + dx))
                sh = max(MIN_SEL_SIZE, min(ch - sy, sh + dy))
                self.sel_rect = [sx, sy, sw, sh]
            else:
                sx = max(0.0, min(cw - sw, sx + dx))
                sy = max(0.0, min(ch - sh, sy + dy))
                self.sel_rect = [sx, sy, sw, sh]
            self._position_toolbars()
            self.canvas.queue_draw()
            return True

        return False

    def _do_undo(self) -> None:
        if self.ann_stack.undo():
            self.canvas.queue_draw()

    def _do_redo(self) -> None:
        if self.ann_stack.redo():
            self.canvas.queue_draw()

    # ── Toolbar smart placement ───────────────────────────────────────────────

    def _position_toolbars(self) -> None:
        if self.sel_rect is None:
            self.toolbar.set_visible(False)
            self.subbar.set_visible(False)
            return

        cw = float(max(1, self.canvas.get_width() or self.output.logical_w))
        ch = float(max(1, self.canvas.get_height() or self.output.logical_h))
        sx, sy, sw, sh = self.sel_rect

        self.toolbar.set_visible(True)
        _, tb_nat = self.toolbar.get_preferred_size()
        tb_w = max(float(tb_nat.width), 580.0)
        tb_h = max(float(tb_nat.height), 40.0)

        show_sub = self.active_tool != "none"
        self.subbar.set_visible(show_sub)
        sb_w, sb_h = 0.0, 0.0
        if show_sub:
            _, sb_nat = self.subbar.get_preferred_size()
            sb_w = max(float(sb_nat.width), 310.0)
            sb_h = max(float(sb_nat.height), 34.0)

        total_h = tb_h + (sb_h + 6.0 if show_sub else 0.0)
        gap = 8.0

        # Prefer right-aligned below selection; flip above if near bottom; tuck inside if fullscreen
        tx = sx + sw - tb_w
        tx = max(8.0, min(cw - tb_w - 8.0, tx))
        if sy + sh + gap + total_h <= ch - 8.0:
            ty = sy + sh + gap
            sub_y = ty + tb_h + 6.0
        elif sy - gap - total_h >= 8.0:
            ty = sy - gap - tb_h
            sub_y = ty - 6.0 - sb_h
        else:
            ty = max(8.0, sy + sh - total_h - 10.0)
            sub_y = ty + tb_h + 6.0

        self.hud_fixed.move(self.toolbar, tx, ty)
        if show_sub:
            sub_x = max(8.0, min(cw - sb_w - 8.0, tx))
            self.hud_fixed.move(self.subbar, sub_x, sub_y)

    # ── Export & actions ──────────────────────────────────────────────────────

    def _export_selection_image(self) -> Image.Image:
        assert self.sel_rect is not None
        self._commit_text_entry()
        sx, sy, sw, sh = self.sel_rect
        cw = float(max(1, self.canvas.get_width() or self.output.logical_w))
        ch = float(max(1, self.canvas.get_height() or self.output.logical_h))
        cropped = self.snap.crop_logical(sx, sy, sw, sh, cw, ch)
        return render_annotations_to_pil(cropped, self.ann_stack.items, sw, sh)

    def _build_selection_result(self) -> SelectionResult:
        assert self.sel_rect is not None
        img = self._export_selection_image()
        sx, sy, sw, sh = self.sel_rect
        cw = int(max(1, self.canvas.get_width() or self.output.logical_w))
        ch = int(max(1, self.canvas.get_height() or self.output.logical_h))
        return SelectionResult(
            output=self.output,
            monitor=self.gdk_monitor,
            logical_rect=(int(round(sx)), int(round(sy)), int(round(sw)), int(round(sh))),
            widget_size=(cw, ch),
            image=img,
            ocr_data=self.ocr_result,
        )

    def finish_copy(self) -> None:
        if self.sel_rect is None:
            return
        img = self._export_selection_image()
        copy_image_to_clipboard(img)
        saved_path = None
        if self.cfg.save_on_copy:
            saved_path = save_image(img, self.cfg)
        msg = f"已复制到剪贴板 ({img.width}×{img.height})"
        if saved_path:
            msg += f"\n同时保存：{saved_path.name}"
        send_notification("NiriPin 截图", msg, icon_path=saved_path, enabled=self.cfg.show_notifications)
        self.session.finish()

    def finish_save(self) -> None:
        if self.sel_rect is None:
            return
        img = self._export_selection_image()
        path = save_image(img, self.cfg)
        if self.cfg.copy_after_save:
            copy_image_to_clipboard(img)
        send_notification(
            "NiriPin 已保存",
            f"{path.name} ({img.width}×{img.height})" + (" · 已复制" if self.cfg.copy_after_save else ""),
            icon_path=path,
            enabled=self.cfg.show_notifications,
        )
        self.session.finish()

    def finish_pin(self) -> None:
        if self.sel_rect is None:
            return
        res = self._build_selection_result()
        self.session.finish(pin_result=res)

    def finish_scroll(self) -> None:
        if self.sel_rect is None:
            return
        res = self._build_selection_result()
        self.session.finish(scroll_result=res)

    def finish_record(self, fmt: str) -> None:
        if self.sel_rect is None:
            return
        res = self._build_selection_result()
        self.session.finish(record_result=(res, fmt))

    # ── Inline OCR + QR recognition ───────────────────────────────────────────

    def run_ocr(self) -> None:
        if self.sel_rect is None or self.ocr_loading:
            return
        self.ocr_loading = True
        self.ocr_result = None
        self.ocr_selected_indices.clear()
        self._dismiss_ocr_panel()
        self._show_toast("正在识别文字与二维码…")
        self.canvas.queue_draw()

        img = self._export_selection_image()

        def _worker() -> None:
            try:
                res = self.session.vision.ocr(img)
            except Exception as exc:
                res = {"ok": False, "error": str(exc)}
            GLib.idle_add(self._on_ocr_done, res)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_ocr_done(self, res: dict[str, Any]) -> bool:
        self.ocr_loading = False
        if not self.get_visible():
            return False
        if not res.get("ok"):
            self._show_toast(f"识别失败: {res.get('error', '未知错误')}")
            self.canvas.queue_draw()
            return False

        self.ocr_result = res
        lines = res.get("lines") or []
        codes = res.get("codes") or []
        if not lines and not codes:
            self._show_toast("未识别到文字或二维码")
            self.canvas.queue_draw()
            return False

        self._show_toast(f"识别完成：{len(lines)} 段文字" + (f" · {len(codes)} 个码" if codes else ""))
        self._show_ocr_panel(res)
        self.canvas.queue_draw()
        return False

    def _hit_ocr_box_index(self, x: float, y: float) -> int | None:
        if not self.ocr_result or not self.sel_rect:
            return None
        sx, sy, sw, sh = self.sel_rect
        img_w = max(1.0, float(self.ocr_result.get("width", sw)))
        img_h = max(1.0, float(self.ocr_result.get("height", sh)))
        rx = (x - sx) * img_w / max(sw, 1.0)
        ry = (y - sy) * img_h / max(sh, 1.0)
        for idx, item in enumerate(self.ocr_result.get("lines") or []):
            bx, by, bw, bh = item["rect"]
            if bx - 4 <= rx <= bx + bw + 4 and by - 4 <= ry <= by + bh + 4:
                return idx
        return None

    def _try_click_ocr_box(self, x: float, y: float) -> bool:
        idx = self._hit_ocr_box_index(x, y)
        if idx is None:
            return False
        if idx in self.ocr_selected_indices:
            self.ocr_selected_indices.remove(idx)
        else:
            self.ocr_selected_indices.add(idx)
        self._sync_ocr_panel_selection()
        self.canvas.queue_draw()
        return True

    def _show_ocr_panel(self, res: dict[str, Any]) -> None:
        self._dismiss_ocr_panel()
        if self.sel_rect is None:
            return

        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        panel.add_css_class("niripin-ocr-panel")
        panel.set_size_request(340, -1)

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        title = Gtk.Label(label="OCR 文字 & 二维码识别（可点击图中文字块多选）", xalign=0.0)
        title.add_css_class("niripin-ocr-title")
        title.set_hexpand(True)
        header.append(title)
        close_btn = Gtk.Button(label="✕")
        close_btn.add_css_class("niripin-pill-btn")
        close_btn.connect("clicked", lambda _b: self._dismiss_ocr_panel())
        header.append(close_btn)
        panel.append(header)

        # QR / Barcode cards if any
        codes = res.get("codes") or []
        for code in codes:
            cbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            ctext = str(code.get("text", ""))
            lbl = Gtk.Label(label=f"[{code.get('format', 'QR')}] {ctext[:48]}", xalign=0.0)
            lbl.set_hexpand(True)
            lbl.set_ellipsize(Pango.EllipsizeMode.END)
            cbox.append(lbl)
            copy_c = Gtk.Button(label="复制")
            copy_c.add_css_class("niripin-pill-btn")
            copy_c.connect("clicked", lambda _b, t=ctext: self._copy_and_toast(t, "已复制二维码内容"))
            cbox.append(copy_c)
            if ctext.startswith(("http://", "https://")):
                open_c = Gtk.Button(label="打开")
                open_c.add_css_class("niripin-pill-btn")
                open_c.add_css_class("primary")
                open_c.connect("clicked", lambda _b, u=ctext: self._open_url_and_finish(u))
                cbox.append(open_c)
            panel.append(cbox)

        # Editable / selectable text view
        scroll = Gtk.ScrolledWindow()
        scroll.set_min_content_height(110)
        scroll.set_max_content_height(260)
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)

        tv = Gtk.TextView()
        tv.add_css_class("niripin-ocr-textview")
        tv.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        tv.get_buffer().set_text(res.get("full_text", ""))
        self._ocr_textview = tv
        scroll.set_child(tv)
        panel.append(scroll)

        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        btn_copy_all = Gtk.Button(label="复制全部")
        btn_copy_all.add_css_class("niripin-pill-btn")
        btn_copy_all.add_css_class("primary")
        btn_copy_all.connect("clicked", lambda _b: self._copy_ocr_text(close_after=True))
        actions.append(btn_copy_all)

        btn_pin_ocr = Gtk.Button(label="贴图并保留OCR")
        btn_pin_ocr.add_css_class("niripin-pill-btn")
        btn_pin_ocr.connect("clicked", lambda _b: self.finish_pin())
        actions.append(btn_pin_ocr)
        panel.append(actions)

        cw = float(max(1, self.canvas.get_width() or self.output.logical_w))
        ch = float(max(1, self.canvas.get_height() or self.output.logical_h))
        sx, sy, sw, sh = self.sel_rect
        px = sx + sw + 12.0
        if px + 360.0 > cw:
            px = max(10.0, sx - 360.0)
        py = max(10.0, min(ch - 320.0, sy))

        self._ocr_panel = panel
        self.hud_fixed.put(panel, px, py)

    def _sync_ocr_panel_selection(self) -> None:
        if not self.ocr_result or not hasattr(self, "_ocr_textview"):
            return
        lines = self.ocr_result.get("lines") or []
        if self.ocr_selected_indices:
            selected = [lines[i]["text"] for i in sorted(self.ocr_selected_indices) if i < len(lines)]
            self._ocr_textview.get_buffer().set_text("\n".join(selected))
        else:
            self._ocr_textview.get_buffer().set_text(self.ocr_result.get("full_text", ""))

    def _copy_ocr_text(self, close_after: bool = False) -> None:
        buf = self._ocr_textview.get_buffer()
        if buf.get_has_selection():
            start, end = buf.get_selection_bounds()
            txt = buf.get_text(start, end, True)
        else:
            txt = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)
        if txt.strip():
            copy_text_to_clipboard(txt)
            send_notification("NiriPin OCR", f"已复制 {len(txt)} 个字符", enabled=self.cfg.show_notifications)
            if close_after:
                self.session.finish()

    def _copy_and_toast(self, text: str, msg: str) -> None:
        copy_text_to_clipboard(text)
        self._show_toast(msg)

    def _open_url_and_finish(self, url: str) -> None:
        try:
            subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass
        self.session.finish()

    def _dismiss_ocr_panel(self) -> None:
        if self._ocr_panel is not None:
            self.hud_fixed.remove(self._ocr_panel)
            self._ocr_panel = None
        self.ocr_result = None
        self.ocr_selected_indices.clear()

    def _show_toast(self, text: str) -> None:
        self._toast_text = text
        if self._toast_timer:
            GLib.source_remove(self._toast_timer)
        self._toast_timer = GLib.timeout_add(2200, self._clear_toast)
        self.canvas.queue_draw()

    def _clear_toast(self) -> bool:
        self._toast_text = None
        self._toast_timer = 0
        self.canvas.queue_draw()
        return False

    # ── Canvas Cairo rendering ────────────────────────────────────────────────

    def draw_canvas_overlay(self, cr: cairo.Context, cw: float, ch: float) -> None:
        ar, ag, ab, _ = self.cfg.hex_to_rgba(self.cfg.accent_color, 1.0)

        # 1. Dim everything outside the active selection (or hover box)
        cr.save()
        if self.sel_rect is not None:
            sx, sy, sw, sh = self.sel_rect
            cr.set_fill_rule(cairo.FILL_RULE_EVEN_ODD)
            cr.rectangle(0, 0, cw, ch)
            cr.rectangle(sx, sy, sw, sh)
            cr.set_source_rgba(0.0, 0.0, 0.0, 0.46)
            cr.fill()
        else:
            cr.set_source_rgba(0.0, 0.0, 0.0, 0.34)
            cr.rectangle(0, 0, cw, ch)
            cr.fill()
        cr.restore()

        # 2. Hover smart-snap box (when no selection yet)
        if self.sel_rect is None and self.pointer_inside and self.hover_rect is not None:
            hx, hy, hw, hh = self.hover_rect
            cr.save()
            # Clear highlight inside hover box slightly
            cr.set_source_rgba(ar, ag, ab, 0.08)
            cr.rectangle(hx, hy, hw, hh)
            cr.fill()
            cr.set_source_rgba(ar, ag, ab, 0.95)
            cr.set_line_width(2.0)
            cr.rectangle(hx + 1.0, hy + 1.0, max(1.0, hw - 2.0), max(1.0, hh - 2.0))
            cr.stroke()
            cr.restore()

            # Dimension pill for hover box
            _, _, pw, ph = self.snap.logical_to_physical_rect(hx, hy, hw, hh, cw, ch)
            self._draw_dimension_pill(cr, hx, hy, cw, f"{pw} × {ph}  · 单击吸附 / 拖拽选区 / Tab 切换层级")

        # 3. Active selection, annotations, OCR highlights, and handles
        if self.sel_rect is not None:
            sx, sy, sw, sh = self.sel_rect
            px, py, pw, ph = self.snap.logical_to_physical_rect(sx, sy, sw, sh, cw, ch)
            rx = self.snap.phys_w / max(cw, 1.0)
            ry = self.snap.phys_h / max(ch, 1.0)

            # Render annotations clipped inside selection
            cr.save()
            cr.rectangle(sx, sy, sw, sh)
            cr.clip()
            cr.translate(sx, sy)
            base_pil = self.snap.to_pil()
            for idx, ann in enumerate(self.ann_stack.all_drawable()):
                is_sel = idx == self.ann_stack.selected_idx and ann is not self.ann_stack.active
                draw_annotation(
                    cr,
                    ann,
                    base_pil=base_pil,
                    sx=rx,
                    sy=ry,
                    origin_px=px,
                    origin_py=py,
                    selected=is_sel,
                    filter_cache=self._filter_cache,
                )

            # Render interactive OCR boxes on top of selection
            if self.ocr_result:
                img_w = max(1.0, float(self.ocr_result.get("width", pw)))
                img_h = max(1.0, float(self.ocr_result.get("height", ph)))
                ox_s = sw / img_w
                oy_s = sh / img_h
                for idx, item in enumerate(self.ocr_result.get("lines") or []):
                    bx, by, bw, bh = item["rect"]
                    x0, y0, w0, h0 = bx * ox_s, by * oy_s, bw * ox_s, bh * oy_s
                    picked = idx in self.ocr_selected_indices
                    cr.set_source_rgba(ar, ag, ab, 0.36 if picked else 0.16)
                    cr.rectangle(x0, y0, w0, h0)
                    cr.fill()
                    cr.set_source_rgba(ar, ag, ab, 0.95 if picked else 0.65)
                    cr.set_line_width(1.5 if picked else 1.0)
                    cr.rectangle(x0, y0, w0, h0)
                    cr.stroke()
            cr.restore()

            # Crisp selection border
            cr.save()
            cr.set_source_rgba(ar, ag, ab, 0.98)
            cr.set_line_width(1.8)
            cr.rectangle(sx - 0.9, sy - 0.9, sw + 1.8, sh + 1.8)
            cr.stroke()

            # 8 resize handles
            handle_pts = [
                (sx, sy),
                (sx + sw / 2, sy),
                (sx + sw, sy),
                (sx + sw, sy + sh / 2),
                (sx + sw, sy + sh),
                (sx + sw / 2, sy + sh),
                (sx, sy + sh),
                (sx, sy + sh / 2),
            ]
            for hx, hy in handle_pts:
                cr.set_source_rgba(1.0, 1.0, 1.0, 1.0)
                cr.arc(hx, hy, HANDLE_SIZE * 0.52, 0, math.tau)
                cr.fill()
                cr.set_source_rgba(ar, ag, ab, 1.0)
                cr.set_line_width(1.6)
                cr.arc(hx, hy, HANDLE_SIZE * 0.52, 0, math.tau)
                cr.stroke()
            cr.restore()

            # Dimension pill
            scale_tag = f" @{self.output.scale:g}x" if abs(self.output.scale - 1.0) > 0.01 else ""
            self._draw_dimension_pill(cr, sx, sy, cw, f"{pw} × {ph} px{scale_tag}")

        # 4. PixPin Magnifier + Color Picker (shown during hover, create-drag, and resize-drag)
        show_mag = self.cfg.show_magnifier and self.pointer_inside and (
            self.sel_rect is None
            or self.drag_mode == "create"
            or (self.drag_mode is not None and self.drag_mode.startswith("resize_"))
        )
        if show_mag:
            self._draw_magnifier(cr, cw, ch, ar, ag, ab)

        # 5. Subtle toast pill
        if self._toast_text:
            self._draw_toast(cr, cw, self._toast_text)

    def _draw_dimension_pill(self, cr: cairo.Context, sx: float, sy: float, cw: float, text: str) -> None:
        cr.save()
        layout = PangoCairo.create_layout(cr)
        layout.set_font_description(Pango.FontDescription("Sans Bold 10"))
        layout.set_text(text, -1)
        tw, th = layout.get_pixel_size()
        pad_x, pad_y = 8.0, 4.0
        bw, bh = tw + pad_x * 2, th + pad_y * 2
        bx = max(8.0, min(cw - bw - 8.0, sx))
        by = sy - bh - 6.0 if sy - bh - 6.0 >= 6.0 else sy + 8.0

        cr.set_source_rgba(0.08, 0.09, 0.12, 0.88)
        self._rounded_rect(cr, bx, by, bw, bh, 6.0)
        cr.fill()
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.14)
        cr.set_line_width(1.0)
        self._rounded_rect(cr, bx, by, bw, bh, 6.0)
        cr.stroke()

        cr.set_source_rgba(0.95, 0.96, 0.99, 0.98)
        cr.move_to(bx + pad_x, by + pad_y)
        PangoCairo.show_layout(cr, layout)
        cr.restore()

    def _draw_magnifier(self, cr: cairo.Context, cw: float, ch: float, ar: float, ag: float, ab: float) -> None:
        grid_w, grid_h = 15, 11
        cell = 10.0
        view_w, view_h = grid_w * cell, grid_h * cell
        info_h = 52.0
        box_w, box_h = view_w, view_h + info_h

        mx, my = self.pointer_x, self.pointer_y
        bx = mx + 22.0 if mx + 22.0 + box_w <= cw - 8.0 else mx - box_w - 22.0
        by = my + 22.0 if my + 22.0 + box_h <= ch - 8.0 else my - box_h - 22.0
        bx = max(8.0, min(cw - box_w - 8.0, bx))
        by = max(8.0, min(ch - box_h - 8.0, by))

        # Exact physical pixel under cursor
        px = max(0, min(self.snap.phys_w - 1, int(mx * self.snap.phys_w / max(cw, 1.0))))
        py = max(0, min(self.snap.phys_h - 1, int(my * self.snap.phys_h / max(ch, 1.0))))
        half_x, half_y = grid_w // 2, grid_h // 2
        rgb = self.snap.rgb_bytes
        pw, ph = self.snap.phys_w, self.snap.phys_h

        cr.save()
        # Drop shadow
        cr.set_source_rgba(0.0, 0.0, 0.0, 0.48)
        self._rounded_rect(cr, bx + 2, by + 4, box_w, box_h, 9.0)
        cr.fill()

        # Clip magnifier card
        self._rounded_rect(cr, bx, by, box_w, box_h, 9.0)
        cr.clip()

        # Pixel grid
        for gy in range(grid_h):
            sy_p = py + gy - half_y
            for gx in range(grid_w):
                sx_p = px + gx - half_x
                if 0 <= sx_p < pw and 0 <= sy_p < ph:
                    idx = (sy_p * pw + sx_p) * 3
                    cr.set_source_rgb(rgb[idx] / 255.0, rgb[idx + 1] / 255.0, rgb[idx + 2] / 255.0)
                else:
                    cr.set_source_rgb(0.08, 0.09, 0.11)
                cr.rectangle(bx + gx * cell, by + gy * cell, cell, cell)
                cr.fill()

        # Subtle pixel grid lines
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.08)
        cr.set_line_width(0.6)
        for gx in range(1, grid_w):
            cr.move_to(bx + gx * cell, by)
            cr.line_to(bx + gx * cell, by + view_h)
        for gy in range(1, grid_h):
            cr.move_to(bx, by + gy * cell)
            cr.line_to(bx + view_w, by + gy * cell)
        cr.stroke()

        # Center crosshair + target pixel frame
        cx0 = bx + half_x * cell
        cy0 = by + half_y * cell
        cr.set_source_rgba(ar, ag, ab, 0.72)
        cr.set_line_width(1.2)
        cr.move_to(bx, cy0 + cell / 2)
        cr.line_to(cx0, cy0 + cell / 2)
        cr.move_to(cx0 + cell, cy0 + cell / 2)
        cr.line_to(bx + view_w, cy0 + cell / 2)
        cr.move_to(cx0 + cell / 2, by)
        cr.line_to(cx0 + cell / 2, cy0)
        cr.move_to(cx0 + cell / 2, cy0 + cell)
        cr.line_to(cx0 + cell / 2, by + view_h)
        cr.stroke()

        cr.set_source_rgba(1.0, 1.0, 1.0, 0.95)
        cr.set_line_width(1.6)
        cr.rectangle(cx0 + 0.5, cy0 + 0.5, cell - 1.0, cell - 1.0)
        cr.stroke()

        # Bottom info strip (HEX, RGB, coordinates, C hint)
        cr.set_source_rgba(0.08, 0.09, 0.13, 0.96)
        cr.rectangle(bx, by + view_h, box_w, info_h)
        cr.fill()

        c_idx = (py * pw + px) * 3
        r, g, b = rgb[c_idx], rgb[c_idx + 1], rgb[c_idx + 2]
        hex_str = f"#{r:02X}{g:02X}{b:02X}"

        # Color swatch dot
        cr.set_source_rgb(r / 255.0, g / 255.0, b / 255.0)
        self._rounded_rect(cr, bx + 9, by + view_h + 10, 14, 14, 3.0)
        cr.fill()
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.35)
        cr.set_line_width(1.0)
        self._rounded_rect(cr, bx + 9, by + view_h + 10, 14, 14, 3.0)
        cr.stroke()

        layout = PangoCairo.create_layout(cr)
        layout.set_font_description(Pango.FontDescription("Monospace Bold 9"))
        layout.set_text(f"{hex_str}  ({px},{py})", -1)
        cr.set_source_rgba(0.95, 0.97, 1.0, 0.96)
        cr.move_to(bx + 29, by + view_h + 9)
        PangoCairo.show_layout(cr, layout)

        layout2 = PangoCairo.create_layout(cr)
        layout2.set_font_description(Pango.FontDescription("Sans 8"))
        layout2.set_text(f"RGB({r},{g},{b})  · 按 C 复制色值", -1)
        cr.set_source_rgba(0.70, 0.74, 0.84, 0.92)
        cr.move_to(bx + 9, by + view_h + 30)
        PangoCairo.show_layout(cr, layout2)

        cr.restore()

        # Card border
        cr.save()
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.22)
        cr.set_line_width(1.2)
        self._rounded_rect(cr, bx, by, box_w, box_h, 9.0)
        cr.stroke()
        cr.restore()

    def _draw_toast(self, cr: cairo.Context, cw: float, text: str) -> None:
        cr.save()
        layout = PangoCairo.create_layout(cr)
        layout.set_font_description(Pango.FontDescription("Sans Bold 11"))
        layout.set_text(text, -1)
        tw, th = layout.get_pixel_size()
        bw, bh = tw + 24.0, th + 14.0
        bx = (cw - bw) * 0.5
        by = 22.0
        cr.set_source_rgba(0.08, 0.10, 0.14, 0.92)
        self._rounded_rect(cr, bx, by, bw, bh, 8.0)
        cr.fill()
        cr.set_source_rgba(1.0, 1.0, 1.0, 0.18)
        cr.set_line_width(1.0)
        self._rounded_rect(cr, bx, by, bw, bh, 8.0)
        cr.stroke()
        cr.set_source_rgba(0.96, 0.97, 1.0, 0.98)
        cr.move_to(bx + 12.0, by + 7.0)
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


class CaptureSession:
    """Coordinates synchronized frozen overlays across all connected Wayland monitors."""

    def __init__(
        self,
        app: Gtk.Application,
        cfg: Config,
        vision: VisionClient,
        mode: str = "region",
        on_done: Callable[[], None] | None = None,
        on_pin: Callable[[SelectionResult], None] | None = None,
        on_scroll: Callable[[SelectionResult], None] | None = None,
        on_record: Callable[[SelectionResult, str], None] | None = None,
    ) -> None:
        self.app = app
        self.cfg = cfg
        self.vision = vision
        self.mode = mode
        self.on_done = on_done
        self.on_pin = on_pin
        self.on_scroll = on_scroll
        self.on_record = on_record
        self.overlays: list[MonitorOverlay] = []
        self._closed = False

    def start(self) -> bool:
        gdk_mons, outputs = _build_monitor_map()
        if not outputs:
            send_notification("NiriPin", "未检测到可用显示器", enabled=self.cfg.show_notifications)
            return False

        # Parallel native-res capture of ALL monitors simultaneously (~120ms)
        snapshots = capture_outputs_parallel(outputs.values())
        if not snapshots:
            send_notification("NiriPin", "抓屏失败：请确认 grim 可正常工作", enabled=self.cfg.show_notifications)
            return False

        focused_out = get_focused_output_name()
        if focused_out not in snapshots:
            focused_out = next(iter(snapshots.keys()))

        win_rects_by_out = get_visible_window_rects_by_output(outputs)

        for out_name, snap in snapshots.items():
            gdk_mon = gdk_mons.get(out_name)
            out_info = outputs.get(out_name)
            if gdk_mon is None or out_info is None:
                continue
            ov = MonitorOverlay(
                session=self,
                app=self.app,
                gdk_monitor=gdk_mon,
                output=out_info,
                snap=snap,
                initial_boxes=win_rects_by_out.get(out_name, []),
                is_primary_focus=(out_name == focused_out),
            )
            self.overlays.append(ov)
            ov.present()

            if self.mode == "screen" and out_name == focused_out:
                GLib.idle_add(ov.select_fullscreen)

            # Kick off async ~20ms OpenCV UI box detection for PixPin smart-snap!
            if self.cfg.smart_snap and self.mode != "screen":
                self._async_detect_boxes(ov, snap)

        return bool(self.overlays)

    def _async_detect_boxes(self, ov: MonitorOverlay, snap: MonitorSnapshot) -> None:
        def _run() -> None:
            try:
                boxes = self.vision.detect_boxes(snap.to_pil(), snap.logical_w, snap.logical_h)
            except Exception:
                boxes = []
            if boxes:
                GLib.idle_add(self._merge_boxes, ov, boxes)

        threading.Thread(target=_run, daemon=True).start()

    def _merge_boxes(self, ov: MonitorOverlay, boxes: list[tuple[int, int, int, int]]) -> bool:
        if self._closed or not ov.get_visible():
            return False
        existing = set(ov.smart_boxes)
        for b in boxes:
            if b not in existing:
                ov.smart_boxes.append(b)
                existing.add(b)
        if ov.sel_rect is None and ov.pointer_inside:
            ov._update_hover_box()
            ov.canvas.queue_draw()
        return False

    def focus_overlay(self, target: MonitorOverlay) -> None:
        for ov in self.overlays:
            mode = Gtk4LayerShell.KeyboardMode.EXCLUSIVE if ov is target else Gtk4LayerShell.KeyboardMode.ON_DEMAND
            Gtk4LayerShell.set_keyboard_mode(ov, mode)

    def clear_other_selections(self, active: MonitorOverlay) -> None:
        for ov in self.overlays:
            if ov is not active and ov.sel_rect is not None:
                ov.clear_selection()

    def cancel(self) -> None:
        self.finish()

    def finish(
        self,
        pin_result: SelectionResult | None = None,
        scroll_result: SelectionResult | None = None,
        record_result: tuple[SelectionResult, str] | None = None,
    ) -> None:
        if self._closed:
            return
        self._closed = True
        for ov in self.overlays:
            try:
                ov.close()
                ov.destroy()
            except Exception:
                pass
        self.overlays.clear()

        if self.on_done:
            self.on_done()

        # Defer follow-up modes slightly so compositor cleanly unmaps overlay surfaces first!
        if pin_result is not None and self.on_pin:
            GLib.timeout_add(45, self._launch_pin, pin_result)
        elif scroll_result is not None and self.on_scroll:
            GLib.timeout_add(90, self._launch_scroll, scroll_result)
        elif record_result is not None and self.on_record:
            res, fmt = record_result
            GLib.timeout_add(90, self._launch_record, res, fmt)

    def _launch_pin(self, res: SelectionResult) -> bool:
        if self.on_pin:
            self.on_pin(res)
        return False

    def _launch_scroll(self, res: SelectionResult) -> bool:
        if self.on_scroll:
            self.on_scroll(res)
        return False

    def _launch_record(self, res: SelectionResult, fmt: str) -> bool:
        if self.on_record:
            self.on_record(res, fmt)
        return False
