#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${HOME}/.local/bin"
DATA_DIR="${XDG_DATA_HOME:-${HOME}/.local/share}/niripin"
SYSTEMD_USER_DIR="${XDG_CONFIG_HOME:-${HOME}/.config}/systemd/user"
WRAPPER="${BIN_DIR}/niripin"

echo "[NiriPin] Installing from: ${REPO_DIR}"
mkdir -p "${BIN_DIR}" "${DATA_DIR}" "${SYSTEMD_USER_DIR}"

# 1. Setup isolated Python vision environment for RapidOCR + OpenCV + zxing-cpp
VISION_VENV="${REPO_DIR}/.vision-venv"
if [[ ! -x "${VISION_VENV}/bin/python" ]]; then
    if command -v uv >/dev/null 2>&1; then
        echo "[NiriPin] Creating vision venv with uv (Python 3.12 + RapidOCR + OpenCV + zxing-cpp)..."
        uv venv --python 3.12 "${VISION_VENV}"
        uv pip install --python "${VISION_VENV}/bin/python" \
            rapidocr-onnxruntime opencv-python-headless numpy pillow zxing-cpp
    else
        echo "[NiriPin] WARNING: 'uv' not found; skipping automatic OCR/CV venv creation."
        echo "          Install uv (https://docs.astral.sh/uv/) or install rapidocr-onnxruntime, opencv-python-headless, zxing-cpp manually."
    fi
fi

# 2. Install launcher wrapper into ~/.local/bin/niripin (uses system python3 with GTK4 + gtk4-layer-shell GI)
cat > "${WRAPPER}" <<EOF
#!/usr/bin/env bash
set -euo pipefail
export PYTHONPATH="${REPO_DIR}\${PYTHONPATH:+:\${PYTHONPATH}}"
exec /usr/bin/python3 -m niripin "\$@"
EOF
chmod +x "${WRAPPER}"
echo "[NiriPin] Installed CLI wrapper -> ${WRAPPER}"

# 3. Install & enable systemd user daemon (optional if systemd user session is active)
install -m 0644 "${REPO_DIR}/systemd/niripin.service" "${SYSTEMD_USER_DIR}/niripin.service"
if systemctl --user status >/dev/null 2>&1 || systemctl --user is-system-running >/dev/null 2>&1; then
    systemctl --user daemon-reload
    systemctl --user enable --now niripin.service || true
    echo "[NiriPin] Enabled & started systemd user service: niripin.service"
fi

cat <<'HINT'

[NiriPin] Installation complete!
Suggested Niri (~/.config/niri/config.kdl) keybindings:

    Print repeat=false hotkey-overlay-title="区域截图/标注/贴图 (NiriPin)" { spawn "niripin" "region"; }
    Mod+Shift+S repeat=false hotkey-overlay-title="区域截图/标注/贴图 (NiriPin)" { spawn "niripin" "region"; }
    Ctrl+Print repeat=false hotkey-overlay-title="当前屏幕截图 (NiriPin)" { spawn "niripin" "screen"; }
    Alt+Print repeat=false hotkey-overlay-title="当前窗口截图 (NiriPin)" { spawn "niripin" "window"; }
    Mod+Shift+O repeat=false hotkey-overlay-title="截图文字/二维码识别 (NiriPin OCR)" { spawn "niripin" "ocr"; }
    Mod+P repeat=false hotkey-overlay-title="剪贴板贴图 (NiriPin Pin)" { spawn "niripin" "pin-clipboard"; }
    Mod+Ctrl+P repeat=false hotkey-overlay-title="显示/隐藏全部贴图 (NiriPin)" { spawn "niripin" "toggle-pins"; }
    Mod+Alt+P repeat=false hotkey-overlay-title="取消贴图鼠标穿透 (NiriPin)" { spawn "niripin" "unghost"; }
    Shift+Print repeat=false hotkey-overlay-title="长截图滚动拼接 (NiriPin)" { spawn "niripin" "scroll"; }
    Mod+Shift+G repeat=false hotkey-overlay-title="区域录制 GIF (NiriPin)" { spawn "niripin" "gif"; }

Recommended Niri layer-rule (keeps recording borders & scroll HUD invisible in captures):

    layer-rule {
        match namespace="^niripin-(border|rec-hud|scroll-hud)$"
        block-out-from "screen-capture"
    }

HINT
