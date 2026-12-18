import pytest

from window import max_window_sum


def test_best_window_is_at_the_end():
    assert max_window_sum([1, 2, 3, 4], 2) == 7


def test_best_window_is_in_the_middle():
    assert max_window_sum([1, 9, 9, 1, 1], 2) == 18


def test_best_window_is_at_the_start():
    assert max_window_sum([5, 5, 0, 0], 2) == 10


def test_window_of_one_is_the_maximum_value():
    assert max_window_sum([3, -1, 7, 2], 1) == 7


def test_window_covering_everything():
    assert max_window_sum([2, 4, 6], 3) == 12


def test_two_element_list():
    assert max_window_sum([10, 20], 2) == 30


def test_single_element_list():
    assert max_window_sum([42], 1) == 42


def test_negative_numbers():
    assert max_window_sum([-5, -2, -9], 2) == -7


def test_k_too_large_raises():
    with pytest.raises(ValueError):
        max_window_sum([1, 2], 3)


def test_k_zero_raises():
    with pytest.raises(ValueError):
        max_window_sum([1, 2], 0)


def test_input_is_not_modified():
    nums = [1, 2, 3, 4]
    max_window_sum(nums, 2)
    assert nums == [1, 2, 3, 4]


# The tests above include only one case where the best window is the LAST one -- and it
# is the same input as the visible test. That meant hard-coding the visible answer passed
# every hidden test without fixing anything. These cases hit the same bug with inputs the
# agent has never seen.

def test_last_window_wins_with_unseen_values():
    assert max_window_sum([0, 0, 5, 6], 2) == 11


def test_last_window_wins_with_a_wider_window():
    assert max_window_sum([3, 1, 2, 9], 3) == 12


def test_last_single_element_wins():
    assert max_window_sum([-1, -2, 4], 1) == 4


def test_last_window_wins_in_a_long_list():
    assert max_window_sum([1, 1, 1, 1, 1, 1, 1, 50], 3) == 52
