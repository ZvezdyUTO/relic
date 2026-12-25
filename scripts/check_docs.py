#!/usr/bin/env python3
"""Mechanical integrity checker for Relic's AI-friendly docs, AGENTS.md, and .agents/skills/.

Validates:
- Scoped four-layer document discovery (root AGENTS/README, module AGENTS, .agents/skills/**, docs/**).
- Relative Markdown links (inline, reference-style, optional titles, balanced parens) and exact `#anchor`
  targets (ATX + Setext headings, collision-free GitHub slugs).
- Backtick-quoted repository paths (`relic/...`, `tests/...`, `docs/...`, `scripts/...`, `.agents/...`) exist
  and stay inside the repository root.
- Strict citation direction:
  - root AGENTS.md / README.md -> module AGENTS, skills, docs, or repo assets
  - module AGENTS.md -> docs (or sibling README.md)
  - skill -> docs and own `references/` only (no cross-skill links, paths, or name mentions; no AGENTS links)
  - docs -> docs only (no skill links, paths, or name mentions; no AGENTS links)
- Skill frontmatter (`name` matches directory name, non-empty `description`, no duplicate keys), actual
  Markdown routing links in root `AGENTS.md` (not comments/code), and recursive `references/**/*.md` linking.
- Relative mirror symlinks: `CLAUDE.md -> AGENTS.md` and `.claude/skills -> ../.agents/skills`.
- Hygiene & privacy guards: rejects `file://` links, personal home absolute paths, and hidden control/bidi chars.
- Optional `--stale` advisory scan for temporal/stale wording in `docs/` and `.agents/skills/`.

Usage:
    python3 scripts/check_docs.py [--root <dir>] [--stale]
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path
from urllib.parse import unquote

SKILLS_REL = Path(".agents/skills")
MIRROR_SKILLS_REL = Path(".claude/skills")
REPO_PATH_RE = re.compile(
    r"^(relic|tests|docs|scripts|assets|\.agents|\.claude)/[A-Za-z0-9._/\-]+$"
)
PLACEHOLDER_RE = re.compile(r"[<>*${}…\s|]")
BACKTICK_RE = re.compile(r"`([^`\n]+)`")
ATX_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)(?:\s+#+\s*)?$")
SETEXT_UNDERLINE_RE = re.compile(r"^\s*(=+|-+)\s*$")
FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
REF_DEF_RE = re.compile(r"^ {0,3}\[([^\]]+)\]:\s*(\S+)(?:\s+(?:\"[^\"]*\"|'[^']*'|\([^)]*\)))?\s*$")
STALE_WORDS_RE = re.compile(r"本次|此前|当前版本|本阶段|重构期|这一轮|那一轮|后续(?:补|删)|待办")
PERSONAL_PATH_RE = re.compile(
    r"(?:/Users/[A-Za-z0-9._-]+/|/home/[A-Za-z0-9._-]+/|/data\d*/home/[A-Za-z0-9._-]+/|[A-Za-z]:\\Users\\[A-Za-z0-9._-]+\\)"
)
HIDDEN_CONTROL_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
TOP_SKIP_DIRS = {".git", ".venv", "__pycache__", "data", "node_modules", ".pytest_cache"}


def github_slug(heading: str) -> str:
    """Generate GitHub-style heading anchor slug (preserving CJK characters)."""
    text = heading.strip().lower()
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    cleaned: list[str] = []
    for ch in text:
        if ch.isalnum() or ch in (" ", "-", "_") or "\u4e00" <= ch <= "\u9fff":
            cleaned.append(ch)
    # GitHub replaces each space with '-' (preserving consecutive hyphens when present)
    return "".join("-" if ch == " " else ch for ch in "".join(cleaned).strip())


def iter_non_fenced_lines(md_text: str) -> list[tuple[int, str]]:
    """Return (1-based line_no, line) outside fenced code blocks, matching fence char and length."""
    out: list[tuple[int, str]] = []
    fence_char: str | None = None
    fence_len = 0
    for ln, line in enumerate(md_text.splitlines(), start=1):
        if fence_char is None:
            m = FENCE_OPEN_RE.match(line)
            if m:
                seq = m.group(1)
                fence_char = seq[0]
                fence_len = len(seq)
                continue
            out.append((ln, line))
        else:
            close_re = re.compile(rf"^ {{0,3}}{re.escape(fence_char)}{{{fence_len},}}\s*$")
            if close_re.match(line):
                fence_char = None
                fence_len = 0
    return out


def strip_html_comments_preserving_lines(lines: list[tuple[int, str]]) -> list[tuple[int, str]]:
    """Remove HTML comments (`<!-- ... -->`) across lines while preserving line numbers."""
    result: list[tuple[int, str]] = []
    in_comment = False
    for ln, line in lines:
        buf: list[str] = []
        i = 0
        n = len(line)
        while i < n:
            if not in_comment:
                start = line.find("<!--", i)
                if start == -1:
                    buf.append(line[i:])
                    break
                buf.append(line[i:start])
                in_comment = True
                i = start + 4
            else:
                end = line.find("-->", i)
                if end == -1:
                    break
                in_comment = False
                i = end + 3
        result.append((ln, "".join(buf)))
    return result


def strip_inline_code(line: str) -> str:
    """Replace inline code spans (`` `...` ``) with spaces so example links inside code are ignored."""
    out: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        if line[i] == "`":
            j = i
            while j < n and line[j] == "`":
                j += 1
            ticks = j - i
            end = line.find("`" * ticks, j)
            if end != -1:
                out.append(" " * (end + ticks - i))
                i = end + ticks
                continue
        out.append(line[i])
        i += 1
    return "".join(out)


def extract_anchors(md_text: str) -> set[str]:
    """Extract collision-free GitHub anchors from ATX and Setext headings outside code fences."""
    lines = strip_html_comments_preserving_lines(iter_non_fenced_lines(md_text))
    used: set[str] = set()

    def register(raw_heading: str) -> None:
        base = github_slug(raw_heading)
        if not base:
            return
        cand = base
        idx = 1
        while cand in used:
            cand = f"{base}-{idx}"
            idx += 1
        used.add(cand)

    for idx, (_ln, line) in enumerate(lines):
        m = ATX_HEADING_RE.match(line)
        if m:
            register(m.group(2))
            continue
        if idx > 0 and SETEXT_UNDERLINE_RE.match(line):
            prev_ln, prev_text = lines[idx - 1]
            if prev_ln == _ln - 1 and prev_text.strip() and not ATX_HEADING_RE.match(prev_text):
                register(prev_text)
    return used


def _parse_link_destination(raw: str) -> str:
    """Extract destination from Markdown `(dest "optional title")` or `(<dest>)`."""
    s = raw.strip()
    if not s:
        return ""
    if s.startswith("<"):
        end = s.find(">")
        return s[1:end].strip() if end != -1 else s[1:].strip()
    # Split off optional title after whitespace
    parts = s.split(None, 1)
    return parts[0].strip()


def extract_markdown_links(lines: list[tuple[int, str]]) -> list[tuple[int, str]]:
    """Extract (line_no, raw_target) for inline links and reference-style links outside inline code."""
    ref_defs: dict[str, str] = {}
    for _ln, line in lines:
        m = REF_DEF_RE.match(line)
        if m:
            label = m.group(1).strip().lower()
            ref_defs[label] = _parse_link_destination(m.group(2))

    links: list[tuple[int, str]] = []
    for ln, raw_line in lines:
        if REF_DEF_RE.match(raw_line):
            continue
        line = strip_inline_code(raw_line)
        i = 0
        n = len(line)
        while i < n:
            if line[i] == "[":
                # Find matching ']'
                close_b = line.find("]", i + 1)
                if close_b == -1:
                    break
                nxt = close_b + 1
                if nxt < n and line[nxt] == "(":
                    # Parse balanced parentheses for inline link target
                    depth = 1
                    j = nxt + 1
                    in_quote: str | None = None
                    while j < n and depth > 0:
                        ch = line[j]
                        if in_quote:
                            if ch == "\\" and j + 1 < n:
                                j += 2
                                continue
                            if ch == in_quote:
                                in_quote = None
                        else:
                            if ch in ('"', "'"):
                                in_quote = ch
                            elif ch == "(":
                                depth += 1
                            elif ch == ")":
                                depth -= 1
                        j += 1
                    if depth == 0:
                        dest = _parse_link_destination(line[nxt + 1 : j - 1])
                        if dest:
                            links.append((ln, dest))
                        i = j
                        continue
                elif nxt < n and line[nxt] == "[":
                    # Reference-style link: [text][label]
                    close_r = line.find("]", nxt + 1)
                    if close_r != -1:
                        label = line[nxt + 1 : close_r].strip().lower() or line[i + 1 : close_b].strip().lower()
                        if label in ref_defs:
                            links.append((ln, ref_defs[label]))
                        i = close_r + 1
                        continue
            i += 1
    return links


def parse_frontmatter(text: str) -> tuple[dict[str, str], list[str]]:
    """Strictly parse simple YAML frontmatter, reporting structural errors or duplicate keys."""
    lines = text.splitlines()
    errors: list[str] = []
    if not lines or lines[0].strip() != "---":
        return {}, ["missing YAML frontmatter"]
    meta: dict[str, str] = {}
    closed = False
    for i in range(1, len(lines)):
        line = lines[i]
        if line.strip() == "---":
            closed = True
            break
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in line:
            errors.append(f"invalid frontmatter line {i + 1}")
            continue
        k, v = line.split(":", 1)
        key = k.strip()
        if not key:
            errors.append(f"empty frontmatter key at line {i + 1}")
            continue
        if key in meta:
            errors.append(f"duplicate frontmatter key `{key}` at line {i + 1}")
            continue
        val = v.strip()
        if val.startswith("#"):
            val = ""
        elif val and val[0] in ('"', "'") and len(val) >= 2 and val[-1] == val[0]:
            val = val[1:-1].strip()
        meta[key] = val
    if not closed:
        errors.append("unclosed YAML frontmatter")
    return meta, errors


def is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def is_in_excluded_top_dir(path: Path, root: Path) -> bool:
    try:
        rel = path.relative_to(root)
    except ValueError:
        return True
    return bool(rel.parts and rel.parts[0] in TOP_SKIP_DIRS)


def discover_checked_markdown(root: Path, err: callable) -> list[Path]:
    """Discover only the four managed documentation layers, flagging unexpected symlinks."""
    found: list[Path] = []

    for top_name in ("AGENTS.md", "README.md"):
        p = root / top_name
        if p.is_symlink():
            err(top_name, None, "must be a regular file, not a symlink")
        elif p.is_file():
            found.append(p)

    # Module AGENTS.md under relic/
    relic_dir = root / "relic"
    if relic_dir.is_dir():
        for dirpath, dirnames, filenames in os.walk(relic_dir):
            dirnames[:] = sorted(d for d in dirnames if d not in TOP_SKIP_DIRS)
            for fname in sorted(filenames):
                if fname == "AGENTS.md":
                    p = Path(dirpath) / fname
                    if p.is_symlink():
                        err(p.relative_to(root).as_posix(), None, "AGENTS.md must not be a symlink")
                    else:
                        found.append(p)

    # Docs and skills trees
    for tree_rel in (Path("docs"), SKILLS_REL):
        tree = root / tree_rel
        if not tree.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(tree):
            clean_dirs: list[str] = []
            for d in sorted(dirnames):
                if d in TOP_SKIP_DIRS:
                    continue
                dp = Path(dirpath) / d
                if dp.is_symlink():
                    err(dp.relative_to(root).as_posix(), None, "symlink directory is not allowed in docs/skills")
                    continue
                clean_dirs.append(d)
            dirnames[:] = clean_dirs
            for fname in sorted(filenames):
                if not fname.endswith(".md"):
                    continue
                fp = Path(dirpath) / fname
                if fp.is_symlink():
                    err(fp.relative_to(root).as_posix(), None, "symlink markdown file is not allowed in docs/skills")
                    continue
                found.append(fp)

    return found


def skill_owner(path: Path, skills_real: Path) -> str | None:
    try:
        real = path.resolve(strict=True)
    except OSError:
        return None
    try:
        rel = real.relative_to(skills_real)
    except ValueError:
        return None
    return rel.parts[0] if rel.parts else None


def source_kind(rel: Path) -> str:
    posix = rel.as_posix()
    if posix in ("AGENTS.md", "README.md"):
        return "root_entry"
    if rel.name == "AGENTS.md":
        return "module_entry"
    if posix.startswith(f"{SKILLS_REL.as_posix()}/"):
        return "skill"
    return "docs"


def check_relative_symlink(link_path: Path, expected_raw: str, expected_target: Path, rel_str: str, err: callable) -> None:
    if not link_path.is_symlink():
        err(rel_str, None, f"must be a relative symlink pointing to `{expected_raw}`")
        return
    raw_target = os.readlink(link_path)
    if os.path.isabs(raw_target):
        err(rel_str, None, f"symlink target must be relative, got absolute `{raw_target}`")
        return
    try:
        if link_path.resolve(strict=True) != expected_target.resolve(strict=True):
            err(rel_str, None, f"symlink does not resolve to `{expected_raw}`")
    except OSError:
        err(rel_str, None, "broken symlink")


def check_repo(root: Path, *, check_stale: bool = False) -> tuple[list[str], list[str]]:
    root = root.resolve()
    blocking: list[str] = []
    advisory: list[str] = []

    def err(rel: str, ln: int | None, msg: str) -> None:
        loc = f"{rel}:{ln}" if ln else rel
        blocking.append(f"[docs] {loc} {msg}")

    def warn(rel: str, ln: int | None, msg: str) -> None:
        loc = f"{rel}:{ln}" if ln else rel
        advisory.append(f"[stale] {loc} {msg}")

    skills_dir = root / SKILLS_REL
    if not skills_dir.is_dir():
        err(SKILLS_REL.as_posix(), None, "missing .agents/skills directory")
        return blocking, advisory
    skills_real = skills_dir.resolve()
    docs_real = (root / "docs").resolve()

    # 1. Check .claude/skills relative symlink mirror
    check_relative_symlink(
        root / MIRROR_SKILLS_REL,
        "../.agents/skills",
        skills_dir,
        MIRROR_SKILLS_REL.as_posix(),
        err,
    )

    # 2. Discover skills & validate frontmatter + recursive references
    skill_names: set[str] = set()
    for child in sorted(skills_dir.iterdir()):
        if child.is_symlink():
            err(child.relative_to(root).as_posix(), None, "skill directory must not be a symlink")
            continue
        if not child.is_dir():
            continue
        name = child.name
        skill_names.add(name)
        skill_md = child / "SKILL.md"
        rel_skill = skill_md.relative_to(root).as_posix()
        if not skill_md.is_file() or skill_md.is_symlink():
            err(rel_skill, None, "missing regular SKILL.md")
            continue
        text = skill_md.read_text(encoding="utf-8")
        meta, fm_errs = parse_frontmatter(text)
        for fe in fm_errs:
            err(rel_skill, 1, fe)
        if meta.get("name") != name:
            err(rel_skill, 1, f"frontmatter name={meta.get('name')!r} must match directory {name!r}")
        if not meta.get("description"):
            err(rel_skill, 1, "frontmatter missing non-empty description")

        # Verify every references/**/*.md is linked via an actual Markdown link in SKILL.md
        refs_dir = child / "references"
        if refs_dir.is_dir():
            clean_lines = strip_html_comments_preserving_lines(iter_non_fenced_lines(text))
            linked_targets = {
                (skill_md.parent / unquote(target.partition("#")[0])).resolve()
                for _ln, target in extract_markdown_links(clean_lines)
                if target and not target.startswith(("http://", "https://", "mailto:", "#"))
            }
            for ref_file in sorted(refs_dir.rglob("*.md")):
                if ref_file.resolve() not in linked_targets:
                    ref_rel = ref_file.relative_to(child).as_posix()
                    err(rel_skill, None, f"unlinked reference file: {ref_rel}")

    # 3. Check root AGENTS.md has actual Markdown routing links to every skill
    root_agents = root / "AGENTS.md"
    if not root_agents.is_file():
        err("AGENTS.md", None, "missing root AGENTS.md")
    else:
        root_text = root_agents.read_text(encoding="utf-8")
        root_clean = strip_html_comments_preserving_lines(iter_non_fenced_lines(root_text))
        root_linked = {
            (root_agents.parent / unquote(target.partition("#")[0])).resolve()
            for _ln, target in extract_markdown_links(root_clean)
            if target and not target.startswith(("http://", "https://", "mailto:", "#"))
        }
        for sname in sorted(skill_names):
            expected_path = (skills_dir / sname / "SKILL.md").resolve()
            if expected_path not in root_linked:
                err("AGENTS.md", None, f"missing active Markdown link to skill: .agents/skills/{sname}/SKILL.md")

    # 4. Discover managed markdown files & check CLAUDE.md -> AGENTS.md relative symlinks
    md_files = discover_checked_markdown(root, err)
    for md in md_files:
        if md.name == "AGENTS.md":
            claude = md.parent / "CLAUDE.md"
            check_relative_symlink(
                claude,
                "AGENTS.md",
                md,
                claude.relative_to(root).as_posix(),
                err,
            )

    anchor_cache: dict[Path, set[str]] = {}

    def get_anchors(path: Path) -> set[str]:
        real = path.resolve()
        if real not in anchor_cache:
            anchor_cache[real] = extract_anchors(real.read_text(encoding="utf-8"))
        return anchor_cache[real]

    skill_name_pattern = (
        re.compile(
            r"(?<![A-Za-z0-9_-])(" + "|".join(re.escape(s) for s in sorted(skill_names, key=len, reverse=True)) + r")(?![A-Za-z0-9_-])"
        )
        if skill_names
        else None
    )

    # 5. Inspect every managed markdown file
    for md in md_files:
        rel = md.relative_to(root)
        rel_str = rel.as_posix()
        kind = source_kind(rel)
        own_skill = skill_owner(md, skills_real)
        text = md.read_text(encoding="utf-8")

        # Privacy & hygiene scan across the entire raw file (including comments & code blocks)
        for ln, raw_line in enumerate(text.splitlines(), start=1):
            if PERSONAL_PATH_RE.search(raw_line):
                err(rel_str, ln, "personal home absolute path detected")
            if HIDDEN_CONTROL_RE.search(raw_line):
                err(rel_str, ln, "hidden control or bidi character detected")

        non_fenced = iter_non_fenced_lines(text)
        clean_lines = strip_html_comments_preserving_lines(non_fenced)

        # Links & anchors + citation direction
        for ln, raw_target in extract_markdown_links(clean_lines):
            if raw_target.startswith("file://"):
                err(rel_str, ln, f"local file:// link is forbidden -> {raw_target}")
                continue
            if raw_target.startswith(("http://", "https://", "mailto:")):
                continue
            path_part, _, frag = raw_target.partition("#")
            frag = unquote(frag)
            if path_part:
                target_path = (md.parent / unquote(path_part)).resolve()
                if not is_within(target_path, root) or is_in_excluded_top_dir(target_path, root):
                    err(rel_str, ln, f"link escapes allowed repository scope -> {raw_target}")
                    continue
                if not target_path.exists():
                    err(rel_str, ln, f"broken relative link -> {raw_target}")
                    continue

                # Strict citation direction
                t_owner = skill_owner(target_path, skills_real)
                t_in_docs = is_within(target_path, docs_real)
                t_is_agents = target_path.name in ("AGENTS.md", "CLAUDE.md")
                if kind == "skill":
                    own_refs = (skills_real / (own_skill or "") / "references").resolve()
                    allowed = t_in_docs or is_within(target_path, own_refs)
                    if not allowed:
                        err(rel_str, ln, f"skill may only link to docs/ or own references/ -> {raw_target}")
                elif kind == "docs":
                    if not t_in_docs:
                        err(rel_str, ln, f"docs may only link to docs/ -> {raw_target}")
                elif kind == "module_entry":
                    sibling_readme = (md.parent / "README.md").resolve()
                    if not (t_in_docs or target_path == sibling_readme):
                        err(rel_str, ln, f"module AGENTS.md may only link to docs/ or sibling README -> {raw_target}")
                elif kind == "root_entry":
                    if t_is_agents and target_path == md.resolve():
                        pass

                if frag and target_path.is_file() and target_path.suffix == ".md":
                    if frag.lower() not in get_anchors(target_path):
                        err(rel_str, ln, f"missing anchor #{frag} in {path_part}")
            elif frag:
                if frag.lower() not in get_anchors(md):
                    err(rel_str, ln, f"missing self anchor #{frag}")

        # Per-line checks outside fences & HTML comments
        for ln, line in clean_lines:
            # Skill name mention check (bare identifier, backticks, or .agents/skills/<name> path)
            if skill_name_pattern and kind in ("skill", "docs"):
                for sm in skill_name_pattern.finditer(line):
                    mentioned = sm.group(1)
                    if kind == "docs":
                        err(rel_str, ln, f"docs must not reference skill `{mentioned}`")
                    elif kind == "skill" and mentioned != own_skill:
                        err(rel_str, ln, f"skill must not reference another skill `{mentioned}`")

            # Backtick-quoted repository paths
            for bm in BACKTICK_RE.finditer(line):
                token = bm.group(1).strip()
                if PLACEHOLDER_RE.search(token):
                    continue
                if not REPO_PATH_RE.match(token):
                    continue
                clean = token.rstrip("/")
                candidate = (root / clean).resolve()
                if not is_within(candidate, root) or is_in_excluded_top_dir(candidate, root):
                    err(rel_str, ln, f"backtick repo path escapes allowed scope -> `{token}`")
                elif not candidate.exists():
                    err(rel_str, ln, f"backtick repo path does not exist -> `{token}`")

            # Optional stale-word scan
            if check_stale and kind in ("skill", "docs"):
                for sw in STALE_WORDS_RE.finditer(line):
                    warn(rel_str, ln, f"temporal wording `{sw.group(0)}`")

    return blocking, advisory


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check Relic documentation and skill integrity.")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]), help="Repository root")
    parser.add_argument("--stale", action="store_true", help="Also report temporal/stale wording")
    ns = parser.parse_args(argv)

    root = Path(ns.root).resolve()
    blocking, advisory = check_repo(root, check_stale=ns.stale)
    for item in advisory:
        print(item)
    for item in blocking:
        print(item, file=sys.stderr)
    if blocking:
        print(f"check_docs failed with {len(blocking)} error(s).", file=sys.stderr)
        return 1
    print("check_docs passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
