#!/usr/bin/env python3
"""Public repository hygiene, markdown single-line, and schema header checks."""

import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_PATTERNS = (
    ("macOS home path", re.compile(r"/" + "Users" + r"/")),
    ("Linux home path", re.compile(r"/" + "home" + r"/[a-z0-9_.-]+/")),
    ("Windows home path", re.compile(r"C:\\\\" + "Users" + r"\\\\", re.IGNORECASE)),
    ("internal task ID", re.compile(r"\b" + "TASK" + r"-\d+\b", re.IGNORECASE)),
    ("internal decision ID", re.compile(r"\b" + "decision" + r"-\d+\b", re.IGNORECASE)),
    ("internal finding ID", re.compile(r"\b" + "finding" + r"-\d+\b", re.IGNORECASE)),
    ("internal card ID", re.compile(r"\b" + "q-" + r"[a-z0-9]{6}\b")),
    ("private workspace path", re.compile(r"local/" + "hub3d")),
    ("private ledger path", re.compile(r"\b" + "backlog" + r"/")),
)


def tracked_files() -> list[Path]:
    res = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files"],
        capture_output=True,
        text=True,
        check=True,
    )
    return [ROOT / line for line in res.stdout.splitlines() if line]


class TestRepositoryHygiene(unittest.TestCase):
    def test_license_is_gpl3(self):
        lic = ROOT / "LICENSE"
        self.assertTrue(lic.is_file())
        self.assertEqual(lic.stat().st_size, 35_149)

    def test_no_private_paths_names_or_internal_ids(self):
        hits = []
        for path in tracked_files():
            if path.name == "LICENSE":
                continue
            text = path.read_text(encoding="utf-8")
            rel = path.relative_to(ROOT).as_posix()
            for lineno, line in enumerate(text.splitlines(), start=1):
                for label, pattern in FORBIDDEN_PATTERNS:
                    if pattern.search(line):
                        hits.append(f"{rel}:{lineno}: {label}")
        self.assertEqual(hits, [], msg="Public hygiene violations:\n" + "\n".join(hits))

    def test_markdown_paragraphs_and_lists_are_single_line(self):
        violations = []
        for path in tracked_files():
            if path.suffix != ".md":
                continue
            rel = path.relative_to(ROOT).as_posix()
            in_fence = False
            prev_kind = "blank"
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                stripped = line.strip()
                if stripped.startswith("```"):
                    in_fence = not in_fence
                    prev_kind = "fence"
                    continue
                if in_fence:
                    continue
                if not stripped:
                    prev_kind = "blank"
                    continue
                if stripped.startswith("#"):
                    prev_kind = "heading"
                    continue
                if stripped.startswith("|"):
                    prev_kind = "table"
                    continue
                if re.match(r"^(?:[-*]|\d+\.)\s+", stripped):
                    prev_kind = "list"
                    continue
                # Plain text line immediately following prose or a list item indicates hard wrapping.
                if prev_kind in ("prose", "list"):
                    violations.append(f"{rel}:{lineno}: hard-wrapped line after {prev_kind}")
                prev_kind = "prose"
        self.assertEqual(violations, [], msg="Markdown single-line violations:\n" + "\n".join(violations))

    def test_committed_headers_match_schemas(self):
        cat_first = (ROOT / "collections" / "catalog.tsv").read_text(encoding="utf-8").splitlines()[0]
        self.assertEqual(
            cat_first,
            "id\tplatform\tcategory\ttitle\tcreator\tsource_url\texpected_count\tstatus",
        )
        exc_first = (ROOT / "audit" / "excluded_fakeouts.tsv").read_text(encoding="utf-8").splitlines()[0]
        self.assertEqual(
            exc_first,
            "collection_id\tsource_url\tplatform\tfakeout_key\tfakeout_name\tslot_rank\tfakeout_ts\treason",
        )

    def test_ci_workflow_pins_actions_and_uses_venv_ruff(self):
        wf = ROOT / ".github" / "workflows" / "test.yml"
        self.assertTrue(wf.is_file(), ".github/workflows/test.yml missing")
        text = wf.read_text(encoding="utf-8")
        self.assertRegex(text, r"(?m)^permissions:\s*\n\s+contents:\s*read\s*$")
        self.assertRegex(text, r"uses:\s*actions/checkout@[0-9a-f]{40}\b")
        self.assertNotRegex(text, r"uses:\s*actions/checkout@v\d+")
        self.assertRegex(text, r"python3 -m venv\b")
        self.assertRegex(text, r"/bin/pip\S*\s+install\b[^\n]*\bruff==\d+\.\d+\.\d+")
        self.assertNotRegex(text, r"python3 -m pip install\b")


if __name__ == "__main__":
    unittest.main(verbosity=2)
