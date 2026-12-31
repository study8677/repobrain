"""Infer conservative, distinguishing matchers from corrective replacements."""
from __future__ import annotations

import ast
import re
from collections.abc import Callable
from dataclasses import dataclass

from ._utils import batch_redactor


@dataclass(frozen=True)
class Mistake:
    bad: str
    good: str
    regex: str
    specificity: int
    kind: str
    call: str | None = None


# Only generalize to a call name when banning the whole call is meaningful.
# A different signature (notably datetime.now(tz)) needs an expression matcher.
_CALLS = {"round", "yaml.load", "eval", "exec", "os.system", "pickle.loads"}
_NAME = r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*"
_FLAG = re.compile(rf"({_NAME})\s*=\s*(True|False|true|false),?")
_OPERATOR = re.compile(rf"({_NAME})\s*(===?|!==?)\s*({_NAME}|\d+)")
_TRIVIAL = {"cls", "self", "super", "print", "debug", "log", "info", "warning", "warn", "error", "trace"}


def _literal(text: str) -> str:
    """Keep both operands/arguments, allowing ordinary whitespace variations."""
    pattern = r"\s+".join(re.escape(word) for word in text.split())
    if re.match(rf"{_NAME}\s*\(", text):
        pattern = pattern.replace(r"\s+\(", r"\(", 1).replace(r"\(", r"\s*\(", 1)
        pattern = pattern.replace(r"\(\)", r"\(\s*\)")
    pattern = pattern.replace(r",\s+", r",\s*")
    return (r"(?<![\w.])" if text[0].isalnum() or text[0] == "_" else "") + pattern + (
        r"(?!\w)" if text[-1].isalnum() or text[-1] == "_" else ""
    )


def _expression(line: str) -> tuple[str, str]:
    """Require the same assignment target or control-flow context on both sides."""
    line = line.strip().removesuffix(";").removesuffix(",").strip()
    match = re.fullmatch(
        rf"((?:(?:const|let|var)\s+)?{_NAME}\s*:?=(?!=)|return\b|if\b|while\b)\s*(.+)", line
    )
    if not match:
        return "", line
    prefix, value = match.groups()
    if prefix in {"if", "while"}:
        value = value.rstrip(":{ ").strip()
        if value.startswith("(") and value.endswith(")"):
            value = value[1:-1]
    return prefix.strip(), value


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Call):
        name = ast.unparse(node.func)
        if re.fullmatch(_NAME, name):
            return name
    return ""


def _same(left: ast.AST, right: ast.AST) -> bool:
    return ast.dump(left) == ast.dump(right)


def _changed_nodes(left: ast.AST, right: ast.AST):
    """Follow a single changed subtree, e.g. a predicate in a comprehension."""
    while not _same(left, right):
        yield left, right
        if type(left) is not type(right):
            return
        before, after = list(ast.iter_child_nodes(left)), list(ast.iter_child_nodes(right))
        if len(before) != len(after):
            return
        changed = [(a, b) for a, b in zip(before, after) if not _same(a, b)]
        if len(changed) != 1:
            return
        left, right = changed[0]


def _operator_changed(old: ast.AST, new: ast.AST) -> bool:
    if isinstance(old, ast.Compare) and isinstance(new, ast.Compare):
        return (len(old.ops) == len(new.ops) == 1 and type(old.ops[0]) is not type(new.ops[0])
                and _same(old.left, new.left) and _same(old.comparators[0], new.comparators[0]))
    if isinstance(old, ast.BinOp) and isinstance(new, ast.BinOp):
        return type(old.op) is not type(new.op) and _same(old.left, new.left) and _same(old.right, new.right)
    return False


def _keyword_score(old: ast.Call, new: ast.Call) -> int:
    """An explicit option is stronger evidence than forwarding a new parameter."""
    before = {k.arg: ast.unparse(k.value) for k in old.keywords if k.arg}
    after = {k.arg: ast.unparse(k.value) for k in new.keywords if k.arg}
    booleans = {"true", "false"}
    for name, value in before.items():
        if value.lower() in booleans and (name not in after or {value.lower(), after[name].lower()} == booleans):
            return 90
    added = after.keys() - before.keys()
    if added and before.items() <= after.items():
        return 70 if all(after[name].isidentifier() and after[name].lower() not in booleans
                         for name in added) else 90
    return 0


def _contains(tree: ast.AST, operand: ast.AST) -> bool:
    return any(_same(operand, n) for n in ast.walk(tree))


def _same_inputs(old: ast.AST, new: ast.AST) -> bool:
    """A boundary helper may encapsulate the literal or a normalization step."""
    names = {n.id for n in ast.walk(old) if isinstance(n, ast.Name)}
    return bool(names) and names <= {n.id for n in ast.walk(new) if isinstance(n, ast.Name)}


