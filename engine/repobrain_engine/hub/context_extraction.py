"""Static, local contract evidence. A link is never a claim about runtime delivery.

Extraction is per file, so cached records contain neither repository identity nor
absolute paths. The caller attaches repo and path before linking by record index.
Only complete literal arguments are considered. There is no expression evaluation.
"""

from __future__ import annotations

import ast
import keyword
import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlsplit

from repobrain_engine.hub._semantic_cache import current_cache, digest, function_spans
from repobrain_engine.hub._utils import batch_redactor
from repobrain_engine.hub.context_axios import axios_prefixes

_EXTS = {
    ".py",
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".mjs",
    ".cjs",
    ".mts",
    ".cts",
    ".go",
    ".java",
    ".kt",
    ".kts",
    ".proto",
}
_VERBS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
EVENT_SCOPE_FIELDS = ("namespace", "cluster", "broker")
_EVENTS = {
    "publish": "publisher",
    "emit": "publisher",
    "produce": "publisher",
    "subscribe": "subscriber",
    "kafkalistener": "subscriber",
    "rabbitlistener": "subscriber",
    "eventpattern": "subscriber",
}
_RPC_LITERAL = {
    "unary_unary",
    "unary_stream",
    "stream_unary",
    "stream_stream",
    "invoke",
    "call",
    "rpc",
}
_CALLS = (
    _EVENTS.keys()
    | _RPC_LITERAL
    | {v.lower() for v in _VERBS}
    | {
        "fetch",
        "axios",
        "route",
        "handlefunc",
        "request",
        "newrequest",
        "newrequestwithcontext",
        "send",
        "grpcmethod",
        "grpcstreammethod",
    }
)
_CONTRACT_HINT = re.compile(
    r"\b(?:"
    + "|".join(sorted(_CALLS))
    + r"|\w*Mapping|\w*Stub|New\w+Client|APIRouter)\s*\(",
    re.IGNORECASE,
)
_JS_EXTS = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts"}
_WORD = r"[A-Za-z_]\w*"
_RPC_PATH = re.compile(rf"/?((?:{_WORD}\.)*{_WORD})/({_WORD})")
_QUOTED = r""""(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|`[^`]*`"""
# Keep literals whole so neither a comment nor code in a string creates a call.
_LEX = {
    python: re.compile(
        (
            r"""(?P<ignore>\#[^\n]*|'''[\s\S]*?'''|\"\"\"[\s\S]*?\"\"\")"""
            if python
            else r"(?P<ignore>//[^\n]*|/\*[\s\S]*?\*/)"
        )
        + rf"|{_QUOTED}|\w+|=>|\S"
    )
    for python in (True, False)
}


# Objects that put a prefix in front of their routes, the argument that sets it,
# and literals that mean the same as leaving that argument out.
_PREFIX_FIELDS = {"APIRouter": "prefix", "Blueprint": "url_prefix"}
_EMPTY_PREFIXES = {
    "APIRouter": ("''", '""'),
    "Blueprint": ("''", '""', "None"),
}


def _literal(tokens: list[str]) -> str:
    if len(tokens) != 1:
        return ""
    s = tokens[0]
    if len(s) <= 2 or s[0] not in ("'", '"', "`") or s[-1] != s[0]:
        return ""
    value = s[1:-1]
    if len(value) > 512 or any(c in value for c in ("$", "\\", "\n", "\r")):
        return ""
    return value


