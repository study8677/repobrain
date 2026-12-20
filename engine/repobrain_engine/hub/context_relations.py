"""Static, local contract evidence. A link is never a claim about runtime delivery.

Extraction is per file, so cached records contain neither repository identity nor
absolute paths. The caller attaches repo and path before linking by record index.
Only complete literal arguments are considered. There is no expression evaluation.
"""

from __future__ import annotations

import ast
import re
from collections import Counter, defaultdict, deque
from pathlib import Path
from urllib.parse import urlsplit

from repobrain_engine.hub._utils import redact_secrets


_EXTS = {
    ".py",
    ".js",
    ".jsx",
    ".ts",
    ".tsx",
    ".mjs",
    ".cjs",
    ".mts",
    ".go",
    ".java",
    ".kt",
    ".kts",
    ".proto",
}
_VERBS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}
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
    re.I,
)
_JS_EXTS = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts"}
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


def _field(tokens: list[str], *keys: str) -> str | None:
    """Inspect outer arguments or a flat options object, never nested payloads.

    None means absent. Empty string means dynamic or conflicting.
    """
    if tokens[:1] == ["{"] and tokens[-1:] == ["}"]:
        tokens = tokens[1:-1]
    depth = 0
    value = None
    for i, t in enumerate(tokens):
        if t in ("(", "[", "{"):
            depth += 1
        elif t in (")", "]", "}"):
            depth -= 1
        if depth or i and tokens[i - 1] != ",":
            continue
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
            if tokens[j + 2 : j + 3] not in (["]"], ["}"]):
                return ""
            j += 1
        if j + 1 < len(tokens) and tokens[j + 1] not in (",", "}", "]"):
            return ""
        value = _literal(tokens[j : j + 1])
    return value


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


def _args(tokens: list[str], pairs: dict[int, int], start: int) -> list[list[str]]:
    """Split outer arguments, jumping over nested calls and object literals."""
    args = []
    pos = first = start + 1
    stop = pairs[start]
    while pos < stop:
        if tokens[pos] == ",":
            args.append(tokens[first:pos])
            first = pos + 1
        pos = pairs.get(pos, pos) + 1
    if first < stop:
        args.append(tokens[first:stop])
    return args


