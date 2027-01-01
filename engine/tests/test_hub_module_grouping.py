"""Tests for hub.module_grouping multi-language loading."""
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath

import pytest
from repobrain_engine.hub import module_grouping
from repobrain_engine.hub._constants import WORKSPACE_ROOT_MODULE_ID
from repobrain_engine.hub.fact_extraction import fact_prompt
from repobrain_engine.hub.module_grouping import (
    MAX_FILES_PER_GROUP,
    _classify_file,
    format_group_context,
    group_files,
    load_module_files,
)
from repobrain_engine.hub.scanner import detect_modules, resolve_module_path


def test_module_doc_path_check_reports_colliding_groups(tmp_path: Path) -> None:
    from repobrain_engine.hub.generation_snapshot import check_group_paths

    with pytest.raises(ValueError) as error:
        check_group_paths({"用户": ["users"], "订单": ["orders"]})

    message = str(error.value)
    assert "用户" in message and "users" in message
    assert "订单" in message and "orders" in message
    assert "agents/group.md" in message


def test_module_doc_path_check_accepts_distinct_paths(tmp_path: Path) -> None:
    from repobrain_engine.hub.generation_snapshot import check_group_paths

    check_group_paths({"users": ["api"], "orders": ["api", "models"]})


@pytest.mark.parametrize(
    ("rel_path", "source"),
    [
        ("cmd/main.go", "package main\nfunc main() {}\n"),
        ("src/lib.rs", "pub fn run() {}\n"),
        ("src/Main.java", "class Main {}\n"),
        ("src/Main.kt", "fun main() {}\n"),
    ],
)
def test_load_module_files_supports_detected_non_python_modules(
    tmp_path: Path,
    rel_path: str,
    source: str,
) -> None:
    """Detected non-Python modules should produce analyzable source files."""
    target = tmp_path / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(source, encoding="utf-8")

    modules = detect_modules(tmp_path)

    assert modules
    module_path = resolve_module_path(tmp_path, modules[0])
    loaded = load_module_files(module_path, tmp_path)

    assert len(loaded) == 1
    assert loaded[0].rel_path == rel_path


@pytest.mark.parametrize("parent", ["projects", "build", "sandbox.egg-info"])
def test_load_module_files_ignores_artifact_names_above_checkout(tmp_path, parent):
    workspace = tmp_path / parent / "checkout"
    _write_text(workspace / "src/main.py", "def main(): return 1\n")
    _write_text(workspace / "src/build/output.py", "def generated(): return 2\n")
    _write_text(workspace / "entry.py", "def entry(): return 3\n")

    assert [f.rel_path for f in load_module_files(workspace / "src", workspace)] == [
        "src/main.py",
    ]
    assert [f.rel_path for f in load_module_files(workspace, workspace)] == [
        "entry.py",
    ]


def test_load_module_files_keeps_kebab_case_sources_next_to_hashed_bundles(tmp_path):
    sources = [
        "src/auth-middleware.js",
        "src/date-Formatter.js",
        "src/format-date_time.js",
        "src/user-service.js",
    ]
    bundles = [
        "src/index-009ZE0m4.js",
        "src/index-DxYzAbCd.js",
        "src/main-a1b2c3d4.js",
        "src/vendor-Dfg0lvlF.js",
    ]
    for path in sources + bundles:
        _write_text(tmp_path / path, "run();\n")

    loaded = [f.rel_path for f in load_module_files(tmp_path / "src", tmp_path)]

    assert sorted(loaded) == sources


@pytest.mark.parametrize("parent", ["projects", "tests", "test"])
def test_load_module_files_ignores_test_names_above_checkout(
    tmp_path: Path,
    parent: str,
) -> None:
    """Test directory names above the checkout must not affect classification."""
    source = "def compute_total(price: int, count: int) -> int:\n    return price * count\n"
    expected_raw = len(source) // 4
    assert expected_raw >= 10

    workspace = tmp_path / parent / "shop"
    _write_text(workspace / "src" / "service.py", source)
    _write_text(workspace / "src" / "test_service.py", source)
    _write_text(workspace / "src" / "service.test.ts", "export const ok = true;\n" * 4)
    _write_text(workspace / "tests" / "service.py", source)

    src_by_path = {f.rel_path: f for f in load_module_files(workspace / "src", workspace)}
    tests_by_path = {f.rel_path: f for f in load_module_files(workspace / "tests", workspace)}

    prod = src_by_path["src/service.py"]
    assert prod.category == "implementation"
    assert prod.raw_tokens == expected_raw
    assert prod.effective_tokens == expected_raw

    for test_file in (
        src_by_path["src/test_service.py"],
        src_by_path["src/service.test.ts"],
        tests_by_path["tests/service.py"],
    ):
        assert test_file.category == "test"
        assert test_file.effective_tokens == 0


