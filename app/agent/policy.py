"""Pure functions the runtime uses to decide whether the *human* has actually consented.

The model never decides this. A typed "yes" counts only if it is a short, unconditional affirmative that arrives in the
turn right after the preview (or re-confirmation question) was shown; a UI button click counts only for the latest preview id.
"""
from __future__ import annotations

import re

_AFFIRM_FIRST = {"yes", "y", "yeah", "yep", "yup", "sure", "ok", "okay", "confirm", "confirmed", "proceed", "haan", "han", "ha", "haa",
                 "hanji", "bilkul", "absolutely", "definitely", "correct", "perfect"}
_AFFIRM_PHRASES = ("go ahead", "place it", "place the order", "order it", "do it", "that's right", "thats right", "sounds good", "looks good",
                   "please do", "kar do", "kardo", "theek hai", "thik hai", "confirm it", "go for it", "let's go", "lets go")
# any of these means "not a plain yes": a condition, an edit, a doubt or a refusal
_NOT_PLAIN = {"no", "nope", "nah", "not", "don't", "dont", "never", "wait", "stop", "cancel", "change", "instead", "but", "however", "actually",
              "hold", "later", "nahi", "nhi", "mat", "ruko", "except", "without", "remove", "add", "swap", "replace", "edit", "make", "more", "less",
              "cheaper", "different", "another", "other", "also", "and"}


def is_affirmative(text: str) -> bool:
    if not text or "?" in text:
        return False
    t = re.sub(r"[^\w\s']", " ", text.lower())
    words = t.split()
    if not words or len(words) > 8:
        return False
    if any(w in _NOT_PLAIN for w in words):
        return False
    padded = f" {' '.join(words)} "
    if any(f" {p} " in padded for p in _AFFIRM_PHRASES):
        return True
    return words[0] in _AFFIRM_FIRST


_CANCEL = re.compile(r"\b(cancel|abort|call off|radd|don'?t (want|need) (it|the order|this)|nahi chahiye|nahin chahiye)\b", re.I)


def has_cancel_intent(text: str) -> bool:
    return bool(_CANCEL.search(text or ""))


def count_questions(text: str) -> int:
    return len(re.findall(r"\?", re.sub(r"https?://\S+", "", text or "")))


def keep_first_question(text: str) -> str:
    """Deterministic fallback for the one-question rule: keep everything up to and including the first question."""
    i = text.find("?")
    return text if i < 0 else text[: i + 1].rstrip()