def _field(
    tokens: list[str], *keys: str, computed_keys: bool = False, scalar: bool = False,
) -> str | None:
    """Inspect outer arguments or a flat options object, never nested payloads.

    None means absent. Empty string means dynamic or conflicting.
    Computed keys are only interpreted for JavaScript request options.
    """
    if tokens[:1] == ["{"] and tokens[-1:] == ["}"]:
        tokens = tokens[1:-1]
    depth = 0
    value = None
    skip_until = -1
    for i, t in enumerate(tokens):
        if i <= skip_until:
            continue
        if computed_keys and depth == 0 and t == "[" and (i == 0 or tokens[i - 1] == ","):
            if i + 3 >= len(tokens) or tokens[i + 2] != "]" or tokens[i + 3] != ":":
                return ""
            computed = _literal(tokens[i + 1 : i + 2])
            if not computed:
                return ""
            if computed in keys:
                if value is not None or i + 4 >= len(tokens):
                    return ""
                j = i + 4
                if j + 1 < len(tokens) and tokens[j + 1] not in (",", "}"):
                    return ""
                value = _literal(tokens[j : j + 1])
            skip_until = i + 2
            continue
        if t in ("(", "[", "{"):
            depth += 1
        elif t in (")", "]", "}"):
            depth -= 1
            if computed_keys and depth < 0:
                return ""  # The argument was an expression, not a single object.
        if depth or i and tokens[i - 1] != ",":
            continue
        if computed_keys and (
            "\\" in t or i + 1 < len(tokens) and tokens[i + 1] not in (":", ",")
        ):
            return ""  # An accessor, spread or escaped key may override the field.
        if (
            tokens[i : i + 3] == [".", ".", "."]
            or t == "*"
            and tokens[i : i + 2] == ["*", "*"]
        ):
            return ""
        if t.strip("'\"") not in keys:
            continue
        if value is not None or i + 1 >= len(tokens) or tokens[i + 1] not in ("=", ":"):
            return ""
        j = i + 2
        if j < len(tokens) and tokens[j] in ("[", "{"):
            if scalar or computed_keys or tokens[j + 2 : j + 3] not in (["]"], ["}"]):
                return ""
            j += 1
        if j + 1 < len(tokens) and tokens[j + 1] not in (",", "}", "]"):
            return ""
        value = _literal(tokens[j : j + 1])
    return value


def _without_empty_prefix(
    tokens: list[str], key: str, empty: tuple[str, ...]
) -> list[str]:
    """Drop an explicit empty prefix argument: it means the same as leaving it out."""
    depth = 0
    drop = None
    for i, token in enumerate(tokens):
        if token in ("(", "[", "{"):
            depth += 1
        elif token in (")", "]", "}"):
            depth -= 1
        elif (
            depth == 0
            and (i == 0 or tokens[i - 1] == ",")
            and tokens[i : i + 2] == [key, "="]
        ):
            if drop is not None:
                return tokens
            if (
                i + 2 < len(tokens)
                and tokens[i + 2] in empty
                and tokens[i + 3 : i + 4] in ([], [","])
            ):
                drop = i
            else:
                return tokens
    return tokens if drop is None else tokens[:drop] + tokens[drop + 3 :]


def _lex(text: str, python: bool) -> tuple[list[str], list[int], dict[int, int]]:
    tokens = []
    lines = []
    pairs = {}
    stack = []
    closings = {"(": ")", "{": "}", "[": "]"}
    prev = 0
    line = 1
    for match in _LEX[python].finditer(text):
        if match.lastgroup == "ignore":
            continue
        line += text.count("\n", prev, match.start())
        prev = match.start()
        token = match.group()
        idx = len(tokens)
        if token in closings:
            stack.append((idx, closings[token]))
        elif stack and token == stack[-1][1]:
            start, _ = stack.pop()
            pairs[start] = idx
        tokens.append(token)
        lines.append(line)
    return tokens, lines, pairs


def _arg_ranges(tokens: list[str], pairs: dict[int, int], start: int) -> Iterator[tuple[int, int]]:
    """Split outer arguments, jumping over nested calls and object literals."""
    pos = first = start + 1
    stop = pairs[start]
    while pos < stop:
        if tokens[pos] == ",":
            yield first, pos
            first = pos + 1
        pos = pairs.get(pos, pos) + 1
    if first < stop:
        yield first, stop


def _args(tokens: list[str], pairs: dict[int, int], start: int) -> list[list[str]]:
    return [tokens[a:b] for a, b in _arg_ranges(tokens, pairs, start)]


