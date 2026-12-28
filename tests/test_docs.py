"""Repository documentation, contributor files, and reference-page style checks."""

from __future__ import annotations

import re
import subprocess
import tomllib
from pathlib import Path

from tracked_files import tracked

from dopflow.diagram import to_mermaid
from dopflow.schema import load_workflow

ROOT = Path(__file__).resolve().parent.parent
REFERENCE = ROOT / "docs" / "reference"
PAGES = ["architecture.md", "workflow.md", "tasks.md", "scheduler.md", "policy.md", "runs.md"]
# pages outside docs/reference/ held to the one-sentence-per-line rule
SITE_PAGES = [
    "reference/api.md",
    "contributing/documentation.md",
    "recipes/agent-board-writes.md",
    "recipes/cross-model-review.md",
    "recipes/pm-agent-setup.md",
    "recipes/pm-agent-manual.md",
    "recipes/writing-a-plugin.md",
    "recipes/entire-trail-findings.md",
    "recipes/pr-landing.md",
    "product/ROADMAP.md",
    "product/DECISIONS.md",
]
_RELATIVE_LINK = re.compile(r"\]\((?!https?://|#)[^)]*\)")

# a sentence end inside a line: `.`, `!` or `?`, a space, then a capital letter or a backtick
_SECOND_SENTENCE = re.compile(r"[.!?] +[A-Z`]")
_LIST_NUMBER = re.compile(r"^\s*\d+\. ")
_LIST_ITEM = re.compile(r"^\s*(?:[-*]|\d+\.) ")
_CODE_SPAN = re.compile(r"`[^`]*`")
_LINK_TARGET = re.compile(r"\]\([^)]*\)")


def _prose_lines(text: str) -> list[str]:
    lines: list[str] = []
    fence_len = 0
    for line in text.splitlines():
        stripped = line.lstrip()
        ticks = len(stripped) - len(stripped.lstrip("`"))
        if fence_len == 0 and ticks >= 3:
            fence_len = ticks
            continue
        if fence_len > 0:
            if ticks >= fence_len and not stripped[ticks:].strip():
                fence_len = 0
            continue
        if line.strip() and not line.startswith("#"):
            lines.append(line)
    return lines


def test_readme_points_to_every_reference_page() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    for page in PAGES:
        assert f"docs/reference/{page}" in readme
    assert len(_prose_lines(readme)) <= 60


def test_reference_pages_put_one_sentence_per_line() -> None:
    paths = [REFERENCE / page for page in PAGES] + [ROOT / "docs" / page for page in SITE_PAGES]
    for path in paths:
        page = path.name
        text = path.read_text(encoding="utf-8")
        for line in _prose_lines(text):
            bare = _LINK_TARGET.sub("]", _CODE_SPAN.sub("x", _LIST_NUMBER.sub("", line)))
            assert not _SECOND_SENTENCE.search(bare), f"{page}: more than one sentence: {line}"


def test_no_list_on_the_runs_page_swallows_the_paragraph_after_it() -> None:
    # Markdown reads an unindented line right after a list item as part of that item
    item = fenced = False
    for line in (REFERENCE / "runs.md").read_text(encoding="utf-8").splitlines():
        if line.lstrip().startswith("```"):
            fenced, item = not fenced, False
        elif not fenced and _LIST_ITEM.match(line):
            item = True
        elif not fenced and not line.startswith(" "):
            swallowed = item and line.strip() and not line.startswith(("#", "|", ">"))
            assert not swallowed, f"a blank line is missing before {line!r}"
            item = False


def test_agents_and_claude_md_import() -> None:
    agents = ROOT / "AGENTS.md"
    claude = ROOT / "CLAUDE.md"
    assert agents.is_file()
    assert claude.is_file()
    agents_text = agents.read_text(encoding="utf-8")
    assert "docs/adr/0001-architecture.md" in agents_text
    assert "Present tense" in agents_text
    claude_lines = [line.strip() for line in claude.read_text(encoding="utf-8").splitlines()]
    assert "@AGENTS.md" in claude_lines


def test_contributing_covers_workflow_commit_form_and_versioning() -> None:
    path = ROOT / "CONTRIBUTING.md"
    assert path.is_file()
    text = path.read_text(encoding="utf-8")
    lower = text.lower()
    # Setup and checks
    assert "uv sync" in text
    assert "uv run pytest" in text
    assert "uv run ruff" in text
    # Commit form
    assert "subject" in lower
    assert "unwrapped" in lower
    assert "trailer" in lower
    # How a change is proposed
    assert "pull request" in lower
    assert "issue" in lower
    # 0.x versioning rule
    assert "0.x" in text
    assert "minor" in lower
    assert "plugin" in lower
    assert "CHANGELOG" in text


