"""Named palette colours stay readable by the oldest supported GTK."""

import re
import unittest
from pathlib import Path

_RESOURCES = Path(__file__).resolve().parents[1] / "resources"


class PaletteCssTests(unittest.TestCase):
    def test_named_colors_avoid_space_separated_rgb(self) -> None:
        """GTK before 4.16 reads only ``@define-color``, and only comma-separated RGB."""
        palettes = sorted(_RESOURCES.glob("palette-*.css"))
        self.assertTrue(palettes)
        for palette in palettes:
            for line in palette.read_text().splitlines():
                match = re.match(r"@define-color\s+(\S+)\s+rgba?\(([^)]*)\)", line, re.I)
                if match is None:
                    continue
                with self.subTest(palette=palette.name, color=match[1]):
                    self.assertEqual(match[2].count(","), 3)
                    self.assertNotIn("/", match[2])


if __name__ == "__main__":
    unittest.main()
