"""Tell two series with one title apart by who made them.

Sites write one name in many ways: "ODA Eiichiro", "Eiichirou Oda",
"Oda, Eiichiro (尾田栄一郎)". Names are therefore compared as sets of Latin
words with long vowels shortened. A name in another script says nothing here.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable

_LONG_VOWELS = (("ou", "o"), ("oo", "o"), ("uu", "u"))
_LONG_OH = re.compile(r"oh(?=[^aeiouy]|$)")
_ASIDE = re.compile(r"\([^()]*\)")
# What sites put in the author field when they have no author, or use it for
# something else: "Updating", "Type: Right(→) to Left(←)".
_NO_NAME = re.compile(r"[:→←]")
_PLACEHOLDERS = {"unknown", "updating", "various", "anonymous", "none", "null", "na", "author", "artist", "tba"}


def _words(text: str) -> list[str]:
    latin = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().casefold()
    words = []
    for word in re.findall(r"[a-z0-9]+", latin.replace("'", "").replace("n/a", "")):
        for long, short in _LONG_VOWELS:
            word = word.replace(long, short)
        word = _LONG_OH.sub("o", word)
        if not word.isdigit() and word not in _PLACEHOLDERS:
            words.append(word)
    return words


def same_author(ours: Iterable[str], theirs: str) -> bool | None:
    """Whether a site's author and artist fields name anyone who made our
    series, or None if either side names nobody. One shared name is enough:
    sites often list only the writer or only the artist."""
    # a site that misuses one field misuses both ("This is ON-GOING series")
    listed = [] if _NO_NAME.search(theirs) else _words(theirs)
    names = [words for name in ours if (words := _words(_ASIDE.sub(" ", name)))]
    if not listed or not names:
        return None
    present = set(listed)
    # neighbours joined, for "Chu-Gong" and "ADACHI Toka"
    joined = present | {a + b for a, b in zip(listed, listed[1:])}
    # Korean syllable-initial ㄹ can be romanized r or l. Only accept that
    # variation on the last syllable of a complete three-part name.
    for words in names:
        if len(words) == 3 and re.fullmatch("[rl][a-z]+", words[2]):
            variant = ("r" if words[2][0] == "l" else "l") + words[2][1:]
            if {words[0], words[1], variant} <= present:
                return True
    return any(
        set(words) <= present or (len("".join(words)) >= 5 and "".join(words) in joined)
        for words in names
    )
