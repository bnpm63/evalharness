import pytest

from stats import median


def test_even_length_averages_the_two_middle_values():
    assert median([1, 2, 3, 4]) == 2.5


def test_even_length_two_values():
    assert median([10, 20]) == 15


def test_odd_length():
    assert median([3, 1, 2]) == 2


def test_single_value():
    assert median([7]) == 7


def test_unsorted_input():
    assert median([9, 1, 8, 2]) == 5


def test_negative_values():
    assert median([-4, -1, -3, -2]) == -2.5


def test_floats():
    assert median([1.5, 2.5]) == 2.0


def test_duplicates():
    assert median([5, 5, 5, 5]) == 5


def test_empty_raises():
    with pytest.raises(ValueError):
        median([])


def test_input_is_not_modified():
    values = [3, 1, 2, 4]
    median(values)
    assert values == [3, 1, 2, 4]