def _functions(
    text: str, path: str, tokens: list[str], lines: list[int], pairs: dict[int, int]
) -> dict[int, tuple[str, int]]:
    """Name the enclosing handler, including its decorators where possible."""
    spans = []
    if Path(path).suffix.lower() == ".py":
        cache = current_cache.get()
        prior = cache.spans.get(path) if cache is not None else None
        if prior is not None and prior[0] == digest(text):
            spans = prior[1]
        else:
            try:
                spans = function_spans(ast.parse(text))
            except (SyntaxError, ValueError):
                # A mid-edit file still has literal call sites, but no reliable owner.
                return {}
    else:
        for i, close in pairs.items():
            if tokens[i] != "(" or i == 0:
                continue
            following = tokens[close + 1 : close + 3]
            if not following:
                continue
            name = tokens[i - 1]
            if following[0] == "=>":
                pos = i - 2 if name == "=" else i - 3
                if pos < 0 or tokens[pos + 1] != "=" or name not in ("=", "async"):
                    continue
                name, brace = tokens[pos], close + 2
                if following != ["=>", "{"]:
                    if name.isidentifier() and brace < len(tokens):
                        spans.append((lines[i], lines[brace], name, lines[i]))
                    continue
            elif following[0] == "{" and name not in {
                "if",
                "for",
                "while",
                "switch",
                "catch",
            }:
                brace = close + 1
            else:
                continue
            if brace in pairs and name.isidentifier():
                spans.append((lines[i], lines[pairs[brace]], name, lines[i]))
    owners = {}
    for first, last, name, definition in sorted(spans):
        for line in range(first, last + 1):
            owners[line] = name, definition
    return owners


_GLOBAL_OBJECTS = {"globalThis", "window", "self", "global"}


def _assigns(tokens: list[str], i: int) -> bool:
    """Whether tokens at `i` start `=`, `&&=`, `||=` or `??=`, not a comparison."""
    if tokens[i : i + 2] in (["&", "&"], ["|", "|"], ["?", "?"]):
        i += 2
    return tokens[i : i + 1] == ["="] and tokens[i + 1 : i + 2] != ["="]


def _fetch_wrappers(
    tokens: list[str], lines: list[int], pairs: dict[int, int]
) -> set[str]:
    """Name top-level `const NAME = (a, b) => fetch(a, b)` forwarders.

    A name qualifies only when that definition is its sole binding in the file
    and every other use is a plain call, so shadowing or reassignment leaves
    calls unresolved.
    """
    found = {}
    pos = 0
    while pos < len(tokens):
        # Jumping over each pair visits only top-level tokens.
        i, pos = pos, pairs.get(pos, pos) + 1
        if tokens[i] != "const" or i + 3 >= len(tokens):
            continue
        name = tokens[i + 1]
        if not name.isidentifier() or tokens[i + 2 : i + 4] != ["=", "("]:
            continue
        close = pairs.get(i + 3)
        if close is None or tokens[close + 1 : close + 4] != ["=>", "fetch", "("]:
            continue
        params = []
        for param in _args(tokens, pairs, i + 3):
            if not param or not param[0].isidentifier() or param[1:2] not in ([], [":"]):
                break
            params.append(param[0])
        else:
            end = pairs.get(close + 3)
            if (
                len(params) == 2
                and len(set(params)) == 2
                and end is not None
                and _args(tokens, pairs, close + 3) == [[p] for p in params]
                and (
                    end + 1 == len(tokens)
                    or tokens[end + 1] == ";"
                    or lines[end + 1] > lines[end]
                    and tokens[end + 1] not in (".", "?", "(", "[", "+", "-")
                )
            ):
                found[name] = i + 1
    rejected = set()
    importing = False
    for j, token in enumerate(tokens):
        if token == "import" and tokens[j + 1 : j + 2] not in (["("], ["."]):
            importing = True
        elif importing and token[0] in "\"'`":
            importing = False
        before = tokens[j - 1 : j]
        if (
            token == "fetch"
            and before != ["."]
            and (
                importing
                or tokens[j + 1 : j + 2] != ["("]
                or before in (["const"], ["let"], ["var"], ["function"], ["class"])
                or before == ["*"]
                and tokens[j - 2 : j - 1] == ["function"]
            )
        ) or (
            # `globalThis.fetch = mock`, `globalThis["fetch"] ??= mock`, etc.
            tokens[j - 2 : j - 1]
            and tokens[j - 2] in _GLOBAL_OBJECTS
            and (
                token == "fetch"
                and before == ["."]
                and _assigns(tokens, j + 1)
                or token in ('"fetch"', "'fetch'", "`fetch`")
                and before == ["["]
                and tokens[j + 1 : j + 2] == ["]"]
                and _assigns(tokens, j + 2)
            )
        ):
            # The file may rebind fetch, so a wrapper might not reach the real one.
            return set()
        if token not in found or j == found[token] or before in (["."], ["$"]):
            continue
        nxt = pairs.get(j + 1) if tokens[j + 1 : j + 2] == ["("] else None
        if (
            nxt is None
            or before in (["function"], ["const"], ["let"], ["var"])
            or tokens[nxt + 1 : nxt + 2] == ["{"]
        ):
            rejected.add(token)
    return set(found) - rejected


