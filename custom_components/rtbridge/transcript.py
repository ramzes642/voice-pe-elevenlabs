"""What a user transcript really is: speech, the speaker's own echo, a playback fragment or nothing."""
from __future__ import annotations

import re

SPEECH, ECHO, FRAGMENT, EMPTY = "speech", "echo", "fragment", "empty"
# What the transcriber tends to hear in the tail of the speaker's own voice.
_ECHO_WORDS = {"готов", "ок", "да", "хорош"}
# Short things worth interrupting the speaker for (its own words are caught as echo before this).
_COMMAND = re.compile(r"включ|выключ|останов|\bстоп|хватит|замолч|громче|тише")
_STOP = {"стоп", "stop", "хватит", "замолчи", "отбой"}
_ANSWER = re.compile(r"\W*(да|нет|ага|давай|не надо)\b")


def _words(x: str) -> set[str]:
    # stems (first 5 letters): «сделал» echoed back from «сделаю» must still match
    return {w[:5] for w in re.sub(r"[^\w ]+", " ", x.lower().replace("ё", "е")).split() if len(w) > 1}


def word_count(text: str) -> int:
    return len(re.findall(r"[^\W\d_]{2,}", text))


def is_stop(text: str) -> bool:
    """Nothing but «стоп»: end at once instead of asking the model (its «Пока» took 4.5 s)."""
    words = re.findall(r"\w+", text.lower())
    return bool(words) and all(w in _STOP for w in words)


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
