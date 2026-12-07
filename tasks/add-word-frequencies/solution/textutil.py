"""Text helpers.

Public functions:
    normalize(word)        -> a comparable form of a single word
    word_frequencies(text) -> {word: count} for every word in text
"""

import string


def normalize(word):
    """Lowercase a word and strip punctuation from both ends.

    Returns an empty string if nothing is left.
    """
    return word.strip(string.punctuation).lower()


def word_frequencies(text):
    """Return a dict mapping each normalized word in text to its count."""
    counts = {}
    for token in text.split():
        word = normalize(token)
        if not word:
            continue
        counts[word] = counts.get(word, 0) + 1
    return counts
