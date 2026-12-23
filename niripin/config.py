"""Configuration management for NiriPin (XDG-compliant, zero hardcoded paths)."""

from __future__ import annotations

import os
import re
import subprocess
import tomllib
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path


def _xdg_config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))


def _xdg_data_home() -> Path:
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))


def _xdg_runtime_dir() -> Path:
    return Path(os.environ.get("XDG_RUNTIME_DIR", f"/tmp/niripin-{os.getuid()}"))


@lru_cache(maxsize=1)
def _detect_pictures_dir() -> Path:
    try:
        out = subprocess.check_output(
            ["xdg-user-dir", "PICTURES"], text=True, stderr=subprocess.DEVNULL, timeout=1.5
        ).strip()
        if out and Path(out).exists():
            return Path(out)
    except Exception:
        pass
    for candidate in (Path.home() / "Pictures", Path.home() / "图片"):
        if candidate.exists():
            return candidate
    return Path.home() / "Pictures"


@lru_cache(maxsize=1)
def _detect_videos_dir() -> Path:
    try:
        out = subprocess.check_output(
            ["xdg-user-dir", "VIDEOS"], text=True, stderr=subprocess.DEVNULL, timeout=1.5
        ).strip()
        if out and Path(out).exists():
            return Path(out)
    except Exception:
        pass
    for candidate in (Path.home() / "Videos", Path.home() / "视频"):
        if candidate.exists():
            return candidate
    return Path.home() / "Videos"


def _detect_accent_color() -> str:
    """Auto-sync accent color from Niri/Noctalia theme if present, fallback to soft blue."""
    cfg_dir = _xdg_config_home() / "niri"
    for fname in ("noctalia.kdl", "config.kdl"):
        fpath = cfg_dir / fname
        if fpath.is_file():
            try:
                text = fpath.read_text(encoding="utf-8", errors="ignore")
                m = re.search(r'active-color\s+"(#[0-9a-fA-F]{6})"', text)
                if m:
                    return m.group(1)
            except OSError:
                pass
    return "#7aa2f7"


@lru_cache(maxsize=1)
def _detect_default_font() -> str:
    """Pick a pleasant CJK-capable sans/kai font installed on the system."""
    try:
        out = subprocess.check_output(
            ["fc-list", ":", "family"], text=True, stderr=subprocess.DEVNULL, timeout=2.0
        )
        families = {line.split(",")[0].strip() for line in out.splitlines() if line.strip()}
        for preferred in (
            "Noto Sans CJK SC",
            "LXGW WenKai GB Screen",
            "Source Han Sans CN",
            "WenQuanYi Micro Hei",
            "Inter",
            "Sans",
        ):
            if preferred in families:
                return preferred
    except Exception:
        pass
    return "Sans"


def find_vision_python() -> str | None:
    """Locate the Python interpreter that has RapidOCR / OpenCV / zxing-cpp installed."""
    env_override = os.environ.get("NIRIPIN_VISION_PYTHON")
    if env_override and Path(env_override).is_file():
        return env_override

    pkg_root = Path(__file__).resolve().parent.parent
    candidates = [
        pkg_root / ".vision-venv" / "bin" / "python",
        _xdg_data_home() / "niripin" / "vision-venv" / "bin" / "python",
        Path("/usr/bin/python3"),
    ]
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


@dataclass
class Config:
    save_dir: Path = field(default_factory=lambda: _detect_pictures_dir() / "Screenshots")
    record_dir: Path = field(default_factory=lambda: _detect_videos_dir() / "Recordings")
    filename_pattern: str = "NiriPin_%Y-%m-%d_%H-%M-%S.png"
    record_pattern: str = "NiriPin_%Y-%m-%d_%H-%M-%S"
    accent_color: str = field(default_factory=_detect_accent_color)
    font_family: str = field(default_factory=_detect_default_font)
    font_size: int = 18
    copy_after_save: bool = True
    save_on_copy: bool = False
    show_notifications: bool = True
    show_magnifier: bool = True
    smart_snap: bool = True
    default_stroke_width: float = 3.0
    default_color: str = "#ff3b30"
    default_mosaic_size: int = 12
    gif_fps: int = 15
    mp4_fps: int = 30
    scroll_interval_ms: int = 220
    pin_default_opacity: float = 1.0
    pin_shadow_margin: int = 14
    socket_path: Path = field(default_factory=lambda: _xdg_runtime_dir() / "niripin.sock")

    @classmethod
    def config_file(cls) -> Path:
        return _xdg_config_home() / "niripin" / "config.toml"

    @classmethod
    def load(cls) -> "Config":
        cfg = cls()
        # Use Chinese subfolder if user already uses ~/图片/截图
        zh_shot_dir = _detect_pictures_dir() / "截图"
        if zh_shot_dir.exists():
            cfg.save_dir = zh_shot_dir

        cfile = cls.config_file()
        if cfile.is_file():
            try:
                data = tomllib.loads(cfile.read_text(encoding="utf-8"))
            except Exception:
                data = {}
            general = data.get("general", data)
            if "save_dir" in general:
                cfg.save_dir = Path(os.path.expanduser(str(general["save_dir"])))
            if "record_dir" in general:
                cfg.record_dir = Path(os.path.expanduser(str(general["record_dir"])))
            for key in (
                "filename_pattern",
                "record_pattern",
                "accent_color",
                "font_family",
                "default_color",
            ):
                if key in general and general[key]:
                    setattr(cfg, key, str(general[key]))
            for key in ("font_size", "default_mosaic_size", "gif_fps", "mp4_fps", "scroll_interval_ms"):
                if key in general:
                    setattr(cfg, key, int(general[key]))
            for key in ("default_stroke_width", "pin_default_opacity"):
                if key in general:
                    setattr(cfg, key, float(general[key]))
            for key in ("copy_after_save", "save_on_copy", "show_notifications", "show_magnifier", "smart_snap"):
                if key in general:
                    setattr(cfg, key, bool(general[key]))
        return cfg

    def ensure_dirs(self) -> None:
        self.save_dir.mkdir(parents=True, exist_ok=True)
        self.record_dir.mkdir(parents=True, exist_ok=True)
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)

    def hex_to_rgba(self, hex_color: str, alpha: float = 1.0) -> tuple[float, float, float, float]:
        s = hex_color.lstrip("#")
        if len(s) == 3:
            s = "".join(c * 2 for c in s)
        if len(s) != 6:
            return (0.48, 0.64, 0.97, alpha)
        return (
            int(s[0:2], 16) / 255.0,
            int(s[2:4], 16) / 255.0,
            int(s[4:6], 16) / 255.0,
            alpha,
        )
