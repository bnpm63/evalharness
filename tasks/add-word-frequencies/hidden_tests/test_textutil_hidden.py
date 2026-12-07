from textutil import normalize, word_frequencies


def test_counts_words_case_insensitively():
    assert word_frequencies("The dog. the DOG!") == {"the": 2, "dog": 2}


def test_single_word():
    assert word_frequencies("hello") == {"hello": 1}


def test_empty_string():
    assert word_frequencies("") == {}


def test_whitespace_only():
    assert word_frequencies("   \t\n ") == {}


def test_strips_surrounding_punctuation():
    assert word_frequencies("'cat', (cat) cat;") == {"cat": 3}


def test_ignores_punctuation_only_tokens():
    assert word_frequencies("yes -- no") == {"yes": 1, "no": 1}


def test_handles_newlines_and_tabs():
    assert word_frequencies("a\tb\na") == {"a": 2, "b": 1}


def test_keeps_internal_punctuation():
    assert word_frequencies("it's it's") == {"it's": 2}


def test_returns_a_plain_dict():
    result = word_frequencies("a a b")
    assert type(result) is dict
    assert result == {"a": 2, "b": 1}


def test_normalize_still_works():
    assert normalize("Dog.") == "dog"
    assert normalize("!!!") == ""
