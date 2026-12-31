"""Mask lexical trivia without moving any source offsets.

Profiles select delimiters, never eligibility. Search for the next opener in
compiled code, then consume its entire span before looking for another opener.
This keeps quotes in comments and comment markers in strings inert.
"""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import PurePosixPath

_JS = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts"}
_CPP = {".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx", ".mm"}
_SLASH = _JS | _CPP | {
    ".go", ".rs", ".java", ".kt", ".kts", ".cs", ".swift", ".php", ".dart",
    ".scala", ".zig", ".m", ".sol", ".groovy", ".proto", ".css", ".scss",
    ".less", ".jsonc", ".json", ".json5",
}
PYTHON_SUFFIXES = {".py", ".pyi", ".pyw"}
_SHELL = {".sh", ".bash", ".zsh"}
_HASH = PYTHON_SUFFIXES | _SHELL | {
    ".rb", ".pl", ".pm", ".r", ".yaml", ".yml", ".toml", ".ex", ".exs",
    ".jl", ".ps1", ".tf", ".hcl", "dockerfile", "makefile",
}
_DASH = {".sql", ".lua", ".hs", ".ada", ".adb", ".ads", ".elm", ".vhdl", ".vhd"}
_SEMI = {".lisp", ".cl", ".clj", ".cljs", ".scm", ".rkt", ".asm", ".s", ".ini"}
_MARKUP = {".html", ".htm", ".xml", ".svg", ".vue", ".svelte", ".md"}
_KNOWN = _SLASH | _HASH | _DASH | _SEMI | _MARKUP
_BLOCKS = {"/*": "*/", "{-": "-}", "<#": "#>", "#=": "=#", "<!--": "-->", "#|": "|#"}
_TEXT = re.compile(r"[^\r\n]+")
_EOL = re.compile(r"[\r\n]")
_TRIPLE = r'"""|' + "'''"
_QUOTES = r"""["'`]"""
_TEMPLATE_TEXT = re.compile(r"\\[\s\S]|\$\{|`")
_TEMPLATE_EXPR = re.compile(r"""(?P<line>//)|(?P<block>/\*)|(?P<slash>/)|(?P<quote>["'])|[{}`]""")
_JS_EXPR_PREFIX = re.compile(
    r"(?:[({\[=,:;!?&|^~%*>]|(?<!\+)\+|(?<!-)-|"
    r"(?<![\w$.])(?:return|throw|case|delete|void|typeof|yield|await|in|instanceof))\Z"
)
_JS_REGEX = re.compile(
    r"""/(?:
        [^/\\[\r\n\u2028\u2029]                       # ordinary character
        | \\[^\r\n\u2028\u2029]                      # escape
        | \[(?:[^\]\\\r\n\u2028\u2029]|\\[^\r\n\u2028\u2029])*\]  # class, including /
    )+/[dgimsuvy]*""", re.VERBOSE,
)
_TAG_END = re.compile(r"""[^>"']*(?:(?:"[^"]*"|'[^']*')[^>"']*)*>""")
_CLOSE = {tag: re.compile(rf"</{tag}\s*>", re.IGNORECASE) for tag in ("script", "style")}


def _profile(path: str) -> str:
    name = PurePosixPath(path.replace("\\", "/")).name.lower()
    base = name.partition(".")[0]
    if base in {"dockerfile", "makefile"}:
        return base
    suffix = PurePosixPath(name).suffix
    return suffix if suffix in _KNOWN else ""


