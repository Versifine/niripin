"""Thread-safe persistent JSON-RPC client to vision_worker.py."""

from __future__ import annotations

import json
import subprocess
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any

from PIL import Image

from .config import find_vision_python


def _shm_dir() -> Path:
    shm = Path("/dev/shm")
    if shm.is_dir():
        d = shm / "niripin-vision"
        d.mkdir(parents=True, exist_ok=True)
        return d
    d = Path(tempfile.gettempdir()) / "niripin-vision"
    d.mkdir(parents=True, exist_ok=True)
    return d


class VisionClient:
    """Manages a lazy-started, auto-restarting vision worker subprocess."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._worker_script = Path(__file__).resolve().parent / "vision_worker.py"

    def _ensure_started(self) -> subprocess.Popen[str]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        py = find_vision_python()
        if not py:
            raise RuntimeError("No Python runtime found for vision worker")
        self._proc = subprocess.Popen(
            [py, str(self._worker_script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        return self._proc

    def call(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            payload = dict(payload)
            payload["id"] = uuid.uuid4().hex[:8]
            for attempt in range(2):
                try:
                    proc = self._ensure_started()
                    assert proc.stdin is not None and proc.stdout is not None
                    proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
                    proc.stdin.flush()
                    line = proc.stdout.readline()
                    if not line:
                        raise BrokenPipeError("vision worker closed stdout")
                    return json.loads(line)
                except Exception:
                    self._restart_unlocked()
                    if attempt == 1:
                        raise
            raise RuntimeError("vision worker unreachable")

    def _restart_unlocked(self) -> None:
        if self._proc is not None:
            for stream in (self._proc.stdin, self._proc.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:
                        pass
            try:
                self._proc.terminate()
                self._proc.wait(timeout=1.0)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None

    def close(self) -> None:
        with self._lock:
            self._restart_unlocked()

    def _save_temp(self, img: Image.Image, ext: str = ".bmp") -> Path:
        # Uncompressed BMP/PPM writes in ~3ms to /dev/shm (much faster than PNG encode)
        path = _shm_dir() / f"img-{uuid.uuid4().hex}{ext}"
        rgb = img.convert("RGB") if img.mode != "RGB" else img
        rgb.save(path)
        return path

    def detect_boxes(self, img: Image.Image, logical_w: int, logical_h: int) -> list[tuple[int, int, int, int]]:
        path = self._save_temp(img, ".bmp")
        try:
            resp = self.call(
                {
                    "cmd": "detect_boxes",
                    "image_path": str(path),
                    "logical_w": logical_w,
                    "logical_h": logical_h,
                }
            )
            if not resp.get("ok"):
                return []
            return [tuple(int(v) for v in b) for b in resp.get("boxes", [])]
        finally:
            path.unlink(missing_ok=True)

    def ocr(self, img: Image.Image) -> dict[str, Any]:
        path = self._save_temp(img, ".png")
        try:
            return self.call({"cmd": "ocr", "image_path": str(path)})
        finally:
            path.unlink(missing_ok=True)

    def qr(self, img: Image.Image) -> dict[str, Any]:
        path = self._save_temp(img, ".png")
        try:
            return self.call({"cmd": "qr", "image_path": str(path)})
        finally:
            path.unlink(missing_ok=True)

    def scroll_start(self, session_id: str, img: Image.Image, preview_path: Path | None = None) -> dict[str, Any]:
        path = self._save_temp(img, ".bmp")
        try:
            return self.call(
                {
                    "cmd": "scroll_start",
                    "session_id": session_id,
                    "image_path": str(path),
                    "preview_path": str(preview_path) if preview_path else None,
                }
            )
        finally:
            path.unlink(missing_ok=True)

    def scroll_append(self, session_id: str, img: Image.Image, preview_path: Path | None = None) -> dict[str, Any]:
        path = self._save_temp(img, ".bmp")
        try:
            return self.call(
                {
                    "cmd": "scroll_append",
                    "session_id": session_id,
                    "image_path": str(path),
                    "preview_path": str(preview_path) if preview_path else None,
                }
            )
        finally:
            path.unlink(missing_ok=True)

    def scroll_finish(self, session_id: str, out_path: Path) -> dict[str, Any]:
        return self.call(
            {
                "cmd": "scroll_finish",
                "session_id": session_id,
                "out_path": str(out_path),
            }
        )

    def scroll_cancel(self, session_id: str) -> None:
        try:
            self.call({"cmd": "scroll_cancel", "session_id": session_id})
        except Exception:
            pass