def test_load_module_files_preserves_semantic_test_detection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Semantic is_test_file should still classify a non-test-named file as test."""
    source = "def check_behavior(value: int) -> bool:\n    return value > 0\n"
    expected_raw = len(source) // 4
    workspace = tmp_path / "projects" / "shop"
    _write_text(workspace / "src" / "verify.py", source)

    real_analyze = module_grouping.analyze_source_file

    def _mark_test(*args, **kwargs):
        return real_analyze(*args, **kwargs).model_copy(update={"is_test_file": True})

    monkeypatch.setattr(module_grouping, "analyze_source_file", _mark_test)

    loaded = load_module_files(workspace / "src", workspace)
    assert len(loaded) == 1
    assert loaded[0].category == "test"
    assert loaded[0].raw_tokens == expected_raw
    assert loaded[0].effective_tokens == 0
    assert group_files(loaded, workspace) == []


def test_load_module_files_limits_workspace_root_to_direct_files(tmp_path: Path) -> None:
    """Workspace-root module loading should not recurse into child directories."""
    (tmp_path / "main.go").write_text("package main\nfunc main() {}\n", encoding="utf-8")
    nested_dir = tmp_path / "internal"
    nested_dir.mkdir()
    (nested_dir / "service.go").write_text(
        "package internal\nfunc Service() {}\n",
        encoding="utf-8",
    )

    modules = detect_modules(tmp_path)

    assert modules == ["internal", WORKSPACE_ROOT_MODULE_ID]
    loaded = load_module_files(resolve_module_path(tmp_path, WORKSPACE_ROOT_MODULE_ID), tmp_path)

    assert [item.rel_path for item in loaded] == ["main.go"]


def test_typescript_grouping_uses_local_import_edges(tmp_path: Path) -> None:
    """Related TS/JS files should group together through semantic import keys."""
    _write_text(
        tmp_path / "src" / "feature" / "service.ts",
        (
            'import { getUser } from "./repo";\n'
            'import { User } from "./types";\n\n'
            "export function loadUser(id: string): User {\n"
            "    return getUser(id);\n"
            "}\n\n"
            + ("// semantic padding\n" * 220)
        ),
    )
    _write_text(
        tmp_path / "src" / "feature" / "repo.ts",
        (
            'import type { User } from "./types";\n\n'
            "export class UserRepo {}\n\n"
            "export function getUser(id: string): User {\n"
            "    return { id };\n"
            "}\n\n"
            + ("// semantic padding\n" * 220)
        ),
    )
    _write_text(
        tmp_path / "src" / "feature" / "types.ts",
        (
            "export interface User {\n"
            "    id: string;\n"
            "}\n\n"
            + ("// semantic padding\n" * 220)
        ),
    )
    _write_text(
        tmp_path / "src" / "other" / "logger.ts",
        "export function log(value: string): void { console.log(value); }\n",
    )
    _write_text(
        tmp_path / "src" / "feature" / "__tests__" / "service.test.ts",
        (
            'import { loadUser } from "../service";\n\n'
            "test('loads user', () => loadUser('1'));\n"
        ),
    )

    files = load_module_files(tmp_path / "src", tmp_path)
    groups = group_files(files, tmp_path, token_budget=3400)
    group_paths = [sorted(source_file.rel_path for source_file in group.files) for group in groups]

    assert any(
        {
            "src/feature/service.ts",
            "src/feature/repo.ts",
            "src/feature/types.ts",
        }.issubset(set(paths))
        for paths in group_paths
    )
    assert all("src/feature/__tests__/service.test.ts" not in paths for paths in group_paths)


def _write_text(path: Path, content: str) -> None:
    """Write a text fixture file, creating parent directories as needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


@pytest.mark.parametrize(
    ("file_limit", "token_slots", "sizes"),
    [(4, 5, [4, 1]), (2, 5, [2, 2, 1]), (5, 2, [2, 2, 1])],
)
def test_tiny_group_merges_respect_limits(
    tmp_path: Path, monkeypatch, file_limit, token_slots, sizes
) -> None:
    monkeypatch.setattr(module_grouping, "MAX_FILES_PER_GROUP", file_limit)
    for idx in range(5):
        _write_text(tmp_path / f"part{idx}.py", "value = 1\n")
    files = load_module_files(tmp_path, tmp_path)
    budget = files[0].effective_tokens * token_slots

    groups = group_files(files, tmp_path, token_budget=budget)

    assert [len(group.files) for group in groups] == sizes
    assert [file for group in groups for file in group.files] == files
    assert all(group.total_effective_tokens <= budget for group in groups)
    assert len({group.name for group in groups}) == len(groups)


