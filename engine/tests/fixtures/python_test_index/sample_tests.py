"""Fixture source for the Python test index extractor tests."""

import pytest


def test_module_function_with_docstring():
    """Checks module-level extraction."""
    assert True


async def test_async_module_function():
    assert True


@pytest.mark.parametrize("value", [1, 2])
def test_parameterized_module_function(value):
    """Covers parameterized tests."""
    assert value


def test_1():
    assert True


def test_x():
    assert True


def test_rejects_duplicate_request():
    assert True


class TestCart:
    def test_retry_keeps_one_item(self):
        """Retrying the same request keeps a single cart item."""
        assert True

    async def test_async_checkout(self):
        assert True

    @pytest.mark.parametrize("item", ["a", "b"])
    def test_add_item(self, item):
        assert item

    def helper_method(self):
        return []


def helper_only_function():
    return []
