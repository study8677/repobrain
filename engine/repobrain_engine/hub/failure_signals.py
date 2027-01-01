"""Parse bounded test and review reports and link advisory drafts to corrective diffs."""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from io import StringIO
from pathlib import Path, PurePosixPath

from ._source_paths import is_test_path
from ._utils import redact_secrets
from .pitfalls.drafts import (
    DRAFTS_FILENAME,
    Row,
    _digest,
    _path,
    candidate_draft,
    capture,
    incident_fingerprint,
)
from .pitfalls.files import _workspace_root
from .pitfalls.models import MAX_SCAN_BYTES

__all__ = [
    "DRAFTS_FILENAME", "incident_fingerprint", "ingest_failure_signals",
    "parse_junit_xml", "parse_review_comments", "parse_test_failures",
]


def _bounded(text: str) -> str:
    if not isinstance(text, str) or len(text.encode()) > MAX_SCAN_BYTES:
        raise ValueError("Expected a text report within MAX_SCAN_BYTES.")
    return text


def _summary(text: str) -> str:
    if not isinstance(text, str):
        raise TypeError("Expected text in failure report.")
    return " ".join(redact_secrets(text).split())[:320]


_LOCATION = re.compile(r"""(?:^|[\s('"])([^\s()'"]+\.(?:py|[cm]?[jt]sx?|go|rs|java|cpp)):(\d+)\b""")
_PYTEST_FRAME = re.compile(r"(?m)^((?:[A-Za-z]:)?[^\s:][^:\n]*?\.py):(\d+):")
_ERROR = re.compile(r"\b([\w.]*(?:Error|Exception|Failure)|panic(?:ked)?|FAIL_ASSERTION)\b")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _failure(runner: str, test_id: str, details: str, *, file: str = "", line: int | None = None,
             error: str = "", status: str = "", include_legacy: bool = False, context: str = "") -> Row:
    # Pytest prints full paths at the start of traceback lines, including spaces.
    locations = list(_PYTEST_FRAME.finditer(details)) if runner == "pytest" else []
    if not locations:
        locations = list(_LOCATION.finditer(details))
    if locations:
        frame = next((loc for loc in locations if not is_test_path(loc[1])), locations[0])
        file, line = frame[1], int(frame[2])
    found = _ERROR.search(details)
    error = error or (found[1] if found else "TestFailure")
    reason = next((s for s in details.splitlines() if error in s), details.partition("\n")[0])
    reason = re.sub(r"0x[\da-fA-F]+|\b\d+(?:\.\d+)?(?:ms|s)\b", "#", reason)
    test_id, error, file = _summary(test_id), _summary(error), _path(file)
    if not test_id:
        raise ValueError("Missing failing test id.")
    base_fingerprint = _digest(test_id, error, file, _summary(reason))[:24]
    identity = (runner, context, test_id) if context else test_id
    if context:
        base_fingerprint = _digest(identity, error, file, _summary(reason))[:24]
    fingerprint = _digest(identity, error, file, _summary(reason), status)[:24] if status else base_fingerprint
    row = {"source_kind": "test_failure", "runner": runner, "test_id": test_id, "file": file, "line": line,
           "error_type": error, "failure_fingerprint": fingerprint}
    if status and include_legacy:
        row["_legacy_fingerprint"] = base_fingerprint
    return row


def _junit_failures(report: str) -> Iterable[tuple[ET.Element, ET.Element]]:
    # Snapshot the totals at each suite boundary so nested cases count once per ancestor.
    totals = {"failures": 0, "errors": 0}
    suites = []
    for event, node in ET.iterparse(StringIO(report), events=("start", "end")):
        tag = node.tag.split("}")[-1]
        if tag in {"testsuite", "testsuites"}:
            if event == "start":
                suites.append(totals.copy())
                continue
            for field, before in suites.pop().items():
                declared = node.get(field)
                found = totals[field] - before
                if declared is not None and (not declared.isdecimal() or int(declared) != found):
                    raise ValueError(f"JUnit {field} count does not match testcase details (found {found}).")
        elif not suites:
            raise ValueError("Expected JUnit test suite.")
        elif tag == "testcase" and event == "end":
            outcomes = set()
            for child in node:
                kind = child.tag.split("}")[-1]
                if kind in {"failure", "error"}:
                    outcomes.add(kind)
                    yield node, child
            for kind in outcomes:
                totals[kind + "s"] += 1


