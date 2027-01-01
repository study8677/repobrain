"""Retire older Git and editor hooks that invoke this file by absolute path."""

import sys

if __name__ == "__main__":
    print(
        "RepoBrain hooks are retired. Remove the old RepoBrain hook from this project. "
        "Use rb context for advisory pitfalls.",
        file=sys.stderr,
    )
