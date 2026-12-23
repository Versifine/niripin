"""Resident GTK4 daemon for instant (<150ms) NiriPin captures, pins, OCR, scroll & recording."""

from __future__ import annotations

import json
import os
import signal
import socket
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import gi
from PIL import Image

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gtk

from . import __app_id__, __version__
from .capture import copy_image_to_clipboard, read_clipboard_image_or_text, save_image, send_notification
from .config import Config
from .niri_ipc import get_focused_output_name, screenshot_focused_window_path
from .overlay import CaptureSession, SelectionResult, _build_monitor_map
from .pin_window import PinWindow, render_text_card_pil
from .recorder import RegionRecorder
from .scroll_capture import ScrollCaptureController
from .ui_theme import apply_theme
from .vision_client import VisionClient


class NiriPinDaemon(Gtk.Application):
    """Single-process GTK4 daemon managing overlays, floating pins, recording, and scroll capture."""

    def __init__(self, cfg: Config) -> None:
        super().__init__(application_id=__app_id__, flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.cfg = cfg
        self.vision = VisionClient()

        self.active_session: CaptureSession | None = None
        self.active_recorder: RegionRecorder | None = None
        self.active_scroll: ScrollCaptureController | None = None
        self.pins: list[PinWindow] = []
        self._pins_hidden: bool = False

        self._sock: socket.socket | None = None
        self._sock_thread: threading.Thread | None = None
        self._stopping = False

    def do_activate(self) -> None:
        # Hold the GtkApplication alive even when zero windows are open
        self.hold()
        apply_theme(self.cfg.accent_color)
        self._start_ipc_server()
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, self._on_unix_signal)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, self._on_unix_signal)

    def _on_unix_signal(self) -> bool:
        self.shutdown()
        return False

    # ── Unix domain socket IPC server ─────────────────────────────────────────

    def _start_ipc_server(self) -> None:
        self.cfg.ensure_dirs()
        sock_path = self.cfg.socket_path
        if sock_path.exists():
            try:
                sock_path.unlink()
            except OSError:
                pass

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        os.chmod(sock_path, 0o600)
        srv.listen(16)
        srv.settimeout(0.5)
        self._sock = srv
        self._sock_thread = threading.Thread(target=self._serve_loop, daemon=True)
        self._sock_thread.start()

    def _serve_loop(self) -> None:
        assert self._sock is not None
        while not self._stopping:
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(conn,), daemon=True).start()

    def _handle_client(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(5.0)
            raw = b""
            while not raw.endswith(b"\n") and len(raw) < 65536:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                raw += chunk
            req = json.loads(raw.decode("utf-8").strip() or "{}")
            done_ev = threading.Event()
            holder: dict[str, Any] = {"resp": {"ok": False, "error": "timeout"}}

            def _run_on_main() -> bool:
                try:
                    holder["resp"] = self.dispatch_command(req)
                except Exception as exc:
                    holder["resp"] = {"ok": False, "error": str(exc)}
                finally:
                    done_ev.set()
                return False

            GLib.idle_add(_run_on_main)
            done_ev.wait(timeout=4.5)
            conn.sendall((json.dumps(holder["resp"], ensure_ascii=False) + "\n").encode("utf-8"))
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    # ── Command dispatch (always runs on GTK main thread) ─────────────────────

    def dispatch_command(self, req: dict[str, Any]) -> dict[str, Any]:
        cmd = str(req.get("cmd", "region")).lower()

        if cmd == "ping":
            return {"ok": True, "version": __version__, "pid": os.getpid()}

        if cmd == "status":
            return {
                "ok": True,
                "version": __version__,
                "pid": os.getpid(),
                "pins": len(self.pins),
                "pins_detail": [p.info_dict() for p in self.pins],
                "pins_hidden": self._pins_hidden,
                "capturing": self.active_session is not None,
                "recording": self.active_recorder is not None,
                "scrolling": self.active_scroll is not None,
            }

        if cmd == "quit":
            GLib.idle_add(self.shutdown)
            return {"ok": True}

        if cmd == "stop-active":
            stopped = False
            if self.active_recorder is not None:
                self.active_recorder.stop(save=True)
                stopped = True
            if self.active_scroll is not None:
                self.active_scroll.finish(action="copy")
                stopped = True
            if self.active_session is not None:
                self.active_session.cancel()
                stopped = True
            return {"ok": True, "stopped": stopped}

        if cmd == "toggle-pins":
            self.toggle_all_pins()
            return {"ok": True, "hidden": self._pins_hidden, "count": len(self.pins)}

        if cmd == "unghost":
            restored = 0
            for pin in list(self.pins):
                if pin.click_through:
                    pin.set_click_through(False)
                    restored += 1
            return {"ok": True, "restored": restored}

        if cmd == "clear-pins":
            self.close_all_pins()
            return {"ok": True}

        if cmd == "center-pins":
            mon, _scale, _mw, _mh = self._focused_monitor_and_info()
            self._pins_hidden = False
            for idx, pin in enumerate(list(self.pins)):
                pin.set_click_through(False)
                pin.center_on_monitor(mon)
                pin.pos_x += (idx % 6) * 20
                pin.pos_y += (idx % 6) * 20
                pin._apply_margins()
            return {"ok": True, "count": len(self.pins)}

        if cmd == "pin-clipboard":
            ok, msg = self.pin_from_clipboard()
            return {"ok": ok, "message": msg}

        if cmd == "window":
            self.capture_focused_window()
            return {"ok": True}

        if cmd in ("region", "screen", "ocr", "scroll", "record", "record_mp4", "gif", "record_gif"):
            # Reload config + theme accent seamlessly (syncs if Noctalia theme changed!)
            self.cfg = Config.load()
            apply_theme(self.cfg.accent_color)

            # If already recording or scrolling, pressing hotkey stops it cleanly
            if self.active_recorder is not None:
                self.active_recorder.stop(save=True)
                return {"ok": True, "action": "stopped_recording"}
            if self.active_scroll is not None:
                self.active_scroll.finish(action="copy")
                return {"ok": True, "action": "finished_scroll"}
            if self.active_session is not None:
                self.active_session.cancel()
                return {"ok": True, "action": "cancelled_capture"}

            mode_map = {
                "region": "region",
                "screen": "screen",
                "ocr": "ocr",
                "scroll": "scroll",
                "record": "record_mp4",
                "record_mp4": "record_mp4",
                "gif": "record_gif",
                "record_gif": "record_gif",
            }
            self._start_capture(mode_map[cmd])
            return {"ok": True, "mode": mode_map[cmd]}

        return {"ok": False, "error": f"Unknown command: {cmd}"}

    # ── Capture / Pin / Scroll / Record orchestration ─────────────────────────

    def _start_capture(self, mode: str) -> None:
        session = CaptureSession(
            app=self,
            cfg=self.cfg,
            vision=self.vision,
            mode=mode,
            on_done=self._on_capture_done,
            on_pin=self._spawn_pin_from_selection,
            on_scroll=self._start_scroll_capture,
            on_record=self._start_recording,
        )
        self.active_session = session
        if not session.start():
            self.active_session = None

    def _on_capture_done(self) -> None:
        self.active_session = None

    def _spawn_pin_from_selection(self, res: SelectionResult) -> bool:
        rx, ry, rw, rh = res.logical_rect
        self._create_pin(
            image=res.image,
            monitor=res.monitor,
            pos_x=rx,
            pos_y=ry,
            logical_w=rw,
            logical_h=rh,
            ocr_data=res.ocr_data,
        )
        return False

    def _create_pin(
        self,
        image: Image.Image,
        monitor: Gdk.Monitor | None,
        pos_x: int,
        pos_y: int,
        logical_w: int,
        logical_h: int,
        ocr_data: dict[str, Any] | None = None,
        source_text: str | None = None,
    ) -> PinWindow:
        if self._pins_hidden:
            self.toggle_all_pins()
        pin = PinWindow(
            app=self,
            cfg=self.cfg,
            vision=self.vision,
            image=image,
            monitor=monitor,
            pos_x=pos_x,
            pos_y=pos_y,
            logical_w=logical_w,
            logical_h=logical_h,
            ocr_data=ocr_data,
            source_text=source_text,
            on_closed=self._on_pin_closed,
            on_hide_all=self.toggle_all_pins,
            on_close_all=self.close_all_pins,
        )
        self.pins.append(pin)
        pin.present()
        return pin

    def _on_pin_closed(self, pin: PinWindow) -> None:
        if pin in self.pins:
            self.pins.remove(pin)

    def toggle_all_pins(self) -> None:
        if not self.pins:
            return
        self._pins_hidden = not self._pins_hidden
        for pin in list(self.pins):
            pin.set_visible(not self._pins_hidden)

    def close_all_pins(self) -> None:
        for pin in list(self.pins):
            pin.close_pin()
        self.pins.clear()
        self._pins_hidden = False

    def _focused_monitor_and_info(self) -> tuple[Gdk.Monitor | None, float, int, int]:
        gdk_mons, outputs = _build_monitor_map()
        focused = get_focused_output_name()
        if focused and focused in gdk_mons and focused in outputs:
            o = outputs[focused]
            return gdk_mons[focused], o.scale, o.logical_w, o.logical_h
        if gdk_mons:
            name, mon = next(iter(gdk_mons.items()))
            o = outputs.get(name)
            if o:
                return mon, o.scale, o.logical_w, o.logical_h
            g = mon.get_geometry()
            return mon, float(mon.get_scale() or 1.0), g.width, g.height
        return None, 1.0, 1920, 1080

    def pin_from_clipboard(self) -> tuple[bool, str]:
        kind, content = read_clipboard_image_or_text()
        if kind is None or content is None:
            send_notification("NiriPin 贴图", "剪贴板中没有可贴图的图片或文字", enabled=self.cfg.show_notifications)
            return False, "empty clipboard"

        mon, scale, mon_w, mon_h = self._focused_monitor_and_info()
        source_text: str | None = None
        if kind == "image":
            assert isinstance(content, Image.Image)
            img = content
            # Display at natural logical size matching monitor scale, capped to 75% screen
            lw = int(round(img.width / max(scale, 1.0)))
            lh = int(round(img.height / max(scale, 1.0)))
        else:
            assert isinstance(content, str)
            source_text = content
            img = render_text_card_pil(content, font_family=self.cfg.font_family, scale=max(2.0, scale))
            lw = int(round(img.width / max(2.0, scale)))
            lh = int(round(img.height / max(2.0, scale)))

        max_w, max_h = int(mon_w * 0.75), int(mon_h * 0.75)
        if lw > max_w or lh > max_h:
            ratio = min(max_w / max(lw, 1), max_h / max(lh, 1))
            lw = max(80, int(round(lw * ratio)))
            lh = max(60, int(round(lh * ratio)))

        offset = (len(self.pins) % 6) * 24
        px = max(20, (mon_w - lw) // 2 + offset)
        py = max(20, (mon_h - lh) // 2 + offset)
        self._create_pin(img, mon, px, py, lw, lh, source_text=source_text)
        return True, f"pinned {kind}"

    def capture_focused_window(self) -> None:
        """Capture focused Niri window natively, copy to clipboard, and offer instant save/pin."""
        tmp = Path(tempfile.gettempdir()) / f"niripin-win-{os.getpid()}-{int(time.time() * 1000)}.png"
        if screenshot_focused_window_path(str(tmp)) and tmp.is_file() and tmp.stat().st_size > 0:
            try:
                img = Image.open(tmp).convert("RGBA")
                copy_image_to_clipboard(img)
                saved = save_image(img, self.cfg)
                send_notification(
                    "NiriPin 窗口截图",
                    f"{saved.name} ({img.width}×{img.height}) · 已复制",
                    icon_path=saved,
                    enabled=self.cfg.show_notifications,
                )
            finally:
                tmp.unlink(missing_ok=True)
            return
        # Fallback: open region capture with smart window snapping pre-ready
        self._start_capture("region")

    def _start_scroll_capture(self, res: SelectionResult) -> None:
        if self.active_scroll is not None:
            self.active_scroll.cancel()
        ctrl = ScrollCaptureController(
            app=self,
            cfg=self.cfg,
            vision=self.vision,
            sel=res,
            on_done=lambda: setattr(self, "active_scroll", None),
            on_pin_image=lambda img, mon, x, y, w, h: self._create_pin(img, mon, x, y, w, h),
        )
        self.active_scroll = ctrl
        ctrl.start()

    def _start_recording(self, res: SelectionResult, fmt: str) -> None:
        if self.active_recorder is not None:
            self.active_recorder.stop(save=True)
        rec = RegionRecorder(
            app=self,
            cfg=self.cfg,
            sel=res,
            fmt=fmt,
            on_done=lambda: setattr(self, "active_recorder", None),
        )
        self.active_recorder = rec
        if not rec.start():
            self.active_recorder = None

    # ── Clean shutdown ────────────────────────────────────────────────────────

    def shutdown(self) -> None:
        if self._stopping:
            return
        self._stopping = True
        if self.active_session is not None:
            self.active_session.cancel()
        if self.active_recorder is not None:
            self.active_recorder.stop(save=False)
        if self.active_scroll is not None:
            self.active_scroll.cancel()
        self.close_all_pins()
        self.vision.close()
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:
                pass
        try:
            self.cfg.socket_path.unlink(missing_ok=True)
        except OSError:
            pass
        self.release()
        self.quit()


def run_daemon() -> int:
    cfg = Config.load()
    app = NiriPinDaemon(cfg)
    return app.run(None)
