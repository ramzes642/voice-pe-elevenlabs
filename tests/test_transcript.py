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
        for text in ("Стоп!", "Стоп! Стоп!", "Хватит."):
            self.assertTrue(t.is_stop(text), text)
        for text in ("", "Стоп музыка", "Выключи свет", "Не стоп"):
            self.assertFalse(t.is_stop(text), text)

    def test_same_words_after_playback_are_a_person(self):
        self.check(t.SPEECH, "А я тоже на связи, привет", "Отлично, я тоже на связи.", True)

    def test_command(self):
        self.check(t.SPEECH, "Выключи свет", "Не поняла", True)


if __name__ == "__main__":
    unittest.main()
