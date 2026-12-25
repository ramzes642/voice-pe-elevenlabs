"""Run: uv run --with aiohttp --with numpy python -m unittest discover tests"""
import importlib.util
import json
import os
import pathlib
import struct
import tempfile
import unittest
import wave

_spec = importlib.util.spec_from_file_location(
    "wake_clip", pathlib.Path(__file__).parents[1] / "custom_components/rtbridge/wake_clip.py")
wake_clip = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wake_clip)


def header(i, n):
    return b"WAKE" + struct.pack("<HH", i, n)


class WakeClipTest(unittest.TestCase):
    def test_live_audio_is_not_taken(self):
        c = wake_clip.WakeClip()
        self.assertFalse(c.add(b"\0" * 1024, b"\0" * 1024))
        self.assertFalse(c.add(b"WAKE" + b"\0" * 1020, None))
        self.assertIsNone(c.pcm)

    def test_complete_only_with_every_chunk(self):
        c = wake_clip.WakeClip()
        for i in range(3):
            self.assertIsNone(c.pcm)
            self.assertTrue(c.add(header(i, 3), bytes([i]) * 1024))
        self.assertEqual(c.pcm, b"\0" * 1024 + b"\1" * 1024 + b"\2" * 1024)

    def test_guess(self):
        self.assertEqual(wake_clip.guess(True, True, "idle"), "true")
        self.assertEqual(wake_clip.guess(False, False, "no voice"), "false")
        self.assertEqual(wake_clip.guess(False, True, "idle"), "false")
        self.assertEqual(wake_clip.guess(False, False, "idle"), "unsure")
        self.assertEqual(wake_clip.guess(False, True, "no voice", confirmed=True), "true")
        self.assertEqual(wake_clip.guess(False, False, "false wake", confirmed=False), "false")
        self.assertEqual(wake_clip.guess(True, False, "false wake", confirmed=False), "true")

    def test_tail_comes_first(self):
        c = wake_clip.WakeClip()                                       # 80 chunks of 32 ms, the last 47 first
        self.assertIsNone(c.tail(1.5))
        for n, i in enumerate([*range(33, 80), *range(33)]):
            self.assertEqual(c.tail(1.5) is None, n < 47)
            c.add(header(i, 80), bytes([i]) * 1024)
        self.assertEqual(c.tail(1.5), c.pcm[-48000:])
        self.assertEqual(c.tail(2.0), c.pcm[-64000:])
        self.assertIsNone(c.tail(3.0))

    def test_save_and_retention(self):
        with tempfile.TemporaryDirectory() as d:
            for i in range(4):
                wake_clip.save(d, f"2026010{i}", b"\1\0" * 1600, {"n": i}, keep=2)
            self.assertEqual(sorted(os.listdir(d)), ["20260102.json", "20260102.wav", "20260103.json", "20260103.wav"])
            with wave.open(os.path.join(d, "20260103.wav")) as w:
                self.assertEqual((w.getframerate(), w.getnchannels(), w.getnframes()), (16000, 1, 1600))
            self.assertEqual(json.loads(pathlib.Path(d, "20260103.json").read_text()), {"n": 3})


if __name__ == "__main__":
    unittest.main()
