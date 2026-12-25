import importlib.util
import pathlib
import unittest

_spec = importlib.util.spec_from_file_location(
    "transcript", pathlib.Path(__file__).parents[1] / "custom_components/rtbridge/transcript.py")
t = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(t)


class ClassifyTest(unittest.TestCase):
    def check(self, want, text, agent="", spoke=False, played=False):
        self.assertEqual(t.classify(text, agent, spoke, played), want, text)

    def test_mumbling_as_first_words_is_answered(self):
        self.check(t.SPEECH, "М-да...")
        self.check(t.SPEECH, "М-да...", agent="Не поняла")       # the reply's text beat the transcript
        self.check(t.SPEECH, "А о у")

    def test_echo(self):
        self.check(t.ECHO, "Готово.", "Готово", True)
        self.check(t.ECHO, "Я здесь, слушаю тебя. Что делаем?", "Привет! Я здесь, слушаю тебя. Что делаем?", True)
        self.check(t.ECHO, "Да.", "Свет включён.", True)

    def test_yes_after_a_question_is_an_answer(self):
        self.check(t.SPEECH, "Да.", "Отметить как сделанное?", True)

    def test_noise(self):
        self.check(t.EMPTY, "")
        self.check(t.EMPTY, "...")
        self.check(t.EMPTY, "А", "Свет включён.", True)
        self.check(t.FRAGMENT, "Жила была", "Свет включён.", True, True)

    def test_misheard_echo(self):
        # 2026-12-22 00:57 UTC: the speaker talked to itself for half a minute
        self.check(t.ECHO, "Лиза, я тоже на связи.", "Отлично, я тоже на связи. Что нужно сделать или рассказать?", True, True)
        self.check(t.FRAGMENT, "Лучше.", "Слушаю.", True, True)
        self.check(t.FRAGMENT, "Здравствуйте.", "Я здесь. Говорите.", True, True)

    def test_interrupting(self):
        weather = "Сейчас на улице около 10 градусов, похоже на прохладный день."
        self.check(t.SPEECH, "Стоп!", weather, True, True)
        self.check(t.SPEECH, "Выключи свет", weather, True, True)
        self.check(t.SPEECH, "Нет, я спрашивал какая погода завтра", weather, True, True)
        self.check(t.SPEECH, "Да.", "Отметить как сделанное?", True, True)

    def test_stop_word(self):
        for text in ("Стоп!", "Стоп! Стоп!", "Хватит.", "Солнце моё, стоп.", "Ну всё, хватит", "Да отстань уже!"):
            self.assertTrue(t.is_stop(text), text)
        for text in ("", "Стоп музыка", "Выключи свет", "Не стоп", "Ну всё", "Мне хватит", "Солнце моё"):
            self.assertFalse(t.is_stop(text), text)

    def test_stop_word_in_the_feed(self):
        def said(*words, dur=2.0):
            return t.stop_in([list(w) for w in words], dur)
        self.assertEqual(said(("стоп", 1.32, 1.56)), "стоп")
        self.assertEqual(said(("скажи", 0.3, 0.6), ("стоп", 0.92, 1.2)), "стоп")
        self.assertEqual(said(("учие", 0.36, 0.8), ("стоп", 0.92, 1.16), ("слово", 1.32, 1.9)), "стоп")
        self.assertEqual(said(("этот", 0.1, 0.3), ("фильм", 0.4, 0.6), ("да", 0.7, 0.8), ("стоп", 1.0, 1.3)), "стоп")
        self.assertEqual(said(("тстоп", 0.4, 0.88)), "стоп")          # through somebody else's voice
        self.assertEqual(said(("стопсто", 1.2, 1.7)), "стоп")         # said twice in a row
        self.assertEqual(said(("да", 0.2, 0.3), ("отстань", 0.4, 0.9), ("от", 1.0, 1.1), ("меня", 1.2, 1.5)), "отстань")

    def test_not_a_stop_word(self):
        def said(*words, dur=2.0):
            return t.stop_in([list(w) for w in words], dur)
        self.assertIsNone(said())
        self.assertIsNone(said(("стоп", 1.64, 1.92)))                 # may go on: «стопка»
        self.assertIsNone(said(("стоп", 0.04, 0.32)))                 # may have begun earlier: «автостоп»
        self.assertIsNone(said(("простоп", 0.3, 0.8), ("озвони", 0.9, 1.3)))
        self.assertIsNone(said(("просто", 0.3, 0.7), ("сто", 0.8, 1.0), ("п", 1.1, 1.14)))
        self.assertIsNone(said(("стоп", 0.4, 0.7), ("музыка", 0.8, 1.2)))
        self.assertIsNone(said(("музыку", 0.2, 0.6), ("стоп", 0.8, 1.2)))
        self.assertIsNone(said(("мне", 0.4, 0.5), ("хватит", 0.6, 1.0)))

    def test_words_that_mean_stop_only_alone(self):
        self.assertEqual(t.stop_in([["хватит", 0.8, 1.2]], 2.0), "хватит")
        self.assertEqual(t.stop_in([["ну", 0.5, 0.6], ["хватит", 0.8, 1.2], ["уже", 1.3, 1.45]], 2.0), "хватит")
        self.assertIsNone(t.stop_in([["хватит", 1.2, 1.7]], 2.0))     # «… ли нам молока» may follow
        self.assertIsNone(t.stop_in([["хватит", 0.1, 0.5]], 2.0))     # «мне этого …» may have been before

    def test_same_words_after_playback_are_a_person(self):
        self.check(t.SPEECH, "А я тоже на связи, привет", "Отлично, я тоже на связи.", True)

    def test_command(self):
        self.check(t.SPEECH, "Выключи свет", "Не поняла", True)


if __name__ == "__main__":
    unittest.main()
