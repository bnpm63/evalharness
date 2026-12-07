"""Sliding-window helpers."""


def max_window_sum(nums, k):
    """Return the largest sum of any k consecutive values in nums.

    Raises ValueError if k is not between 1 and len(nums).
    """
    if k <= 0 or k > len(nums):
        raise ValueError("k must be between 1 and len(nums)")

    best = sum(nums[0:k])
    for start in range(1, len(nums) - k + 1):
        window = sum(nums[start:start + k])
        if window > best:
            best = window
    return best
