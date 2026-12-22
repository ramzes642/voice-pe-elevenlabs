"""Run: uv run --with aiohttp --with numpy python -m unittest discover tests"""
import importlib.util
import pathlib
import unittest

import numpy as np

_spec = importlib.util.spec_from_file_location(
    "chime", pathlib.Path(__file__).parents[1] / "custom_components/rtbridge/chime.py")
chime = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(chime)


def tone(dbfs, seconds):
    t = np.arange(int(seconds * chime.RATE)) / chime.RATE
    return (np.sin(2 * np.pi * 300 * t) * 32768 * 2 ** 0.5 * 10 ** (dbfs / 20)).astype(np.int16)


class CutEndTest(unittest.TestCase):
    def test_ringing_is_cut(self):
        self.assertEqual(chime.cut_end(np.concatenate([tone(-24, .1), tone(-45, .5)]), 0), 1600)

    def test_quick_speech_is_kept(self):
        for gap in (0, .06, .12):
            pcm = np.concatenate([tone(-28, gap), tone(-8, .5)])
            self.assertEqual(chime.cut_end(pcm, 0), 0, gap)


if __name__ == "__main__":
    unittest.main()