@lru_cache(maxsize=128)
def _openers(ext: str) -> re.Pattern[str]:
    """Order matters where a longer opener starts with a shorter one."""
    rules = {}
    if ext in _MARKUP:
        rules["embedded"] = r"<(?:script|style)(?=[\s>])"
        rules["block"] = "<!--"
        # An apostrophe in prose must not swallow the next script element.
        rules["quote"] = r"""(?<!\w)'|["`]"""
        return re.compile("|".join(f"(?P<{k}>{v})" for k, v in rules.items()), re.IGNORECASE)

    if ext in _SLASH or ext in {"", ".tf", ".hcl"}:
        rules["block"] = r"/\*"
        rules["line"] = "//"
        rules["raw"] = r'\b[bc]?r#*"'
        rules["verbatim"] = r'\$?@\$?"'
    if ext in _JS:
        rules["slash"] = "/"  # Comment openers take precedence.
    if ext in _CPP:
        rules["cpp"] = r'\b(?:u8|[uUL])?R"[^\s()\\]{0,16}\('
        rules["separator"] = r"(?<=\d)'(?=[\da-fA-F])"
    if ext == ".rs":
        rules["lifetime"] = r"'(?=\w+\b(?!['(]))"
    if ext == ".swift":
        rules["swift_raw"] = r'#+(?:"""|")'
    if ext in _SHELL or ext in {".php", ".rb", ".tf", ".hcl"}:
        # Require a label at the end of the line to avoid consuming shifts.
        prefix = {".php": "<<<", ".rb": "<<[-~]?"}.get(ext, "<<-?[ \t]*")
        rules["heredoc"] = prefix + r"""['"]?[a-zA-Z_]\w*['"]?[ \t]*(?=[\r\n])"""
    if ext in _HASH or ext in {"", ".php"}:
        if ext == ".ps1":
            rules["block"] = "<#"
        if ext == ".jl":
            rules["block"] = "#="
        if ext == ".rb":
            rules["ruby_doc"] = r"^=begin\b"
        hash_mark = r"#(?!\[)" if ext == ".php" else "#"
        if ext in _SHELL:
            hash_mark = r"(?<![\w${])#"
        rules["line"] = "//|" + hash_mark if "line" in rules else hash_mark
    if ext in _DASH:
        if ext == ".lua":
            rules["lua"] = r"(?:--)?\[=*\["
        if ext == ".sql":
            rules["dollar"] = r"\$(?:[a-zA-Z_]\w*)?\$"
        rules["block"] = r"/\*|\{-"
        rules["line"] = "--"
    if ext in _SEMI:
        rules["line"] = ";"
        if ext not in {".asm", ".s", ".ini"}:
            rules["block"] = r"#\|"
            # Lisp quote and quasiquote are reader operators.
            rules["quote"] = '"'
    if ext in PYTHON_SUFFIXES:
        rules["python"] = rf"\b(?:[rRfFbBuU]|[fFbB][rR]|[rR][fFbB])(?:{_TRIPLE}|[\"'])"
    if ext in _SLASH or ext in _HASH or not ext:
        rules["triple"] = _TRIPLE
    rules.setdefault("quote", _QUOTES)
    return re.compile("|".join(f"(?P<{k}>{v})" for k, v in rules.items()), re.MULTILINE)


def _through(source: str, pos: int, closer: str) -> int:
    end = source.find(closer, pos)
    return len(source) if end < 0 else end + len(closer)


@lru_cache(maxsize=32)
def _quoted_tokens(quote: str, escape: str) -> re.Pattern[str]:
    return re.compile(re.escape(escape) + r"[\s\S]|" + re.escape(quote))


def _quoted_end(source: str, pos: int, quote: str, ext: str) -> int:
    if quote == "`" and ext in _JS:
        return _template_end(source, pos)
    if (ext == ".go" and quote == "`") or ext == ".sql":
        return _through(source, pos, quote)
    if quote == "'" and ext in {".sh", ".bash", ".zsh", ".ps1", ".yaml", ".yml", ".toml"}:
        return _through(source, pos, quote)
    escape = "`" if ext == ".ps1" else "\\"
    for token in _quoted_tokens(quote, escape).finditer(source, pos):
        if token[0] == quote:
            return token.end()
    return len(source)


def _js_slash(source: str, start: int, match: re.Match[str], allow_regex: bool) -> tuple[int, bool]:
    """Return the token end and whether another regex can follow it."""
    end = match.start()
    while end > start and source[end - 1].isspace():
        end -= 1
    if end > start:
        allow_regex = bool(_JS_EXPR_PREFIX.search(source, start, end))
    if match.lastgroup != "slash":
        # Comments leave the preceding expression context unchanged.
        return _end(source, match, ".js"), allow_regex
    if allow_regex and (literal := _JS_REGEX.match(source, match.start())):
        return literal.end(), False
    return match.end(), True  # Division


