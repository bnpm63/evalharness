"""Small statistics helpers."""


def median(values):
    """Return the median of a list of numbers.

    Raises ValueError if values is empty.
    """
    if not values:
        raise ValueError("median() of an empty sequence")

    ordered = sorted(values)
    middle = len(ordered) // 2
    return ordered[middle]
