"""Unit tests for mixed-DPI coordinate mapping and PPM parsing."""

from __future__ import annotations

import unittest

from niripin.capture import MonitorSnapshot, parse_ppm_p6


class TestCaptureMath(unittest.TestCase):
    def test_parse_ppm_p6_with_comment(self) -> None:
        raw = b"P6\n# grim output\n2 2\n255\n" + bytes([255, 0, 0, 0, 255, 0, 0, 0, 255, 10, 20, 30])
        w, h, rgb = parse_ppm_p6(raw)
        self.assertEqual((w, h), (2, 2))
        self.assertEqual(len(rgb), 12)
        self.assertEqual(tuple(rgb[:3]), (255, 0, 0))
        self.assertEqual(tuple(rgb[9:12]), (10, 20, 30))

    def test_fractional_scale_175_mapping(self) -> None:
        # Mirrors eDP-1: 2880x1800 physical @ 1.75x -> 1646x1029 logical
        snap = MonitorSnapshot(
            output_name="eDP-1",
            phys_w=2880,
            phys_h=1800,
            logical_x=0,
            logical_y=0,
            logical_w=1646,
            logical_h=1029,
            scale=1.75,
            rgb_bytes=bytes(2880 * 1800 * 3),
        )
        px, py, pw, ph = snap.logical_to_physical_rect(0, 0, 1646, 1029, 1646, 1029)
        self.assertEqual((px, py, pw, ph), (0, 0, 2880, 1800))

        px, py, pw, ph = snap.logical_to_physical_rect(100, 200, 400, 300, 1646, 1029)
        self.assertAlmostEqual(pw, 700, delta=2)
        self.assertAlmostEqual(ph, 525, delta=2)

    def test_standard_100_mapping(self) -> None:
        # Mirrors HDMI-A-1: 1920x1080 @ 1.0x
        snap = MonitorSnapshot(
            output_name="HDMI-A-1",
            phys_w=1920,
            phys_h=1080,
            logical_x=1646,
            logical_y=0,
            logical_w=1920,
            logical_h=1080,
            scale=1.0,
            rgb_bytes=bytes(1920 * 1080 * 3),
        )
        self.assertEqual(snap.logical_to_physical_rect(50, 60, 320, 240, 1920, 1080), (50, 60, 320, 240))


if __name__ == "__main__":
    unittest.main()
