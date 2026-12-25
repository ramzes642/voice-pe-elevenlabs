"""Reading the recogniser's output (speaker_id/hear.py), without the model itself.
Run: uv run --with aiohttp --with numpy python -m unittest discover tests"""
import importlib.util
import pathlib
import sys
import types
import unittest
from unittest import mock

import numpy as np

_spec = importlib.util.spec_from_file_location("hear", pathlib.Path(__file__).parents[1] / "speaker_id/hear.py")
hear = importlib.util.module_from_spec(_spec)
with mock.patch.dict(sys.modules, {n: types.ModuleType(n) for n in ("kaldi_native_fbank", "onnxruntime")}):
    _spec.loader.exec_module(hear)


def output(frames: str, doubt: dict | None = None):
    """Log-probabilities of a reading, one letter per 40 ms frame, «_» = blank. `doubt`: frame → a letter 1 nat behind."""
    p = np.full((len(frames), len(hear.LETTERS) + 1), -20.0, np.float32)
    for t, ch in enumerate(frames):
        p[t, hear.BLANK if ch == "_" else hear.LETTERS.index(ch)] = -0.1
    for t, ch in (doubt or {}).items():
        p[t, hear.LETTERS.index(ch)] = -1.1
    return p


class ReadingTest(unittest.TestCase):
    def test_words(self):
        self.assertEqual(hear.words(output("__ссто_п__ ___ммасс_са_")),
                         [("стоп", 0.08, 0.32), ("масса", 0.56, 0.88)])
        self.assertEqual(hear.words(output("_____")), [])

    def test_cost(self):
        said = output("__со_лнце _мо_е___")
        self.assertAlmostEqual(hear.cost(said, "солнце мое"), 0.0, places=3)
        self.assertAlmostEqual(hear.cost(said, "мое"), 0.0, places=3)            # anywhere in the audio
        self.assertGreater(hear.cost(said, "солнце моя"), 15)
        self.assertGreater(hear.cost(said, "стоп"), 30)

    def test_a_doubtful_letter_costs_little(self):
        said = output("__со_лнте _мо_е___", {7: "ц"})
        self.assertAlmostEqual(hear.cost(said, "солнце мое"), 1.0, places=3)

    def test_double_letter_needs_a_blank(self):
        self.assertAlmostEqual(hear.cost(output("мас_са"), "масса"), 0.0, places=3)
        self.assertGreater(hear.cost(output("_масса_"), "масса"), 15)


if __name__ == "__main__":
    unittest.main()
