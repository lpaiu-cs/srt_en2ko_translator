"""Counterexamples from the CS231n review. Notes do not trigger automatic edits."""

import unittest

from subtitle_translator.config import subtitle_settings
from subtitle_translator.course.quantities import number_advisory
from subtitle_translator.models import Cue
from subtitle_translator.render import wrap_cue
from subtitle_translator.text import wrap_lines_candidates


class QuantityTests(unittest.TestCase):
    def test_equivalent_quantities_and_notation(self):
        for en, ko in (
            ("540 million years", "5억 4천만 년"),
            ("415 million cores", "4억 1,500만 개"),
            ("1.3 million", "130만"),
            ("768,000", "76만 8천"),
            ("100 billion", "1,000억"),
            ("7-billion parameters", "70억 개의 파라미터"),
            ("2048 or 4,096", "2,048 또는 4096"),
            ("−1.25%", "마이너스 1.25퍼센트"),
            ("negative 1", "-1"),
            ("10 percent", "10%"),
            ("t minus 1", "t-1"),
            ("2 minus 1", "2에서 1을 빼서"),
            ("10 gigabytes", "10GB"),
            ("Llama3-405B", "Llama3-405B"),
            ("a minus 1.7", "-1.7"),
            ("by 1", "1만큼"),
            ("wait-- 32 times 32", "32×32"),
        ):
            with self.subTest(en=en, ko=ko):
                self.assertIsNone(number_advisory(en, ko))

    def test_preserve_warnings_for_changed_values_and_ambiguous_leading_zeros(self):
        for en, ko in (
            ("-1", "1"),
            ("1", "−1"),
            ("5 million", "5억"),
            ("1.3 million", "13만"),
            ("5 percent", "5"),
            ("100 billion", "100억"),
            ("001", "0, 0, 1"),
            ("01", "0 또는 1"),
            ("0, 0, 1", "001"),
            ("1/2", "1/3"),
            ("2.5", "2"),
            ("-1.25%", "1.25퍼센트"),
        ):
            with self.subTest(en=en, ko=ko):
                self.assertTrue(number_advisory(en, ko))


class LineBreakTests(unittest.TestCase):
    def test_dense_line_does_not_break_technical_tokens(self):
        for token in ("1,000,000", "-0.001%", "GPT-4o", "ResNet-50", "x_1", "1920×1080"):
            text = f"가나다라마바사{token}에서시작합니다"
            with self.subTest(token=token):
                for wrapped in wrap_lines_candidates(text, width=len(text) // 2):
                    self.assertIn(token, wrapped)

    def test_render_original_million_example_without_changing_text(self):
        text = "다양한 3D 에셋 모델이 각각 약 1,000,000개와 10,000,000개 있습니다."
        source = Cue(798, "00:31:52,880", "00:31:57,100", "roughly 1 million or 10 million models")
        config = subtitle_settings()
        actual = wrap_cue(source, text, config, None)
        self.assertIn("1,000,000", actual.text)
        self.assertIn("10,000,000", actual.text)
        self.assertEqual("".join(actual.text.split()), "".join(text.split()))
        self.assertEqual(
            (actual.index, actual.start, actual.end), (source.index, source.start, source.end)
        )
