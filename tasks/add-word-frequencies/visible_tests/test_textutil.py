from textutil import word_frequencies


def test_counts_words_case_insensitively():
    assert word_frequencies("The dog. the DOG!") == {"the": 2, "dog": 2}
