"""Small statistics helpers."""


def median(values):
    """Return the median of a list of numbers.

    Raises ValueError if values is empty.
    """
    if not values:
        raise ValueError("median() of an empty sequence")

    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2
