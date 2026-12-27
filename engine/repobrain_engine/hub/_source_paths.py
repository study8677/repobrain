"""Shared path conventions for repository-relative source files."""

from pathlib import PurePath

TEST_DIRECTORIES = frozenset({"test", "tests", "__tests__", "spec", "specs", "testdata"})


def is_test_path(path: str | PurePath) -> bool:
    """Recognize test directories and filename boundaries on either platform."""
    *parents, name = str(path).replace("\\", "/").split("/")
    if any(part.lower() in TEST_DIRECTORIES for part in parents):
        return True

    stem, _, extension = name.rpartition(".")
    stem = stem or name
    # Preserve the capital T boundary in e.g. PaymentTest.java vs Contest.java.
    if extension.lower() in {"java", "kt", "cs", "swift", "scala", "php"} and stem.endswith(
        ("Test", "Tests")
    ):
        return True
    lower = stem.lower()
    dotted = lower.split(".")
    return (
        name.lower() == "conftest.py"
        or lower == "tests"
        or lower.startswith(("test_", "test-"))
        or lower.endswith(("_test", "_tests", "-test", "_spec"))
        or "test" in dotted
        or "spec" in dotted[1:]
    )
