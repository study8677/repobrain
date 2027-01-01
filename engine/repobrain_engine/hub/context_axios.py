"""Resolve unambiguous file-local Axios clients with literal path prefixes."""

from __future__ import annotations


def axios_prefixes(
    tokens: list[str], lines: list[int], pairs: dict[int, int]
) -> dict[str, str]:
    """Accept a single top-level const binding used only for direct method calls."""
    create = ["=", "axios", ".", "create", "("]
    bindings: dict[str, tuple[int, str]] = {}
    pos = 0
    while pos < len(tokens):
        i, pos = pos, pairs.get(pos, pos) + 1
        if tokens[i] != "const" or tokens[i + 2 : i + 7] != create:
            continue
        name = tokens[i + 1]
        end = pairs.get(i + 6)
        if not name.isidentifier() or end is None:
            continue
        if (
            end + 1 < len(tokens)
            and tokens[end + 1] != ";"
            and (
                lines[end + 1] == lines[end] or tokens[end + 1] in {".", "?", "(", "["}
            )
        ):
            continue
        options = tokens[i + 7 : end]
        if len(options) not in (5, 6) or options[:3] != ["{", "baseURL", ":"]:
            continue
        if options[4:] not in (["}"], [",", "}"]):
            continue
        literal = options[3]
        if literal[0] not in ("'", '"') or len(literal) > 514:
            continue
        base = literal[1:-1]
        if (
            base.startswith("/")
            and not base.startswith("//")
            and not any(c.isspace() or c in "\\$?#" for c in base)
        ):
            bindings[name] = (i + 1, base)

    if not bindings:
        return {}
    for i, token in enumerate(tokens):
        if token not in bindings or bindings[token][0] == i:
            continue
        # A second declaration, function parameter or property mutation makes
        # this file ambiguous. Leave those calls at their literal paths.
        if (
            i < bindings[token][0]
            or tokens[i - 1 : i] == ["."]
            or tokens[i + 1 : i + 2] != ["."]
            or tokens[i + 3 : i + 4] != ["("]
        ):
            del bindings[token]
    return {name: base for name, (_, base) in bindings.items()}
