"""Region MP4 & GIF recorder with click-through red capture border and floating HUD."""

from __future__ import annotations

import datetime
import os
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk4LayerShell", "1.0")
from gi.repository import Gdk, GLib, Gtk, Gtk4LayerShell

from .capture import copy_text_to_clipboard, send_notification
from .config import Config
from .overlay import SelectionResult

BORDER_OUTSET = 4


class _BorderFrameWindow(Gtk.Window):
    """Click-through red dashed border drawn OUTSIDE the capture region so it never appears in footage."""

    def __init__(
        self,
        app: Gtk.Application,
        monitor: Gdk.Monitor,
        x: int,
        y: int,
        w: int,
        h: int,
        color_rgba: tuple[float, float, float, float] = (1.0, 0.24, 0.24, 0.95),
    ) -> None:
        super().__init__(application=app)
        self._color = color_rgba
        self.add_css_class("niripin-hud")
        self.set_decorated(False)
        self.set_resizable(False)

        Gtk4LayerShell.init_for_window(self)
        Gtk4LayerShell.set_layer(self, Gtk4LayerShell.Layer.OVERLAY)
        Gtk4LayerShell.set_namespace(self, "niripin-border")
        Gtk4LayerShell.set_monitor(self, monitor)
        Gtk4LayerShell.set_anchor(self, Gtk4LayerShell.Edge.TOP, True)
        Gtk4LayerShell.set_anchor(self, Gtk4LayerShell.Edge.LEFT, True)
        Gtk4LayerShell.set_exclusive_zone(self, -1)
        Gtk4LayerShell.set_keyboard_mode(self, Gtk4LayerShell.KeyboardMode.NONE)

        left = max(0, x - BORDER_OUTSET)
        top = max(0, y - BORDER_OUTSET)
        total_w = w + BORDER_OUTSET * 2
        total_h = h + BORDER_OUTSET * 2
        Gtk4LayerShell.set_margin(self, Gtk4LayerShell.Edge.LEFT, left)
        Gtk4LayerShell.set_margin(self, Gtk4LayerShell.Edge.TOP, top)
        self.set_default_size(total_w, total_h)

        da = Gtk.DrawingArea()
        da.set_content_width(total_w)
        da.set_content_height(total_h)
        da.set_draw_func(self._draw)
        self.set_child(da)
        self.connect("map", self._make_click_through)

    def _make_click_through(self, *_args) -> None:
        surf = self.get_surface()
        if surf is not None:
            surf.set_input_region(cairo.Region())

    def _draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, w: int, h: int) -> None:
        cr.set_source_rgba(*self._color)
        cr.set_line_width(2.5)
        cr.set_dash([8.0, 5.0])
        cr.rectangle(1.5, 1.5, max(1.0, w - 3.0), max(1.0, h - 3.0))
        cr.stroke()