def _classify(old: ast.AST, new: ast.AST, bad: str, good: str) -> Mistake | None:
    if _operator_changed(old, new) and any(isinstance(n, ast.Name) for n in ast.walk(old)):
        return Mistake(bad, good, _literal(bad), 80, "operator")
    if (_call_name(old).endswith((".startswith", ".endswith")) and isinstance(new, ast.BoolOp)
            and _same_inputs(old, new)):
        return Mistake(bad, good, _literal(bad), 90, "boundary")
    after = _call_name(new)
    if not isinstance(new, ast.Call) or not after or after.split(".")[-1] in _TRIVIAL:
        return None
    if (isinstance(old, ast.Compare) and len(old.ops) == 1 and isinstance(old.ops[0], ast.In)
            and _same_inputs(old, new)):
        return Mistake(bad, good, _literal(bad), 90, "membership")
    # Forbid bypassing a batch validator while allowing its single-item helper.
    if (isinstance(old, ast.ListComp) and _call_name(old.elt) and len(old.generators) == 1
            and _contains(new, old.generators[0].iter)):
        return Mistake(bad, good, _literal(bad), 90, "comprehension")
    before = _call_name(old)
    if not isinstance(old, ast.Call) or not before or before.split(".")[-1] in _TRIVIAL:
        return None
    if before != after:
        # Require common inputs or a receiver, e.g. path.startswith(...) -> is_test_path(path).
        inputs = [*old.args, *(kw.value for kw in old.keywords)]
        if isinstance(old.func, ast.Attribute):
            inputs.append(old.func.value)
        if inputs and not any(
            _contains(new, node) for value in inputs for node in ast.walk(value)
            if isinstance(node, (ast.Name, ast.Constant))
        ):
            return None
        if before in _CALLS:
            return Mistake(f"{before}(...)", good, _literal(before + "("), 90, "call", before)
        score = 90 if before.endswith((".startswith", ".endswith")) else 80
        return Mistake(bad, good, _literal(bad), score, "call")
    elif len(old.args) == len(new.args) and all(_same(a, b) for a, b in zip(old.args, new.args)):
        if score := _keyword_score(old, new):
            return Mistake(bad, good, _literal(bad), score, "keyword")
    elif before.endswith(".now") and not old.args and not old.keywords and new.args:
        return Mistake(bad, good, _literal(bad), 90, "timezone")
    elif (len(old.args) == len(new.args) == 1 and isinstance(new.args[0], ast.Call)
          and _contains(new.args[0], old.args[0])):
        return Mistake(bad, good, _literal(bad), 80, "argument")
    return None


def _analyze(removed: str, added: str) -> Mistake | None:
    flag, fixed = _FLAG.fullmatch(removed), _FLAG.fullmatch(added)
    if flag and fixed and flag[1] == fixed[1] and flag[2].lower() != fixed[2].lower():
        return Mistake(removed.rstrip(","), added.rstrip(","), rf"\b{re.escape(flag[1])}\s*=\s*{flag[2]}\b", 85, "flag")
    target, left = _expression(removed)
    other, right = _expression(added)
    if target != other or left == right:
        return None
    # Strict equality in JavaScript is not a Python expression.
    op, replacement = _OPERATOR.fullmatch(left), _OPERATOR.fullmatch(right)
    if op and replacement and op[1] == replacement[1] and op[3] == replacement[3] and op[2] != replacement[2]:
        return Mistake(left, right, _literal(left), 80, "operator")
    if left.endswith("(") and right.endswith("(") and left[:-1] in _CALLS and re.fullmatch(_NAME, right[:-1]):
        return Mistake(left + "...)", right + "...)", _literal(left), 90, "call", left[:-1])
    try:
        old = ast.parse(left, mode="eval").body
        new = ast.parse(right, mode="eval").body
    except (SyntaxError, ValueError, RecursionError):
        # A partial hunk, declaration or unfamiliar language syntax is not evidence.
        return None
    for a, b in _changed_nodes(old, new):
        if not isinstance(a, ast.expr) or not isinstance(b, ast.expr):
            continue
        bad, good = ast.get_source_segment(left, a), ast.get_source_segment(right, b)
        if bad and good and (match := _classify(a, b, bad, good)):
            return match
    return None


