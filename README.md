# NiriPin

**原生 Wayland / Niri 平台的 PixPin 级全能截图、标注、悬浮贴图、离线 OCR、二维码、录屏/GIF 与长截图工具。**

> Native GTK4 + `gtk4-layer-shell` PixPin alternative crafted for **Niri** (and wlroots-based Wayland compositors) with first-class **mixed fractional-DPI multi-monitor** support (e.g. `2880×1800 @ 1.75x` + `1920×1080 @ 1.0x`).

---

## 为什么做 NiriPin？

在 Linux Wayland（尤其是 **Niri** 这类滚动平铺合成器 + 多屏混合小数缩放环境）里，常见方案各有痛点：
- **PixPin / SnowShot** 暂无原生 Linux Wayland 版本；
- **Snipaste / Flameshot / Ksnip** 在 Niri + 混合缩放下常遇到 Portal 弹窗割裂、热键失效、选区偏移、发糊或贴图被平铺；
- **slurp + grim + satty** 组合在框选时不冻结屏幕、无法微调选区、缺少放大镜取色/智能吸附/贴图/OCR/长截图/录 GIF，且 Satty 独立弹全屏窗非常割裂。

**NiriPin** 采用「**常驻 GTK4 守护进程 + 每屏独立 1:1 原生像素 `gtk4-layer-shell` 冻结层 + 隔离后台视觉引擎**」架构，把 PixPin 的一体化顺滑体验完整带到原生 Wayland：

- **真·原生分辨率零发糊**：并行调用 `grim -o <output>` 抓取每块屏幕的 1:1 物理像素，通过 GTK4 GSK GPU 纹理直接铺满各屏 `LAYER_OVERLAY`，在 `1.75x + 1.0x` 双屏混用下依然像素级锐利、零偏移。
- **即按即冻**：常驻守护进程（空闲内存 ~40MB）通过 Unix Socket 响应，按下快捷键瞬间冻结全部显示器。
- **全流程原地完成**：冻结桌面 → 智能吸附/微调选区 → 选区旁浮动工具栏标注 → 一键复制 / 保存 / 原地无跳变贴图 / 离线 OCR / 长截图 / 录屏 GIF。

---

## 核心功能一览

| 模块 | 能力详情 |
| --- | --- |
| **冻结选区与取色** | 多屏同步冻结、8 向手柄微调、键盘 1px/10px 精调、OpenCV + Niri IPC **智能窗口与 UI 控件吸附**（`Tab` 切换嵌套层级）、实时像素放大镜 + **HEX / RGB 取色器**（按 `C` / `Shift+C` 直接复制色值） |
| **原地悬浮标注** | 矩形、椭圆、PixPin 风格锥形箭头、直线、平滑画笔、荧光高亮笔、**真实像素马赛克**、**高斯模糊**、自动递增序号气泡（可拖出指示尖角）、原生 **Fcitx5 中文输入法内联文字**、8 色板 + 3 档线宽/字号 + 填充开关 + 拖动已有标注 + 撤销/重做 |
| **置顶悬浮贴图 (Pin)** | 基于 `LAYER_TOP` 跨工作区置顶无边框贴图；截图一键原地无缝贴图；**剪贴板图片 & 纯文本卡片贴图**；滚轮缩放（15%–500%）、`Ctrl+滚轮` 调透明度、跨显示器拖拽迁移、**`Space` 缩略图折叠**、旋转/翻转、**`H` 鼠标穿透**、**贴图上直接二次标注 (`E`)** |
| **离线中英文 OCR & 二维码** | 基于常驻 **RapidOCR (ONNXRuntime)** + **zxing-cpp**；支持截图框内直接识别、**贴图上直接点击或框选文字块复制 (`O`)**、自动识别 QR / 条形码并一键复制或打开 URL |
| **区域录屏 (MP4 / GIF)** | 基于 `wf-recorder` + `ffmpeg` 双通道 `palettegen/paletteuse` 高清 GIF 转码；在选区**外侧**绘制鼠标穿透红色虚线框（配合 Niri `block-out-from "screen-capture"` 绝不入镜）+ 悬浮计时控制条 |
| **交互式长截图 (Scroll)** | 在选区外侧绘制鼠标穿透采集框，用户自由滚动滚轮，后台 OpenCV 自动识别**固定顶栏/底栏**与**忽略滚动条**，多峰全重叠校验抗重复列表误拼，右侧实时显示拼接缩略图与像素高度，完成后可一键复制 / 保存 / 贴图 |

