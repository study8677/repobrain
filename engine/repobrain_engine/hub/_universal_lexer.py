"""Mask lexical trivia without moving any source offsets.

Profiles select delimiters, never eligibility. Search for the next opener in
compiled code, then consume its entire span before looking for another opener.
This keeps quotes in comments and comment markers in strings inert.
"""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import PurePosixPath

TS_SUFFIXES = {".ts", ".tsx", ".mts", ".cts"}
JS_SUFFIXES = TS_SUFFIXES | {".js", ".jsx", ".mjs", ".cjs"}
CPP_SUFFIXES = {".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx", ".mm"}
_SLASH = JS_SUFFIXES | CPP_SUFFIXES | {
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
_TEXT = re.compile(r"[^\r\n\u2028\u2029]+")
_EOL = re.compile(r"[\r\n]")
_JS_EOL = re.compile(r"[\r\n\u2028\u2029]")
_CPP_EOL = re.compile(r"(?<!\\)\r|(?<![\\\r])\n")
_PHP_EOL = re.compile(r"[\r\n]|\?>")
_JAVA_EOL = re.compile(r"\\\\|\\u+000[aAdD]|[\r\n]")
_PHP_OPEN = re.compile(r"<\?(?:php(?=\s|$)|=)", re.IGNORECASE)
_YAML_INDENT = re.compile(r"(?<=[\r\n]) *(?=[^ \r\n])")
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
_ATTRIBUTE = re.compile(r""""[^"]*"|'[^']*'""")
_JSX_TAG = re.compile(r"""["'{>]|/>""")
_JSX_TEXT = re.compile(r"</[\w$.:-]*\s*>|<|\{|[^<{]+")
_JSX_PREFIX = re.compile(r"(?:^|[=(:,;!&|?>\[{}]|\b(?:return|yield|default))\s*\Z")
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
        if ext in {".html", ".htm", ".vue", ".svelte"}:
            rules["tag"] = r"<[a-z][\w:.-]*(?=[\s/>])"
        else:
            rules["quote"] = r"""(?<!\w)'|["`]"""
        return re.compile("|".join(f"(?P<{k}>{v})" for k, v in rules.items()), re.IGNORECASE)

    if ext in _SLASH or ext in {"", ".tf", ".hcl"}:
        rules["block"] = r"/\*"
        rules["line"] = "//"
        rules["raw"] = r'\b[bc]?r#*"'
        rules["verbatim"] = r'\$?@\$?"'
    if ext in JS_SUFFIXES:
        rules["slash"] = "/"  # Comment openers take precedence.
    if ext in {".jsx", ".tsx"}:
        rules["jsx"] = r"<(?=>|[a-zA-Z_$][\w$.:-]*(?=[\s/>])(?!\s+extends\b))"
    if ext in CPP_SUFFIXES:
        rules["cpp"] = r'\b(?:u8|[uUL])?R"[^\s()\\]{0,16}\('
        rules["splice"] = r"\\(?=[\r\n])"
        rules["separator"] = r"\b0[xX][\da-fA-F]+(?:'[\da-fA-F]+)+|(?<=\d)'(?=[\da-fA-F])"
    if ext == ".rs":
        rules["lifetime"] = r"'(?=\w+\b(?!'))"
    if ext in {".kt", ".kts", ".swift"}:
        rules["identifier"] = r"`\w+`"
    if ext == ".cs":
        rules["cs_raw"] = r'"{3,}'
        rules["interpolated"] = r'\$"(?!"")'
    if ext == ".swift":
        rules["swift_raw"] = r'#+(?:"""|")'
    if ext == ".php":
        rules["php_close"] = r"\?>"
    if ext == ".dart":
        rules["raw"] = r"""\br(?:'''|"{3}|['"])"""
    if ext == ".zig":
        rules["line"] = r"//|\\\\"
    if ext in _SHELL:
        rules["escaped"] = r"\$'"
        rules["heredoc"] = (
            r"""(?<!<)<<-?[ \t]*(?:'[^'\r\n]+'|"[^"\r\n]+"|[a-zA-Z_][\w-]*)"""
            r"(?=[ \t]*(?:[|;&#][^\r\n]*)?[\r\n])"
        )
    if ext in {".php", ".rb", ".tf", ".hcl"}:
        prefix = {".php": "<<<", ".rb": "<<[-~]?"}.get(ext, "<<-?[ \t]*")
        tail = r"(?:[.#][^\r\n]*)?" if ext == ".rb" else ""
        rules["heredoc"] = prefix + r"""['"]?[a-zA-Z_]\w*['"]?""" + rf"(?=[ \t]*{tail}[\r\n])"
    if ext in _HASH or ext in {"", ".php"}:
        if ext == ".ps1":
            rules["block"] = "<#"
            rules["here_string"] = r"""@['"](?=[ \t]*[\r\n])"""
        if ext in {".yaml", ".yml"}:
            rules["scalar"] = (
                r"(?:^|(?<=[:-]))[ \t]*[|>](?:[+-]?[1-9]?|[1-9][+-])"
                r"[ \t]*(?:#[^\r\n]*)?(?=[\r\n])"
            )
        if ext == ".jl":
            rules["block"] = "#="
        if ext == ".rb":
            rules["ruby_doc"] = r"^=begin\b"
            rules["percent"] = r"%[qQ][^\w\s]"
        hash_mark = r"#(?!\[)" if ext == ".php" else "#"
        if ext in _SHELL:
            hash_mark = r"(?<![^\s;&|()<>])#"
        rules["line"] = "//|" + hash_mark if "line" in rules else hash_mark
    if ext in _DASH:
        if ext == ".lua":
            rules["lua"] = r"(?:--)?\[=*\["
        if ext == ".sql":
            rules["dollar"] = r"\$(?:[a-zA-Z_]\w*)?\$"
            rules["escaped"] = r"\b[Ee]'"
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
    if quote == "`" and ext in JS_SUFFIXES:
        return _template_end(source, pos)
    if (ext == ".go" and quote == "`") or ext == ".sql":
        return _through(source, pos, quote)
    if quote == "'" and ext in {".sh", ".bash", ".zsh", ".ps1", ".yaml", ".yml", ".toml"}:
        return _through(source, pos, quote)
    escape = "`" if ext == ".ps1" else "\\"
    return _escaped_end(source, pos, quote, escape)


def _escaped_end(source: str, pos: int, quote: str, escape: str, *, doubled: bool = False) -> int:
    tokens = re.compile(r"\\[\s\S]|''|'") if doubled else _quoted_tokens(quote, escape)
    for token in tokens.finditer(source, pos):
        if token[0] == quote:
            return token.end()
    return len(source)


def _ruby_percent_end(source: str, pos: int, opener: str) -> int:
    closer = {"(": ")", "[": "]", "{": "}", "<": ">"}.get(opener, opener)
    depth = 1
    tokens = re.compile(r"\\[\s\S]|[" + re.escape(opener + closer) + "]")
    for token in tokens.finditer(source, pos):
        if token[0] == closer:
            depth -= 1
            if not depth:
                return token.end()
        elif token[0] == opener:
            depth += 1
    return len(source)


@lru_cache(maxsize=8)
def _expression_tokens(ext: str) -> re.Pattern[str]:
    return re.compile(_openers(ext).pattern + r"|[{}]", re.MULTILINE)


def _interpolated_end(source: str, pos: int, quote: str, ext: str) -> int:
    """A quote inside a replacement field starts a separate literal."""
    text = re.compile(r"\\[^{]|\{\{|\{|" + re.escape(quote))
    expr = _expression_tokens(ext)
    depth = 0
    while match := (expr if depth else text).search(source, pos):
        pos = match.end()
        if match.lastgroup:
            pos = _end(source, match, ext)
        elif match[0] == "{":
            depth += 1
        elif match[0] == "}":
            depth -= 1
        elif match[0] == quote:
            return pos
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


def _heredoc_end(source: str, token: str, pos: int, ext: str) -> int:
    label = re.sub(r"^<<<?[-~]?[ \t]*", "", token).strip("'\"")
    indent = r"[ \t]*"
    suffix = r"(?=;?[ \t]*(?:[\r\n]|$))"
    if ext in _SHELL:
        indent = r"\t*" if token.startswith("<<-") else ""
        suffix = r"(?=[\r\n]|\Z)"
    elif ext == ".rb":
        indent = indent if token.startswith(("<<-", "<<~")) else ""
        suffix = r"(?=[\r\n]|\Z)"
    elif ext == ".php":
        suffix = r"(?!\w)"
    closer = re.compile(rf"(?<=[\r\n]){indent}{re.escape(label)}{suffix}")
    end = closer.search(source, pos)
    return end.end() if end else len(source)


def _yaml_end(source: str, match: re.Match[str]) -> int:
    """Blank lines belong to the scalar. The first content line sets implicit indentation."""
    start = match.start()
    line = max(source.rfind("\n", 0, start), source.rfind("\r", 0, start)) + 1
    base = re.match(r" *(?:- +)*", source[line:start]).end()
    size = re.search(r"[1-9]", match[0].partition("#")[0])
    indent = base + int(size[0]) if size else None
    for spaces in _YAML_INDENT.finditer(source, match.end()):
        width = len(spaces[0])
        if indent is None:
            indent = max(base + 1, width)
        if width < indent:
            return spaces.start()
    return len(source)


def _end(source: str, match: re.Match[str], ext: str) -> int:
    token, kind, pos = match[0], match.lastgroup, match.end()
    if kind == "line":
        eol = _EOL
        if ext in JS_SUFFIXES:
            eol = _JS_EOL
        elif ext in CPP_SUFFIXES:
            eol = _CPP_EOL
        elif ext == ".php":
            eol = _PHP_EOL
        elif ext == ".java":
            # Skip pairs of backslashes. Only an eligible backslash can
            # introduce a Unicode escape before Java tokenization.
            for end in _JAVA_EOL.finditer(source, pos):
                if end[0] != "\\\\":
                    return end.start() if len(end[0]) == 1 else end.end()
            return len(source)
        newline = eol.search(source, pos)
        return newline.start() if newline else len(source)
    if kind == "php_close":
        opening = _PHP_OPEN.search(source, pos)
        return opening.end() if opening else len(source)
    if kind == "escaped":
        return _escaped_end(source, pos, "'", "\\", doubled=ext == ".sql")
    if kind == "percent":
        return _ruby_percent_end(source, pos, token[-1])
    if kind == "splice":
        return pos
    if kind == "block":
        return _block_end(source, pos, token, ext)
    if kind == "lua":
        return _through(source, pos, "]" + "=" * token.count("=") + "]")
    if kind in {"dollar", "cs_raw"} or (token == '"""' and ext in {".kt", ".kts"}):
        return _through(source, pos, token)
    if kind == "ruby_doc":
        end = re.compile(r"^=end\b[^\r\n]*", re.MULTILINE).search(source, pos)
        return end.end() if end else len(source)
    if kind == "raw":
        if ext == ".dart":
            return _through(source, pos, token[1:])
        return _through(source, pos, '"' + "#" * token.count("#"))
    if kind == "swift_raw":
        return _through(source, pos, token[::-1])
    if kind == "heredoc":
        return _heredoc_end(source, token, pos, ext)
    if kind == "here_string":
        end = re.compile(r"(?<=[\r\n])" + token[1] + "@").search(source, pos)
        return end.end() if end else len(source)
    if kind == "scalar":
        return _yaml_end(source, match)
    if kind == "cpp":
        return _through(source, pos, ")" + token.partition('"')[2][:-1] + '"')
    if kind == "verbatim":
        # Doubled quotes escape a quote, backslashes are literal.
        while (end := source.find('"', pos)) >= 0:
            if not source.startswith('""', end):
                return end + 1
            pos = end + 2
        return len(source)
    if kind == "interpolated":
        return _interpolated_end(source, pos, '"', ext)
    if kind == "python":
        if "f" in token.lower():
            return _interpolated_end(source, pos, token.lstrip("rRfF"), ext)
        token = token.lstrip("rRfFbBuU")
    return _quoted_end(source, pos, token, ext)


def _blank(span: str) -> str:
    return _TEXT.sub(lambda run: " " * len(run[0]), span)


def _strip_js(source: str, ext: str) -> str:
    """Scan JS expressions, switching to tag and text modes only for JSX."""
    js = _expression_tokens(ext) if ext in {".jsx", ".tsx"} else _openers(ext)
    modes = [js]
    result = []
    start = pos = 0
    allow_regex = True
    while match := modes[-1].search(source, pos):
        previous, pos = pos, match.end()
        token = match[0]
        if token == "{":
            modes.append(js)
            allow_regex = True
            continue
        if match.lastgroup in {"line", "block", "slash"}:
            pos, allow_regex = _js_slash(source, previous, match, allow_regex)
            if match.lastgroup == "slash" and pos == match.end():
                continue  # Keep division visible.
        elif modes[-1] is js:
            allow_regex = False
            if token == "<":
                if _JSX_PREFIX.search(source[max(0, match.start() - 64):match.start()]):
                    modes.append(_JSX_TAG)
                continue
            if token == "}":
                if len(modes) > 1:
                    modes.pop()
                continue
            pos = _end(source, match, ext)
        elif modes[-1] is _JSX_TAG:
            if token == "/>":
                modes.pop()
                continue
            if token == ">":
                modes[-1] = _JSX_TEXT
                continue
            pos = _through(source, pos, token)
        elif token.startswith("</"):
            modes.pop()
            continue
        elif token == "<":
            modes.append(_JSX_TAG)
            continue
        result.append(source[start:match.start()])
        result.append(_blank(source[match.start():pos]))
        start = pos
    result.append(source[start:])
    return "".join(result)


def _strip(source: str, ext: str, script_bounds: list[int] | None = None) -> str:
    if ext in JS_SUFFIXES:
        return _strip_js(source, ext)
    openers = _openers(ext)
    result = []
    start = pos = 0
    # Untagged PHP fragments are still scanned as code.
    if ext == ".php" and (opening := _PHP_OPEN.search(source)):
        start = pos = opening.end()
        result.append(_blank(source[:pos]))
    while match := openers.search(source, pos):
        if match.lastgroup in {"lifetime", "separator"}:
            pos = match.end()
            continue
        if match.lastgroup == "heredoc" and ext == ".rb":
            prefix = source[max(0, match.start() - 128):match.start()]
            if re.search(r"(?:\b\d[\w.]*[ \t]*|[\w)\]])\Z", prefix):
                pos = match.end()
                continue
        if match.lastgroup == "identifier":
            result.append(source[start:match.start()])
            result.append(" " + match[0][1:-1] + " ")
            start = pos = match.end()
            continue
        if match.lastgroup in {"tag", "embedded"}:
            # Keep the tags and mask their attributes as ordinary markup.
            opening = _TAG_END.match(source, match.end())
            if not opening:
                pos = match.end()
                continue
            body = opening.end()
            result.append(source[start:match.start()])
            result.append(_ATTRIBUTE.sub(lambda m: _blank(m[0]), source[match.start():body]))
            if match.lastgroup == "tag":
                start = pos = body
                continue
            tag = match[0][1:].lower()
            close = _CLOSE[tag].search(source, body)
            end = close.start() if close else len(source)
            if tag == "script" and script_bounds is not None:
                script_bounds.extend((body, end))
            result.append(_strip(source[body:end], ".js" if tag == "script" else ".css"))
            start = pos = end
            continue
        pos = _end(source, match, ext)
        result.append(source[start:match.start()])
        if match.lastgroup == "heredoc" and ext in _SHELL | {".rb"}:
            # A pipe or method on the opening line remains executable.
            body = _EOL.search(source, match.end()).start()
            result.append(_blank(match[0]))
            result.append(_strip(source[match.end():body], ext))
            result.append(_blank(source[body:pos]))
        else:
            result.append(_blank(source[match.start():pos]))
        start = pos
    result.append(source[start:])
    return "".join(result)


def mask_with_script_bounds(source: str, path: str) -> tuple[str, list[int]]:
    """Return masked code and the ordered start/end offsets of embedded JS bodies."""
    bounds: list[int] = []
    code = _strip(source, _profile(path), bounds)
    return code, bounds


def strip_comments_and_strings(source: str, path: str) -> str:
    """Replace comments and literals with spaces, retaining CR, LF and columns."""
    return mask_with_script_bounds(source, path)[0]