def test_security_md_states_isolation_and_private_reporting() -> None:
    path = ROOT / "SECURITY.md"
    assert path.is_file()
    text = path.read_text(encoding="utf-8")
    lower = text.lower()
    assert "sandbox" in lower
    assert "access" in lower
    assert "credential" in lower
    assert "private vulnerability reporting" in lower
    assert "public issue" in lower


def test_changelog_notes_commit_generation_and_unreleased_section() -> None:
    path = ROOT / "CHANGELOG.md"
    assert path.is_file()
    text = path.read_text(encoding="utf-8")
    assert "commit messages" in text.lower()
    assert re.search(r"^##\s+\[?Unreleased\]?", text, re.MULTILINE)


def test_github_issue_and_pr_templates_exist() -> None:
    pr_template = ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md"
    issue_dir = ROOT / ".github" / "ISSUE_TEMPLATE"
    assert pr_template.is_file() and pr_template.read_text(encoding="utf-8").strip()
    assert issue_dir.is_dir()
    templates = [
        p
        for p in tracked(".github/ISSUE_TEMPLATE/*")
        if p.parent == issue_dir and p.suffix in {".md", ".yml", ".yaml"}
    ]
    assert len(templates) >= 2
    for template in templates:
        assert template.read_text(encoding="utf-8").strip()


def _nav_pages(entries: list[object]) -> set[str]:
    pages: set[str] = set()
    for entry in entries:
        if isinstance(entry, str):
            pages.add(entry)
        elif isinstance(entry, dict):
            for value in entry.values():
                pages |= _nav_pages(value) if isinstance(value, list) else {value}
    return pages


def _is_valid_nav_page(docs: Path, page: str, excluded: set[str]) -> bool:
    rel = Path(page)
    return (
        bool(rel.parts)
        and not rel.is_absolute()
        and ".." not in rel.parts
        and rel.as_posix() == page
        and rel.suffix == ".md"
        and rel.parts[0] not in excluded
        and (docs / rel).is_file()
    )


def _site_nav_mismatches(repo: Path) -> tuple[set[str], set[str]]:
    project = tomllib.loads((repo / "zensical.toml").read_text(encoding="utf-8"))["project"]
    nav = _nav_pages(project["nav"])
    excluded = {line.strip("/") for line in project["exclude_docs"].split()}
    docs = repo / "docs"
    # Tracked pages are the shipped docs; untracked operator drafts in the base checkout stay out.
    # A new doc page edited into zensical.toml before commit is valid once its file exists on disk.
    tracked_pages = {
        path.relative_to(docs).as_posix()
        for path in tracked("docs/*.md", repo=repo)
        if path.relative_to(docs).parts[0] not in excluded
    }
    missing_from_nav = tracked_pages - nav
    invalid_in_nav = {page for page in nav if not _is_valid_nav_page(docs, page, excluded)}
    return missing_from_nav, invalid_in_nav


def test_site_nav_lists_every_page_outside_the_excluded_directories() -> None:
    missing_from_nav, invalid_in_nav = _site_nav_mismatches(ROOT)
    assert missing_from_nav == set(), f"tracked docs missing from nav: {sorted(missing_from_nav)}"
    assert invalid_in_nav == set(), f"nav entries missing or excluded: {sorted(invalid_in_nav)}"


