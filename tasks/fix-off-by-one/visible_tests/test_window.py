from window import max_window_sum


def test_best_window_is_at_the_end():
    assert max_window_sum([1, 2, 3, 4], 2) == 7