---

## 系统依赖

### 必需（核心截图 / 贴图 / 录屏）
- **Python 3.11+** + **PyGObject** (`python3-gobject`) + **Pillow** (`python3-pillow`)
- **GTK4** + **gtk4-layer-shell** (`gtk4`, `gtk4-layer-shell`)
- **grim**、`wl-clipboard` (`wl-copy` / `wl-paste`)、`libnotify` (`notify-send`)
- **wf-recorder** + **ffmpeg**（用于 MP4 / GIF 区域录屏）

以 Fedora 44 为例：
```bash
sudo dnf install gtk4 gtk4-layer-shell python3-gobject python3-pillow grim wl-clipboard libnotify wf-recorder ffmpeg
```

以 Arch Linux 为例：
```bash
sudo pacman -S gtk4 gtk4-layer-shell python-gobject python-pillow grim wl-clipboard libnotify wf-recorder ffmpeg
```

### 视觉引擎（离线 OCR / 二维码 / 智能吸附 / 长截图拼接）
安装脚本会自动使用 [`uv`](https://docs.astral.sh/uv/) 创建隔离的 Python 3.12 视觉环境 `.vision-venv`，安装：
`rapidocr-onnxruntime`、`opencv-python-headless`、`numpy`、`pillow`、`zxing-cpp`（与系统 Python 3.14 / PyGObject 互不冲突）。

---

## 快速安装

```bash
git clone https://github.com/Versifine/niripin.git
cd niripin
./install.sh
```

`install.sh` 会自动完成：
1. 用 `uv` 初始化 `.vision-venv` 视觉引擎环境；
2. 安装 CLI 入口 `~/.local/bin/niripin`；
3. 安装并启用 `systemd --user` 守护进程 `niripin.service`（开机随 Niri 自动启动）。

---

## Niri 配置示例 (`~/.config/niri/config.kdl`)

### 1. 防入镜规则（强烈推荐）
让录屏红框与长截图 HUD 永远不会被 `grim` / `wf-recorder` 录进去：

```kdl
layer-rule {
    match namespace="^niripin-(border|rec-hud|scroll-hud)$"
    block-out-from "screen-capture"
}
```

### 2. 快捷键绑定

```kdl
binds {
    Print           repeat=false hotkey-overlay-title="区域截图/标注/贴图 (NiriPin)" { spawn "niripin" "region"; }
    Mod+Shift+S     repeat=false hotkey-overlay-title="区域截图/标注/贴图 (NiriPin)" { spawn "niripin" "region"; }
    Ctrl+Print      repeat=false hotkey-overlay-title="当前屏幕截图并标注 (NiriPin)" { spawn "niripin" "screen"; }
    Alt+Print       repeat=false hotkey-overlay-title="当前窗口截图 (NiriPin)"       { spawn "niripin" "window"; }
    Mod+Shift+O     repeat=false hotkey-overlay-title="截图 OCR / 二维码 (NiriPin)"  { spawn "niripin" "ocr"; }
    Mod+P           repeat=false hotkey-overlay-title="剪贴板贴图 (NiriPin Pin)"     { spawn "niripin" "pin-clipboard"; }
    Mod+Ctrl+P      repeat=false hotkey-overlay-title="显示/隐藏全部贴图 (NiriPin)"  { spawn "niripin" "toggle-pins"; }
    Mod+Alt+P       repeat=false hotkey-overlay-title="取消贴图鼠标穿透 (NiriPin)"   { spawn "niripin" "unghost"; }
    Shift+Print     repeat=false hotkey-overlay-title="长截图滚动拼接 (NiriPin)"     { spawn "niripin" "scroll"; }
    Mod+Shift+G     repeat=false hotkey-overlay-title="区域录制 GIF (NiriPin)"       { spawn "niripin" "gif"; }
}
```

---

## 交互快捷键速查

### 截图选区界面
| 按键 / 操作 | 功能 |
| --- | --- |
| 鼠标悬停 + 单击 | 智能吸附高亮窗口 / UI 控件 |
| `Tab` | 切换光标下嵌套的吸附层级（按钮 → 卡片 → 面板 → 整屏） |
| `C` / `Shift+C` | 复制放大镜中心像素的 `#HEX` / `rgb(...)` 色值 |
| `F` | 选中当前显示器全屏 |
| 方向键 / `Ctrl+方向键` / `Shift+方向键` | 1px 移动 / 10px 移动 / 1px 调整选区大小 |
| `1`–`9`, `T` | 矩形 / 椭圆 / 箭头 / 直线 / 画笔 / 荧光笔 / 马赛克 / 模糊 / 序号 / 文字 |
| `Ctrl+Z` / `Ctrl+Shift+Z` | 撤销 / 重做标注 |
| `O` | 识别选区内文字（可点击图中文字块多选）与二维码 |
| `L` / `V` / `G` | 启动长截图 / 录制 MP4 / 录制 GIF |
| `P` / `F3` | 将当前选区原地贴图到屏幕置顶 |
| `Ctrl+S` | 保存为 PNG（默认同时复制） |
| `Enter` / `Ctrl+C` / 双击选区 | 复制到剪贴板并完成 |
| 右键 / `Esc` | 有选区时重置选区，无选区时退出 |

### 悬浮贴图窗口 (Pin)
| 按键 / 操作 | 功能 |
| --- | --- |
| 左键拖拽 | 自由移动（拖过屏幕边缘自动跨显示器迁移） |
| 滚轮 / `Ctrl+滚轮` | 缩放（15%–500%）/ 调节透明度（15%–100%） |
| `O` | 开启/关闭**贴图内直接点选/框选 OCR 文字** |
| `E` | 开启/关闭贴图内二次标注 |
| `Space` | 折叠为 96×96 缩略图 / 还原 |
| `R` / `Shift+R` / `1` | 顺时针旋转 90° / 水平翻转 / 还原 100% |
| `H` | 开启鼠标穿透（按 `Mod+Alt+P` 或 `niripin unghost` 恢复） |
| `Ctrl+C` / `Ctrl+S` | 复制图片（或选中的 OCR 文字）/ 保存图片 |
| 右键 | 打开完整上下文菜单 |
| 双击 / 中键 / `Esc` | 关闭贴图 |

---

## 配置文件 (`~/.config/niripin/config.toml`)

可参考 [config.example.toml](config.example.toml) 自定义保存目录、主题强调色（默认自动同步 Niri / Noctalia 的 `active-color`）、字体、GIF 帧率与长截图采样间隔等。

---

## 架构概览

```
niripin (CLI, <15ms pure stdlib socket client)
   │ Unix Socket ($XDG_RUNTIME_DIR/niripin.sock)
   ▼
niripin daemon (GTK4 + Gtk4LayerShell 常驻进程, ~40MB RAM)
   ├── niri_ipc.py        Niri outputs/workspaces/windows 查询
   ├── capture.py         并行 grim -o 原生分辨率抓屏 + wl-clipboard
   ├── overlay.py         多屏同步 LAYER_OVERLAY 冻结画布 + 放大镜 + 原地标注工具栏
   ├── annotations.py     矢量标注模型 + 真实马赛克/模糊 + HiDPI Cairo/Pango 导出
   ├── pin_window.py      LAYER_TOP 置顶贴图 + 跨屏迁移 + 贴图内 OCR 选字 + 二次标注
   ├── recorder.py        wf-recorder 区域录屏 + 外部防入镜红框 + ffmpeg 高清 GIF
   ├── scroll_capture.py  长截图实时采集框 + 预览 HUD
   └── vision_client.py ──▶ vision_worker.py (.vision-venv, Python 3.12)
                             ├── RapidOCR (中英文离线 OCR)
                             ├── zxing-cpp (QR / 条形码)
                             ├── OpenCV UI 控件矩形检测
                             └── OpenCV 抗固定顶栏/重复列表长截图拼接引擎
```

## License

[MIT](LICENSE)
