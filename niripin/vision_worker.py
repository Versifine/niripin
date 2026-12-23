#!/usr/bin/env python3
"""Warm background vision worker for NiriPin.

Handles CPU/ML-heavy tasks in an isolated process so the GTK4 overlay stays 120 FPS:
- RapidOCR (offline Chinese + English OCR with polygon bounding boxes)
- zxing-cpp (QR code & barcode decoding)
- OpenCV smart UI element / panel rectangle detection (PixPin-style hover snap)
- OpenCV vertical scroll-screenshot stitching (fixed header/footer & scrollbar aware)

Protocol: newline-delimited JSON on stdin/stdout.
"""

from __future__ import annotations

import json
import os
import sys
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cv2
import numpy as np

try:
    import zxingcpp
except Exception:
    zxingcpp = None

_OCR_ENGINE = None


def _get_ocr():
    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        from rapidocr_onnxruntime import RapidOCR

        _OCR_ENGINE = RapidOCR()
    return _OCR_ENGINE


def _load_bgr(image_path: str) -> np.ndarray:
    img = cv2.imread(image_path, cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError(f"Failed to read image: {image_path}")
    return img


def _bbox_iou(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> float:
    ax1, ay1, aw, ah = a
    bx1, by1, bw, bh = b
    ax2, ay2 = ax1 + aw, ay1 + ah
    bx2, by2 = bx1 + bw, by1 + bh
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = (ix2 - ix1) * (iy2 - iy1)
    union = aw * ah + bw * bh - inter
    return inter / max(union, 1)


def handle_detect_boxes(req: dict[str, Any]) -> dict[str, Any]:
    """Detect rectangular UI elements/panels/windows from a screenshot in ~25-50ms."""
    img = _load_bgr(req["image_path"])
    h_phys, w_phys = img.shape[:2]
    logical_w = float(req.get("logical_w", w_phys))
    logical_h = float(req.get("logical_h", h_phys))

    # Downscale to ~960px wide for fast contour detection
    target_w = min(960, w_phys)
    scale = target_w / float(w_phys)
    small = cv2.resize(img, (target_w, max(1, int(round(h_phys * scale)))), interpolation=cv2.INTER_AREA)
    sh, sw = small.shape[:2]

    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    blur = cv2.GaussianBlur(gray, (3, 3), 0)

    # Combine Canny edges + Sobel horizontal/vertical emphasis for crisp UI frames
    edges = cv2.Canny(blur, 22, 68)
    kernel_close = cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))
    closed = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, kernel_close)

    # Also detect sharp color-block boundaries (e.g. cards, dark sidebars, dialogs)
    lap = cv2.Laplacian(blur, cv2.CV_8U, ksize=3)
    _, lap_bin = cv2.threshold(lap, 18, 255, cv2.THRESH_BINARY)
    combined = cv2.bitwise_or(closed, cv2.morphologyEx(lap_bin, cv2.MORPH_CLOSE, kernel_close))

    candidates: list[tuple[int, int, int, int]] = []
    for mask in (closed, combined):
        contours, _ = cv2.findContours(mask, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE)
        for cnt in contours:
            x, y, w, h = cv2.boundingRect(cnt)
            if w < 18 or h < 18:
                continue
            if w > sw * 0.992 and h > sh * 0.992:
                continue
            area = w * h
            # Prefer rectangular contours or large bounding frames
            peri = cv2.arcLength(cnt, True)
            approx = cv2.approxPolyDP(cnt, 0.025 * peri, True)
            cnt_area = cv2.contourArea(cnt)
            extent = cnt_area / float(area) if area > 0 else 0.0
            if len(approx) <= 8 or extent >= 0.45 or area >= (sw * sh * 0.02):
                # Convert to logical coordinates
                lx = int(round(x / scale * (logical_w / w_phys)))
                ly = int(round(y / scale * (logical_h / h_phys)))
                lw = int(round(w / scale * (logical_w / w_phys)))
                lh = int(round(h / scale * (logical_h / h_phys)))
                if lw >= 24 and lh >= 24:
                    candidates.append((lx, ly, lw, lh))

    # Deduplicate overlapping boxes (keep tighter/distinct boxes)
    candidates.sort(key=lambda r: r[2] * r[3])
    deduped: list[tuple[int, int, int, int]] = []
    for box in candidates:
        if all(_bbox_iou(box, existing) < 0.88 for existing in deduped):
            deduped.append(box)
            if len(deduped) >= 140:
                break

    return {"ok": True, "boxes": [list(b) for b in deduped]}


