# scripts/test_pr_template.py — the org-default pull request template asks the two review questions.
#
# GitHub serves a public `.github` repo's PR template to every BJGLLC repo that has no template of its
# own, so this one file is the template for most gated repos (claude-dotfiles and the cd-* sites keep
# their own). The checks guard structure, not wording: each question is a level-2 heading outside a
# code fence, so the author gets a section to fill in; and the repo holds exactly one PR template, so
# no second file can shadow this one. Each check has a seeded case proving it can fail.
import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TEMPLATE = REPO / ".github" / "pull_request_template.md"
QUESTIONS = ("How was this tested?", "How do we undo it?")


def norm(text):
    """Lower-case, markdown emphasis and backticks dropped, whitespace collapsed."""
    return re.sub(r"\s+", " ", re.sub(r"[*_`]", "", text)).strip().lower()


def headings(md, level=2):
    """Every heading of exactly `level` outside fenced code."""
    out, fence, mark = [], False, "#" * level + " "
    for line in md.splitlines():
        if line.lstrip().startswith("```"):
            fence = not fence
        elif not fence and line.startswith(mark):
            out.append(line[len(mark):].strip())
    return out


def template_gaps(md):
    heads = {norm(h) for h in headings(md)}
    return [q for q in QUESTIONS if norm(q) not in heads]


def pr_templates(root):
    """Every PR template file or folder GitHub would read, in any of its three places, any case."""
    found = []
    for place in (root, root / ".github", root / "docs"):
        if place.is_dir():
            found += [p for p in place.iterdir() if p.name.lower().startswith("pull_request_template")]
    return sorted(found)


class OrgDefaultTemplate(unittest.TestCase):
    def test_template_asks_both_questions(self):
        self.assertEqual(template_gaps(TEMPLATE.read_text()), [])

    def test_missing_question_is_caught(self):
        self.assertEqual(template_gaps("## Summary\n\n## How was this tested?\n"), ["How do we undo it?"])

    def test_question_in_prose_is_not_a_section(self):
        self.assertEqual(template_gaps("How was this tested? How do we undo it?\n"), list(QUESTIONS))

    def test_heading_inside_a_fence_does_not_count(self):
        md = "```\n## How was this tested?\n## How do we undo it?\n```\n"
        self.assertEqual(template_gaps(md), list(QUESTIONS))

    def test_rewording_around_the_questions_passes(self):
        md = "## What and why\n\nx\n\n## **How was this tested?**\n\n## How do we `undo` it?\n"
        self.assertEqual(template_gaps(md), [])

    def test_repo_holds_exactly_one_pr_template(self):
        self.assertEqual(pr_templates(REPO), [TEMPLATE])

    def test_a_second_template_is_caught(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".github").mkdir()
            (root / ".github" / "pull_request_template.md").write_text("x")
            (root / "PULL_REQUEST_TEMPLATE.md").write_text("y")
            self.assertEqual(len(pr_templates(root)), 2)


if __name__ == "__main__":
    unittest.main()
