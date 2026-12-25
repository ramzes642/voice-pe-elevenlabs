"""What a user transcript really is: speech, the speaker's own echo, a playback fragment or nothing."""
from __future__ import annotations

import re

SPEECH, ECHO, FRAGMENT, EMPTY = "speech", "echo", "fragment", "empty"
# What the transcriber tends to hear in the tail of the speaker's own voice.
_ECHO_WORDS = {"готов", "ок", "да", "хорош"}
# Short things worth interrupting the speaker for (its own words are caught as echo before this).
_COMMAND = re.compile(r"включ|выключ|останов|\bстоп|хватит|замолч|отстань|заткни|отвали|прекрат|перестань|громче|тише")
# «Be quiet», whoever it is said to …
_STOP = {"стоп", "stop", "отстань", "замолчи", "заткнись", "отвали"}
# … and what means it only when nothing else is said («мне хватит», «перестань, Петя»)
_STOP_ALONE = {"хватит", "прекрати", "перестань", "отбой"}
_FILLER = {"солнце", "солнышко", "мое", "моя", "колонка", "ну", "все", "да", "нет", "эй", "так", "уже", "ладно", "тебе", "болтать",
           "говорить", "спасибо", "пожалуйста"}
# «Стоп музыка», «стоп-кадр»: a request or a phrase, not for the speaker to be quiet
_NOT_US = re.compile(r"музык|песн|трек|плеер|фильм|кино|мульт|видео|телев|телек|ютуб|таймер|будильник|пылесос|полив|"
                     r"кадр|кран|лист|лосс|сигнал")
# «Стоп» as the recogniser on the Pi hears it through other voices or said twice in a row: «тстоп», «стопсто»; not «просто п…»
_STOP_SLURRED = re.compile(r"\w{0,8}?(?<!про)(?<!авто)(?<!нон)стоп(стоп)*(ст?о?)?")
_ANSWER = re.compile(r"\W*(да|нет|ага|давай|не надо)\b")


def _words(x: str) -> set[str]:
    # stems (first 5 letters): «сделал» echoed back from «сделаю» must still match
    return {w[:5] for w in re.sub(r"[^\w ]+", " ", x.lower().replace("ё", "е")).split() if len(w) > 1}


def word_count(text: str) -> int:
    return len(re.findall(r"[^\W\d_]{2,}", text))


def _spoken(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower().replace("ё", "е"))


def is_stop(text: str) -> bool:
    """Nothing but «стоп»: end at once instead of asking the model (its «Пока» took 4.5 s)."""
    words = set(_spoken(text))
    return bool(words & (_STOP | _STOP_ALONE)) and words <= _STOP | _STOP_ALONE | _FILLER


def stop_in(words: list, dur: float) -> str | None:
    """The word by which somebody told the speaker to stop during the last `dur` seconds, whatever else was said around it.
    `words`: [word, start, end] from the recogniser on the Pi (ears.py). The window slides over the feed, so a word at its edge
    may be a piece of a longer one («стоп…ка»): the next window will tell."""
    said = [w for w, _, _ in words]
    alone = set(said) <= _STOP | _STOP_ALONE | _FILLER
    for i, (w, start, end) in enumerate(words):
        if any(_NOT_US.match(n) for n in said[max(0, i - 1):i + 2]):
            continue
        silence = float("inf") if i + 1 < len(words) else dur - end
        if _STOP_SLURRED.fullmatch(w):
            w = "стоп"
        if w in _STOP and start >= 0.1 and silence >= 0.2:
            return w
        if w in _STOP_ALONE and alone and words[0][1] >= 0.3 and dur - words[-1][2] >= 0.5:
            return w
    return None


def says(text: str, word: str) -> bool:
    return word in _spoken(text)


def _similar(text: str, agent_text: str) -> bool:
    """Is `text` a misheard piece of `agent_text`? Half of its words (at least two) are the same, e.g.
    «Лиза, я тоже на связи» from «Отлично, я тоже на связи»."""
    said, ours = _words(text), _words(agent_text)
    same = len(said & ours)
    return same >= 2 and same * 2 >= len(said)


def classify(text: str, agent_text: str, agent_spoke: bool, overlapped: bool) -> str:
    """`agent_text`: what the speaker was saying (or had said last) when this utterance began.
    `agent_spoke`: the speaker had said something in this session before this utterance began —
    without that there is nothing to echo («М-да…» as the first words used to be dropped as echo).
    `overlapped`: the utterance BEGAN while the device was playing. The time the transcript arrives
    says nothing: that is 1.3-1.7 s later, when the device is long silent."""
    question = agent_text.rstrip().endswith("?")
    if agent_spoke:
        words = _words(text)
        # After its own question «да» is most likely the answer.
        extra = set() if question else _ECHO_WORDS
        if words and words <= _words(agent_text) | extra:
            return ECHO
        if overlapped and _similar(text, agent_text):
            return ECHO
    n = word_count(text)
    # One or two words that began while the device was speaking are its own voice misheard («Лучше» from
    # «Слушаю») or room noise («Жила была», «Садат маса»), and the model babbles on them.
    if 0 < n <= 2 and overlapped and not _COMMAND.search(text.lower()) and not (question and _ANSWER.match(text.lower())):
        return FRAGMENT
    if n:
        return SPEECH
    # Single letters («А о у»): a person mumbling, unless our own voice may have caused them.
    if re.search(r"[^\W\d_]", text) and not agent_spoke:
        return SPEECH
    return EMPTY