def _decode_barcodes(img: np.ndarray) -> list[dict[str, Any]]:
    if zxingcpp is None:
        return []
    results = zxingcpp.read_barcodes(img)
    scale_used = 1.0
    if not results and min(img.shape[:2]) < 600:
        # Upscale small QR codes 2x for better decoding
        up = cv2.resize(img, None, fx=2.0, fy=2.0, interpolation=cv2.INTER_CUBIC)
        results = zxingcpp.read_barcodes(up)
        scale_used = 2.0

    codes = []
    seen = set()
    for r in results:
        text = r.text
        fmt = str(r.format).replace("BarcodeFormat.", "")
        key = (fmt, text)
        if key in seen:
            continue
        seen.add(key)
        pos = r.position
        pts = [
            (pos.top_left.x / scale_used, pos.top_left.y / scale_used),
            (pos.top_right.x / scale_used, pos.top_right.y / scale_used),
            (pos.bottom_right.x / scale_used, pos.bottom_right.y / scale_used),
            (pos.bottom_left.x / scale_used, pos.bottom_left.y / scale_used),
        ]
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)
        codes.append(
            {
                "format": fmt,
                "text": text,
                "rect": [x1, y1, max(1.0, x2 - x1), max(1.0, y2 - y1)],
            }
        )
    return codes


def _join_ocr_lines(items: list[dict[str, Any]]) -> str:
    """Group OCR boxes into visual lines so same-row spans join cleanly."""
    if not items:
        return ""
    sorted_items = sorted(items, key=lambda it: (it["rect"][1] + it["rect"][3] * 0.5, it["rect"][0]))
    rows: list[list[dict[str, Any]]] = []
    for it in sorted_items:
        x, y, w, h = it["rect"]
        cy = y + h * 0.5
        placed = False
        for row in rows:
            ry = sum(r["rect"][1] + r["rect"][3] * 0.5 for r in row) / len(row)
            rh = sum(r["rect"][3] for r in row) / len(row)
            if abs(cy - ry) <= max(rh, h) * 0.55:
                row.append(it)
                placed = True
                break
        if not placed:
            rows.append([it])

    rows.sort(key=lambda r: min(it["rect"][1] for it in r))
    lines = []
    for row in rows:
        row.sort(key=lambda it: it["rect"][0])
        lines.append(" ".join(it["text"] for it in row))
    return "\n".join(lines)


def handle_ocr(req: dict[str, Any]) -> dict[str, Any]:
    img = _load_bgr(req["image_path"])
    h, w = img.shape[:2]

    # Small snippets benefit from 2x upscaling before OCR
    upscale = 1.0
    ocr_img = img
    if max(w, h) < 420 or min(w, h) < 80:
        upscale = 2.0
        ocr_img = cv2.resize(img, None, fx=upscale, fy=upscale, interpolation=cv2.INTER_CUBIC)

    engine = _get_ocr()
    result, _elapse = engine(ocr_img)

    items: list[dict[str, Any]] = []
    if result:
        for poly, text, score in result:
            text_clean = str(text).strip()
            if not text_clean:
                continue
            pts = [[float(p[0]) / upscale, float(p[1]) / upscale] for p in poly]
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            x1, y1, x2, y2 = min(xs), min(ys), max(xs), max(ys)
            items.append(
                {
                    "text": text_clean,
                    "score": float(score),
                    "box": pts,
                    "rect": [x1, y1, max(1.0, x2 - x1), max(1.0, y2 - y1)],
                }
            )

    # Re-sort items in reading order for consistent selection
    items.sort(key=lambda it: (round(it["rect"][1] / 12.0), it["rect"][0]))
    full_text = _join_ocr_lines(items)
    codes = _decode_barcodes(img)

    return {
        "ok": True,
        "width": w,
        "height": h,
        "lines": items,
        "full_text": full_text,
        "codes": codes,
    }