def parse_junit_xml(report: str) -> list[Row]:
    """Read only failures/errors, ignoring system output, skipped and passing cases."""
    if re.search(r"<!DOCTYPE|<!ENTITY", _bounded(report), re.IGNORECASE):
        raise ValueError("DTD and entity declarations aren't supported in JUnit.")
    rows = []
    try:
        for case, child in _junit_failures(report):
            name = case.get("name")
            if not name:
                raise ValueError("Missing JUnit test name.")
            test_id = "::".join(filter(None, [case.get("classname"), name]))
            details = child.get("message", "") + "\n" + (child.text or "")
            rows.append(_failure("junit", test_id, details, file=case.get("file", ""),
                                 line=int(case.get("line")) if "line" in case.attrib else None,
                                 error=child.get("type", "")))
    except ET.ParseError as exc:
        raise ValueError(f"Malformed JUnit XML: {exc}") from exc
    return rows


_HEADER = re.compile(
    r"(?m)^[ \t]*(?:(?P<pytest>FAILED|ERROR) +(?=\S.*?\.py(?:::| - |$))"
    r"|(?P<go>--- FAIL:) +|(?P<jest>●) +|(?P<js>FAIL) +"
    r"|(?P<cargo>---- )(?=.+ stdout ----)|(?P<rust>test )(?=.+ \.\.\. FAILED$))(?P<title>.+)$"
)
_GO_PACKAGE = re.compile(r"(?m)^FAIL\t(\S+)")


# Long titles leave a single underscore on each side. "_ _ _" separates frames inside one trace.
_TRACE_HEADING = re.compile(r"(?m)^_+ (?!_ )(.+?) _+$")
_REPORT_SECTION = re.compile(r"(?m)^={3,} \S")
_PYTEST_PHASE = re.compile(r"^ERROR at (?:setup|teardown) of ")


def _pytest_module(test_id: str) -> str:
    """The test file with "/", as pytest prints backslashes on Windows."""
    return test_id.partition("::")[0].replace("\\", "/")


def _pytest_name(test_id: str) -> str:
    """The name in a traceback heading: the node ID without its file. Parameters stay as written."""
    name, bracket, params = test_id.partition("::")[2].partition("[")
    return name.replace("::", ".") + bracket + params


def _pytest_id(title: str, names: set[str]) -> str:
    """Split the node ID from the reason. Both can contain " - " and brackets."""
    separator = title.find(" - ", title.index(".py"))
    plain = title if separator < 0 else title[:separator]
    file, _, test = plain.partition("::")
    start = plain.find("[", len(file))
    if start < 0:
        return plain
    ends = [m.end() for m in re.finditer(r"\](?= - |$)", title) if m.end() > start]
    # A heading states the exact name.
    prefix = test.partition("[")[0].replace("::", ".")
    longest = max(map(len, names), default=0) - len(prefix)
    known = [end for end in ends if end - start <= longest and prefix + title[start:end] in names]
    if known:
        return title[:known[-1]]
    # Without one, prefer the end that closes every bracket of the ID.
    depth, boundaries = 0, set(ends)
    for bracket in re.finditer(r"[\[\]]", title[start:]):
        depth += 1 if bracket[0] == "[" else -1
        if depth <= 0 and start + bracket.end() in boundaries:
            return title[:start + bracket.end()]
    return title[:ends[0]] if ends else plain


def _traces_by_module(traces: list[str], files: set[str]) -> Row:
    """Link traces under one heading to test modules. Leave out a trace that doesn't show whose it is."""
    if len(traces) == len(files) == 1:
        return dict(zip(files, traces))
    owned = {}
    for trace in traces:
        named = files.intersection(frame[1].replace("\\", "/") for frame in _PYTEST_FRAME.finditer(trace))
        if len(named) == 1:
            owned[named.pop()] = trace
    return owned


