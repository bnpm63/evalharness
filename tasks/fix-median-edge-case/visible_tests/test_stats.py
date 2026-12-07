from stats import median


def test_even_length_averages_the_two_middle_values():
    assert median([1, 2, 3, 4]) == 2.5
