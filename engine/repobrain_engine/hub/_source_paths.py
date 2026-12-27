"""Shared path conventions for repository-relative source files."""

import re
from pathlib import PurePath

TEST_DIRECTORIES = frozenset({
    "test", "tests", "__tests__", "spec", "specs", "__specs__", "testdata",
    "fixtures", "testfixtures", "androidtest", "integrationtest", "e2e",
})
_TEST_WORD = re.compile(r"(?:^|[._-])(?:tests?|specs?|conftest|e2e)(?:[._-]|$)", re.IGNORECASE)
# Keep class boundaries case sensitive so Contest.java and Latest.kt stay in scope.
_TEST_CLASS = re.compile(r"^(?:[Tt]est|[Ss]pec)[A-Z]|(?:Tests?|Specs?|TestCase|TestSuite|IT)$")


def is_test_directory(name: str) -> bool:
    """Match a single directory component, including .NET test projects."""
    lower = name.lower()
    return lower in TEST_DIRECTORIES or lower.endswith((".tests", ".test"))


def is_test_path(path: str | PurePath) -> bool:
    """Recognize test directories and filename boundaries on either platform."""
    *parents, name = str(path).replace("\\", "/").split("/")
    if any(is_test_directory(part) for part in parents):
        return True
    stem = name.rpartition(".")[0] or name
    return bool(_TEST_WORD.search(stem) or _TEST_CLASS.search(stem))
