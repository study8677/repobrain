"""Helper module without any identifiable tests."""


def make_cart():
    return []


def normalise_quantity(value):
    return max(0, int(value))