def parse_test_failures(output: str) -> list[Row]:
    """Parse local pytest summaries, Jest/Vitest, Go, Cargo or JUnit output."""
    return _parse_test_failures(output, include_legacy=False)


def _parse_test_failures(output: str, *, include_legacy: bool) -> list[Row]:
    text = _ANSI.sub("", _bounded(output)).replace("\r", "")
    if text.lstrip().startswith("<"):
        return parse_junit_xml(text)
    parts = _TRACE_HEADING.split(text)
    sections: dict[str, list[str]] = {}
    for name, body in zip(parts[1::2], parts[2::2]):
        sections.setdefault(name, []).append(_REPORT_SECTION.split(body, maxsplit=1)[0])
    names = {_PYTEST_PHASE.sub("", name) for name in sections}
    headers = list(_HEADER.finditer(text))
    pytest_ids = {i: _pytest_id(header["title"].strip(), names)
                  for i, header in enumerate(headers) if header["pytest"]}
    files: dict[str, set[str]] = {}
    for i, test_id in pytest_ids.items():
        if headers[i]["pytest"] == "FAILED":
            files.setdefault(_pytest_name(test_id), set()).add(_pytest_module(test_id))
    traces = {name: _traces_by_module(sections[name], modules)
              for name, modules in files.items() if name in sections}
    rows = {}
    suite = ""
    # Go prints the package after all of its failed tests.
    packages = _GO_PACKAGE.finditer(text)
    package = next(packages, None)
    for i, header in enumerate(headers):
        title = header["title"].strip()
        details = text[header.end():headers[i + 1].start() if i + 1 < len(headers) else len(text)].strip()
        file = ""
        context = ""
        if header["pytest"]:
            kind = "pytest"
            if header["pytest"] == "ERROR":
                context = "ERROR"
            reason = title[len(pytest_ids[i]):].removeprefix(" - ")
            title = pytest_ids[i]
            file = _pytest_module(title)
            # An ERROR is a setup or teardown failure. The trace under the plain name isn't its own.
            trace = (traces.get(_pytest_name(title), {}).get(file, "")
                     if header["pytest"] == "FAILED" else "")
            if not trace and i == 0 and not sections and len(headers) == 1:
                trace = text[:header.start()]
            details = reason + "\n" + trace
        elif header["go"]:
            kind = "go"
            title = title.split()[0]
            while package and package.start() < header.start():
                package = next(packages, None)
            if package:
                context = _summary(package[1])
        elif header["rust"] or header["cargo"]:
            kind = "cargo"
            title = title.removesuffix(" ... FAILED").removesuffix(" stdout ----")
        elif header["js"]:
            suite, _, label = title.partition(" ")
            if not label.strip() or label.startswith("("):
                continue
            kind, file, title = "vitest", suite, label.strip().removeprefix("> ")
        else:
            kind, file = "jest", suite
        pytest_status = header["pytest"] or ""
        # Keep existing single-failure FAILED fingerprints unchanged; salt ERROR
        # so a teardown/setup error with the same node ID and reason gets its own identity.
        status_tag = pytest_status if pytest_status == "ERROR" else ""
        row = _failure(kind, title, details, file=file, status=status_tag, include_legacy=include_legacy,
                       context=context if kind == "go" else "")
        if include_legacy and pytest_status:
            row["_summary_status"] = pytest_status
        key = (kind, title, row["file"] if kind == "go" else file, pytest_status, context)
        if key not in rows or row["line"] is not None:
            rows[key] = row
    return list(rows.values())