def _functions(
    text: str, python: bool, tokens: list[str], lines: list[int], pairs: dict[int, int]
) -> dict[int, tuple[str, int]]:
    """Name the enclosing handler, including its decorators where possible."""
    spans = []
    if python:
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            # A mid-edit file still has literal call sites, but no reliable owner.
            return {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                start = min(
                    (d.lineno for d in node.decorator_list), default=node.lineno
                )
                spans.append(
                    (start, node.end_lineno or node.lineno, node.name, node.lineno)
                )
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
        after = tokens[j + 1 : j + 4]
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


def _http(
    name: str,
    receiver: str,
    decorated: bool,
    args: list[list[str]],
    body: list[str],
    prefix: str | None,
) -> tuple[str, str, str] | None:
    method = name.upper()
    owner = receiver.lower()
    url = _literal(args[0])
    role = "client"
    if name == "fetch":
        if len(args) == 1:
            method = "GET"
        elif args[1][:1] == ["{"] and args[1][-1:] == ["}"]:
            explicit = _field(args[1], "method")
            method = (explicit if explicit is not None else "GET").upper()
        else:
            return None
    elif name == "route" and decorated:
        role = "server"
        verbs = _field(body, "methods")
        method = (verbs if verbs is not None else "GET").upper()
    elif name.endswith("Mapping") and decorated:
        role, method = "server", name[:-7].upper()
        url = url or _field(body, "value", "path") or ""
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
    elif name == "HandleFunc" and " " in url:
        role = "server"
        method, url = url.split(" ", 1)
    elif name == "axios" or name == "request" and not url:
        method = (_field(body, "method") or "").upper()
        url = _field(body, "url") or ""
    elif name in {"request", "NewRequest", "NewRequestWithContext"}:
        offset = int(name == "NewRequestWithContext")
        if len(args) < offset + 2:
            return None
        method = _literal(args[offset]).upper()
        url = _literal(args[offset + 1])
    elif method in _VERBS:
        if decorated or owner in {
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
    else:
        return None
    if role == "server" and prefix is None:
        return None
    if role == "server" and prefix and url:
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


def _event(
    name: str, receiver: str, args: list[list[str]], body: list[str]
) -> tuple[str, str, str] | None:
    lower = name.lower()
    role = _EVENTS.get(lower)
    if lower == "send" and re.search(
        r"producer|kafka|queue|broker|bus|pubsub", receiver, re.I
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
    scope = _field(body, "namespace", "cluster", "broker") or ""
    if "://" in scope:
        try:
            parts = urlsplit(scope)
        except ValueError:
            return None
        if not parts.netloc or "@" in parts.netloc:
            return None
        scope = parts.scheme + "://" + parts.netloc.lower() + parts.path
    elif re.search(r"[@/?\s]", scope):
        scope = ""
    return role, topic, scope


def _stub_service(name: str, receiver: str) -> str:
    """Only explicit generated stub bindings, never a guess from a variable name."""
    if name.endswith("Stub") and name != "Stub":
        if receiver.endswith("Grpc"):
            return receiver[:-4]
        return name[:-4]
    if name.startswith("New") and name.endswith("Client"):
        return name[3:-6]
    return ""


def _proto(tokens: list[str], lines: list[int], pairs: dict[int, int]) -> list[dict]:
    package = ""
    records = []
    for i, word in enumerate(tokens):
        if word == "package":
            end = i + 1
            while end < len(tokens) and tokens[end] != ";":
                end += 1
            package = "".join(tokens[i + 1 : end])
        elif word == "service" and i + 2 in pairs and tokens[i + 2] == "{":
            service = f"{package}.{tokens[i + 1]}" if package else tokens[i + 1]
            for j in range(i + 3, pairs[i + 2] - 1):
                if tokens[j] == "rpc" and tokens[j + 2] == "(":
                    key = service + "/" + tokens[j + 1]
                    if _RPC_PATH.fullmatch(key):
                        records.append(
                            dict(
                                kind="rpc",
                                role="server",
                                key=key,
                                line=lines[j],
                                end=lines[pairs.get(j + 2, j + 2)],
                                # Same method names on distinct services must not
                                # be treated as two outputs of the same handler.
                                symbol=f"{service}.{tokens[j + 1]}",
                                declaration=True,
                            )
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
    tokens, lines, pairs = _lex(text, ext == ".py")
    if ext == ".proto":
        return _proto(tokens, lines, pairs)
    records = []
    pending = []  # Records still eligible for name or enclosing-function lookup.
    inline = []
    js_bodies = []  # Active token ranges, innermost registration last.
    js_handlers = []  # Each group starts with its route, followed by calls in its body.
    stubs = {}
    owners = None
    prefixes = {}
    class_prefix, class_end = "", -1
    wrappers = set()
    if ext in _JS_EXTS and "=>" in tokens:
        wrappers = _fetch_wrappers(tokens, lines, pairs)
    for i, name in enumerate(tokens):
        if owners is not None and name == "=" and i and tokens[i - 1].isidentifier():
            stubs.pop((owners.get(lines[i]), tokens[i - 1]), None)
        if i + 1 not in pairs or tokens[i + 1] != "(" or not name.isidentifier():
            continue
        receiver = tokens[i - 2] if i >= 2 and tokens[i - 1] == "." else ""
        root = i - 2 if receiver else i
        decorated = root > 0 and tokens[root - 1] == "@"
        close = pairs[i + 1]
        service = _stub_service(name, receiver)
        if service and root >= 2 and tokens[root - 1] == "=":
            assigned = root - 3 if tokens[root - 2] == ":" else root - 2
            if assigned >= 0 and tokens[assigned].isidentifier():
                if owners is None:
                    owners = _functions(text, ext == ".py", tokens, lines, pairs)
                stubs[owners.get(lines[i]), tokens[assigned]] = service
        rpc_stub = (
            stubs.get((owners.get(lines[i]), receiver)) if owners is not None else None
        )
        if name == "APIRouter" and root >= 2 and tokens[root - 1] == "=":
            value = _field(tokens[i + 2 : close], "prefix")
            prefixes[tokens[root - 2]] = None if value == "" else value or ""
            continue
        if name == "RequestMapping" and decorated:
            # A Spring class-level mapping changes all method paths inside its body.
            following = tokens[close + 1 : close + 10]
            if "class" in following and "{" in following:
                brace = close + 1 + following.index("{")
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
            details = _event(name, receiver, args, body)
        else:
            prefix = class_prefix if i < class_end else prefixes.get(receiver, "")
            details = _http(name, receiver, decorated, args, body, prefix)
        if not details:
            continue
        role, key, scope = details
        if redact_secrets(key) != key or redact_secrets(scope) != scope:
            continue
        record = dict(kind=kind, role=role, key=key, line=lines[i], end=lines[close])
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
            elif "{" in args[1]:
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
            owners = _functions(text, ext == ".py", tokens, lines, pairs)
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


def _group_key(row: dict) -> tuple[str, str]:
    key = row["key"]
    if row["kind"] == "rpc":
        key = key.rsplit(".", 1)[-1]
    return row["kind"], key


def _same_domain(source: dict, target: dict) -> bool:
    if (
        source.get("scope")
        and target.get("scope")
        and source["scope"] != target["scope"]
    ):
        return False
    if source["kind"] == "rpc" and "." in source["key"] and "." in target["key"]:
        return source["key"] == target["key"]
    return True


def _link(records: list[dict], i: int, j: int, count: int) -> dict:
    source, target = records[i], records[j]
    kind = source["kind"]
    qualified = (
        kind == "rpc" and "." in source["key"] and source["key"] == target["key"]
    )
    if count > 1:
        confidence = "ambiguous"
        reason = f"{count} possible targets for this {kind} contract"
    elif qualified or source.get("scope") and target.get("scope"):
        confidence = "matched"
        reason = "Matching static contract and scope"
    else:
        confidence = "candidate"
        reason = {
            "http": "Same method and path; service routing unverified",
            "rpc": "Same service and method; RPC package unverified",
            "event": "Same topic; broker and payload schema unverified",
        }[kind]
    if target.get("declaration"):
        reason += " (declaration only)"
    return dict(
        source=i,
        target=j,
        kind=kind,
        key=target["key"],
        confidence=confidence,
        reason=reason,
    )


def scoped_links(
    records: list[dict], seeds: list[int], *, max_hops: int = 2, limit: int = 512
) -> tuple[list[dict], bool]:
    """Follow only reachable contracts. Keep indices relative to the original input.

    The bound applies to emitted links, never to the ambiguity test. For a query
    starting at a subscriber, count all compatible destinations of each publisher,
    including subscribers outside the current frontier.
    """
    if max_hops < 0 or limit < 0 or any(not 0 <= i < len(records) for i in seeds):
        raise ValueError("Invalid relation seed, hop limit or result limit")
    if not seeds or not max_hops:
        return [], False

    clients = defaultdict(list)
    targets = defaultdict(list)
    owners = defaultdict(list)
    for i, row in enumerate(records):
        side = clients if row["role"] in {"client", "publisher"} else targets
        side[_group_key(row)].append(i)
        owner = row.get("owner") or row.get("symbol")
        if owner:
            owners[row["repo"], row["path"], owner].append(i)

    # Reuse cardinality across all call sites of one contract. Same-file
    # matches are excluded individually without rescanning the target bucket.
    counts = {}
    visited = set()
    edges = {}
    frontier = dict.fromkeys(seeds)
    for _ in range(max_hops):
        if not frontier:
            break
        group = frontier.copy()
        for i in frontier:
            row = records[i]
            owner = row.get("owner") or row.get("symbol")
            if owner:
                group.update(
                    dict.fromkeys(owners.pop((row["repo"], row["path"], owner), ()))
                )
        frontier = {}
        visited.update(group)
        for current in group:
            row = records[current]
            forward = row["role"] in {"client", "publisher"}
            bucket = _group_key(row)
            for other in (targets if forward else clients)[bucket]:
                i, j = (current, other) if forward else (other, current)
                if (i, j) in edges:
                    continue
                source, target = records[i], records[j]
                location = source["repo"], source["path"]
                if location == (target["repo"], target["path"]) or not _same_domain(
                    source, target
                ):
                    continue
                if len(edges) >= limit:
                    return list(edges.values()), True
                signature = source["kind"], source["key"], source.get("scope")
                if signature not in counts:
                    files = Counter(
                        (records[k]["repo"], records[k]["path"])
                        for k in targets[bucket]
                        if _same_domain(source, records[k])
                    )
                    counts[signature] = sum(files.values()), files
                total, files = counts[signature]
                edges[i, j] = _link(records, i, j, total - files[location])
                if other not in visited:
                    frontier[other] = None
    return list(edges.values()), False


def link_relations(records: list[dict]) -> list[dict]:
    """Return the full join when explicitly requested, preserving input order."""
    sources = [
        i for i, row in enumerate(records) if row["role"] in {"client", "publisher"}
    ]
    links, _ = scoped_links(records, sources, max_hops=1, limit=len(records) ** 2)
    return links


def impact_relations(
    records: list[dict], links: list[dict], seeds: list[int], *, max_hops: int = 2
) -> list[dict]:
    """Trace contract consumers. A handler's own output may carry an impact onward."""
    if max_hops < 0 or any(not 0 <= s < len(records) for s in seeds):
        raise ValueError("Invalid impact seed or hop limit")
    owners = defaultdict(list)
    outgoing = defaultdict(list)
    for i, row in enumerate(records):
        owner = row.get("owner") or row.get("symbol")
        if owner:
            owners[row["repo"], row["path"], owner].append(i)
    for link in links:
        src, dst = link["source"], link["target"]
        if link["kind"] != "event":
            src, dst = dst, src
        outgoing[src].append((dst, link))
    queue = deque((i, 0, "matched") for i in seeds)
    # A literal topic can select *both* endpoints. Its direct consumers are
    # still impacts, even though those seeds must not be enqueued a second time.
    initial = set(seeds)
    scheduled = initial.copy()
    reported = set()
    results = []
    levels = ["matched", "candidate", "ambiguous"]
    while queue:
        i, hops, prior = queue.popleft()
        if hops >= max_hops:
            continue
        row = records[i]
        owner = row.get("owner") or row.get("symbol")
        # FIFO visits every owner at its shallowest reachable depth. Avoid
        # traversing the same handler once per matching contract in that body.
        peers = owners.pop((row["repo"], row["path"], owner), ()) if owner else [i]
        for peer in peers:
            for dst, edge in outgoing[peer]:
                if dst in reported or (hops > 0 and dst in scheduled):
                    continue
                reported.add(dst)
                confidence = max((prior, edge["confidence"]), key=levels.index)
                if peer != i and peer not in initial and confidence == "matched":
                    confidence = "candidate"
                results.append(
                    dict(
                        index=dst,
                        hops=hops + 1,
                        via=peer,
                        confidence=confidence,
                        reason=edge["reason"],
                    )
                )
                if dst not in scheduled:
                    scheduled.add(dst)
                    queue.append((dst, hops + 1, confidence))
    return results
