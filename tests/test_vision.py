"""Unit tests for RapidOCR, QR decoding, UI box detection, and scroll stitching."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from niripin.vision_client import VisionClient


def _load_test_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for family in ("Noto Sans CJK SC", "LXGW WenKai GB Screen", "Source Han Sans CN", "Sans"):
        try:
            fpath = subprocess.check_output(
                ["fc-match", "-f", "%{file}", family], text=True, stderr=subprocess.DEVNULL, timeout=2.0
            ).strip()
            if fpath and Path(fpath).is_file():
                return ImageFont.truetype(fpath, size)
        except Exception:
            pass
    return ImageFont.load_default()


class TestVisionWorker(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.vc = VisionClient()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.vc.close()

    def test_ocr_chinese_and_english(self) -> None:
        img = Image.new("RGB", (640, 150), (255, 255, 255))
        d = ImageDraw.Draw(img)
        d.text((24, 30), "NiriPin 截图贴图工具", fill=(15, 15, 15), font=_load_test_font(34))
        d.text((24, 90), "Native Wayland OCR", fill=(20, 60, 180), font=_load_test_font(30))
        res = self.vc.ocr(img)
        self.assertTrue(res["ok"])
        self.assertIn("NiriPin", res["full_text"])
        self.assertIn("截图", res["full_text"])
        self.assertGreaterEqual(len(res["lines"]), 2)

    def test_box_detection(self) -> None:
        img = Image.new("RGB", (800, 600), (242, 244, 248))
        d = ImageDraw.Draw(img)
        d.rectangle((40, 40, 340, 260), fill=(255, 255, 255), outline=(60, 60, 60), width=2)
        d.rectangle((420, 120, 740, 500), fill=(24, 28, 36), outline=(110, 150, 250), width=2)
        boxes = self.vc.detect_boxes(img, 800, 600)
        self.assertGreaterEqual(len(boxes), 2)

    def test_scroll_stitch_fixed_header(self) -> None:
        font = _load_test_font(20)
        tall = Image.new("RGB", (500, 900), (250, 250, 250))
        d = ImageDraw.Draw(tall)
        for i in range(18):
            y = 60 + i * 44
            d.rectangle((20, y, 470, y + 34), fill=(230 + (i % 2) * 15, 236, 246), outline=(140, 160, 200))
            d.text((34, y + 4), f"Item {i:02d} 滚动拼接测试", fill=(20, 20, 20), font=font)

        def frame(sy: int) -> Image.Image:
            f = tall.crop((0, sy, 500, sy + 400)).copy()
            df = ImageDraw.Draw(f)
            df.rectangle((0, 0, 500, 48), fill=(30, 40, 60))
            df.text((16, 10), "Fixed Header", fill=(255, 255, 255), font=font)
            return f

        sid = "unit-scroll"
        s0 = self.vc.scroll_start(sid, frame(0))
        s1 = self.vc.scroll_append(sid, frame(140))
        s2 = self.vc.scroll_append(sid, frame(280))
        self.assertEqual(s0["status"], "started")
        self.assertEqual(s1["status"], "stitched")
        self.assertEqual(s1["dy"], 140)
        self.assertEqual(s2["status"], "stitched")
        self.assertEqual(s2["dy"], 140)

        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "stitched.png"
            fin = self.vc.scroll_finish(sid, out)
            self.assertTrue(fin["ok"])
            self.assertTrue(out.is_file())
            with Image.open(out) as im:
                self.assertEqual(im.size, (500, 680))


if __name__ == "__main__":
    unittest.main()