def handle_qr(req: dict[str, Any]) -> dict[str, Any]:
    img = _load_bgr(req["image_path"])
    codes = _decode_barcodes(img)
    return {"ok": True, "codes": codes}


@dataclass
class ScrollSession:
    canvas: np.ndarray
    prev_frame: np.ndarray
    prev_gray: np.ndarray
    static_top: int = 0
    static_bottom: int = 0
    footer_slice: np.ndarray | None = None
    frames_stitched: int = 1
    history_checked: bool = False


_SCROLL_SESSIONS: dict[str, ScrollSession] = {}


def _to_match_gray(bgr: np.ndarray) -> np.ndarray:
    """Convert to grayscale and trim outer 3% horizontal edges to ignore scrollbars."""
    h, w = bgr.shape[:2]
    mx = min(max(8, int(w * 0.03)), max(0, w // 6))
    cropped = bgr[:, mx : w - mx] if w - 2 * mx >= 32 else bgr
    return cv2.cvtColor(cropped, cv2.COLOR_BGR2GRAY)


def _detect_static_margins(prev_g: np.ndarray, curr_g: np.ndarray) -> tuple[int, int]:
    """Detect fixed top navbar and bottom toolbar rows that stay identical while scrolling."""
    h = prev_g.shape[0]
    row_diff = np.mean(np.abs(prev_g.astype(np.float32) - curr_g.astype(np.float32)), axis=1)
    max_top = int(h * 0.35)
    max_bot = int(h * 0.30)

    top = 0
    while top < max_top and row_diff[top] < 1.2:
        top += 1

    bot = 0
    while bot < max_bot and row_diff[h - 1 - bot] < 1.2:
        bot += 1

    # Ignore tiny 1-3px borders unless real bar
    if top < 12:
        top = 0
    if bot < 12:
        bot = 0
    return top, bot


def _pick_textured_strip(band_gray: np.ndarray, strip_h: int) -> tuple[int, np.ndarray]:
    """Pick the most textured strip in the lower half of the band to avoid blank-area false matches."""
    bh = band_gray.shape[0]
    start_min = max(0, int(bh * 0.35))
    start_max = max(start_min, bh - strip_h)
    best_y = start_max
    best_score = -1.0

    step = max(8, strip_h // 4)
    for y in range(start_max, start_min - 1, -step):
        patch = band_gray[y : y + strip_h]
        gx = cv2.Sobel(patch, cv2.CV_32F, 1, 0, ksize=3)
        gy = cv2.Sobel(patch, cv2.CV_32F, 0, 1, ksize=3)
        score = float(np.mean(np.abs(gx) + np.abs(gy)))
        if score > best_score:
            best_score = score
            best_y = y
    return best_y, band_gray[best_y : best_y + strip_h]


def _blend_append(canvas: np.ndarray, new_slice: np.ndarray, seam_prev: np.ndarray | None = None) -> np.ndarray:
    """Append new_slice below canvas with a tiny 4px feather to eliminate sub-pixel seams."""
    if new_slice.shape[0] <= 0:
        return canvas
    if seam_prev is not None and canvas.shape[0] >= 4 and new_slice.shape[0] >= 4 and seam_prev.shape[0] >= 4:
        alpha = np.linspace(0.25, 0.85, 4, dtype=np.float32)[:, None, None]
        blended = (
            canvas[-4:].astype(np.float32) * (1.0 - alpha) + seam_prev[:4].astype(np.float32) * alpha
        ).astype(np.uint8)
        canvas = canvas.copy()
        canvas[-4:] = blended
    return np.vstack([canvas, new_slice])


def _write_scroll_preview(canvas: np.ndarray, footer: np.ndarray | None, preview_path: str | None) -> None:
    if not preview_path:
        return
    full = np.vstack([canvas, footer]) if footer is not None and footer.shape[0] > 0 else canvas
    h, w = full.shape[:2]
    max_w = 240
    scale = min(1.0, max_w / float(max(w, 1)))
    pw = max(1, int(round(w * scale)))
    ph = max(1, int(round(h * scale)))
    # Show the bottom tail if super tall so user sees live progress
    if ph > 520:
        crop_src_h = int(round(520 / scale))
        tail = full[max(0, h - crop_src_h) :]
        thumb = cv2.resize(tail, (pw, 520), interpolation=cv2.INTER_AREA)
    else:
        thumb = cv2.resize(full, (pw, ph), interpolation=cv2.INTER_AREA)
    cv2.imwrite(preview_path, thumb)


def handle_scroll_start(req: dict[str, Any]) -> dict[str, Any]:
    sid = str(req["session_id"])
    img = _load_bgr(req["image_path"])
    gray = _to_match_gray(img)
    sess = ScrollSession(canvas=img.copy(), prev_frame=img.copy(), prev_gray=gray)
    _SCROLL_SESSIONS[sid] = sess
    _write_scroll_preview(sess.canvas, None, req.get("preview_path"))
    return {
        "ok": True,
        "status": "started",
        "width": int(img.shape[1]),
        "height": int(img.shape[0]),
        "frames": 1,
    }


def handle_scroll_append(req: dict[str, Any]) -> dict[str, Any]:
    sid = str(req["session_id"])
    sess = _SCROLL_SESSIONS.get(sid)
    if sess is None:
        return {"ok": False, "error": f"Unknown scroll session: {sid}"}

    curr = _load_bgr(req["image_path"])
    if curr.shape[:2] != sess.prev_frame.shape[:2]:
        return {"ok": False, "error": "Frame dimensions changed"}

    curr_gray = _to_match_gray(curr)
    diff = float(np.mean(np.abs(curr_gray.astype(np.float32) - sess.prev_gray.astype(np.float32))))
    if diff < 1.1:
        return {
            "ok": True,
            "status": "idle",
            "width": int(sess.canvas.shape[1]),
            "height": int(sess.canvas.shape[0] + (sess.footer_slice.shape[0] if sess.footer_slice is not None else 0)),
            "frames": sess.frames_stitched,
            "dy": 0,
        }

    h = curr.shape[0]
    if not sess.history_checked:
        st, sb = _detect_static_margins(sess.prev_gray, curr_gray)
        sess.static_top = st
        sess.static_bottom = sb
        sess.history_checked = True
        if sb > 0:
            # Remove fixed bottom bar from canvas body; keep as final footer
            sess.footer_slice = sess.canvas[h - sb :].copy()
            sess.canvas = sess.canvas[: h - sb].copy()

    band_top = sess.static_top
    band_bot = h - sess.static_bottom
    band_h = band_bot - band_top
    if band_h < 60:
        band_top, band_bot = 0, h
        band_h = h

    prev_band = sess.prev_gray[band_top:band_bot]
    curr_band = curr_gray[band_top:band_bot]

    strip_h = min(max(64, band_h // 3), 180)
    tmpl_y, tmpl = _pick_textured_strip(prev_band, strip_h)

    # Search for tmpl in curr_band ABOVE tmpl_y (scrolling down moves content UP)
    search_end = min(band_h, tmpl_y + strip_h - 1)
    search_region = curr_band[:search_end]
    if search_region.shape[0] < strip_h:
        return {
            "ok": True,
            "status": "fast",
            "width": int(sess.canvas.shape[1]),
            "height": int(sess.canvas.shape[0]),
            "frames": sess.frames_stitched,
            "dy": 0,
        }

    res = cv2.matchTemplate(search_region, tmpl, cv2.TM_CCOEFF_NORMED)
    col = res[:, 0]
    # Find up to 6 best distinct local peaks and verify each over the full overlap band
    best_dy = 0
    best_val = -1.0
    best_ov_diff = 999.0

    work = col.copy()
    suppress = max(8, strip_h // 6)
    for _ in range(6):
        idx = int(np.argmax(work))
        val = float(work[idx])
        if val < 0.72:
            break
        lo = max(0, idx - suppress)
        hi = min(len(work), idx + suppress + 1)
        work[lo:hi] = -1.0

        cand_dy = tmpl_y - idx
        if cand_dy < 4:
            continue
        overlap_h = band_h - cand_dy
        if overlap_h < 24:
            continue
        a_ov = prev_band[cand_dy:]
        b_ov = curr_band[:overlap_h]
        ov_diff = float(np.mean(np.abs(a_ov.astype(np.float32) - b_ov.astype(np.float32))))
        # Prefer dramatically lower full-overlap error (distinguishes repeating list rows)
        if ov_diff < best_ov_diff - 0.5 or (abs(ov_diff - best_ov_diff) <= 0.5 and val > best_val):
            best_ov_diff = ov_diff
            best_val = val
            best_dy = cand_dy

    dy = best_dy
    max_val = best_val

    if max_val < 0.75 or dy < 4 or (best_ov_diff > 20.0 and max_val < 0.92):
        status = "duplicate" if (best_val >= 0.75 and dy <= 3) else "fast"
        return {
            "ok": True,
            "status": status,
            "confidence": float(max(0.0, max_val)),
            "width": int(sess.canvas.shape[1]),
            "height": int(sess.canvas.shape[0] + (sess.footer_slice.shape[0] if sess.footer_slice is not None else 0)),
            "frames": sess.frames_stitched,
            "dy": 0,
        }

    # Append newly revealed slice from curr[band_bot - dy : band_bot]
    new_slice = curr[band_bot - dy : band_bot]
    seam_ref = curr[max(band_top, band_bot - dy - 4) : band_bot - dy]
    sess.canvas = _blend_append(sess.canvas, new_slice, seam_ref if seam_ref.shape[0] == 4 else None)
    if sess.static_bottom > 0:
        sess.footer_slice = curr[h - sess.static_bottom :].copy()
    sess.prev_frame = curr
    sess.prev_gray = curr_gray
    sess.frames_stitched += 1

    # Cap max stitched height at 24000px for safety
    if sess.canvas.shape[0] > 24000:
        sess.canvas = sess.canvas[:24000]

    _write_scroll_preview(sess.canvas, sess.footer_slice, req.get("preview_path"))
    total_h = int(sess.canvas.shape[0] + (sess.footer_slice.shape[0] if sess.footer_slice is not None else 0))
    return {
        "ok": True,
        "status": "stitched",
        "confidence": float(max_val),
        "width": int(sess.canvas.shape[1]),
        "height": total_h,
        "frames": sess.frames_stitched,
        "dy": int(dy),
    }


def handle_scroll_finish(req: dict[str, Any]) -> dict[str, Any]:
    sid = str(req["session_id"])
    out_path = str(req["out_path"])
    sess = _SCROLL_SESSIONS.pop(sid, None)
    if sess is None:
        return {"ok": False, "error": f"Unknown scroll session: {sid}"}
    final = (
        np.vstack([sess.canvas, sess.footer_slice])
        if sess.footer_slice is not None and sess.footer_slice.shape[0] > 0
        else sess.canvas
    )
    cv2.imwrite(out_path, final)
    return {
        "ok": True,
        "out_path": out_path,
        "width": int(final.shape[1]),
        "height": int(final.shape[0]),
        "frames": sess.frames_stitched,
    }


def handle_scroll_cancel(req: dict[str, Any]) -> dict[str, Any]:
    sid = str(req["session_id"])
    _SCROLL_SESSIONS.pop(sid, None)
    return {"ok": True}


HANDLERS = {
    "ping": lambda _req: {"ok": True, "zxing": zxingcpp is not None},
    "detect_boxes": handle_detect_boxes,
    "ocr": handle_ocr,
    "qr": handle_qr,
    "scroll_start": handle_scroll_start,
    "scroll_append": handle_scroll_append,
    "scroll_finish": handle_scroll_finish,
    "scroll_cancel": handle_scroll_cancel,
}


def main() -> None:
    # Ensure OpenCV doesn't spawn excessive threads
    cv2.setNumThreads(min(4, os.cpu_count() or 2))
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        req_id = None
        try:
            req = json.loads(line)
            req_id = req.get("id")
            cmd = req.get("cmd")
            handler = HANDLERS.get(cmd)
            if handler is None:
                resp = {"ok": False, "error": f"Unknown command: {cmd}"}
            else:
                resp = handler(req)
        except Exception as exc:
            resp = {"ok": False, "error": str(exc), "trace": traceback.format_exc()}
        if req_id is not None:
            resp["id"] = req_id
        sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