def _template_end(source: str, pos: int) -> int:
    """Track interpolation brace depth for each nested JS template."""
    depths = [0]
    allow_regex = True
    while depths:
        tokens = _TEMPLATE_EXPR if depths[-1] else _TEMPLATE_TEXT
        match = tokens.search(source, pos)
        if not match:
            return len(source)
        if match.lastgroup in {"line", "block", "slash"}:
            pos, allow_regex = _js_slash(source, pos, match, allow_regex)
            continue
        pos = match.end()
        allow_regex = match[0] in {"{", "${"}
        if match.lastgroup:
            pos = _end(source, match, ".js")
        elif match[0] == "`":
            if depths[-1]:
                depths.append(0)
            else:
                depths.pop()
        elif match[0] == "}":
            depths[-1] -= 1
        elif match[0] in {"{", "${"}:
            depths[-1] += 1
    return pos


@lru_cache(maxsize=8)
def _block_tokens(opener: str) -> re.Pattern[str]:
    return re.compile(re.escape(opener) + "|" + re.escape(_BLOCKS[opener]))


def _block_end(source: str, pos: int, opener: str, ext: str) -> int:
    if opener in {"<!--", "<#"} or (
        opener == "/*" and ext not in {".rs", ".kt", ".kts", ".swift", ".scala", ".sql"}
    ):
        return _through(source, pos, _BLOCKS[opener])
    depth = 1
    for token in _block_tokens(opener).finditer(source, pos):
        depth += 1 if token[0] == opener else -1
        if not depth:
            return token.end()
    return len(source)


def _end(source: str, match: re.Match[str], ext: str) -> int:
    token, kind, pos = match[0], match.lastgroup, match.end()
    if kind == "line":
        newline = _EOL.search(source, pos)
        return newline.start() if newline else len(source)
    if kind == "block":
        return _block_end(source, pos, token, ext)
    if kind == "lua":
        return _through(source, pos, "]" + "=" * token.count("=") + "]")
    if kind == "dollar":
        return _through(source, pos, token)
    if kind == "ruby_doc":
        end = re.compile(r"^=end\b[^\r\n]*", re.MULTILINE).search(source, pos)
        return end.end() if end else len(source)
    if kind == "raw":
        return _through(source, pos, '"' + "#" * token.count("#"))
    if kind == "swift_raw":
        return _through(source, pos, token[::-1])
    if kind == "heredoc":
        label = token.strip("<-~ \t'\"")
        closer = re.compile(rf"(?<=[\r\n])[ \t]*{re.escape(label)}(?=;?[ \t]*(?:[\r\n]|$))")
        end = closer.search(source, pos)
        return end.end() if end else len(source)
    if kind == "cpp":
        return _through(source, pos, ")" + token.partition('"')[2][:-1] + '"')
    if kind == "verbatim":
        # Doubled quotes escape a quote, backslashes are literal.
        while (end := source.find('"', pos)) >= 0:
            if not source.startswith('""', end):
                return end + 1
            pos = end + 2
        return len(source)
    if kind == "python":
        token = token.lstrip("rRfFbBuU")
    return _quoted_end(source, pos, token, ext)


def _blank(span: str) -> str:
    return _TEXT.sub(lambda run: " " * len(run[0]), span)


def _strip(source: str, ext: str) -> str:
    openers = _openers(ext)
    result = []
    start = pos = 0
    allow_regex = True
    while match := openers.search(source, pos):
        if match.lastgroup in {"lifetime", "separator"}:
            pos = match.end()
            continue
        if match.lastgroup == "embedded":
            # Keep the tags and mask their attributes as ordinary markup.
            tag = match[0][1:].lower()
            opening = _TAG_END.match(source, match.end())
            if not opening:
                pos = match.end()
                continue
            body = opening.end()
            close = _CLOSE[tag].search(source, body)
            end = close.start() if close else len(source)
            result.append(source[start:match.start()])
            result.append(_strip(source[match.start():body], ".js"))
            result.append(_strip(source[body:end], ".js" if tag == "script" else ".css"))
            start = pos = end
            continue
        if ext in _JS and match.lastgroup in {"line", "block", "slash"}:
            pos, allow_regex = _js_slash(source, pos, match, allow_regex)
            if match.lastgroup == "slash" and pos == match.end():
                continue
        else:
            pos = _end(source, match, ext)
            allow_regex = False
        result.append(source[start:match.start()])
        result.append(_blank(source[match.start():pos]))
        start = pos
    result.append(source[start:])
    return "".join(result)


def strip_comments_and_strings(source: str, path: str) -> str:
    """Replace comments and literals with spaces, retaining CR, LF and columns."""
    return _strip(source, _profile(path))
