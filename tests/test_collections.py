#!/usr/bin/env python3
"""Tests proving all five fake-out audit layers reject bad inputs and pass valid ones."""

import gzip
import hashlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
VALIDATE = ROOT / "scripts" / "validate_collections.py"
BUILD = ROOT / "scripts" / "build_collections.py"


class TestCollectionsValidatorAndBuilder(unittest.TestCase):
    def _copy_valid_workspace(self, base: Path) -> tuple[Path, Path]:
        col_dir = base / "collections"
        aud_dir = base / "audit"
        shutil.copytree(FIXTURES / "collections", col_dir)
        shutil.copytree(FIXTURES / "audit", aud_dir)
        return col_dir, aud_dir

    def _run_validate(self, col_dir: Path, aud_dir: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(VALIDATE),
                "--collections-dir",
                str(col_dir),
                "--audit-dir",
                str(aud_dir),
                "--games-tsv",
                str(FIXTURES / "games.tsv"),
                "--retro-dir",
                str(FIXTURES),
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    def _run_build(self, col_dir: Path, aud_dir: Path, out_file: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(BUILD),
                "--collections-dir",
                str(col_dir),
                "--audit-dir",
                str(aud_dir),
                "--games-tsv",
                str(FIXTURES / "games.tsv"),
                "--retro-dir",
                str(FIXTURES),
                "--out",
                str(out_file),
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_valid_collections_pass_and_build_deterministically(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            col_dir, aud_dir = self._copy_valid_workspace(base)
            # Layer 1: staging drafts alongside collections must be ignored cleanly.
            staging = base / "staging"
            staging.mkdir()
            (staging / "unverified.draft.tsv").write_text("bad\tdraft\n", encoding="utf-8")

            vres = self._run_validate(col_dir, aud_dir)
            self.assertEqual(vres.returncode, 0, msg=vres.stderr)

            out1 = base / "collections1.tsv.gz"
            out2 = base / "collections2.tsv.gz"
            bres1 = self._run_build(col_dir, aud_dir, out1)
            bres2 = self._run_build(col_dir, aud_dir, out2)
            self.assertEqual(bres1.returncode, 0, msg=bres1.stderr)
            self.assertEqual(bres2.returncode, 0, msg=bres2.stderr)

            gz1 = out1.read_bytes()
            gz2 = out2.read_bytes()
            self.assertEqual(hashlib.sha256(gz1).hexdigest(), hashlib.sha256(gz2).hexdigest())
            self.assertEqual(gz1[4:8], b"\x00\x00\x00\x00")  # deterministic mtime=0

            lines = gzip.decompress(gz1).decode("utf-8").splitlines()
            self.assertEqual(lines[0], "kgb-collections\t1")
            c_rows = [line for line in lines[1:] if line.startswith("C\t")]
            m_rows = [line for line in lines[1:] if line.startswith("M\t")]
            self.assertEqual(len(c_rows), 2)
            self.assertEqual(len(m_rows), 5)
            self.assertIn(
                "C\t3ds-sample-top3\t3ds\tgraphics\tGraphically Impressive Sample\t"
                "Retro Countdown Lab\thttps://example.org/videos/3ds-top3\t3",
                c_rows,
            )
            self.assertEqual(m_rows[0].split("\t")[:4], ["M", "3ds-sample-top3", "1", "00040000FFF00100"])
            self.assertEqual(m_rows[3].split("\t")[:4], ["M", "3ds-sample-top3", "HM", "000480044B533145"])
            self.assertEqual(m_rows[4].split("\t")[:4], ["M", "nds-sample-top1", "1", "A1NE"])

    def test_layer1_rejects_unverified_status_stray_file_and_long_note(self):
        with tempfile.TemporaryDirectory() as tmp:
            col_dir, aud_dir = self._copy_valid_workspace(Path(tmp) / "c1")
            cat = col_dir / "catalog.tsv"
            cat.write_text(cat.read_text(encoding="utf-8").replace("\tverified", "\tdraft", 1), encoding="utf-8")
            res = self._run_validate(col_dir, aud_dir)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Layer 1", res.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            col_dir, aud_dir = self._copy_valid_workspace(Path(tmp) / "c2")
            (col_dir / "unregistered.tsv").write_text("slot_rank\ttitle_id_or_key\tnote\n", encoding="utf-8")
            res = self._run_validate(col_dir, aud_dir)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Layer 1", res.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            col_dir, aud_dir = self._copy_valid_workspace(Path(tmp) / "c3")
            entry_file = col_dir / "nds-sample-top1.tsv"
            entry_file.write_text(
                "slot_rank\ttitle_id_or_key\tnote\n"
                f"1\tA1NE\t{'x' * 121}\n",
                encoding="utf-8",
            )
            res = self._run_validate(col_dir, aud_dir)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Layer 1", res.stderr)

    def test_layer2_rejects_rank_gaps_extra_slots_and_duplicate_keys(self):
        # Gap in slots (missing rank 2)
        with tempfile.TemporaryDirectory() as tmp:
            col_dir, aud_dir = self._copy_valid_workspace(Path(tmp) / "gap")
            (col_dir / "3ds-sample-top3.tsv").write_text(
                "slot_rank\ttitle_id_or_key\tnote\n"
                "1\t00040000FFF00100\tOne\n"
                "3\t00040000FFF00A00\tThree\n",
                encoding="utf-8",
            )
            res = self._run_validate(col_dir, aud_dir)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Layer 2", res.stderr)

        # Extra slot (4 ranked slots when expected_count=3)
        with tempfile.TemporaryDirectory() as tmp:
            col_dir, aud_dir = self._copy_valid_workspace(Path(tmp) / "extra")
            (col_dir / "3ds-sample-top3.tsv").write_text(
                "slot_rank\ttitle_id_or_key\tnote\n"
                "1\t00040000FFF00100\tOne\n"
                "2\t00040000FFF00500\tTwo\n"
                "3\t00040000FFF00A00\tThree\n"
                "4\t00040000FFF00200\tFour\n",
                encoding="utf-8",
            )
            res = self._run_validate(col_dir, aud_dir)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Layer 2", res.stderr)

        # Duplicate game key between ranked and HM
        with tempfile.TemporaryDirectory() as tmp:
            col_dir, aud_dir = self._copy_valid_workspace(Path(tmp) / "dup")
            text = (col_dir / "3ds-sample-top3.tsv").read_text(encoding="utf-8")
            (col_dir / "3ds-sample-top3.tsv").write_text(
                text.replace("000480044B533145", "00040000FFF00100"),
                encoding="utf-8",
            )
            res = self._run_validate(col_dir, aud_dir)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Layer 2", res.stderr)

    def test_layer3_rejects_unknown_or_addon_catalog_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            col_dir, aud_dir = self._copy_valid_workspace(Path(tmp) / "unknown")
            for p in (col_dir / "3ds-sample-top3.tsv", aud_dir / "3ds-sample-top3.audit.tsv"):
                p.write_text(p.read_text(encoding="utf-8").replace("00040000FFF00A00", "00040000DEAD0000"), encoding="utf-8")
            res = self._run_validate(col_dir, aud_dir)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Layer 3", res.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            col_dir, aud_dir = self._copy_valid_workspace(Path(tmp) / "addon")
            for p in (col_dir / "3ds-sample-top3.tsv", aud_dir / "3ds-sample-top3.audit.tsv"):
                p.write_text(p.read_text(encoding="utf-8").replace("00040000FFF00A00", "0004000EFFF00100"), encoding="utf-8")
            res = self._run_validate(col_dir, aud_dir)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Layer 3", res.stderr)

    def test_layer4_rejects_excluded_fakeout_inline_and_master_denylist(self):
        # Case A: fake-out key appears in slot's own fakeouts_excluded column
        with tempfile.TemporaryDirectory() as tmp:
            col_dir, aud_dir = self._copy_valid_workspace(Path(tmp) / "inline_fakeout")
            for p in (col_dir / "3ds-sample-top3.tsv", aud_dir / "3ds-sample-top3.audit.tsv"):
                p.write_text(p.read_text(encoding="utf-8").replace("00040000FFF00A00", "00040000FFF00800"), encoding="utf-8")
            # Clear master denylist so inline fakeouts_excluded alone triggers rejection.
            (aud_dir / "excluded_fakeouts.tsv").write_text(
                "collection_id\tsource_url\tplatform\tfakeout_key\tfakeout_name\tslot_rank\tfakeout_ts\treason\n",
                encoding="utf-8",
            )
            res = self._run_validate(col_dir, aud_dir)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Layer 4", res.stderr)

        # Case B: fake-out key listed only in master excluded_fakeouts.tsv (same source_url + platform)
        with tempfile.TemporaryDirectory() as tmp:
            col_dir, aud_dir = self._copy_valid_workspace(Path(tmp) / "master_fakeout")
            audit_file = aud_dir / "3ds-sample-top3.audit.tsv"
            audit_file.write_text(
                audit_file.read_text(encoding="utf-8")
                .replace("00040000FFF00800@07:58[comedic_fakeout]", "")
                .replace("00040000FFF00A00", "00040000FFF00800"),
                encoding="utf-8",
            )
            col_file = col_dir / "3ds-sample-top3.tsv"
            col_file.write_text(
                col_file.read_text(encoding="utf-8").replace("00040000FFF00A00", "00040000FFF00800"),
                encoding="utf-8",
            )
            res = self._run_validate(col_dir, aud_dir)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Layer 4", res.stderr)

        # Case C: malformed fakeouts_excluded token syntax
        with tempfile.TemporaryDirectory() as tmp:
            col_dir, aud_dir = self._copy_valid_workspace(Path(tmp) / "bad_token")
            af = aud_dir / "nds-sample-top1.audit.tsv"
            af.write_text(
                af.read_text(encoding="utf-8").replace("A2NE@00:55[comedic_fakeout]", "bad-token-no-ts"),
                encoding="utf-8",
            )
            res = self._run_validate(col_dir, aud_dir)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Layer 4", res.stderr)

    def test_empty_committed_collections_registry_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "empty.collections.tsv.gz"
            res = self._run_build(ROOT / "collections", ROOT / "audit", out_file)
            self.assertEqual(res.returncode, 0, msg=res.stderr)
            self.assertEqual(gzip.decompress(out_file.read_bytes()).decode("utf-8"), "kgb-collections\t1\n")

    def test_layer5_rejects_missing_reveal_ts_unconfirmed_recap_and_single_reviewer(self):
        # Missing reveal_ts
        with tempfile.TemporaryDirectory() as tmp:
            col_dir, aud_dir = self._copy_valid_workspace(Path(tmp) / "no_ts")
            af = aud_dir / "nds-sample-top1.audit.tsv"
            af.write_text(af.read_text(encoding="utf-8").replace("\t01:12\t", "\t\t"), encoding="utf-8")
            out_file = Path(tmp) / "should_not_exist.tsv.gz"
            res = self._run_build(col_dir, aud_dir, out_file)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Layer 5", res.stderr)
            self.assertFalse(out_file.exists())

        # recap_confirmed != yes
        with tempfile.TemporaryDirectory() as tmp:
            col_dir, aud_dir = self._copy_valid_workspace(Path(tmp) / "no_recap")
            af = aud_dir / "nds-sample-top1.audit.tsv"
            af.write_text(af.read_text(encoding="utf-8").replace("\tyes\t", "\tno\t"), encoding="utf-8")
            res = self._run_validate(col_dir, aud_dir)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Layer 5", res.stderr)

        # Identical reviewer_1 and reviewer_2 (not two-pass independent sign-off)
        with tempfile.TemporaryDirectory() as tmp:
            col_dir, aud_dir = self._copy_valid_workspace(Path(tmp) / "same_rev")
            af = aud_dir / "nds-sample-top1.audit.tsv"
            af.write_text(af.read_text(encoding="utf-8").replace("\tcarol\tdave", "\tcarol\tcarol"), encoding="utf-8")
            res = self._run_validate(col_dir, aud_dir)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Layer 5", res.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