_ACTION = re.compile(
    r"\b(?:avoid|replace|use|remove|change|prefer|fix|must|should|need(?:s)? to|ensure|check|"
    r"validate|handle|guard|prevent|reject|escape|sanitize|don't|do not|breaks?|fails?|"
    r"incorrect|leaks?|crashes?|instead|missing|add|return|throw|unsafe)\b|```suggestion", re.IGNORECASE,
)
_NOISE = re.compile(r"^(?:\W*)(?:nit(?:pick)?s?|lgtm|looks good|great|nice|thanks|minor|style)\b", re.IGNORECASE)


def parse_review_comments(report: str | Row | list[Row]) -> list[Row]:
    """Extract actionable GitHub review comments with file locations."""
    payload = json.loads(_bounded(report)) if isinstance(report, str) else report
    if isinstance(payload, dict):
        payload = payload.get("comments", [payload])
    if not isinstance(payload, list):
        raise TypeError("Expected a review comment or list.")
    _bounded(json.dumps(payload))
    rows = []
    for comment in payload:
        if not isinstance(comment, dict) or not isinstance(comment.get("body"), str):
            raise TypeError("Expected a review comment with a body.")
        body = _summary(comment["body"])
        user = comment.get("user") or {}
        if not isinstance(user, dict):
            raise TypeError("Expected a review author object.")
        if (_NOISE.search(body) or not _ACTION.search(body) or comment.get("outdated")
                or user.get("type") == "Bot"):
            continue
        file = _path(comment.get("path", ""))
        link = _summary(comment.get("html_url") or comment.get("url") or "")
        identifier = _summary(str(comment.get("id") or link))
        if (not identifier or not file or ".." in PurePosixPath(file).parts or file.startswith("/")
                or ":" in file or not file.isprintable()):
            raise ValueError("Expected an anchored review comment with id or permalink.")
        line = comment.get("line") or comment.get("original_line")
        if line is not None and (type(line) is not int or line <= 0):
            raise ValueError("Invalid review line.")
        rows.append({
            "source_kind": "pr_review", "comment_id": identifier, "permalink": link, "file": file,
            "line": line, "guidance": body, "hunk_context": redact_secrets(comment.get("diff_hunk") or "")[-600:],
            "commit_sha": _summary(comment.get("commit_id") or ""),
        })
    return rows


def ingest_failure_signals(workspace: Path | str, *, test_output: str = "", source_id: str = "",
                           review_comments: str | Row | list[Row] | None = None,
                           from_diff: str | None = None, from_commit: str | None = None,
                           dry_run: bool = True) -> list[Row]:
    """Preview by default. Link by changed file and span, without inferring trust from prose."""
    drafts = []
    legacy_ids: dict[str, str] = {}
    for signal in _parse_test_failures(test_output, include_legacy=True):
        legacy_fp = signal.pop("_legacy_fingerprint", None)
        summary_status = signal.pop("_summary_status", None)
        target = signal["failure_fingerprint"]
        src = _summary(source_id) or target
        extra = {"summary_status": summary_status} if summary_status is not None else {}
        draft = candidate_draft(signal.pop("source_kind"), src, target,
                                scope=[signal["file"]], **signal, **extra)
        if legacy_fp and legacy_fp != target:
            legacy_src = _summary(source_id) or legacy_fp
            legacy_ids[draft["id"]] = f"incident-{incident_fingerprint('test_failure', [signal['file']], legacy_fp, legacy_src)}"
        drafts.append(draft)
    if review_comments is not None:
        for signal in parse_review_comments(review_comments):
            drafts.append(candidate_draft(signal.pop("source_kind"), signal["comment_id"], signal["guidance"],
                                          scope=[signal["file"]], **signal))
    if from_diff is not None or from_commit is not None:
        from .pitfall_extraction import diff_candidate

        correction = diff_candidate(workspace, from_diff=from_diff, from_commit=from_commit)
        start, end = correction["bad_span"]
        correction["related_incidents"] = sorted({
            d["id"] for d in drafts if d["scope"] == correction["scope"]
            and d["line"] is not None and start <= d["line"] <= end
        })
        drafts.append(correction)
    return capture(_workspace_root(workspace), drafts, dry_run, legacy_ids=legacy_ids)[0]
