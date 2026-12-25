"""Mechanical integrity tests (positive + negative regressions) for AGENTS.md, .agents/skills/, and docs/."""

from __future__ import annotations

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_check_docs():
    spec = importlib.util.spec_from_file_location("check_docs", ROOT / "scripts" / "check_docs.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_minimal_repo(tmp: Path) -> Path:
    (tmp / "docs").mkdir(parents=True)
    (tmp / ".agents" / "skills" / "demo-a").mkdir(parents=True)
    (tmp / ".agents" / "skills" / "demo-b").mkdir(parents=True)
    (tmp / ".claude").mkdir(parents=True)
    (tmp / "relic" / "mod").mkdir(parents=True)

    (tmp / "AGENTS.md").write_text(
        "# AGENTS\n"
        "- [a](.agents/skills/demo-a/SKILL.md)\n"
        "- [b](.agents/skills/demo-b/SKILL.md)\n",
        encoding="utf-8",
    )
    os.symlink("AGENTS.md", tmp / "CLAUDE.md")
    os.symlink("../.agents/skills", tmp / ".claude" / "skills")

    (tmp / "relic" / "mod" / "AGENTS.md").write_text(
        "# Mod\nSee [doc](../../docs/guide.md).\n",
        encoding="utf-8",
    )
    os.symlink("AGENTS.md", tmp / "relic" / "mod" / "CLAUDE.md")

    (tmp / "docs" / "guide.md").write_text(
        "# Guide\n\n## Alpha\n\nText.\n",
        encoding="utf-8",
    )
    for name in ("demo-a", "demo-b"):
        (tmp / ".agents" / "skills" / name / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: Trigger for {name}.\n---\n\n"
            f"# {name}\nSee [guide](../../../docs/guide.md#alpha).\n",
            encoding="utf-8",
        )
    return tmp


class TestDocsIntegrity(unittest.TestCase):
    def setUp(self) -> None:
        self.mod = _load_check_docs()

    def test_real_repo_passes_all_checks(self) -> None:
        blocking, _ = self.mod.check_repo(ROOT, check_stale=False)
        self.assertEqual(blocking, [], "\n".join(blocking))

    def test_minimal_fixture_passes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_minimal_repo(Path(td))
            blocking, _ = self.mod.check_repo(repo)
            self.assertEqual(blocking, [])

    def test_markdown_links_titles_inline_code_parens_and_reference_links(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_minimal_repo(Path(td))
            (repo / "docs" / "file(1).md").write_text("# OK\n", encoding="utf-8")
            (repo / "docs" / "guide.md").write_text(
                "# Guide\n\n"
                'Valid title: [t](file(1).md "doc title")\n'
                "Inline code ignored: `[sample](missing.md)`\n"
                "Broken ref: [broken][bad]\n"
                "Forbidden file url: [local](file:///tmp/x.md)\n"
                "Invalid frag punct: [badfrag](#guide!)\n\n"
                "[bad]: missing-ref.md\n",
                encoding="utf-8",
            )
            blocking, _ = self.mod.check_repo(repo)
            joined = "\n".join(blocking)
            self.assertNotIn("file(1).md", joined)
            self.assertNotIn("missing.md", joined)
            self.assertIn("missing-ref.md", joined)
            self.assertIn("file://", joined)
            self.assertIn("missing self anchor #guide!", joined)

    def test_duplicate_heading_anchors_are_collision_free(self) -> None:
        anchors = self.mod.extract_anchors("## a\n## a-1\n## a\n## a\n")
        self.assertEqual(anchors, {"a", "a-1", "a-2", "a-3"})

    def test_citation_direction_and_skill_name_mentions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_minimal_repo(Path(td))
            (repo / "docs" / "guide.md").write_text(
                "# Guide\n"
                "Bad link to AGENTS: [a](../relic/mod/AGENTS.md)\n"
                "Bare skill mention: please follow demo-a\n",
                encoding="utf-8",
            )
            (repo / ".agents" / "skills" / "demo-a" / "SKILL.md").write_text(
                "---\nname: demo-a\ndescription: Trigger.\n---\n"
                "Bad link to AGENTS: [a](../../../relic/mod/AGENTS.md)\n"
                "Cross skill mention: see demo-b\n",
                encoding="utf-8",
            )
            blocking, _ = self.mod.check_repo(repo)
            joined = "\n".join(blocking)
            self.assertIn("docs may only link to docs/", joined)
            self.assertIn("docs must not reference skill `demo-a`", joined)
            self.assertIn("skill may only link to docs/ or own references/", joined)
            self.assertIn("skill must not reference another skill `demo-b`", joined)

    def test_commented_routing_link_and_nested_references_are_caught(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_minimal_repo(Path(td))
            (repo / "AGENTS.md").write_text(
                "# AGENTS\n"
                "<!-- [a](.agents/skills/demo-a/SKILL.md) -->\n"
                "- [b](.agents/skills/demo-b/SKILL.md)\n",
                encoding="utf-8",
            )
            nested = repo / ".agents" / "skills" / "demo-b" / "references" / "sub"
            nested.mkdir(parents=True)
            (nested / "extra.md").write_text("# Extra\n", encoding="utf-8")

            blocking, _ = self.mod.check_repo(repo)
            joined = "\n".join(blocking)
            self.assertIn("missing active Markdown link to skill: .agents/skills/demo-a/SKILL.md", joined)
            self.assertIn("unlinked reference file: references/sub/extra.md", joined)

    def test_frontmatter_symlinks_privacy_and_escape_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = _make_minimal_repo(Path(td))
            # Absolute symlink should fail
            (repo / "CLAUDE.md").unlink()
            os.symlink(str((repo / "AGENTS.md").resolve()), repo / "CLAUDE.md")
            # Duplicate frontmatter key & comment-only description
            (repo / ".agents" / "skills" / "demo-a" / "SKILL.md").write_text(
                "---\nname: demo-a\nname: demo-a\ndescription: # empty\n---\n# A\n",
                encoding="utf-8",
            )
            # Personal path & hidden bidi char & out-of-repo link
            (repo / "docs" / "guide.md").write_text(
                "# Guide\n"
                "Path: /home/alice/secret/repo\n"
                "Hidden: ok\u200btext\n"
                "Escape: [out](../../outside.md)\n",
                encoding="utf-8",
            )
            blocking, _ = self.mod.check_repo(repo)
            joined = "\n".join(blocking)
            self.assertIn("symlink target must be relative", joined)
            self.assertIn("duplicate frontmatter key `name`", joined)
            self.assertIn("frontmatter missing non-empty description", joined)
            self.assertIn("personal home absolute path detected", joined)
            self.assertIn("hidden control or bidi character detected", joined)
            self.assertIn("link escapes allowed repository scope", joined)


if __name__ == "__main__":
    unittest.main()
