import io
import random
import unittest
from collections import defaultdict

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from PIL import Image

from ytmanage import attendance_chart


class AttendanceChartTest(unittest.TestCase):
    def assert_chart_layout(self, groups):
        fig = attendance_chart(groups, "2024-11-05", "2024-12-03", 8)
        self.addCleanup(plt.close, fig)
        fig.canvas.draw()
        renderer = fig.canvas.get_renderer()
        ax = fig.axes[0]
        texts = ax.texts
        self.assertEqual(len(ax.patches), 3 * len(groups))
        self.assertEqual(len({text.get_fontsize() for text in texts}), 1)

        width, height = fig.canvas.get_width_height()
        for text in texts:
            bbox = (text.get_bbox_patch().get_window_extent(renderer)
                    if text.get_bbox_patch() else text.get_window_extent(renderer))
            self.assertGreaterEqual(bbox.x0, 0)
            self.assertLessEqual(bbox.x1, width)
            self.assertGreaterEqual(bbox.y0, 0)
            self.assertLessEqual(bbox.y1, height)

        box_width = ax.patches[0].get_width()
        for index, count in enumerate(sorted(groups, reverse=True)):
            background, fill, border = ax.patches[3 * index:3 * index + 3]
            name_box = border.get_window_extent(renderer)
            number_box = texts[1 + 2 * index].get_window_extent(renderer)
            name_text = texts[2 + 2 * index].get_window_extent(renderer)
            self.assertEqual(background.get_width(), box_width)
            self.assertEqual(border.get_width(), box_width)
            self.assertAlmostEqual(fill.get_width(), box_width * count / max(groups))
            self.assertEqual(fill.get_alpha(), 0.3)
            self.assertEqual(fill.get_facecolor()[:3], border.get_edgecolor()[:3])
            self.assertEqual(border.get_linewidth(), 5)
            border_half = border.get_linewidth() * fig.dpi / 144
            self.assertGreaterEqual(name_text.x0, name_box.x0 + border_half)
            self.assertLessEqual(name_text.x1, name_box.x1 - border_half)
            self.assertGreaterEqual(name_text.y0, name_box.y0 + border_half)
            self.assertLessEqual(name_text.y1, name_box.y1 - border_half)
            self.assertEqual(" ".join(texts[2 + 2 * index].get_text().split()),
                             ", ".join(sorted(groups[count])))
            self.assertEqual(texts[1 + 2 * index].get_text(), str(count))
            self.assertFalse(number_box.overlaps(name_box))
            self.assertGreater(number_box.x0, name_box.x1 + border_half)
            if index + 1 < len(groups):
                next_box = ax.patches[3 * (index + 1)].get_window_extent(renderer)
                self.assertGreater(name_box.y0, next_box.y1 + 2 * border_half)

        image_bytes = io.BytesIO()
        fig.savefig(image_bytes, format="png")
        image_bytes.seek(0)
        with Image.open(image_bytes) as image:
            self.assertEqual(image.height, 2 * image.width)

    def test_phone_layout_and_group_spacing(self):
        groups = {
            count: [f"Attendee {count}-{i} Müller" for i in range(1, count * 2 + 1)]
            for count in range(1, 9)
        }
        self.assert_chart_layout(groups)

    def test_randomized_attendance_groups(self):
        names = [f"Attendee {index:02} Müller" for index in range(37)]
        for seed in range(4):
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                groups = defaultdict(list)
                for name in names:
                    groups[rng.randint(1, 8)].append(name)
                self.assert_chart_layout(groups)

    def test_bright_jet_endpoints(self):
        fig = attendance_chart({1: ["One"], 8: ["Eight"]},
                               "2026-01-01", "2026-01-01", 8)
        self.addCleanup(plt.close, fig)
        red = fig.axes[0].patches[2].get_edgecolor()
        blue = fig.axes[0].patches[5].get_edgecolor()
        self.assertGreater(red[0], 0.98)
        self.assertLess(red[1], 0.1)
        self.assertLess(red[2], 0.1)
        self.assertGreater(blue[2], 0.98)
        self.assertLess(blue[0], 0.1)
        self.assertLess(blue[1], 0.1)

    def test_short_name_is_not_wrapped(self):
        fig = attendance_chart({1: ["Short Name"]}, "2026-01-01", "2026-01-01", 1)
        self.addCleanup(plt.close, fig)
        self.assertEqual(fig.axes[0].texts[2].get_text(), "Short Name")
        self.assertGreater(fig.axes[0].patches[2].get_edgecolor()[0], 0.98)


if __name__ == "__main__":
    unittest.main()
