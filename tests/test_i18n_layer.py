"""DRADUCK: the language layer (assets/i18n.js) has Japanese for Luwu's pages, including the 0.3.7 hardware check
that every page shows before the first motion."""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
ROW = re.compile(r"^\[('(?:[^'\\]|\\.)*'),('(?:[^'\\]|\\.)*'),('(?:[^'\\]|\\.)*')\],?$", re.M)
LITERAL = re.compile(r"t\('((?:[^'\\]|\\.)+)',")


def rows():
    source = (ROOT / 'assets/i18n.js').read_text()
    table = source[source.index('const D=['):source.index('\n];')]
    return [[cell[1:-1].replace("\\'", "'") for cell in match.groups()] for match in ROW.finditer(table)]


class LanguageLayerTest(unittest.TestCase):
    def test_every_row_keeps_the_same_placeholders_in_all_three_languages(self):
        for en, zh, ja in rows():
            with self.subTest(en=en):
                names = sorted(re.findall(r'\{#?(\w+)\}', en))
                self.assertEqual(sorted(re.findall(r'\{(\w+)\}', zh)), names)
                self.assertEqual(sorted(re.findall(r'\{(\w+)\}', ja)), names)

    def test_english_text_appears_once(self):
        english = [row[0] for row in rows()]
        self.assertEqual(sorted({e for e in english if english.count(e) > 1}), [])

    def test_hardware_check_is_all_in_japanese(self):
        japanese = {en: ja for en, _, ja in rows()}
        shown = LITERAL.findall((ROOT / 'assets/hardware-check.js').read_text())
        self.assertGreaterEqual(len(shown), 10)
        for en in shown:
            with self.subTest(en=en):
                self.assertIn(en, japanese)
                self.assertRegex(japanese[en], r'[぀-ヿ]')

    def test_pages_load_the_current_layer(self):
        for page in ('calibrate.html', 'gamepad.html', 'index.html', 'mobile.html', 'servo.html'):
            with self.subTest(page=page):
                self.assertIn('<script src="i18n.js?v=8"></script>', (ROOT / 'assets' / page).read_text())


if __name__ == '__main__':
    unittest.main()