def _class_body(tokens: list[str], pairs: dict[int, int], pos: int) -> int | None:
    """Return the opening brace of the class annotated just before `pos`.

    Other annotations and modifiers may come before `class`. A constructor and
    supertypes may come before the body. Anything else is not a class header.
    """
    while tokens[pos : pos + 1] != ["class"]:
        if tokens[pos : pos + 1] == ["@"]:
            pos += 2
            while tokens[pos : pos + 1] == ["."]:
                pos += 2
            if tokens[pos : pos + 1] == ["("]:
                pos = pairs.get(pos, pos) + 1
        elif pos < len(tokens) and tokens[pos].isidentifier():
            pos += 1
        else:
            return None
    pos += 1
    while pos < len(tokens) and tokens[pos] not in ("class", "fun", ";", "}"):
        if tokens[pos] == "{":
            return pos
        pos = pairs.get(pos, pos) + 1
    return None


def _python_url(args: list[list[str]], index: int, *keys: str) -> str:
    """Accept a literal URL either positionally or by one unambiguous keyword."""
    named = [arg[2:] for arg in args if arg[1:2] == ["="] and arg[0] in keys]
    if not named:
        return _literal(args[index])
    positional = [arg for arg in args if arg[1:2] != ["="] and arg[:2] != ["*", "*"]]
    if len(named) > 1 or len(positional) != index:
        return ""
    return _literal(named[0])


def _http(
    name: str,
    receiver: str,
    decorated: bool,
    args: list[list[str]],
    body: list[str],
    prefix: str | None,
    ext: str,
    axios_base: str = "",
) -> tuple[str, str, str] | None:
    method = name.upper()
    owner = receiver.lower()
    url = _literal(args[0])
    role = "client"
    class_only = False
    if name == "fetch":
        if len(args) == 1:
            method = "GET"
        elif args[1][:1] == ["{"] and args[1][-1:] == ["}"]:
            explicit = _field(args[1], "method", computed_keys=True)
            method = (explicit if explicit is not None else "GET").upper()
        else:
            return None
    elif name == "route" and decorated:
        role = "server"
        verbs = _field(body, "methods")
        method = (verbs if verbs is not None else "GET").upper()
        if ext == ".py":
            url = _python_url(args, 0, "path", "rule")
        else:
            url = url or _field(body, "path") or ""
    elif name.endswith("Mapping") and decorated:
        role, method = "server", name[:-7].upper()
        named = _field(body, "value", "path") if not url else None
        url = url or (named or "")
        if name == "RequestMapping":
            verbs = [
                tokens[4]
                for tokens in args
                if len(tokens) == 5
                and tokens[:4] == ["method", "=", "RequestMethod", "."]
            ]
            if len(verbs) != 1:
                return None
            method = verbs[0]
        # Attributes without a handler path resolve to the literal class-level
        # prefix, trailing slash and root included; a dynamic or absent child
        # path still yields nothing (#445).
        class_only = not url and named is None and args[0][1:2] == ["="]
    elif name == "HandleFunc" and " " in url:
        role = "server"
        method, url = url.split(" ", 1)
    elif ext in _JS_EXTS and (name == "axios" or name == "request" and owner == "axios" and not url):
        # axios(config), axios.request(config) and axios(url[, config]) default only
        # an absent method.
        if url and len(args) == 1:
            method = "GET"
        else:
            options = args[-1]
            if (
                len(args) != (2 if url else 1)
                or options[:1] != ["{"]
                or options[-1:] != ["}"]
            ):
                return None
            named = _field(options, "url", computed_keys=True)
            if url and named is not None:
                return None
            url = url or named or ""
            explicit = _field(options, "method", computed_keys=True)
            method = (explicit if explicit is not None else "GET").upper()
    elif name == "axios" or name == "request" and not url:
        method = (_field(body, "method") or "").upper()
        url = _field(body, "url") or ""
    elif name in {"request", "NewRequest", "NewRequestWithContext"}:
        offset = int(name == "NewRequestWithContext")
        if len(args) < offset + 2:
            return None
        method = _literal(args[offset]).upper()
        if ext == ".go" and receiver == "http" and name != "request" and args[offset] in (['""'], ['``']):
            method = "GET"
        url = _python_url(args, 1, "url") if ext == ".py" else _literal(args[offset + 1])
    elif method in _VERBS:
        if axios_base and not decorated:
            config_index = 2 if method in {"POST", "PUT", "PATCH"} else 1
            if len(args) > config_index:
                options = args[config_index]
                if options[:1] != ["{"] or _field(options, "baseURL", computed_keys=True) is not None:
                    return None
            if url.startswith("/") and not url.startswith("//"):
                url = axios_base.rstrip("/") + url
        elif decorated or owner in {
            "app",
            "router",
            "routes",
            "server",
            "fastify",
            "mux",
            "gin",
            "r",
        }:
            role = "server"
            if decorated:
                url = url or _field(body, "path") or ""
        elif owner not in {
            "requests",
            "httpx",
            "http",
            "client",
            "api",
            "axios",
            "session",
        }:
            return None
        elif ext == ".py":
            url = _python_url(args, 0, "url")
    else:
        return None
    if role == "server" and prefix is None:
        return None
    if role == "server" and prefix and class_only and not url:
        url = prefix
    elif role == "server" and prefix and url:
        url = prefix.rstrip("/") + "/" + url.lstrip("/")
    if method not in _VERBS or not url.startswith(("/", "http://", "https://")):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if "@" in parts.netloc or any(c.isspace() for c in parts.path + parts.netloc):
        return None
    return role, f"{method} {parts.path or '/'}", parts.netloc.lower()