# Keep quoted strings opaque. Compare tokens around a single substitution so that
# identical punctuation in different assignments isn't evidence of a correction.
_TOKEN = re.compile(
    r"""'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`"""
    r"|--?[a-zA-Z][\w-]*|[\w$]+(?:(?:::|->|\?\.|\.)[\w$]+)*!?(?=\()"
    r"|[\w$]+(?:(?:::|->|\?\.|\.)[\w$]+)*|===|!==|==|!=|>=|<=|<>|&&|\|\||\?\?|\S"
)
_OPERATORS = {"==", "===", "!=", "!==", "<", ">", ">=", "<=", "<>", "=", "&&", "||", "??",
              "+", "-", "*", "/", "%", "-EQ", "-NE", "-GT", "-GE", "-LT", "-LE", "AND", "OR", "IS"}


def _call_text(text: str, tokens: list[re.Match[str]], index: int) -> str:
    """Keep the receiver and arguments when the line-based matcher can express both."""
    depth = 0
    for token in tokens[index + 1:]:
        if token[0] == "(":
            depth += 1
        elif token[0] == ")":
            depth -= 1
            if not depth:
                return text[tokens[index].start():token.end()]
    return text[tokens[index].start():tokens[index + 1].end()]


def _generic(removed: str, added: str) -> Mistake | None:
    before, after = [list(_TOKEN.finditer(text)) for text in (removed, added)]
    a, b = [[token[0] for token in tokens] for tokens in (before, after)]
    if not a or not b or a == b:
        return None
    i = 0
    while i < min(len(a), len(b)) and a[i] == b[i]:
        i += 1
    if i == len(a) or any(t in {"def", "function", "fn", "func", "class"} for t in a[:i]):
        return None
    if i and re.fullmatch(r"--?[a-zA-Z][\w-]*", a[i]) and a[i + 1:] == b[i:]:
        return Mistake(a[i], added, rf"(?<!\S){re.escape(a[i])}(?![\w-])", 85, "flag")
    if i == len(b):
        return None
    x, y = a[i], b[i]
    if a[i + 1:] == b[i + 1:]:
        if (i and i + 1 < len(a) and x.upper() in _OPERATORS and y.upper() in _OPERATORS
                and re.match(r"""[\w$'"]""", a[i - 1])):
            bad = removed[before[i - 1].start():before[i + 1].end()]
            good = added[after[i - 1].start():after[i + 1].end()]
            return Mistake(bad, good, _literal(bad), 80, "operator")
        if i >= 2 and a[i - 1] in {"=", ":"} and {x.lower(), y.lower()} == {"true", "false"}:
            bad = removed[before[i - 2].start():before[i].end()]
            good = added[after[i - 2].start():after[i].end()]
            return Mistake(bad, good, _literal(bad), 85, "flag")
        if i and x.startswith("-") and y.startswith("-"):
            return Mistake(x, y, rf"(?<!\S){re.escape(x)}(?![\w-])", 85, "flag")
    if not all(re.match(r"[\w$]", name) and re.split(r"\.|::|->", name)[-1] not in _TRIVIAL
               for name in (x, y)):
        return None
    if a[i + 1:i + 2] != ["("] or b[i + 1:i + 2] != ["("]:
        # Shell command replacement with unchanged arguments.
        if i == 0 and len(a) > 1 and a[1:] == b[1:] and re.match(r'[-"$\w]', a[1]):
            return Mistake(removed, added, _literal(removed), 75, "call")
        return None
    bad, good = _call_text(removed, before, i), _call_text(added, after, i)
    if removed[before[i].start() + len(bad):].strip() != added[after[i].start() + len(good):].strip():
        return None
    left, right = bad.partition("(")[2], good.partition("(")[2]
    if left != right and not set(re.findall(r"\w+", left)).intersection(re.findall(r"\w+", right)):
        return None
    if bad.endswith(")") and "\n" not in bad and len(_literal(bad)) <= 1000:
        return Mistake(bad, good, _literal(bad), 80, "call")
    # A call prefix is executable even if the arguments span several lines.
    bad = removed[before[i].start():before[i + 1].end()]
    return Mistake(x + "(...)", y + "(...)", _literal(bad), 80, "call")


def analyze_replacement(
    removed: str, added: str, *, redact: Callable[[str], str] | None = None,
) -> Mistake | None:
    """Abstain on ambiguous, unbounded, secret-bearing or non-discriminating edits."""
    removed, added = removed.strip(), added.strip()
    if not removed or not added or max(len(removed), len(added)) > 16384:
        return None
    if redact is None:
        redact = batch_redactor()
    for line in (removed, added):
        if (line.startswith(("#", "//", "/*", "-- ")) or redact(line) != line
                or any(not c.isprintable() and c not in "\n\r\t" for c in line)):
            return None
    match = _analyze(removed, added)
    if not match or "\n" in match.bad or len(match.regex) > 1000:
        match = _generic(removed, added) or match
    if (match and len(match.regex) <= 1000 and redact(match.regex) == match.regex
            and re.search(match.regex, removed) and not re.search(match.regex, added)):
        return match
    return None
