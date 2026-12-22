"""What a user transcript really is: speech, the speaker's own echo, a playback fragment or nothing."""
from __future__ import annotations

import re

SPEECH, ECHO, FRAGMENT, EMPTY = "speech", "echo", "fragment", "empty"
# What the transcriber tends to hear in the tail of the speaker's own voice.
_ECHO_WORDS = {"готов", "ок", "да", "хорош"}


def _words(x: str) -> set[str]:
    # stems (first 5 letters): «сделал» echoed back from «сделаю» must still match
    return {w[:5] for w in re.sub(r"[^\w ]+", " ", x.lower().replace("ё", "е")).split() if len(w) > 1}


def word_count(text: str) -> int:
    return len(re.findall(r"[^\W\d_]{2,}", text))


def classify(text: str, last_agent_text: str, agent_spoke: bool, just_played: bool) -> str:
    """`agent_spoke`: the speaker had said something in this session before this utterance began —
    without that there is nothing to echo («М-да…» as the first words used to be dropped as echo).
    `just_played`: the device is playing or stopped less than a second ago."""
    if agent_spoke:
        words = _words(text)
        # After its own question «да» is most likely the answer.
        extra = set() if last_agent_text.rstrip().endswith("?") else _ECHO_WORDS
        if words and words <= _words(last_agent_text) | extra:
            return ECHO
    n = word_count(text)
    # One or two words arriving while the device speaks (or just after) are its own voice or room
    # noise («Жила была», «Садат маса»), and the model babbles on them.
    if 0 < n <= 2 and just_played:
        return FRAGMENT
    if n:
        return SPEECH
    # Single letters («А о у»): a person mumbling, unless our own voice may have caused them.
    if re.search(r"[^\W\d_]", text) and not agent_spoke:
        return SPEECH
    return EMPTY