def _event_options(
    tokens: list[str], pairs: dict[int, int], start: int, body: list[str], ext: str
) -> list[str]:
    """Expose only complete literal unpacks to the event field checks.

    Leave uncertain spreads intact so _field treats them as possible overrides.
    A positional payload is never an options object.
    """
    js = ext in _JS_EXTS
    if ext == ".py":
        if "*" not in body:
            # Do not let _field unwrap a positional dictionary as keyword options.
            return [*body, ","] if body[0] == "{" else body
        spread = ["*", "*"]
    elif js and body[0] == "{":
        last = pairs[start] - (2 if body[-1] == "," else 1)
        if pairs.get(start + 1) != last:
            return []
        if body[-1] == ",":
            body = body[:-1]
        if "." not in body:
            return body
        start += 1
        spread = [".", ".", "."]
    else:
        return body

    def static_key(pos: int) -> bool:
        return (js and tokens[pos].isidentifier()) or bool(_literal(tokens[pos : pos + 1]))

    options = []
    expanded = False
    for first, stop in _arg_ranges(tokens, pairs, start):
        brace = first + len(spread)
        if tokens[first:brace] == spread:
            if brace >= stop or tokens[brace] != "{" or pairs.get(brace) != stop - 1:
                return body
            for key, end in _arg_ranges(tokens, pairs, brace):
                if key + 2 >= end or tokens[key + 1] != ":" or not static_key(key):
                    return body
            expanded = True
            options.extend(tokens[brace + 1 : stop - 1])
        else:
            # An accessor or computed/escaped sibling may override a spread key.
            if js and (not static_key(first) or first + 1 < stop and tokens[first + 1] != ":"):
                return body
            options.extend(tokens[first:stop])
        options.append(",")
    return options if expanded else body


def _event(
    name: str, receiver: str, args: list[list[str]], body: list[str]
) -> tuple[str, str, dict[str, str]] | None:
    lower = name.lower()
    role = _EVENTS.get(lower)
    if lower == "send" and re.search(
        r"producer|kafka|queue|broker|bus|pubsub", receiver, re.IGNORECASE
    ):
        role = "publisher"
    if not role:
        return None
    topic = _literal(args[0]) or _field(body, "topic", "topics", "queues", "subject")
    if (
        not topic
        and name in ("Publish", "Subscribe")
        and len(args) >= 2
        and args[0] == ["ctx"]
    ):
        topic = _literal(args[1])
    if not topic or not re.fullmatch(r"[\w./:-]+", topic):
        return None
    fields = {}
    for key in EVENT_SCOPE_FIELDS:
        value = _field(body, key, scalar=True)
        if value is None:
            continue
        if "://" in value:
            try:
                parts = urlsplit(value)
            except ValueError:
                return None
            if not parts.netloc or "@" in parts.netloc:
                return None
            value = parts.scheme + "://" + parts.netloc.lower() + parts.path
        elif re.search(r"[@/?\s]", value):
            value = ""
        # Keep an explicit unknown distinct from an omitted field.
        fields[key] = value
    return role, topic, fields


