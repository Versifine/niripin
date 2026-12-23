"""Interactive Long / Scroll Screenshot controller with live stitched preview HUD."""

from __future__ import annotations

import tempfile
import threading
import uuid
from pathlib import Path
from typing import Callable

import gi
from PIL import Image

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk4LayerShell", "1.0")
from gi.repository import Gdk, GLib, Gtk, Gtk4LayerShell

from .capture import (
    capture_single_output_region,
    copy_image_to_clipboard,
    save_image,
    send_notification,
)
from .config import Config
from .overlay import SelectionResult
from .recorder import _BorderFrameWindow
from .vision_client import VisionClient


class ScrollCaptureController:
    """Captures and stitches frames in real time while the user scrolls freely inside the framed region."""

    def __init__(
        self,
        app: Gtk.Application,
        cfg: Config,
        vision: VisionClient,
        sel: SelectionResult,
        on_done: Callable[[], None] | None = None,
        on_pin_image: Callable[[Image.Image, Gdk.Monitor, int, int, int, int], None] | None = None,
    ) -> None:
        self.app = app
        self.cfg = cfg
        self.vision = vision
        self.sel = sel
        self.on_done = on_done
        self.on_pin_image = on_pin_image

        self._session_id = uuid.uuid4().hex[:10]
        shm_base = Path("/dev/shm") if Path("/dev/shm").is_dir() else Path(tempfile.gettempdir())
        self._preview_path = shm_base / f"niripin-scroll-prev-{self._session_id}.png"
        self._out_path = shm_base / f"niripin-scroll-out-{self._session_id}.png"

        self._border_win: _BorderFrameWindow | None = None
        self._hud_win: Gtk.Window | None = None
        self._preview_pic: Gtk.Picture | None = None
        self._status_lbl: Gtk.Label | None = None
        self._hint_lbl: Gtk.Label | None = None

        self._running = False
        self._busy = False
        self._timer_id = 0
        self._final_w = sel.image.width
        self._final_h = sel.image.height
        self._frames = 1

    def start(self) -> bool:
        self._running = True
        rx, ry, rw, rh = self.sel.logical_rect
        ar, ag, ab, _ = self.cfg.hex_to_rgba(self.cfg.accent_color, 0.96)

        # Click-through border outside the selected scroll area
        self._border_win = _BorderFrameWindow(self.app, self.sel.monitor, rx, ry, rw, rh, color_rgba=(ar, ag, ab, 0.96))
        self._border_win.present()

        self._build_hud(rx, ry, rw, rh)

        # Seed session with initial frame in background
        self._busy = True
        threading.Thread(target=self._init_session_worker, daemon=True).start()
        self._timer_id = GLib.timeout_add(self.cfg.scroll_interval_ms, self._poll_tick)
        return True

    def _build_hud(self, rx: int, ry: int, rw: int, rh: int) -> None:
        win = Gtk.Window(application=self.app)
        win.add_css_class("niripin-hud")
        win.set_decorated(False)
        win.set_resizable(False)

        Gtk4LayerShell.init_for_window(win)
        Gtk4LayerShell.set_layer(win, Gtk4LayerShell.Layer.OVERLAY)
        Gtk4LayerShell.set_namespace(win, "niripin-scroll-hud")
        Gtk4LayerShell.set_monitor(win, self.sel.monitor)
        Gtk4LayerShell.set_anchor(win, Gtk4LayerShell.Edge.TOP, True)
        Gtk4LayerShell.set_anchor(win, Gtk4LayerShell.Edge.LEFT, True)
        Gtk4LayerShell.set_exclusive_zone(win, 0)
        Gtk4LayerShell.set_keyboard_mode(win, Gtk4LayerShell.KeyboardMode.ON_DEMAND)

        out = self.sel.output
        hud_w = 272
        hx = rx + rw + 14
        if hx + hud_w > out.logical_w - 8:
            hx = max(10, rx - hud_w - 14)
        hy = max(12, min(out.logical_h - 420, ry))
        Gtk4LayerShell.set_margin(win, Gtk4LayerShell.Edge.LEFT, hx)
        Gtk4LayerShell.set_margin(win, Gtk4LayerShell.Edge.TOP, hy)

        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        card.add_css_class("niripin-hud-card")
        card.set_size_request(hud_w, -1)

        title = Gtk.Label(label="长截图拼接中 · 请向下滚动内容", xalign=0.0)
        title.add_css_class("niripin-ocr-title")
        card.append(title)

        status = Gtk.Label(label=f"{self._final_w} × {self._final_h} px · 1 帧", xalign=0.0)
        self._status_lbl = status
        card.append(status)

        hint = Gtk.Label(label="匀速滚动鼠标滚轮，自动去重与识别固定顶栏", xalign=0.0)
        hint.set_wrap(True)
        hint.set_max_width_chars(28)
        self._hint_lbl = hint
        card.append(hint)

        # Live stitched tail preview
        pic = Gtk.Picture()
        pic.set_can_shrink(True)
        pic.set_size_request(240, 220)
        pic.set_content_fit(Gtk.ContentFit.CONTAIN)
        self._preview_pic = pic
        card.append(pic)

        row1 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        btn_copy = Gtk.Button(label="完成复制")
        btn_copy.add_css_class("niripin-pill-btn")
        btn_copy.add_css_class("primary")
        btn_copy.set_hexpand(True)
        btn_copy.connect("clicked", lambda _b: self.finish(action="copy"))
        row1.append(btn_copy)

        btn_pin = Gtk.Button(label="贴图")
        btn_pin.add_css_class("niripin-pill-btn")
        btn_pin.connect("clicked", lambda _b: self.finish(action="pin"))
        row1.append(btn_pin)

        btn_save = Gtk.Button(label="保存")
        btn_save.add_css_class("niripin-pill-btn")
        btn_save.connect("clicked", lambda _b: self.finish(action="save"))
        row1.append(btn_save)
        card.append(row1)

        row2 = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        btn_reset = Gtk.Button(label="重新开始")
        btn_reset.add_css_class("niripin-pill-btn")
        btn_reset.set_hexpand(True)
        btn_reset.connect("clicked", lambda _b: self._reset())
        row2.append(btn_reset)

        btn_cancel = Gtk.Button(label="取消 (Esc)")
        btn_cancel.add_css_class("niripin-pill-btn")
        btn_cancel.add_css_class("danger")
        btn_cancel.connect("clicked", lambda _b: self.cancel())
        row2.append(btn_cancel)
        card.append(row2)

        key = Gtk.EventControllerKey()
        key.connect(
            "key-pressed",
            lambda _c, kv, _kc, _st: (self.cancel(), True)[1]
            if kv == Gdk.KEY_Escape
            else (self.finish(action="copy"), True)[1]
            if kv in (Gdk.KEY_Return, Gdk.KEY_KP_Enter)
            else False,
        )
        win.add_controller(key)

        win.set_child(card)
        win.present()
        self._hud_win = win

    def _init_session_worker(self) -> None:
        try:
            rx, ry, rw, rh = self.sel.logical_rect
            ww, wh = self.sel.widget_size
            first = capture_single_output_region(self.sel.output, rx, ry, rw, rh, ww, wh) or self.sel.image
            resp = self.vision.scroll_start(self._session_id, first, self._preview_path)
            GLib.idle_add(self._on_step_resp, resp)
        except Exception as exc:
            GLib.idle_add(self._on_step_resp, {"ok": False, "error": str(exc)})

    def _reset(self) -> None:
        if not self._running or self._busy:
            return
        self._busy = True
        self._frames = 1
        threading.Thread(target=self._init_session_worker, daemon=True).start()

    def _poll_tick(self) -> bool:
        if not self._running:
            return False
        if self._busy:
            return True
        self._busy = True
        threading.Thread(target=self._capture_and_append_worker, daemon=True).start()
        return True

    def _capture_and_append_worker(self) -> None:
        try:
            rx, ry, rw, rh = self.sel.logical_rect
            ww, wh = self.sel.widget_size
            frame = capture_single_output_region(self.sel.output, rx, ry, rw, rh, ww, wh)
            if frame is None:
                GLib.idle_add(self._on_step_resp, {"ok": True, "status": "idle"})
                return
            resp = self.vision.scroll_append(self._session_id, frame, self._preview_path)
            GLib.idle_add(self._on_step_resp, resp)
        except Exception as exc:
            GLib.idle_add(self._on_step_resp, {"ok": False, "error": str(exc)})

    def _on_step_resp(self, resp: dict) -> bool:
        self._busy = False
        if not self._running:
            return False
        if not resp.get("ok"):
            if self._hint_lbl:
                self._hint_lbl.set_text(f"拼接异常：{resp.get('error', '')}")
            return False

        status = resp.get("status", "idle")
        if "width" in resp and "height" in resp:
            self._final_w = int(resp["width"])
            self._final_h = int(resp["height"])
            self._frames = int(resp.get("frames", self._frames))
            if self._status_lbl:
                self._status_lbl.set_text(f"{self._final_w} × {self._final_h} px · {self._frames} 帧")

        if status == "stitched":
            if self._hint_lbl:
                self._hint_lbl.set_text(f"✓ 拼接成功 (+{resp.get('dy', 0)}px)，可继续向下滚动")
            self._refresh_preview()
        elif status == "started":
            self._refresh_preview()
        elif status == "fast":
            if self._hint_lbl:
                self._hint_lbl.set_text("⚠ 滚动略快或无重叠区，请稍往回滚一点再慢滚")

        return False

    def _refresh_preview(self) -> None:
        if self._preview_pic is not None and self._preview_path.is_file():
            try:
                tex = Gdk.Texture.new_from_filename(str(self._preview_path))
                self._preview_pic.set_paintable(tex)
            except Exception:
                pass

    def finish(self, action: str = "copy") -> None:
        if not self._running:
            return
        self._running = False
        if self._timer_id:
            GLib.source_remove(self._timer_id)
            self._timer_id = 0

        def _finalize() -> None:
            resp = self.vision.scroll_finish(self._session_id, self._out_path)
            img = None
            if resp.get("ok") and self._out_path.is_file():
                try:
                    img = Image.open(self._out_path).convert("RGBA")
                except Exception:
                    img = None
            self._out_path.unlink(missing_ok=True)
            self._preview_path.unlink(missing_ok=True)
            GLib.idle_add(self._deliver_result, action, img)

        threading.Thread(target=_finalize, daemon=True).start()

    def _deliver_result(self, action: str, img: Image.Image | None) -> bool:
        self._cleanup_ui()
        if img is None:
            send_notification("NiriPin 长截图", "导出长截图失败", enabled=self.cfg.show_notifications)
            return False

        if action == "pin" and self.on_pin_image is not None:
            rx, ry, rw, _ = self.sel.logical_rect
            out = self.sel.output
            # Cap initial logical height to 80% of monitor height so long pin fits comfortably
            aspect = img.height / float(max(img.width, 1))
            lw = max(120, min(rw, int(out.logical_w * 0.55)))
            lh = int(round(lw * aspect))
            max_h = int(out.logical_h * 0.80)
            if lh > max_h:
                lh = max_h
                lw = max(80, int(round(lh / max(aspect, 0.01))))
            self.on_pin_image(img, self.sel.monitor, rx, max(20, ry), lw, lh)
            return False

        if action == "save":
            path = save_image(img, self.cfg)
            if self.cfg.copy_after_save:
                copy_image_to_clipboard(img)
            send_notification(
                "NiriPin 长截图已保存",
                f"{path.name} ({img.width}×{img.height})",
                icon_path=path,
                enabled=self.cfg.show_notifications,
            )
            return False

        copy_image_to_clipboard(img)
        saved_path = save_image(img, self.cfg) if self.cfg.save_on_copy else None
        send_notification(
            "NiriPin 长截图",
            f"已复制到剪贴板 ({img.width}×{img.height} · {self._frames} 帧)",
            icon_path=saved_path,
            enabled=self.cfg.show_notifications,
        )
        return False

    def cancel(self) -> None:
        if not self._running:
            return
        self._running = False
        if self._timer_id:
            GLib.source_remove(self._timer_id)
            self._timer_id = 0
        threading.Thread(target=self.vision.scroll_cancel, args=(self._session_id,), daemon=True).start()
        self._preview_path.unlink(missing_ok=True)
        self._out_path.unlink(missing_ok=True)
        self._cleanup_ui()

    def _cleanup_ui(self) -> None:
        for win in (self._border_win, self._hud_win):
            if win is not None:
                try:
                    win.close()
                    win.destroy()
                except Exception:
                    pass
        self._border_win = None
        self._hud_win = None
        if self.on_done:
            cb = self.on_done
            self.on_done = None
            cb()
