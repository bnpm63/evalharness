"""Text helpers.

Public functions:
    normalize(word)        -> a comparable form of a single word
    word_frequencies(text) -> {word: count} for every word in text   <-- MISSING
"""

import string


def normalize(word):
    """Lowercase a word and strip punctuation from both ends.

    Returns an empty string if nothing is left.
    """
    return word.strip(string.punctuation).lower()