def test_group_files_skips_large_all_test_modules(tmp_path: Path) -> None:
    """No test group should be scheduled, regardless of file count."""
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    for idx in range(MAX_FILES_PER_GROUP + 5):
        (tests_dir / f"test_feature_{idx}.py").write_text(
            "def test_feature():\n"
            "    assert True\n"
            + ("# padding\n" * 250),
            encoding="utf-8",
        )

    loaded = load_module_files(tests_dir, tmp_path)
    groups = group_files(loaded, tmp_path, token_budget=100_000)

    assert len(loaded) > MAX_FILES_PER_GROUP
    assert groups == []
    assert detect_modules(tmp_path) == []


@pytest.mark.parametrize("budget", [5, 100_000])
def test_group_files_excludes_tests_before_budgeting(tmp_path, budget):
    production = ["attestation.py", "latest.py", "contest.ts", "protest.go", "testimony.py"]
    tests = [
        "test_api.py", "api_test.go", "conftest.py", "service_tests.py", "api.spec.ts", "api.test.js",
        "tests/helpers.py", "__tests__/fixture.ts", "specs/service.rb", "api_spec.rb",
    ]
    for name in production:
        _write_text(tmp_path / "src" / name, "value = 12345\n")
    for name in tests:
        _write_text(tmp_path / "src" / name, "TEST_ONLY_CONTENT = 12345\n")

    files = load_module_files(tmp_path / "src", tmp_path)
    groups = group_files(files, tmp_path, token_budget=budget)

    assert sorted(f.rel_path for g in groups for f in g.files) == sorted("src/" + p for p in production)
    assert all(not g.name.startswith("tests") for g in groups)
    assert all("TEST_ONLY_CONTENT" not in format_group_context(g) for g in groups)
    assert all("TEST_ONLY_CONTENT" not in fact_prompt(tmp_path, g, 0) for g in groups)
    assert sum(g.total_tokens for g in groups) == len(production) * (len("value = 12345\n") // 4)


def test_group_files_disambiguates_identical_directory_names(tmp_path: Path) -> None:
    """Same-named directories in one module must not share a group name.

    Regression test for #217: ``shop/north/views`` and ``shop/south/views``
    both chunked to a group named ``views``, so their document paths
    collided and the refresh preflight check stopped the whole refresh.
    """
    from repobrain_engine.hub.generation_snapshot import check_group_paths

    for side in ("north", "south"):
        _write_text(
            tmp_path / "shop" / side / "views" / "page.py",
            "def page(): return 1\n" + ("# padding\n" * 7000),
        )

    files = load_module_files(tmp_path / "shop", tmp_path)
    groups = group_files(files, tmp_path)

    names = [group.name for group in groups]
    assert len(names) == len(set(names)) == 2
    assert "views" in names
    assert any(name.endswith("_views") for name in names)
    # The preflight guard stays in place and now passes.
    check_group_paths({"shop": names})


def test_resolve_module_path_handles_underscore_parent_names(tmp_path: Path) -> None:
    """Auto-split module ids should resolve when the parent has underscores."""
    target = tmp_path / "docs_src" / "additional_responses"
    target.mkdir(parents=True)
    (target / "tutorial.py").write_text("def example():\n    return None\n", encoding="utf-8")

    resolved = resolve_module_path(tmp_path, "docs_src_additional_responses")

    assert resolved == target


@pytest.mark.parametrize("path_cls", [Path, PurePosixPath, PureWindowsPath])
@pytest.mark.parametrize(
    ("raw_path", "expected"),
    [
        ("tests/helper.py", "test"),
        ("pkg/test/fixtures.ts", "test"),
        ("latest/app.py", "implementation"),
        ("contest/judge.py", "implementation"),
        ("protests/model.py", "implementation"),
    ],
)
def test_classify_file_matches_test_directory_components(
    path_cls: type[PurePath],
    raw_path: str,
    expected: str,
) -> None:
    """Test directory detection should check exact parent path components."""
    assert _classify_file(path_cls(raw_path), "def helper():\n    return 1\n") == expected


def test_dedupe_group_names_monotonic_suffix_and_collisions() -> None:
    """PR #486: duplicate group renaming should resume numeric suffixes and honor reserved names."""
    from repobrain_engine.hub.generation_snapshot import check_group_paths
    from repobrain_engine.hub.module_grouping import (
        FileGroup,
        SourceFile,
        _dedupe_group_names,
    )

    def _grp(name: str, rel_path: str | None = None) -> FileGroup:
        g = FileGroup(name=name, files=[])
        if rel_path is not None:
            g.add(
                SourceFile(
                    rel_path=rel_path,
                    abs_path=Path(rel_path),
                    content="x = 1\n",
                    language="python",
                    raw_tokens=2,
                    category="implementation",
                    effective_tokens=2,
                    prefix=name,
                )
            )
        return g

    # Simple duplicate sequence -> views, views_2, views_3
    simple = _dedupe_group_names([_grp("views"), _grp("views"), _grp("views")])
    assert [g.name for g in simple] == ["views", "views_2", "views_3"]

    # Reserved numeric suffix must not be stolen
    reserved_seq = _dedupe_group_names([_grp("views"), _grp("views"), _grp("views_2")])
    assert [g.name for g in reserved_seq] == ["views", "views_3", "views_2"]

    # Existing gaps views_2 and views_4 -> allocate views_3 then views_5
    gapped = _dedupe_group_names([
        _grp("views"),
        _grp("views"),
        _grp("views"),
        _grp("views_2"),
        _grp("views_4"),
    ])
    assert [g.name for g in gapped] == ["views", "views_3", "views_5", "views_2", "views_4"]

    # Parent qualification preferred over numeric suffix; deeper qualification when reserved
    qualified = _dedupe_group_names([
        _grp("views", "shop/north/views/a.py"),
        _grp("views", "shop/south/views/b.py"),
        _grp("south_views", "other/south_views/c.py"),
        _grp("views", "app/south/views/d.py"),
    ])
    assert [g.name for g in qualified] == ["views", "shop_south_views", "south_views", "app_south_views"]

    # Interleaved base names maintain independent cursors + shallow paths fall back cleanly
    interleaved = _dedupe_group_names([
        _grp("api", "api/a.py"),
        _grp("web", "web/a.py"),
        _grp("api", "api/b.py"),
        _grp("web", "web/b.py"),
        _grp("api", "api/c.py"),
    ])
    assert [g.name for g in interleaved] == ["api", "web", "api_2", "web_2", "api_3"]

    # Large duplicate set: unique, deterministic, passes check_group_paths
    many = _dedupe_group_names([_grp("chunk") for _ in range(250)])
    names = [g.name for g in many]
    assert len(names) == len(set(names)) == 250
    assert names[0] == "chunk"
    assert names[-1] == "chunk_250"
    check_group_paths({"pkg": names})


def test_newline_normalized_token_estimate_consistent_across_line_endings(tmp_path: Path):
    from repobrain_engine.hub.module_grouping import (
        _MAX_FILE_TOKENS,
        load_module_files,
        read_module_source,
    )

    def _write_newlines(path: Path, text: str, eol: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.replace("\n", "__EOL__").encode("utf-8").replace(b"__EOL__", eol))

    # Normal small file: identical eligibility, raw_tokens, and preserved content.
    small_text = "def f():\n    return 1\n"
    small_tokens = []
    for tag, eol in (("lf", b"\n"), ("crlf", b"\r\n"), ("cr", b"\r")):
        pkg = tmp_path / f"small_{tag}" / "pkg"
        fpath = pkg / "mod.py"
        _write_newlines(fpath, small_text, eol)
        assert read_module_source(tmp_path / f"small_{tag}", fpath) is not None
        loaded = load_module_files(pkg, tmp_path / f"small_{tag}", grouping_only=True)
        assert len(loaded) == 1
        small_tokens.append(loaded[0].raw_tokens)
        assert loaded[0].content == fpath.read_bytes().decode("utf-8")
    assert len(set(small_tokens)) == 1

    # At the 50,000-token threshold: 50,000 * 4 = 200,000 logical chars (10,000 lines of 19 'a' + '\n').
    # CRLF adds 10,000 extra '\r' bytes (which would exceed 50,000 tokens without normalization).
    at_limit_text = ("a" * 19 + "\n") * 10_000
    assert len(at_limit_text) // 4 == _MAX_FILE_TOKENS
    limit_tokens = []
    for tag, eol in (("lf", b"\n"), ("crlf", b"\r\n"), ("cr", b"\r")):
        root = tmp_path / f"limit_{tag}"
        fpath = root / "pkg" / "big.py"
        _write_newlines(fpath, at_limit_text, eol)
        assert read_module_source(root, fpath) is not None
        loaded = load_module_files(root / "pkg", root, grouping_only=True)
        assert len(loaded) == 1
        limit_tokens.append(loaded[0].raw_tokens)
    assert limit_tokens == [_MAX_FILE_TOKENS, _MAX_FILE_TOKENS, _MAX_FILE_TOKENS]

    # Beyond the 50,000-token threshold: excluded identically for LF, CRLF, and CR.
    over_limit_text = at_limit_text + "bbbb"
    for tag, eol in (("lf", b"\n"), ("crlf", b"\r\n"), ("cr", b"\r")):
        root = tmp_path / f"over_{tag}"
        fpath = root / "pkg" / "huge.py"
        _write_newlines(fpath, over_limit_text, eol)
        assert read_module_source(root, fpath) is None