def _stub_service(name: str, receiver: str) -> str:
    """Only explicit generated stub bindings, never a guess from a variable name."""
    if name.endswith("Stub") and name != "Stub":
        if receiver.endswith("Grpc"):
            return receiver[:-4]
        return name[:-4]
    if name.startswith("New") and name.endswith("Client"):
        return name[3:-6]
    return ""


def _proto_package(tokens: list[str]) -> str:
    """The file package also qualifies earlier services. Ignore message fields."""
    depth = 0
    for i, word in enumerate(tokens):
        if word == "{":
            depth += 1
        elif word == "}":
            depth = max(0, depth - 1)
        elif word == "package" and depth == 0:
            end = i + 1
            while end < len(tokens) and tokens[end] != ";":
                end += 1
            return "".join(tokens[i + 1 : end])
    return ""


def _proto(tokens: list[str], lines: list[int], pairs: dict[int, int]) -> list[dict]:
    package = _proto_package(tokens)
    records = []
    for i, word in enumerate(tokens):
        if word == "service" and i + 2 in pairs and tokens[i + 2] == "{":
            service = f"{package}.{tokens[i + 1]}" if package else tokens[i + 1]
            for j in range(i + 3, pairs[i + 2] - 1):
                if tokens[j] == "rpc" and tokens[j + 2] == "(":
                    key = service + "/" + tokens[j + 1]
                    if _RPC_PATH.fullmatch(key):
                        records.append(
                            {
                                "kind": "rpc",
                                "role": "server",
                                "key": key,
                                "line": lines[j],
                                "end": lines[pairs.get(j + 2, j + 2)],
                                # Same method names on distinct services must not
                                # be treated as two outputs of the same handler.
                                "symbol": f"{service}.{tokens[j + 1]}",
                                "declaration": True,
                            }
                        )
    return records


def _js_route_handler(
    tokens: list[str], pairs: dict[int, int], first: int, args: list[list[str]]
) -> tuple[str, int | None]:
    """Return the final name or opening body brace of a static middleware chain."""
    # _args splits only at outer commas. Keep absolute offsets so callbacks
    # sharing a line can be distinguished without searching their source text.
    stop = first + len(args[0])
    name, brace = "", None
    for arg in args[1:]:
        start = stop + 1
        stop = start + len(arg)
        if len(arg) == 1 and arg[0].isidentifier():
            name, brace = arg[0], None
            continue

        if not arg or arg[-1] != "}":
            return "", None
        pos = start
        if tokens[pos] == "async" and tokens[pos + 1] != "=>":
            pos += 1
        function = tokens[pos] == "function"
        if function:
            pos += 1
            if tokens[pos].isidentifier():
                pos += 1
        if tokens[pos] == "(" and pos in pairs:
            pos = pairs[pos] + 1
        elif not function and tokens[pos].isidentifier():
            pos += 1
        else:
            return "", None
        if not function:
            if tokens[pos] != "=>":
                return "", None
            pos += 1
        if tokens[pos] != "{" or pairs.get(pos) != stop - 1:
            return "", None
        name, brace = "", pos
    return name, brace


def _attach_owners(
    records: list[dict],
    owners: dict[int, tuple[str, int]],
    inline: list[tuple[int, int]],
) -> None:
    """Bind named registrations only to unique local definitions."""
    definitions = defaultdict(set)
    for name, declaration in owners.values():
        definitions[name].add(declaration)
    for start, stop in inline:
        for n in range(start, stop + 1):
            owners[n] = "", start
    for record in records:
        if "symbol" in record:
            locations = definitions[record["symbol"]]
            if len(locations) == 1:
                record["owner"] = next(iter(locations))
            continue
        owner = owners.get(record["line"])
        if "_js_body" in record:
            # Keep a nested function or subscription's own binding.
            body = record.pop("_js_body")
            if not owner or owner[1] <= body:
                continue
        if record.pop("_decorator", False) and not owner:
            owner = owners.get(record["end"] + 1)
        if owner:
            if owner[0]:
                record["symbol"] = owner[0]
            record["owner"] = owner[1]
            record["end"] = max(record["end"], owner[1])


