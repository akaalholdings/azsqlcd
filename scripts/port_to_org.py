"""Rewrite the references to the tool repository after a copy to another organisation, or a rename.

The workflows, the action, the templates, the example, the documents, scripts/setup_repo.py and
some tests name the tool repository as OWNER/REPO, and other repositories and teams of the same
owner (OWNER/db-sales, @OWNER/dba). GitHub resolves these names, so every one must change when the
repository moves. Standard library only: the script runs before `uv sync`.

    python scripts/port_to_org.py --org NEW_ORG                  rewrite; print each file and its count
    python scripts/port_to_org.py --org NEW_ORG --repo NEW_NAME  the repository also has a new name
    python scripts/port_to_org.py --org NEW_ORG --check          change nothing; exit 1 if one is left
    python scripts/port_to_org.py --org C --from B/NAME          a later move: B/NAME is the source
    python scripts/port_to_org.py --org NEW_ORG --runs-on-light '{"group":"azsql-light"}'
    python scripts/port_to_org.py --org NEW_ORG --runs-on-nonprod '{"group":"np"}'
    python scripts/port_to_org.py --org NEW_ORG --runs-on-prod '{"group":"p"}'
    python scripts/port_to_org.py --org NEW_ORG --pin-sha <40-hex-sha>
    python scripts/port_to_org.py --org NEW_ORG --stages dev,test,prod

What is a reference: the owner name as a whole word, in any letter case (GitHub compares owner
names without letter case). A name that only holds the owner name (OWNER-eu, OWNERltd, OWNER.com)
is another name and stays. With --repo, the repository name changes only directly after the owner
(OWNER/REPO, OWNER/REPO.git): the command, the package and the action keep their name.

Read: action.yml, README.md, pyproject.toml, and every text file under .github/, templates/,
examples/, docs/, scripts/ and tests/. Not rewritten: this script, which names the source so that
--check knows what to look for after a port, and its test. Never rewritten: src/azsqlcd. A
reference there is reported and makes the exit code 1; remove it by a normal pull request.

Exit code: 0 = done, or --check found nothing; 1 = --check found a reference, or a source file of
the tool holds one; 2 = wrong arguments.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

# Where the tool was built. A port does not change this line: see NOT_REWRITTEN.
SOURCE = "akaalholdings/azsqlcd"
SCOPE = (
    "action.yml",
    "README.md",
    "pyproject.toml",
    ".github",
    "templates",
    "examples",
    "docs",
    "scripts",
    "tests",
)
NOT_REWRITTEN = ("scripts/port_to_org.py", "tests/unit/test_port_to_org.py")
TOOL_SOURCE = "src/azsqlcd"
CACHE_DIRS = frozenset({"__pycache__", ".pytest_cache", ".ruff_cache", ".venv", ".git"})

STAGES = ("dev", "sandbox", "test", "preprod", "prod")
WORKFLOW_DIRS = (
    ".github/workflows",
    "templates/db-repo/.github/workflows",
    "examples/demo-db/.github/workflows",
)
TEMPLATE_WORKFLOW_DIRS = (
    "templates/db-repo/.github/workflows",
    "examples/demo-db/.github/workflows",
)
STAGE_DB_WORKFLOWS = (
    "templates/db-repo/.github/workflows/db.yml",
    "examples/demo-db/.github/workflows/db.yml",
)
TEMPLATE_TOML = "templates/db-repo/azsqlcd.toml"
DEFAULT_NONPROD_RUNNER = '\'{"group":"azsql-nonprod"}\''
DEFAULT_PROD_RUNNER = '\'{"group":"azsql-prod"}\''

_WORD = "A-Za-z0-9_-"
_OWNER_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?")
_REPO_NAME = re.compile(r"[A-Za-z0-9._-]+")
_PIN_SHA = re.compile(r"[0-9a-f]{40}")
_SEMVER_TAG = r"v\d+\.\d+\.\d+(?:-[A-Za-z0-9.-]+)?(?:\+[A-Za-z0-9.-]+)?"

_LIGHT_JSON_DEFAULT = re.compile(
    r"^([ \t]*(?:default|runs-on-light|runs-on):[ \t]+)'\"ubuntu-latest\"'([ \t]*(?:#.*)?)$"
)
_LIGHT_JOB_RUNNER = re.compile(
    r"^([ \t]*runs-on:[ \t]+)(?:ubuntu-latest|\"ubuntu-latest\"|'ubuntu-latest')([ \t]*(?:#.*)?)$"
)
_FROM_STAGE_HEADER = re.compile(r"^(?P<indent>[ \t]+)from_stage:[ \t]*(?:#.*)?$")
_OPTIONS_LINE = re.compile(r"^(?P<indent>[ \t]+)options:[ \t]+\[[^\]]*\](?P<tail>[ \t]*(?:#.*)?)$")
_DEFAULT_LINE = re.compile(r"^(?P<indent>[ \t]+)default:[ \t]+\S+(?P<tail>[ \t]*(?:#.*)?)$")
_JOB_HEADER = re.compile(r"^(?P<indent>[ \t]+)(?P<name>[A-Za-z0-9_-]+):[ \t]*(?:#.*)?$")
_NEEDS_LINE = re.compile(r"^(?P<indent>[ \t]+)needs:[ \t]+(?P<val>[^#\r\n]*?)(?P<tail>[ \t]*(?:#.*)?)$")
_WITH_HEADER = re.compile(r"^(?P<indent>[ \t]+)with:[ \t]*(?:#.*)?$")
_CHECK_ONLY_LINE = re.compile(
    r"^(?P<indent>[ \t]+)check-only:[ \t]+(?P<val>[^#\r\n]*?)(?P<tail>[ \t]*(?:#.*)?)$"
)
_DRIFT_STAGE_LINE = re.compile(
    r"^[ \t]*-[ \t]*\{[ \t]*environment:[ \t]*['\"]?"
    r"(?P<stage>dev|sandbox|test|preprod|prod)['\"]?(?=[ \t,}])"
)
_TOML_TABLE = re.compile(r"^[ \t]*\[(?P<table>[^\]]+)\][ \t]*(?:#.*)?$")


@dataclass(frozen=True)
class Port:
    old_owner: str
    old_repo: str
    new_owner: str
    new_repo: str


def _pattern(owner: str) -> re.Pattern[str]:
    """The owner as a whole word, with the path segment after it when there is one."""
    segment = rf"[{_WORD}]+(?:\.[{_WORD}]+)*"
    return re.compile(
        rf"(?<![{_WORD}]){re.escape(owner)}(?:/(?P<name>{segment}))?(?![{_WORD}])(?!\.[A-Za-z0-9])",
        re.IGNORECASE,
    )


def rewrite(text: str, port: Port) -> tuple[str, int]:
    """The text with every reference to the old owner rewritten, and the number of references changed.

    A reference that already has the new form counts as 0, so a second run changes nothing.
    """
    changed = 0

    def new_form(match: re.Match[str]) -> str:
        nonlocal changed
        name = match.group("name")
        if name is None:
            new = port.new_owner
        else:
            stem, dot_git = (name[:-4], name[-4:]) if name.lower().endswith(".git") else (name, "")
            if stem.lower() == port.old_repo.lower():
                stem = port.new_repo
            new = f"{port.new_owner}/{stem}{dot_git}"
        if new != match.group(0):
            changed += 1
        return new

    return _pattern(port.old_owner).sub(new_form, text), changed


def _split_eol(line: str) -> tuple[str, str]:
    if line.endswith("\r\n"):
        return line[:-2], "\r\n"
    if line.endswith("\n"):
        return line[:-1], "\n"
    return line, ""


def _yaml_single_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _indent_width(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _in_dirs(relative: str, dirs: tuple[str, ...], suffix: str) -> bool:
    parent, sep, name = relative.rpartition("/")
    return bool(sep) and parent in dirs and name.endswith(suffix)


def validate_runner_json(value: str) -> str:
    """Validate a single-line JSON runner expression (string, list of strings, or object)."""
    if "\n" in value or "\r" in value or len(value.splitlines()) != 1:
        raise ValueError("must be a single-line JSON value with no line breaks")
    stripped = value.strip()
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise ValueError(f"must be valid JSON: {exc.msg}") from None
    if isinstance(parsed, str):
        if not parsed.strip():
            raise ValueError("runner label string must not be empty")
    elif isinstance(parsed, list):
        if not parsed or not all(isinstance(item, str) and item.strip() for item in parsed):
            raise ValueError("runner label list must contain non-empty strings")
    elif isinstance(parsed, dict):
        if not parsed:
            raise ValueError("runner object must not be empty")
    else:
        raise ValueError("runner JSON must be a string, list of strings, or object")
    return stripped


def validate_pin_sha(value: str) -> str:
    """Validate a 40-character lowercase hexadecimal commit SHA."""
    if not _PIN_SHA.fullmatch(value):
        raise ValueError("must be exactly 40 lowercase hexadecimal characters")
    return value


def parse_stages(value: str) -> tuple[str, ...]:
    """Parse and validate a comma-separated ordered subset of the five promotion stages."""
    if not value.strip():
        raise ValueError(f"must be a non-empty comma-separated subset of {','.join(STAGES)}")
    parts = [part.strip() for part in value.split(",")]
    if any(not part for part in parts):
        raise ValueError(f"empty stage entry; valid stages: {', '.join(STAGES)}")
    return validate_stages(parts)


def validate_stages(stages: Sequence[str]) -> tuple[str, ...]:
    """Validate a non-empty ordered subset of STAGES with no duplicates."""
    if isinstance(stages, str):
        return parse_stages(stages)
    items = tuple(stages)
    if not items:
        raise ValueError(f"must name at least one stage from {', '.join(STAGES)}")
    unknown = [stage for stage in items if stage not in STAGES]
    if unknown:
        raise ValueError(f"unknown stage(s): {', '.join(unknown)} (valid: {', '.join(STAGES)})")
    if len(set(items)) != len(items):
        raise ValueError("duplicate stage names are not allowed")
    order = {stage: index for index, stage in enumerate(STAGES)}
    if [order[stage] for stage in items] != sorted(order[stage] for stage in items):
        raise ValueError(f"stages must be in canonical promotion order: {', '.join(STAGES)}")
    return items


def rewrite_runs_on_light(text: str, runner_json: str) -> tuple[str, int]:
    """Replace default '\"ubuntu-latest\"' and direct `runs-on: ubuntu-latest` lines."""
    validated = validate_runner_json(runner_json)
    quoted = _yaml_single_quote(validated)
    is_default_ubuntu = json.loads(validated) == "ubuntu-latest"
    changed = 0
    out: list[str] = []
    for line in text.splitlines(keepends=True):
        body, eol = _split_eol(line)
        match = _LIGHT_JSON_DEFAULT.match(body)
        if match:
            new_body = f"{match.group(1)}{quoted}{match.group(2)}"
            if new_body != body:
                changed += 1
            out.append(new_body + eol)
            continue
        job_match = _LIGHT_JOB_RUNNER.match(body)
        if job_match and not is_default_ubuntu:
            new_body = f"{job_match.group(1)}{validated}{job_match.group(2)}"
            if new_body != body:
                changed += 1
            out.append(new_body + eol)
            continue
        out.append(line)
    return "".join(out), changed


def rewrite_runs_on_db(text: str, *, nonprod: str | None = None, prod: str | None = None) -> tuple[str, int]:
    """Replace default nonprod/prod runner JSON literals in template/example workflow files."""
    replacements: dict[str, str] = {}
    if nonprod is not None:
        target = _yaml_single_quote(validate_runner_json(nonprod))
        if target != DEFAULT_NONPROD_RUNNER:
            replacements[DEFAULT_NONPROD_RUNNER] = target
    if prod is not None:
        target = _yaml_single_quote(validate_runner_json(prod))
        if target != DEFAULT_PROD_RUNNER:
            replacements[DEFAULT_PROD_RUNNER] = target
    if not replacements:
        return text, 0
    pattern = re.compile("|".join(re.escape(key) for key in replacements))
    changed = 0
    out: list[str] = []

    def sub_token(match: re.Match[str]) -> str:
        nonlocal changed
        changed += 1
        return replacements[match.group(0)]

    for line in text.splitlines(keepends=True):
        body, eol = _split_eol(line)
        if body.lstrip(" \t").startswith("#"):
            out.append(line)
        else:
            out.append(pattern.sub(sub_token, body) + eol)
    return "".join(out), changed


def rewrite_pin_sha(text: str, owner_repo: str, sha: str) -> tuple[str, int]:
    """Pin `uses:` lines referencing owner_repo to a 40-hex commit SHA."""
    validated_sha = validate_pin_sha(sha)
    pattern = re.compile(
        rf"^(?P<prefix>[ \t]*(?:-[ \t]+)?uses:[ \t]+(?i:{re.escape(owner_repo)})(?:/[^\s@#]+)?)@"
        rf"(?:(?P<tag>{_SEMVER_TAG})(?P<tag_tail>[ \t]*(?:#.*)?)"
        rf"|(?P<old_sha>[0-9a-f]{{40}})(?P<sha_tail>[ \t]*(?:#.*)?))$"
    )
    changed = 0
    out: list[str] = []
    for line in text.splitlines(keepends=True):
        body, eol = _split_eol(line)
        match = pattern.match(body)
        if not match:
            out.append(line)
            continue
        prefix = match.group("prefix")
        tag = match.group("tag")
        if tag is not None:
            tail = match.group("tag_tail").strip()
            if not tail or tail == f"# {tag}":
                new_body = f"{prefix}@{validated_sha} # {tag}"
            else:
                new_body = f"{prefix}@{validated_sha} # {tag} {tail}"
        else:
            new_body = f"{prefix}@{validated_sha}{match.group('sha_tail')}"
        if new_body != body:
            changed += 1
        out.append(new_body + eol)
    return "".join(out), changed


def _check_only_expression(later: Sequence[str]) -> str | None:
    if not later:
        return None
    if len(later) == 1:
        return f"${{{{ inputs.from_stage == '{later[0]}' }}}}"
    names = json.dumps(list(later), separators=(",", ":"))
    return f"${{{{ contains(fromJSON('{names}'), inputs.from_stage) }}}}"


def _rewrite_stage_job(block: list[str], stages: tuple[str, ...], index: int) -> tuple[list[str], int]:
    want_needs = "release" if index == 0 else f"[release, {stages[index - 1]}]"
    want_check_only = _check_only_expression(stages[index + 1 :])
    changed = 0
    out: list[str] = []
    in_with = False
    with_indent = 0
    with_key_indent: str | None = None
    last_with_out_idx: int | None = None
    last_with_eol = "\n"
    saw_check_only = False

    for i, line in enumerate(block):
        body, eol = _split_eol(line)
        if i == 0:
            out.append(line)
            continue
        stripped = body.strip()
        indent = _indent_width(body)
        if in_with and stripped and indent <= with_indent:
            in_with = False

        if not in_with:
            needs_match = _NEEDS_LINE.match(body)
            if needs_match:
                new_body = f"{needs_match.group('indent')}needs: {want_needs}{needs_match.group('tail')}"
                if new_body != body:
                    changed += 1
                out.append(new_body + eol)
                continue
            with_match = _WITH_HEADER.match(body)
            if with_match:
                in_with = True
                with_indent = len(with_match.group("indent"))
                out.append(line)
                continue
            out.append(line)
            continue

        if stripped:
            check_match = _CHECK_ONLY_LINE.match(body)
            if check_match:
                saw_check_only = True
                if want_check_only is None:
                    changed += 1
                    continue
                new_body = (
                    f"{check_match.group('indent')}check-only: {want_check_only}{check_match.group('tail')}"
                )
                if new_body != body:
                    changed += 1
                out.append(new_body + eol)
                last_with_out_idx = len(out) - 1
                last_with_eol = eol or last_with_eol
                continue
            if with_key_indent is None and not stripped.startswith("#"):
                with_key_indent = body[:indent]
            out.append(line)
            last_with_out_idx = len(out) - 1
            last_with_eol = eol or last_with_eol
        else:
            out.append(line)

    if want_check_only is not None and not saw_check_only and last_with_out_idx is not None:
        key_indent = with_key_indent if with_key_indent is not None else " " * (with_indent + 2)
        if not out[last_with_out_idx].endswith(("\n", "\r\n")):
            out[last_with_out_idx] += last_with_eol
        out.insert(last_with_out_idx + 1, f"{key_indent}check-only: {want_check_only}{last_with_eol}")
        changed += 1

    return out, changed


def rewrite_db_stages(text: str, stages: Sequence[str]) -> tuple[str, int]:
    """Rewrite db.yml so only the selected stages exist in from_stage, stage jobs and drift matrix."""
    selected = validate_stages(stages)
    selected_set = set(selected)
    stage_index = {stage: idx for idx, stage in enumerate(selected)}
    lines = text.splitlines(keepends=True)
    if not lines:
        return text, 0

    out: list[str] = []
    changed = 0
    in_from_stage = False
    from_stage_indent = 0
    in_jobs = False
    job_indent: int | None = None
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        body, eol = _split_eol(line)
        stripped = body.strip()
        indent = _indent_width(body)

        if stripped and not stripped.startswith("#") and indent == 0:
            in_from_stage = False
            in_jobs = body.split("#", 1)[0].strip() == "jobs:"
            job_indent = None
            out.append(line)
            i += 1
            continue

        if not in_jobs:
            if in_from_stage and stripped and indent <= from_stage_indent:
                in_from_stage = False
            if not in_from_stage:
                fs_match = _FROM_STAGE_HEADER.match(body)
                if fs_match:
                    in_from_stage = True
                    from_stage_indent = len(fs_match.group("indent"))
                out.append(line)
                i += 1
                continue
            opt_match = _OPTIONS_LINE.match(body)
            if opt_match:
                new_body = (
                    f"{opt_match.group('indent')}options: [{', '.join(selected)}]{opt_match.group('tail')}"
                )
                if new_body != body:
                    changed += 1
                out.append(new_body + eol)
                i += 1
                continue
            def_match = _DEFAULT_LINE.match(body)
            if def_match:
                new_body = f"{def_match.group('indent')}default: {selected[0]}{def_match.group('tail')}"
                if new_body != body:
                    changed += 1
                out.append(new_body + eol)
                i += 1
                continue
            out.append(line)
            i += 1
            continue

        if stripped and not stripped.startswith("#") and job_indent is None:
            job_indent = indent

        if job_indent is not None and indent == job_indent and (job_match := _JOB_HEADER.match(body)):
            job_name = job_match.group("name")
            j = i + 1
            while j < n:
                next_body, _ = _split_eol(lines[j])
                if next_body.strip() and _indent_width(next_body) <= job_indent:
                    break
                j += 1
            block = lines[i:j]
            if job_name in STAGES:
                if job_name not in selected_set:
                    changed += 1
                else:
                    rewritten, block_changes = _rewrite_stage_job(block, selected, stage_index[job_name])
                    out.extend(rewritten)
                    changed += block_changes
            elif job_name == "drift":
                for dline in block:
                    dbody, _ = _split_eol(dline)
                    dmatch = _DRIFT_STAGE_LINE.match(dbody)
                    if dmatch and dmatch.group("stage") not in selected_set:
                        changed += 1
                    else:
                        out.append(dline)
            else:
                out.extend(block)
            i = j
            continue

        out.append(line)
        i += 1

    if changed and lines[-1].strip():
        while out and not out[-1].strip():
            out.pop()
    return "".join(out), changed


def _toml_env_stage(table: str) -> str | None:
    """Return the canonical promotion stage for `[env.<stage>]` or `[env.<stage>.*]`, else None."""
    stripped = table.strip()
    if not stripped.startswith("env."):
        return None
    stage = stripped[4:].split(".", 1)[0].strip()
    return stage if stage in STAGES else None


def rewrite_toml_stages(text: str, stages: Sequence[str]) -> tuple[str, int]:
    """Keep only `[env.<stage>]` blocks for the selected stages in azsqlcd.toml."""
    selected_set = set(validate_stages(stages))
    lines = text.splitlines(keepends=True)
    if not lines:
        return text, 0

    headers: list[tuple[int, str]] = []
    for idx, line in enumerate(lines):
        body, _ = _split_eol(line)
        match = _TOML_TABLE.match(body)
        if match:
            headers.append((idx, match.group("table")))
    if not headers:
        return text, 0

    out: list[str] = list(lines[: headers[0][0]])
    changed = 0
    for pos, (start, table) in enumerate(headers):
        raw_end = headers[pos + 1][0] if pos + 1 < len(headers) else len(lines)
        stage = _toml_env_stage(table)
        if stage is None or stage in selected_set:
            out.extend(lines[start:raw_end])
            continue
        keep_from = raw_end
        next_kept = pos + 1 < len(headers) and (
            (next_stage := _toml_env_stage(headers[pos + 1][1])) is None or next_stage in selected_set
        )
        if next_kept:
            cursor = raw_end
            while cursor > start + 1 and lines[cursor - 1].lstrip(" \t").startswith("#"):
                cursor -= 1
            if cursor < raw_end and cursor > start + 1 and not lines[cursor - 1].strip():
                keep_from = cursor
        changed += 1
        out.extend(lines[keep_from:raw_end])

    if changed and lines[-1].strip():
        while out and not out[-1].strip():
            out.pop()
    return "".join(out), changed


def _text_files(root: Path, top: str) -> list[str]:
    """Relative POSIX paths of the files under root/top, or [top] for a file. Links are not followed."""
    start = root / top
    if start.is_file() and not start.is_symlink():
        return [top]
    found: list[str] = []
    for folder, folders, files in os.walk(start):
        folders[:] = sorted(name for name in folders if name not in CACHE_DIRS)
        for name in files:
            path = Path(folder) / name
            if not path.is_symlink():
                found.append(path.relative_to(root).as_posix())
    return found


def files_in_scope(root: Path) -> list[str]:
    """Every file that a port may rewrite, sorted."""
    found = {path for top in SCOPE for path in _text_files(root, top)}
    return sorted(found - set(NOT_REWRITTEN))


def _read(path: Path) -> str | None:
    """The text of a UTF-8 file with its line ends as they are; None for a file that is not text."""
    try:
        return path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return None


def port_files(
    root: Path,
    port: Port,
    check: bool,
    *,
    runs_on_light: str | None = None,
    runs_on_nonprod: str | None = None,
    runs_on_prod: str | None = None,
    pin_sha: str | None = None,
    stages: Sequence[str] | None = None,
) -> list[tuple[str, int]]:
    """(path, changes) for each file in scope that would change. Writes unless `check`."""
    light = validate_runner_json(runs_on_light) if runs_on_light is not None else None
    nonprod = validate_runner_json(runs_on_nonprod) if runs_on_nonprod is not None else None
    prod = validate_runner_json(runs_on_prod) if runs_on_prod is not None else None
    sha = validate_pin_sha(pin_sha) if pin_sha is not None else None
    selected_stages = validate_stages(stages) if stages is not None else None
    target_owner_repo = f"{port.new_owner}/{port.new_repo}"

    found: list[tuple[str, int]] = []
    for relative in files_in_scope(root):
        text = _read(root / relative)
        if text is None:
            continue
        new_text, count = rewrite(text, port)
        if selected_stages is not None:
            if relative in STAGE_DB_WORKFLOWS:
                new_text, n = rewrite_db_stages(new_text, selected_stages)
                count += n
            elif relative == TEMPLATE_TOML:
                new_text, n = rewrite_toml_stages(new_text, selected_stages)
                count += n
        if light is not None and _in_dirs(relative, WORKFLOW_DIRS, ".yml"):
            new_text, n = rewrite_runs_on_light(new_text, light)
            count += n
        if (nonprod is not None or prod is not None) and _in_dirs(relative, TEMPLATE_WORKFLOW_DIRS, ".yml"):
            new_text, n = rewrite_runs_on_db(new_text, nonprod=nonprod, prod=prod)
            count += n
        if sha is not None and _in_dirs(relative, WORKFLOW_DIRS, ".yml"):
            new_text, n = rewrite_pin_sha(new_text, target_owner_repo, sha)
            count += n
        if new_text != text:
            found.append((relative, count))
            if not check:
                # bytes, not text mode: text mode on Windows writes CRLF and the repository pins LF
                (root / relative).write_bytes(new_text.encode("utf-8"))
    return found


def references_in_tool_source(root: Path, port: Port) -> list[tuple[str, int]]:
    """(path, references) for each file of src/azsqlcd that names the old owner. Reads only."""
    found: list[tuple[str, int]] = []
    for relative in sorted(_text_files(root, TOOL_SOURCE)):
        text = _read(root / relative)
        count = rewrite(text, port)[1] if text is not None else 0
        if count:
            found.append((relative, count))
    return found


def run(
    root: Path,
    port: Port,
    check: bool,
    out: Callable[[str], None],
    *,
    runs_on_light: str | None = None,
    runs_on_nonprod: str | None = None,
    runs_on_prod: str | None = None,
    pin_sha: str | None = None,
    stages: Sequence[str] | None = None,
) -> int:
    found = port_files(
        root,
        port,
        check,
        runs_on_light=runs_on_light,
        runs_on_nonprod=runs_on_nonprod,
        runs_on_prod=runs_on_prod,
        pin_sha=pin_sha,
        stages=stages,
    )
    old, new = f"{port.old_owner}/{port.old_repo}", f"{port.new_owner}/{port.new_repo}"
    out(f"{'check' if check else 'port'}: {old} -> {new}")
    for path, count in found:
        out(f"{count:5d}  {path}")
    total = sum(count for _, count in found)
    in_source = references_in_tool_source(root, port)
    for path, count in in_source:
        out(f"{count:5d}  {path}  NOT CHANGED: this script does not rewrite the source of the tool")
    has_extras = any(
        option is not None for option in (runs_on_light, runs_on_nonprod, runs_on_prod, pin_sha, stages)
    )
    if has_extras:
        if check:
            out(f"{total} change(s) pending in {len(found)} file(s)")
        else:
            out(f"applied {total} change(s) in {len(found)} file(s)")
    elif check:
        out(f"{total} reference(s) to {port.old_owner} left in {len(found)} file(s)")
    else:
        out(f"rewrote {total} reference(s) in {len(found)} file(s)")
    if pin_sha is not None and not check:
        out(
            f"note: workflows are pinned to SHA {pin_sha}; pass --tool-sha {pin_sha} to "
            "scripts/setup_repo.py --print-azure (and --check-runners) so Entra OIDC "
            f"job_workflow_ref subjects match @{pin_sha}."
        )
    return 1 if in_source or (check and found) else 0


def _owner_and_repo(value: str) -> tuple[str, str]:
    owner, _, repo = value.partition("/")
    if not _OWNER_NAME.fullmatch(owner) or not _REPO_NAME.fullmatch(repo):
        raise argparse.ArgumentTypeError("must be OWNER/REPO")
    return owner, repo


def _runner_json_arg(value: str) -> str:
    try:
        return validate_runner_json(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _pin_sha_arg(value: str) -> str:
    try:
        return validate_pin_sha(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _stages_arg(value: str) -> tuple[str, ...]:
    try:
        return parse_stages(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def main(argv: Sequence[str] | None = None, root: Path | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Rewrite the references to the tool repository after a copy to another organisation."
    )
    parser.add_argument("--org", required=True, metavar="NEW_ORG", help="owner, in the letter case of GitHub")
    parser.add_argument("--repo", metavar="NEW_REPO_NAME", help="new repository name (default: no change)")
    parser.add_argument(
        "--from",
        dest="source",
        type=_owner_and_repo,
        default=_owner_and_repo(SOURCE),
        metavar="OWNER/REPO",
        help=f"the references to replace (default: {SOURCE})",
    )
    parser.add_argument("--check", action="store_true", help="change nothing; exit 1 if a change is needed")
    parser.add_argument(
        "--runs-on-light",
        type=_runner_json_arg,
        metavar="JSON",
        help="JSON runner expression replacing default '\"ubuntu-latest\"' and runs-on: ubuntu-latest",
    )
    parser.add_argument(
        "--runs-on-nonprod",
        type=_runner_json_arg,
        metavar="JSON",
        help='JSON runner expression replacing \'{"group":"azsql-nonprod"}\' in template/example workflows',
    )
    parser.add_argument(
        "--runs-on-prod",
        type=_runner_json_arg,
        metavar="JSON",
        help='JSON runner expression replacing \'{"group":"azsql-prod"}\' in template/example workflows',
    )
    parser.add_argument(
        "--pin-sha",
        type=_pin_sha_arg,
        metavar="SHA",
        help="pin OWNER/REPO workflow and action uses: lines to a 40-hex commit SHA",
    )
    parser.add_argument(
        "--stages",
        type=_stages_arg,
        metavar="STAGES",
        help=f"ordered comma-separated subset of {','.join(STAGES)} for db.yml and template azsqlcd.toml",
    )
    args = parser.parse_args(argv)
    old_owner, old_repo = args.source
    new_repo = args.repo if args.repo is not None else old_repo
    if not _OWNER_NAME.fullmatch(args.org):
        parser.error("--org is the name of the organisation only: letters, digits and '-', no URL, no '/'")
    if not _REPO_NAME.fullmatch(new_repo) or new_repo in (".", "..") or new_repo.lower().endswith(".git"):
        parser.error("--repo is the name of the repository only: letters, digits, '.', '_' and '-'")
    port = Port(old_owner=old_owner, old_repo=old_repo, new_owner=args.org, new_repo=new_repo)
    return run(
        root or Path(__file__).resolve().parent.parent,
        port,
        args.check,
        print,
        runs_on_light=args.runs_on_light,
        runs_on_nonprod=args.runs_on_nonprod,
        runs_on_prod=args.runs_on_prod,
        pin_sha=args.pin_sha,
        stages=args.stages,
    )


if __name__ == "__main__":
    sys.exit(main())
