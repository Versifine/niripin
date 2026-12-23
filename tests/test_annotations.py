"""Unit tests for vector annotations, undo/redo, mosaic/blur, and HiDPI export."""

from __future__ import annotations

import unittest

from PIL import Image

from niripin.annotations import Annotation, AnnotationStack, render_annotations_to_pil


class TestAnnotations(unittest.TestCase):
    def test_undo_redo_and_numbering(self) -> None:
        st = AnnotationStack()
        self.assertEqual(st.next_number(), 1)
        st.push(Annotation(kind="number", x1=20, y1=20, number=1))
        self.assertEqual(st.next_number(), 2)
        st.push(Annotation(kind="arrow", x1=10, y1=10, x2=80, y2=80))
        self.assertEqual(len(st.items), 2)
        self.assertTrue(st.undo())
        self.assertEqual(len(st.items), 1)
        self.assertTrue(st.redo())
        self.assertEqual(len(st.items), 2)

    def test_render_all_primitives_hidpi(self) -> None:
        # Simulate a 1.75x native crop (700x525 physical for 400x300 logical)
        base = Image.new("RGB", (700, 525), (240, 244, 250))
        for x in range(100, 300):
            for y in range(100, 250):
                base.putpixel((x, y), (255, 0, 0) if (x + y) % 2 == 0 else (0, 255, 0))

        anns = [
            Annotation(kind="mosaic", x1=50, y1=50, x2=180, y2=140, mosaic_size=10),
            Annotation(kind="blur", x1=200, y1=40, x2=340, y2=140, mosaic_size=10),
            Annotation(kind="rect", color="#ff3b30", x1=20, y1=20, x2=160, y2=120, stroke_width=4.0),
            Annotation(kind="ellipse", color="#0a84ff", x1=180, y1=150, x2=320, y2=260, stroke_width=3.0),
            Annotation(kind="arrow", color="#34c759", x1=30, y1=260, x2=240, y2=180, stroke_width=4.0),
            Annotation(kind="brush", color="#ffcc00", points=[(10, 10), (40, 30), (80, 20)], stroke_width=4.0),
            Annotation(kind="highlight", color="#ffcc00", points=[(20, 220), (180, 220)], stroke_width=4.0),
            Annotation(kind="number", color="#ff3b30", x1=350, y1=50, x2=310, y2=90, number=1),
            Annotation(kind="text", color="#1c1c1e", x1=30, y1=160, text="中文标注 OK", font_size=20),
        ]

        out = render_annotations_to_pil(base, anns, logical_w=400.0, logical_h=300.0)
        self.assertEqual(out.size, (700, 525))
        # Ensure output differs from untouched base
        self.assertNotEqual(out.tobytes(), base.convert("RGBA").tobytes())


if __name__ == "__main__":
    unittest.main()