def _python_assignments(tokens: list[str], lines: list[int], pairs: dict[int, int]) -> dict[int, str]:
    """Locate simple name assignments, skipping calls, defaults and annotation metadata."""
    targets = {}
    start = pos = 0
    while pos < len(tokens):
        if pos and (lines[pos] != lines[pos - 1] or tokens[pos - 1] == ";"):
            start = pos
        if tokens[pos] == ":" and keyword.iskeyword(tokens[start]):
            start = pos + 1  # A one-line function body or conditional suite.
        if (
            tokens[pos] == "=" and pos > start and tokens[pos + 1 : pos + 2] != ["="]
            and tokens[start].isidentifier() and not keyword.iskeyword(tokens[start])
        ):
            end = start + 1
            while end + 1 < pos and tokens[end] == "." and tokens[end + 1].isidentifier():
                end += 2
            if pos == end or tokens[end] == ":":
                targets[pos] = "".join(tokens[start:end])
        pos = pairs.get(pos, pos) + 1
    return targets


def extract_relations(path: str, text: str) -> list[dict]:
    """Return JSON-serializable, one-based literal contract occurrences."""
    ext = Path(path).suffix.lower()
    if (
        ext not in _EXTS
        or "(" not in text
        or ext != ".proto"
        and not _CONTRACT_HINT.search(text)
    ):
        return []
    text = text.removeprefix("\ufeff")
    tokens, lines, pairs = _lex(text, ext == ".py")
    if ext == ".proto":
        return _proto(tokens, lines, pairs)
    records = []
    pending = []  # Records still eligible for name or enclosing-function lookup.
    inline = []
    js_bodies = []  # Active token ranges, innermost registration last.
    js_handlers = []  # Each group starts with its route, followed by calls in its body.
    stubs = {}
    python_targets = None

    def assignment_target(eq: int) -> str:
        nonlocal python_targets
        if ext == ".py":
            if python_targets is None:
                python_targets = _python_assignments(tokens, lines, pairs)
            return python_targets.get(eq, "")
        pos = eq - 2 if tokens[eq - 1] == ":" else eq - 1
        return tokens[pos] if pos >= 0 and tokens[pos].isidentifier() else ""

    owners = None
    redact = None
    prefixes = {}
    class_prefix, class_end = "", -1
    clients = axios_prefixes(tokens, lines, pairs) if ext in _JS_EXTS and "baseURL" in tokens else {}
    wrappers = set()
    if ext in _JS_EXTS and "=>" in tokens:
        wrappers = _fetch_wrappers(tokens, lines, pairs)
    for i, name in enumerate(tokens):
        if stubs and name == "=" and i:
            target = assignment_target(i)
            stubs.pop((owners.get(lines[i]), target), None)
        if i + 1 not in pairs or tokens[i + 1] != "(" or not name.isidentifier():
            continue
        receiver = tokens[i - 2] if i >= 2 and tokens[i - 1] == "." else ""
        root = i - 2 if receiver else i
        decorated = root > 0 and tokens[root - 1] == "@"
        close = pairs[i + 1]
        service = _stub_service(name, receiver)
        if service and root >= 2 and tokens[root - 1] == "=":
            target = assignment_target(root - 1)
            if target:
                if owners is None:
                    owners = _functions(text, path, tokens, lines, pairs)
                stubs[owners.get(lines[i]), target] = service
        rpc_stub = None
        if stubs and receiver:
            start = root
            if ext == ".py":
                while start >= 2 and tokens[start - 1] == "." and tokens[start - 2].isidentifier():
                    start -= 2
            rpc_stub = stubs.get((owners.get(lines[i]), "".join(tokens[start:i - 1])))
        if name in _PREFIX_FIELDS and root >= 2 and tokens[root - 1] == "=":
            key = _PREFIX_FIELDS[name]
            fields = _without_empty_prefix(
                tokens[i + 2 : close], key, _EMPTY_PREFIXES[name]
            )
            value = _field(fields, key)
            prefixes[tokens[root - 2]] = None if value == "" else value or ""
            continue
        if name == "RequestMapping" and decorated:
            # A Spring class-level mapping changes all method paths inside its body.
            brace = _class_body(tokens, pairs, close + 1)
            if brace is not None:
                class_end = pairs.get(brace, brace)
                options = tokens[i + 2 : close]
                class_prefix = (
                    _literal(options) or _field(options, "path", "value") or None
                )
                continue
        args = None
        if name in wrappers and not receiver and tokens[i - 1 : i] != ["$"]:
            args = _args(tokens, pairs, i + 1)
            if len(args) == 2:
                name = "fetch"
        if not rpc_stub and name.lower() not in _CALLS and not name.endswith("Mapping"):
            continue
        if args is None:
            args = _args(tokens, pairs, i + 1)
        if not args and not rpc_stub:
            continue
        body = tokens[i + 2 : close]
        kind = "http"
        details = None
        if rpc_stub:
            kind = "rpc"
            method = name[0].upper() + name[1:] if ext in {".java", ".kt"} else name
            details = ("client", rpc_stub + "/" + method, "")
        elif name.lower() in _RPC_LITERAL:
            arg = args[1] if name == "Invoke" and len(args) > 1 else args[0]
            match = _RPC_PATH.fullmatch(_literal(arg))
            if match:
                kind = "rpc"
                details = ("client", match[1] + "/" + match[2], "")
        elif (
            name in ("GrpcMethod", "GrpcStreamMethod") and decorated and len(args) == 2
        ):
            key = _literal(args[0]) + "/" + _literal(args[1])
            if _RPC_PATH.fullmatch(key):
                kind = "rpc"
                details = ("server", key, "")
        elif name.lower() in _EVENTS or name.lower() == "send":
            kind = "event"
            details = _event(name, receiver, args, _event_options(tokens, pairs, i + 1, body, ext))
        else:
            prefix = class_prefix if i < class_end else prefixes.get(receiver, "")
            details = _http(name, receiver, decorated, args, body, prefix, ext, clients.get(receiver, ""))
        if not details:
            continue
        role, key, scope = details
        fields = {}
        if isinstance(scope, dict):
            fields = scope
            if len(fields) == 1:
                scope = next(iter(fields.values()))
            else:
                scope = ", ".join(f"{k}={v}" for k, v in fields.items() if v)
        if redact is None:
            redact = batch_redactor()
        if redact(key) != key or redact(scope) != scope:
            continue
        record = {"kind": kind, "role": role, "key": key, "line": lines[i], "end": lines[close]}
        record.update(fields)
        records.append(record)
        if decorated:
            record["_decorator"] = True
        if scope:
            record["scope"] = scope
        while js_bodies and i >= js_bodies[-1][1]:
            js_bodies.pop()
        if role in ("server", "subscriber") and not decorated and len(args) > 1:
            if (
                kind == "http"
                and role == "server"
                and ext in _JS_EXTS
                and len(args) > 2
                and _literal(args[0])
            ):
                symbol, brace = _js_route_handler(tokens, pairs, i + 2, args)
                if brace is not None or "{" in args[1]:
                    record["end"] = lines[i + 2]
                if brace is not None:
                    handler = [record]
                    js_handlers.append(handler)
                    js_bodies.append((brace, pairs[brace], handler))
                if not symbol:
                    # Neither inline nor unresolved routes belong to the setup function.
                    continue
                record["symbol"] = symbol
            elif "{" in args[1] and not (kind == "event" and ext == ".py"):
                record["end"] = lines[i + 2]
                inline.append((lines[i], lines[close]))
            elif len(args[1]) == 1 and args[1][0].isidentifier():
                record["symbol"] = args[1][0]
        elif js_bodies and role in ("client", "publisher") and not decorated:
            start, _, handler = js_bodies[-1]
            if i < start:
                continue  # A call in middleware, outside the final handler.
            record["_js_body"] = lines[start]
            handler.append(record)
        pending.append(record)
    if pending:
        if owners is None:
            owners = _functions(text, path, tokens, lines, pairs)
        _attach_owners(pending, owners, inline)
    if js_handlers:
        # Owners are line numbers. Do not combine registrations on the same
        # line, or reuse a line already identifying another function.
        used = Counter(r.get("owner") for r in records)
        used.update(group[0]["line"] for group in js_handlers)
        for group in js_handlers:
            line = group[0]["line"]
            if used[line] == 1:
                for row in group:
                    row.setdefault("owner", line)
    return records