def test_site_nav_ignores_untracked_docs_and_validates_nav_entries(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for rel in ("docs/index.md", "docs/adr/0001-a.md", "docs/spikes/note.md"):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# Title\n", encoding="utf-8")
    zensical = tmp_path / "zensical.toml"
    zensical.write_text(
        '[project]\nexclude_docs = "/spikes/\\n"\n'
        'nav = [{ "Home" = "index.md" }, { "Architecture" = ["adr/0001-a.md"] }]\n',
        encoding="utf-8",
    )
    subprocess.run(
        ["git", "add", "zensical.toml", "docs/index.md", "docs/adr/0001-a.md", "docs/spikes/note.md"],
        cwd=tmp_path,
        check=True,
    )

    # An untracked draft outside nav (like an operator's work in the base checkout) is ignored.
    (tmp_path / "docs" / "adr" / "0008-draft.md").write_text("# Draft\n", encoding="utf-8")
    assert _site_nav_mismatches(tmp_path) == (set(), set())

    # An uncommitted new page that is already listed in nav passes before it is committed.
    (tmp_path / "docs" / "adr" / "0009-new.md").write_text("# New\n", encoding="utf-8")
    zensical.write_text(
        '[project]\nexclude_docs = "/spikes/\\n"\n'
        'nav = [{ "Home" = "index.md" }, { "Architecture" = ["adr/0001-a.md", "adr/0009-new.md"] }]\n',
        encoding="utf-8",
    )
    assert _site_nav_mismatches(tmp_path) == (set(), set())

    # Once a doc is tracked without a nav entry, or nav names a missing or excluded page, it fails.
    subprocess.run(["git", "add", "docs/adr/0008-draft.md"], cwd=tmp_path, check=True)
    zensical.write_text(
        '[project]\nexclude_docs = "/spikes/\\n"\n'
        'nav = [{ "Home" = "index.md" }, { "Architecture" = ["adr/0001-a.md", "adr/missing.md", "spikes/note.md"] }]\n',
        encoding="utf-8",
    )
    assert _site_nav_mismatches(tmp_path) == ({"adr/0008-draft.md"}, {"adr/missing.md", "spikes/note.md"})


def test_text_included_into_the_site_holds_no_relative_links() -> None:
    # snippets paste text as is, so a relative link breaks on the site and the strict build misses it
    contributing = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert not _RELATIVE_LINK.findall(contributing)
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    index = (ROOT / "docs" / "index.md").read_text(encoding="utf-8")
    sections = re.findall(r'--8<-- "README\.md:(\w+)"', index)
    assert sections
    for name in sections:
        start, end = f"--8<-- [start:{name}]", f"--8<-- [end:{name}]"
        assert start in readme and end in readme
        included = readme[readme.index(start) : readme.index(end)]
        assert "](" not in included, f"README section {name} holds a link"


def test_recipes_nav_and_agent_board_writes_recipe(tmp_path: Path) -> None:
    from dopflow.schema import load_workflow
    from dopflow.validation import validate_workflow

    recipes_dir = ROOT / "docs" / "recipes"
    recipe = recipes_dir / "agent-board-writes.md"
    assert recipes_dir.is_dir()
    assert recipe.is_file()

    project = tomllib.loads((ROOT / "zensical.toml").read_text(encoding="utf-8"))["project"]
    recipes_entries = [entry["Recipes"] for entry in project["nav"] if isinstance(entry, dict) and "Recipes" in entry]
    assert recipes_entries, "zensical.toml nav is missing a Recipes section"
    assert "recipes/agent-board-writes.md" in recipes_entries[0]

    text = recipe.read_text(encoding="utf-8")
    # Covers Pattern A (declarative output + file-tasks), Pattern B (dop board / DOP_SOCKET), and ADR-0001 premises
    for token in ("file-tasks", "dop output", "dop board", "DOP_SOCKET", "ADR-0001", "P1", "P2", "P3", "P5"):
        assert token in text, f"agent-board-writes.md is missing {token!r}"
    assert "TASK-0007" not in text, "agent-board-writes.md must describe dopflow in the present tense without task IDs"

    # Every complete workflow YAML block in the recipe validates cleanly under dop validate
    yaml_blocks = re.findall(r"```yaml\n(.*?)```", text, re.DOTALL)
    workflow_blocks = [b for b in yaml_blocks if "flows:" in b and "modules:" in b]
    assert workflow_blocks, "agent-board-writes.md needs a complete workflow YAML snippet"
    for i, block in enumerate(workflow_blocks):
        case_dir = tmp_path / f"wf_{i}"
        case_dir.mkdir()
        wf_path = case_dir / "workflow.yaml"
        wf_path.write_text(block, encoding="utf-8")
        wf = load_workflow(wf_path)
        for mod in wf.modules.values():
            if mod.prompt:
                prompt_path = case_dir / mod.prompt
                prompt_path.parent.mkdir(parents=True, exist_ok=True)
                prompt_path.write_text("Task {{task.id}}\n{{review.findings}}\n", encoding="utf-8")
        report = validate_workflow(wf, case_dir)
        assert report.errors == [], f"workflow snippet {i} failed validation: {report.errors}"


def test_workflow_page_review_loop_diagram_is_dop_diagram_output(tmp_path: Path) -> None:
    page = (REFERENCE / "workflow.md").read_text(encoding="utf-8")
    section = page.split("A review loop is an `on_findings` edge", 1)[1]
    example = re.search(r"```yaml\n(.*?)```", section, re.DOTALL)
    shown = re.search(r"```mermaid\n(.*?)```", section, re.DOTALL)
    assert example and shown
    path = tmp_path / "workflow.yaml"
    path.write_text(example.group(1), encoding="utf-8")
    from dopflow.validation import validate_workflow

    wf = load_workflow(path)
    assert validate_workflow(wf, tmp_path).errors == []
    assert shown.group(1) == to_mermaid(wf)
