"""The one word rule Hipo, Memento and Knowhere share (Memento is its source).

Text is lowercased and split into tokens; a text mentions a term when the
term's tokens appear as one consecutive run in the text's tokens.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass


@dataclass(frozen=True)
class WordLanguage:
    """Which characters form tokens for one language (regex class bodies).

    ``word_chars``: a run of these is one token. Case is folded by lowercasing
    each token, so upper-case letters are listed beside lower-case ones.
    ``single_chars``: each of these is a token by itself.
    """

    word_chars: str = ""
    single_chars: str = ""


# Symbols that are part of English words (C++, C#, $NVDA, AT&T, 100%).
WORD_SYMBOLS = "+#$¥￥€£%&@"
# Chinese ideographs: CJK Extension A, Unified, Compatibility.
CJK_IDEOGRAPHS = "㐀-䶿一-鿿豈-﫿"

# TODO: add other languages' letters here as new entries, in step with
# Memento's ``tokenSequence`` and Hipo's follow-topic key.
WORD_LANGUAGES = (
    # English: letters, digits and the symbols that are part of words.
    WordLanguage(word_chars=f"a-zA-Z0-9{WORD_SYMBOLS}"),
    WordLanguage(single_chars=CJK_IDEOGRAPHS),
)
# Every other character (whitespace, hyphen, underscore, dot, slash, other
# punctuation, unsupported scripts) separates tokens.
_WORD_TOKEN = re.compile(
    "|".join(
        part
        for language in WORD_LANGUAGES
        for part in (
            f"[{language.word_chars}]+" if language.word_chars else "",
            f"[{language.single_chars}]" if language.single_chars else "",
        )
        if part
    )
)


def iter_word_matches(text: str) -> Iterator[re.Match[str]]:
    """One match per token of ``text``, in order, in its original case."""
    return _WORD_TOKEN.finditer(text)


def iter_word_tokens(text: str) -> Iterator[tuple[str, int, int]]:
    """Apply the shared word rule without retaining all spans for a long page."""
    for match in iter_word_matches(text):
        yield match.group().lower(), match.start(), match.end()


def word_tokens(text: str) -> list[tuple[str, int, int]]:
    """Lowercased tokens of ``text`` with their character spans."""
    return list(iter_word_tokens(text))