class RegionRecorder:
    """Manages a live wf-recorder region recording session (MP4 or GIF)."""

    def __init__(
        self,
        app: Gtk.Application,
        cfg: Config,
        sel: SelectionResult,
        fmt: str = "mp4",
        on_done: Callable[[], None] | None = None,
    ) -> None:
        self.app = app
        self.cfg = cfg
        self.sel = sel
        self.fmt = fmt.lower()
        self.on_done = on_done

        self._proc: subprocess.Popen[bytes] | None = None
        self._border_win: _BorderFrameWindow | None = None
        self._hud_win: Gtk.Window | None = None
        self._timer_id: int = 0
        self._start_ts: float = 0.0
        self._stopping: bool = False
        self._cancelled: bool = False
        self._tmp_mp4: Path | None = None
        self._final_path: Path | None = None
        self._status_lbl: Gtk.Label | None = None
        self._stop_btn: Gtk.Button | None = None

    def start(self) -> bool:
        self.cfg.ensure_dirs()
        out = self.sel.output
        rx, ry, rw, rh = self.sel.logical_rect

        # Compute clamped, even global logical coordinates required by wf-recorder
        rx = max(0, min(out.logical_w - 16, rx))
        ry = max(0, min(out.logical_h - 16, ry))
        rw = max(16, min(out.logical_w - rx, rw)) & ~1
        rh = max(16, min(out.logical_h - ry, rh)) & ~1

        gx = out.logical_x + rx
        gy = out.logical_y + ry
        geometry = f"{gx},{gy} {rw}x{rh}"

        now = datetime.datetime.now().strftime(self.cfg.record_pattern)
        if self.fmt == "gif":
            self._final_path = self.cfg.record_dir / f"{now}.gif"
            self._tmp_mp4 = Path(tempfile.gettempdir()) / f"niripin-rec-{os.getpid()}-{int(time.time())}.mp4"
            rec_target = self._tmp_mp4
            fps = self.cfg.gif_fps
        else:
            self._final_path = self.cfg.record_dir / f"{now}.mp4"
            rec_target = self._final_path
            fps = self.cfg.mp4_fps

        cmd = [
            "wf-recorder",
            "-y",
            "-D",
            "-r",
            str(fps),
            "-g",
            geometry,
            "-f",
            str(rec_target),
        ]

        try:
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
        except Exception as exc:
            send_notification("NiriPin 录屏失败", f"无法启动 wf-recorder：{exc}", enabled=self.cfg.show_notifications)
            if self.on_done:
                self.on_done()
            return False

        self._start_ts = time.monotonic()

        # Click-through dashed red capture border
        self._border_win = _BorderFrameWindow(self.app, self.sel.monitor, rx, ry, rw, rh)
        self._border_win.present()

        # Compact floating control HUD
        self._build_hud(rx, ry, rw, rh)
        self._timer_id = GLib.timeout_add(250, self._tick_timer)
        return True

    def _build_hud(self, rx: int, ry: int, rw: int, rh: int) -> None:
        win = Gtk.Window(application=self.app)
        win.add_css_class("niripin-hud")
        win.set_decorated(False)
        win.set_resizable(False)

        Gtk4LayerShell.init_for_window(win)
        Gtk4LayerShell.set_layer(win, Gtk4LayerShell.Layer.OVERLAY)
        Gtk4LayerShell.set_namespace(win, "niripin-rec-hud")
        Gtk4LayerShell.set_monitor(win, self.sel.monitor)
        Gtk4LayerShell.set_anchor(win, Gtk4LayerShell.Edge.TOP, True)
        Gtk4LayerShell.set_anchor(win, Gtk4LayerShell.Edge.LEFT, True)
        Gtk4LayerShell.set_exclusive_zone(win, 0)
        Gtk4LayerShell.set_keyboard_mode(win, Gtk4LayerShell.KeyboardMode.ON_DEMAND)

        out = self.sel.output
        hud_w, hud_h = 260, 44
        hx = max(12, min(out.logical_w - hud_w - 12, rx + rw - hud_w))
        if ry + rh + 12 + hud_h <= out.logical_h - 8:
            hy = ry + rh + 12
        elif ry - 12 - hud_h >= 8:
            hy = ry - 12 - hud_h
        else:
            hy = 14
        Gtk4LayerShell.set_margin(win, Gtk4LayerShell.Edge.LEFT, hx)
        Gtk4LayerShell.set_margin(win, Gtk4LayerShell.Edge.TOP, hy)

        card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        card.add_css_class("niripin-hud-card")

        lbl = Gtk.Label(label=f"● REC 00:00  [{self.fmt.upper()}]")
        self._status_lbl = lbl
        card.append(lbl)

        stop_btn = Gtk.Button(label="停止保存")
        stop_btn.add_css_class("niripin-pill-btn")
        stop_btn.add_css_class("primary")
        stop_btn.connect("clicked", lambda _b: self.stop(save=True))
        self._stop_btn = stop_btn
        card.append(stop_btn)

        cancel_btn = Gtk.Button(label="取消")
        cancel_btn.add_css_class("niripin-pill-btn")
        cancel_btn.add_css_class("danger")
        cancel_btn.connect("clicked", lambda _b: self.stop(save=False))
        card.append(cancel_btn)

        key = Gtk.EventControllerKey()
        key.connect(
            "key-pressed",
            lambda _c, kv, _kc, _st: (self.stop(save=False), True)[1]
            if kv == Gdk.KEY_Escape
            else (self.stop(save=True), True)[1]
            if kv in (Gdk.KEY_Return, Gdk.KEY_KP_Enter)
            else False,
        )
        win.add_controller(key)

        win.set_child(card)
        win.present()
        self._hud_win = win

    def _tick_timer(self) -> bool:
        if self._stopping:
            return False
        if self._proc is not None and self._proc.poll() is not None:
            # wf-recorder exited unexpectedly
            err = ""
            if self._proc.stderr:
                try:
                    err = self._proc.stderr.read().decode("utf-8", errors="ignore").strip()[-200:]
                except Exception:
                    pass
            send_notification("NiriPin 录屏中断", err or "wf-recorder 意外退出", enabled=self.cfg.show_notifications)
            self._cleanup_ui()
            return False
        elapsed = int(time.monotonic() - self._start_ts)
        mm, ss = divmod(elapsed, 60)
        dot = "●" if (elapsed % 2 == 0) else "○"
        if self._status_lbl is not None:
            self._status_lbl.set_text(f"{dot} REC {mm:02d}:{ss:02d}  [{self.fmt.upper()}]")
        return True

    def stop(self, save: bool = True) -> None:
        if self._stopping:
            return
        self._stopping = True
        self._cancelled = not save
        if self._timer_id:
            GLib.source_remove(self._timer_id)
            self._timer_id = 0
        if self._border_win is not None:
            try:
                self._border_win.close()
                self._border_win.destroy()
            except Exception:
                pass
            self._border_win = None
        if self._stop_btn is not None:
            self._stop_btn.set_sensitive(False)
        if self._status_lbl is not None:
            self._status_lbl.set_text("正在导出 GIF…" if (save and self.fmt == "gif") else "正在收尾…")

        threading.Thread(target=self._finalize_worker, args=(save,), daemon=True).start()

    def _finalize_worker(self, save: bool) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.send_signal(signal.SIGINT)
                proc.wait(timeout=4.0)
            except Exception:
                try:
                    proc.terminate()
                    proc.wait(timeout=2.0)
                except Exception:
                    proc.kill()

        if not save:
            if self._tmp_mp4:
                self._tmp_mp4.unlink(missing_ok=True)
            if self._final_path:
                self._final_path.unlink(missing_ok=True)
            GLib.idle_add(self._finish_on_main, False, "")
            return

        if self.fmt == "gif" and self._tmp_mp4 and self._tmp_mp4.is_file() and self._final_path:
            # High-quality two-pass palettegen/paletteuse GIF conversion capped cleanly at logical width
            _, _, rw, _ = self.sel.logical_rect
            target_w = max(160, min(1280, rw))
            vf = (
                f"fps={self.cfg.gif_fps},scale='min({target_w},iw)':-1:flags=lanczos,"
                f"split[s0][s1];[s0]palettegen=stats_mode=diff[p];[s1][p]paletteuse=dither=bayer:bayer_scale=3"
            )
            res = subprocess.run(
                ["ffmpeg", "-y", "-i", str(self._tmp_mp4), "-vf", vf, "-loop", "0", str(self._final_path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            self._tmp_mp4.unlink(missing_ok=True)
            if res.returncode != 0 or not self._final_path.is_file():
                err = res.stderr.decode("utf-8", errors="ignore")[-160:]
                GLib.idle_add(self._finish_on_main, False, f"GIF 转码失败: {err}")
                return

        ok = bool(self._final_path and self._final_path.is_file() and self._final_path.stat().st_size > 0)
        msg = ""
        if ok and self._final_path is not None:
            size_kb = self._final_path.stat().st_size / 1024.0
            size_str = f"{size_kb / 1024.0:.2f} MB" if size_kb >= 1024 else f"{size_kb:.0f} KB"
            copy_text_to_clipboard(str(self._final_path))
            msg = f"{self._final_path.name} ({size_str})\n路径已复制到剪贴板"
        else:
            msg = "录制文件为空"
        GLib.idle_add(self._finish_on_main, ok, msg)

    def _finish_on_main(self, ok: bool, msg: str) -> bool:
        self._cleanup_ui()
        if not self._cancelled:
            title = "NiriPin 录屏完成" if ok else "NiriPin 录屏失败"
            send_notification(title, msg, enabled=self.cfg.show_notifications)
        return False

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
