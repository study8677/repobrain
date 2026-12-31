"""Local, opt-in failure reports and review-only candidates.

Reports are untrusted observations. Only a corrective diff supplies executable
evidence. An approval always replays its matcher on the original Git blobs.
"""
from __future__ import annotations

import json
import re
import tokenize
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable
from hashlib import sha256
from io import StringIO
from pathlib import Path, PurePosixPath
from subprocess import TimeoutExpired
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from . import living_knowledge as lk
from ._guardrail_matchers import Source
from ._source_paths import is_test_path
from ._utils import redact_secrets, run_git
from .storage import atomic_write_text

DRAFTS_FILENAME = "pitfall_drafts.jsonl"
Row = dict[str, Any]


def _bounded(text: str) -> str:
    if not isinstance(text, str) or len(text.encode()) > lk.MAX_SCAN_BYTES:
        raise ValueError("Expected a text report within MAX_SCAN_BYTES.")
    return text


def _summary(text: str) -> str:
    if not isinstance(text, str):
        raise TypeError("Expected text in failure report.")
    return " ".join(redact_secrets(text).split())[:320]


def _digest(*fields: object) -> str:
    return sha256(json.dumps(fields, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _path(name: str) -> str:
    if not isinstance(name, str):
        raise TypeError("Expected a file path.")
    return PurePosixPath(redact_secrets(name).replace("\\", "/")).as_posix() if name else ""


def incident_fingerprint(source_kind: str, scope: Iterable[str] | str, target: str, source_id: str) -> str:
    paths = [scope] if isinstance(scope, str) else scope
    return _digest(source_kind.strip().lower(), sorted({_path(path) for path in paths}),
                   " ".join(target.split()), source_id.strip())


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
    """Extract actionable GitHub review comments, never treating prose as a matcher."""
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


def candidate_draft(source_kind: str, source_id: str, target: str, **fields: Any) -> Row:
    fingerprint = incident_fingerprint(source_kind, fields["scope"], target, source_id)
    return {**fields, "source_kind": source_kind, "source_id": source_id,
            "id": f"incident-{fingerprint}", "incident_id": f"incident-{fingerprint}",
            "incident_fingerprint": fingerprint, "occurrence_count": 1, "status": "candidate_draft",
            "authority": "auto_captured", "enforcement": "advisory_only"}


class _Draft(BaseModel):
    id: str
    incident_id: str
    incident_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_id: str = Field(min_length=1)
    source_kind: str
    scope: list[str] = Field(min_length=1, max_length=1)
    occurrence_count: int = Field(ge=1)
    status: Literal["candidate_draft", "approved"]
    authority: Literal["auto_captured", "human_approved"]
    enforcement: Literal["advisory_only", "blocking"]


class _TestFailure(_Draft):
    runner: str
    test_id: str = Field(min_length=1)
    file: str
    line: int | None
    error_type: str
    failure_fingerprint: str
    # Older pytest records predate the FAILED/ERROR distinction.
    summary_status: Literal["FAILED", "ERROR"] | None = None


class _Review(_Draft):
    comment_id: str = Field(min_length=1)
    permalink: str
    file: str
    line: int | None
    guidance: str
    hunk_context: str
    commit_sha: str


class _Replay(BaseModel):
    verified: bool
    bad_hits: list[int]
    good_hits: list[int]
    control_hits: list[list[int]]
    normalized_sha256: str
    evidence: str


class _Correction(_Draft):
    commit: str | None
    bad_blob: str
    good_blob: str
    bad_span: list[int] = Field(min_length=2, max_length=2)
    title: str
    prevention_rule: str
    symptom: str
    anchors: list[dict[str, str]]
    changes: list[dict[str, str | int]]
    signals: list[str]
    specificity: int
    confidence: int
    kind: str
    candidate_matcher: Literal["regex", "ast_call"]
    candidate_forbidden_call: str | None
    candidate_forbidden_regex: str
    related_incidents: list[str] = Field(default_factory=list)
    replay: _Replay | None = None
    approver: str | None = None


def _validate_draft(row: Row) -> None:
    """Validate without rewriting legacy or additional fields on a duplicate."""
    kind = row.get("source_kind")
    if kind == "test_failure":
        schema = _TestFailure
    elif kind == "pr_review":
        schema = _Review
    elif kind in ("staged", "working", "commit"):
        schema = _Correction
    else:
        raise ValueError("Missing or invalid source_kind.")
    try:
        draft = schema.model_validate(row, strict=True)
    except ValidationError as exc:
        error = exc.errors(include_input=False)[0]
        field = ".".join(map(str, error["loc"]))
        raise ValueError(f"Invalid draft {field}: {error['msg']}") from None
    if draft.id != draft.incident_id or draft.id != f"incident-{draft.incident_fingerprint}":
        raise ValueError("Inconsistent draft id.")
    if "replay" in row and row["replay"] is None:
        raise ValueError("Invalid draft replay.")
    if draft.status == "approved":
        if (not isinstance(draft, _Correction) or not draft.approver or not draft.replay
                or not draft.replay.verified or draft.authority != "human_approved"
                or draft.enforcement != "blocking"):
            raise ValueError("Invalid approved draft.")
    elif draft.authority != "auto_captured" or draft.enforcement != "advisory_only":
        raise ValueError("Invalid candidate authority or enforcement.")


def _read(root: Path) -> dict[str, Row]:
    rows = {}
    for number, line in enumerate(lk._control_text(root, DRAFTS_FILENAME).split("\n"), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                raise TypeError("Expected a draft with a string id.")
            _validate_draft(row)
            if row["id"] in rows:
                raise ValueError("Duplicate draft id.")
            rows[row["id"]] = row
        except (TypeError, ValueError) as exc:
            raise lk.LivingKnowledgeError(f"{DRAFTS_FILENAME}:{number}: {exc}") from None
    return rows


def _write(root: Path, rows: dict[str, Row]) -> None:
    content = "".join(json.dumps(d, ensure_ascii=False, sort_keys=True) + "\n" for d in rows.values())
    content = lk._checked_content(content, DRAFTS_FILENAME)
    path = lk._safe_control_path(root, DRAFTS_FILENAME)
    lk._check_cancellation(committing=True)
    atomic_write_text(path, content, newline="")


def _capture(root: Path, drafts: list[Row], dry_run: bool,
             legacy_ids: dict[str, str] | None = None) -> tuple[list[Row], int]:
    """Compare and insert under the same OS lock. Never refresh a duplicate's baseline."""
    batch_ids = {draft["id"] for draft in drafts}
    legacy_ids = legacy_ids or {}

    def insert() -> tuple[list[Row], int]:
        rows = _read(root)
        size = len(rows)
        selected = {}
        links_changed = False
        for draft in drafts:
            key = draft["id"]
            # Compatibility policy for pre-upgrade standalone pytest ERROR drafts:
            # only untagged historical records (no summary_status) are ambiguous.
            # If a standalone ERROR matches such an untagged record that no FAILED
            # entry in this batch claims, reuse it untouched rather than silently
            # reclassifying it or creating a duplicate draft. Newly captured FAILED
            # drafts carry summary_status="FAILED" and are never aliased by ERROR.
            legacy_key = legacy_ids.get(key)
            legacy_row = rows.get(legacy_key) if legacy_key else None
            if (legacy_row is not None
                    and "summary_status" not in legacy_row
                    and key not in rows
                    and legacy_key not in batch_ids):
                selected[legacy_key] = legacy_row
                continue
            stored = rows.setdefault(key, draft)
            if draft.get("related_incidents"):
                previous = stored.get("related_incidents", [])
                merged = sorted(set(previous).union(draft["related_incidents"]))
                if merged != previous:
                    stored["related_incidents"] = merged
                    links_changed = True
            selected[key] = stored
        if not dry_run and (len(rows) > size or links_changed):
            _write(root, rows)
        return list(selected.values()), 0 if dry_run else len(rows) - size

    return lk._record_operation(root, dry_run, insert) if drafts else ([], 0)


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
    return _capture(lk._workspace_root(workspace), drafts, dry_run, legacy_ids=legacy_ids)[0]


def read_blob(root: Path, spec: str) -> bytes:
    """Read bytes directly from the selected object, including :./path in the index."""
    try:
        size = run_git(["cat-file", "-s", spec], cwd=root)
        if size.returncode:
            raise RuntimeError(redact_secrets(size.stderr.strip() or "Cannot size Git blob."))
        if int(size.stdout) > lk.MAX_SCAN_BYTES:
            raise ValueError("Git blob exceeds MAX_SCAN_BYTES.")
        blob = run_git(["show", "--no-textconv", spec], cwd=root, binary=True)
    except TimeoutExpired:
        raise RuntimeError("Git blob read timed out.") from None
    if blob.returncode:
        raise RuntimeError(redact_secrets(blob.stderr.decode("utf-8", errors="replace").strip()))
    if len(blob.stdout) != int(size.stdout):
        raise ValueError("Git blob changed during capture.")
    return blob.stdout


def _candidate(rows: dict[str, Row], incident_id: str) -> Row:
    row = rows.get(incident_id)
    if not row or row.get("source_kind") not in {"staged", "working", "commit"}:
        raise ValueError("Replay requires a captured corrective diff.")
    if row.get("status") == "candidate_draft" and (
        row.get("authority") != "auto_captured" or row.get("enforcement") != "advisory_only"
    ):
        raise ValueError("Invalid candidate authority.")
    return row


def _rule(root: Path, row: Row) -> lk.Guardrail:
    path, = row["scope"]
    call = row["candidate_forbidden_call"]
    rule = lk._build_guardrail(
        root, row, forbidden_regex=row["candidate_forbidden_regex"], forbidden_calls=[call] if call else [],
        scope_glob=[path], exclude_glob=["*/**"] if "/" not in path else [],
        case_sensitive=True, message=None, source="explicit",
    )
    if not rule or rule["matcher"] != row["candidate_matcher"]:
        raise ValueError("Candidate has no compatible runtime matcher.")
    return rule


def _replay_evidence(rule: lk.Guardrail, row: Row) -> str:
    return _digest(rule, row["bad_blob"], row["good_blob"], row["anchors"], row["bad_span"])


def _replay_snapshots(root: Path, row: Row) -> tuple[Row, Callable[[bytes], list[int]]]:
    """Replay the captured pair and return the same matcher for any clean controls."""
    path, = row["scope"]
    rule = _rule(root, row)
    pattern = lk._executable_pattern(rule["forbidden_regex"], True)

    def hits(data: bytes) -> list[int]:
        if not data.strip() or len(data) > lk.MAX_SCAN_BYTES or b"\0" in data:
            raise ValueError("Expected a non-empty text snapshot within MAX_SCAN_BYTES.")
        try:
            source = Source(path, data)
            if "\ufffd" in source.text:
                raise ValueError("Invalid snapshot encoding.")
            return sorted(lk._matching_lines(source, rule, pattern))
        except (SyntaxError, tokenize.TokenError, RecursionError, UnicodeError) as exc:
            raise ValueError(redact_secrets(f"Cannot replay {path}: {exc}")) from exc

    before, after = row["bad_blob"], row["good_blob"]
    if not all(re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", oid) for oid in (before, after)):
        raise ValueError("Invalid Git snapshot identifiers.")
    bad = read_blob(root, before)
    if row["source_kind"] == "working":
        current, relative = lk._resolve_inside(root, path, what="Replay")
        if relative != path or not current.is_file() or current.stat().st_size > lk.MAX_SCAN_BYTES:
            raise ValueError("Expected a regular working snapshot within MAX_SCAN_BYTES.")
        good = current.read_bytes()
    else:
        good = read_blob(root, after)
    if row["anchors"] != [{"file": path, "sha256": sha256(good).hexdigest()}]:
        raise ValueError("Corrected snapshot no longer matches the captured anchor.")
    bad_hits, good_hits = hits(bad), hits(good)
    start, end = row["bad_span"]
    passed = bool(bad_hits) and all(start <= n <= end for n in bad_hits) and not good_hits
    return {"verified": passed, "bad_hits": bad_hits, "good_hits": good_hits, "control_hits": [],
            "normalized_sha256": sha256(good.replace(b"\r\n", b"\n")).hexdigest(),
            "evidence": _replay_evidence(rule, row)}, hits


def verify_candidate_replay(workspace: Path | str, incident_id: str, *,
                            clean_controls: Iterable[str | bytes] = ()) -> Row:
    """Verify full captured before/after snapshots and any additional clean controls."""
    root = lk._workspace_root(workspace)
    with lk._store_lock(root):
        rows = _read(root)
        row = _candidate(rows, incident_id)
        if row["status"] != "candidate_draft":
            raise ValueError("Expected a pending candidate.")
        result, hits = _replay_snapshots(root, row)
        prior = row.get("replay", {})
        if isinstance(clean_controls, (bytes, str)):
            clean_controls = [clean_controls]
        complete = False
        try:
            for control in clean_controls:
                result["control_hits"].append(hits(control.encode() if isinstance(control, str) else control))
            complete = True
        finally:
            # Keep observed counterexamples even if a later control raises.
            result["verified"] = complete and result["verified"] and not any(result["control_hits"])
            if prior.get("evidence") == result["evidence"] and any(prior["control_hits"]):
                result = prior
            elif prior != result:
                row["replay"] = result
                _write(root, rows)
        return result


def approve_candidate_rule(workspace: Path | str, incident_id: str, *, approver: str) -> Row:
    """Activate a replayed rule once, recording the reviewer on the authoritative pitfall."""
    if not isinstance(approver, str):
        raise TypeError("Supply an explicit approver.")
    reviewer = _summary(approver)
    if not reviewer or reviewer != approver.strip() or "<redacted>" in reviewer:
        raise ValueError("Supply an explicit approver.")
    root = lk._workspace_root(workspace)
    with lk._store_lock(root):
        rows = _read(root)
        row = _candidate(rows, incident_id)
        receipt = row.get("replay", {})
        if (row["status"] not in {"candidate_draft", "approved"} or receipt.get("verified") is not True
                or any(receipt["control_hits"])):
            raise ValueError("Successful bad/good replay required before approval.")
        rule = _rule(root, row)
        store = lk._read_store(root, lk.PITFALLS_FILENAME)
        prior = next((p for p in store.records if p["id"] == incident_id), None)
        approved = row["status"] == "approved"
        recorded_by = row.get("approver") if approved else reviewer
        reason = f"Approved by {recorded_by} after replay {receipt['evidence']}"
        if approved:
            if (row.get("authority") != "human_approved" or row.get("enforcement") != "blocking"
                    or receipt["evidence"] != _replay_evidence(rule, row)
                    or not prior or prior["status"] != "graduated_to_guardrail"
                    or prior["guardrail"] != rule or prior["root_cause"] != reason
                    or lk.verify_record_freshness(root, prior)["is_expired"]
                    or rule not in lk.load_guardrails(root)):
                raise ValueError("Approved draft is out of sync with the stored pitfall or guardrail.")
            return row
        result, _ = _replay_snapshots(root, row)
        if not result["verified"] or result["evidence"] != receipt["evidence"]:
            raise ValueError("Candidate changed since replay.")
        path, = row["scope"]
        anchors = lk._build_anchors(root, [path])
        if not anchors or anchors[0]["file"] != path or anchors[0]["sha256"] != result["normalized_sha256"]:
            raise ValueError("Current file differs from the verified correction.")
        if prior:
            # Repair an interrupted mirror/draft write without counting a second occurrence.
            if prior["guardrail"] != rule or prior["root_cause"] != reason:
                raise ValueError("Conflicting pitfall for incident.")
        else:
            if any(g["id"] == rule["id"] for g in lk.load_guardrails(root)):
                raise ValueError("Conflicting guardrail for incident.")
            stamp = lk._iso(lk._utc_now(None))
            record = {**row, "status": "graduated_to_guardrail", "guardrail": rule, "anchors": anchors,
                      "created_at": stamp, "updated_at": stamp, "root_cause": reason}
            store.records.append(lk._validate_pitfall(root, record, incident_id))
        lk._save_records(root, store)
        row.update(status="approved", authority="human_approved", approver=reviewer, enforcement="blocking")
        _write(root, rows)
        return row
