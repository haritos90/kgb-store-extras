#!/usr/bin/env python3
"""Tests proving all five fake-out audit layers reject bad inputs and pass valid ones."""

import gzip
import hashlib
import importlib.util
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


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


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

    def test_layer3_recognizes_psx_serial_and_extended_catalog_keys(self):
        validator = load_module("scripts.validate_collections", VALIDATE)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            col_dir = base / "collections"
            aud_dir = base / "audit"
            retro_dir = base / "retro"
            col_dir.mkdir()
            aud_dir.mkdir()
            retro_dir.mkdir()

            (retro_dir / "psx.tsv").write_text(
                "serial\tdisc\tname\tregion\trev\ttags\tyear\tpublisher\tgenres\tplayers\tkinds\n"
                "SLUS-00067\t\tCastle Night (USA)\tUSA\t\t\t1997\tExample Studios\taction|adventure\t1\tbts\n"
                "SLES-01234-d2\t2\tDual Disc Tale (Europe)\tEurope\t\t\t1998\tSample Works\trpg\t1\tb\n",
                encoding="utf-8",
            )
            (col_dir / "catalog.tsv").write_text(
                "id\tplatform\tcategory\ttitle\tcreator\tsource_url\texpected_count\tstatus\n"
                "psx-sample-top1\tpsx\thidden_gems\tSample PSX Top 1\tRetro Lab\thttps://example.org/videos/psx-top1\t1\tverified\n",
                encoding="utf-8",
            )
            (col_dir / "psx-sample-top1.tsv").write_text(
                "slot_rank\ttitle_id_or_key\tnote\n"
                "1\tSLUS-00067\tLandmark gothic action platformer.\n",
                encoding="utf-8",
            )
            (aud_dir / "excluded_fakeouts.tsv").write_text(
                "collection_id\tsource_url\tplatform\tfakeout_key\tfakeout_name\tslot_rank\tfakeout_ts\treason\n",
                encoding="utf-8",
            )
            (aud_dir / "psx-sample-top1.audit.tsv").write_text(
                "collection_id\tplatform\tslot_rank\ttitle_id_or_key\treveal_ts\trecap_confirmed\tfakeouts_excluded\treviewer_1\treviewer_2\n"
                "psx-sample-top1\tpsx\t1\tSLUS-00067\t03:15\tyes\t\talice\tbob\n",
                encoding="utf-8",
            )

            res = subprocess.run(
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
                    str(retro_dir),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)

            # Unknown PSX serial still fails Layer 3.
            for p in (col_dir / "psx-sample-top1.tsv", aud_dir / "psx-sample-top1.audit.tsv"):
                p.write_text(p.read_text(encoding="utf-8").replace("SLUS-00067", "SLUS-99999"), encoding="utf-8")
            bad_res = subprocess.run(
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
                    str(retro_dir),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(bad_res.returncode, 0)
            self.assertIn("Layer 3", bad_res.stderr)

            # Direct catalog loader checks for extended key columns (serial, romset, md5, key, id, title_id).
            for plat, header, row_val in (
                ("psx", "serial\tname", "SLUS-00067\tCastle Night"),
                ("fbneo", "romset\tname", "mslug\tMetal Slug"),
                ("gb", "md5\tname", "0123456789ab\tSample Hack"),
                ("gba", "key\tname", "88dab27f\tSample Entry"),
                ("nes", "id\tname", "nes-001\tSample Entry"),
                ("dsi", "title_id\tname", "000480044B533145\tSample DSi"),
            ):
                (retro_dir / f"{plat}.tsv").write_text(f"{header}\n{row_val}\n", encoding="utf-8")
                keys = validator._load_platform_catalog(plat, None, retro_dir)
                self.assertIn(row_val.split("\t")[0], keys, msg=f"missing key for header {header!r}")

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

    def test_source_url_safety_parity_with_rust(self):
        builder = load_module("scripts.build_collections", BUILD)
        valid_meta = {
            "id": "nds-sample-top1",
            "platform": "nds",
            "category": "top_rated",
            "title": "Top DS Racing Sample",
            "creator": "Handheld Archive",
            "source_url": "https://example.org/videos/nds-top1?part=1#top",
            "expected_count": "1",
        }
        valid_entries = [{"slot_rank": "1", "title_id_or_key": "A1NE", "note": "Clean racer."}]
        raw, packed = builder.build_collections_bytes([(valid_meta, valid_entries)])
        self.assertEqual(gzip.decompress(packed), raw)

        adversarial_urls = [
            "http://example.org/videos/nds-top1",
            "javascript:alert(1)",
            "data:text/plain,hello",
            "https://user:pass@example.org/v",
            "https://user@example.org/v",
            "https://@example.org/v",
            "https://localhost/v",
            "https://sub.localhost/v",
            "https://LOCALHOST./v",
            "https://local/v",
            "https://device.local/v",
            "https://127.0.0.1/v",
            "https://127.8.9.10/v",
            "https://0.0.0.0/v",
            "https://0.1.2.3/v",
            "https://10.0.0.1/v",
            "https://172.16.0.1/v",
            "https://192.168.1.20/v",
            "https://169.254.169.254/v",
            "https://224.0.0.1/v",
            "https://255.255.255.255/v",
            "https://100.64.0.1/v",
            "https://[::1]/v",
            "https://[fe80::1]/v",
            "https://0x7f000001/v",
            "https://2130706433/v",
            "https://0177.0.0.1/v",
            "https://127.1/v",
            "https://0x7f.0.0.1/v",
            "https://../a",
            "https://example.org/./v",
            "https://example.org/../v",
            "https://example.org/a/./b",
            "https://example.org/a/../b",
            "https://example.org/a/..",
            "https://example.org/a/%2e%2e/b",
            "https://example.org/has space",
            'https://example.org/"quoted"',
            "https://example.org/'quoted'",
            "https://example.org/<tag>",
            "https://example.org/back\\slash",
            "https://example.org/\u202ev",
            "https://example.org/\u009bv",
            "https://example.org/\u2028v",
            "https://example.org/\u200bv",
            "https://bücher.example/v",
            "https://example.org:0/v",
            "https://example.org:99999/v",
            "https://example.org:/v",
            "https://example.org/" + ("a" * 500),
        ]
        for bad_url in adversarial_urls:
            bad_meta = dict(valid_meta, source_url=bad_url)
            with self.subTest(url=bad_url), self.assertRaises(ValueError):
                builder.build_collections_bytes([(bad_meta, valid_entries)])

        # Also verify end-to-end validator CLI rejects private/dot-segment URLs in catalog.tsv.
        for bad_url in ("https://192.168.1.20/list", "https://localhost/list", "https://example.org/a/../b"):
            with tempfile.TemporaryDirectory() as tmp:
                col_dir, aud_dir = self._copy_valid_workspace(Path(tmp))
                cat = col_dir / "catalog.tsv"
                cat.write_text(
                    cat.read_text(encoding="utf-8").replace("https://example.org/videos/nds-top1", bad_url),
                    encoding="utf-8",
                )
                res = self._run_validate(col_dir, aud_dir)
                self.assertNotEqual(res.returncode, 0, msg=f"accepted bad URL: {bad_url}")
                self.assertIn("Layer 1", res.stderr)

    def test_hidden_whitespace_text_expected_count_and_hm_order_rejected(self):
        builder = load_module("scripts.build_collections", BUILD)
        base_meta = {
            "id": "nds-sample-top1",
            "platform": "nds",
            "category": "top_rated",
            "title": "Top DS Racing Sample",
            "creator": "Handheld Archive",
            "source_url": "https://example.org/videos/nds-top1",
            "expected_count": "1",
        }
        base_entries = [{"slot_rank": "1", "title_id_or_key": "A1NE", "note": ""}]
        # Empty note is allowed.
        builder.build_collections_bytes([(base_meta, base_entries)])

        # Whitespace-only, blank-filler, hidden/bidi/C1/line-sep/angle-bracket text rejected.
        bad_texts = [
            "   ",
            "\u00a0",
            "\u2800",
            "\u3164",
            "\u3000",
            "Title\u202eHidden",
            "Title\u009bC1",
            "Title\u2028LineSep",
            "Title\u2029ParaSep",
            "Title\u200bZero",
            "Title\u200dJoiner",
            "Title\x07Bell",
            "Title<script>",
        ]
        for bad in bad_texts:
            with self.subTest(bad_title=bad), self.assertRaises(ValueError):
                builder.build_collections_bytes([(dict(base_meta, title=bad), base_entries)])
            with self.subTest(bad_creator=bad), self.assertRaises(ValueError):
                builder.build_collections_bytes([(dict(base_meta, creator=bad), base_entries)])
            with self.subTest(bad_note=bad), self.assertRaises(ValueError):
                builder.build_collections_bytes(
                    [(base_meta, [{"slot_rank": "1", "title_id_or_key": "A1NE", "note": bad}])]
                )

        # CLI validator rejects whitespace-only title in catalog.tsv.
        with tempfile.TemporaryDirectory() as tmp:
            col_dir, aud_dir = self._copy_valid_workspace(Path(tmp))
            cat = col_dir / "catalog.tsv"
            cat.write_text(
                cat.read_text(encoding="utf-8").replace("Top DS Racing Sample", "   "),
                encoding="utf-8",
            )
            res = self._run_validate(col_dir, aud_dir)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Layer 1", res.stderr)

        # Strict expected_count > 0, canonical integer, <= 250.
        for bad_count in ("0", "-1", "01", "+1", "251"):
            with self.subTest(expected_count=bad_count), self.assertRaises(ValueError):
                builder.build_collections_bytes([(dict(base_meta, expected_count=bad_count), base_entries)])

        # HM appearing before ranked entries is rejected both in build_collections_bytes and CLI validator.
        hm_before_ranked = [
            {"slot_rank": "HM", "title_id_or_key": "A2NE", "note": "Honorable mention"},
            {"slot_rank": "1", "title_id_or_key": "A1NE", "note": "First place"},
        ]
        with self.assertRaises(ValueError):
            builder.build_collections_bytes([(base_meta, hm_before_ranked)])

        with tempfile.TemporaryDirectory() as tmp:
            col_dir, aud_dir = self._copy_valid_workspace(Path(tmp))
            col_file = col_dir / "3ds-sample-top3.tsv"
            lines = col_file.read_text(encoding="utf-8").splitlines()
            # Move HM line before rank 3.
            reordered = [lines[0], lines[1], lines[4], lines[2], lines[3]]
            col_file.write_text("\n".join(reordered) + "\n", encoding="utf-8")
            res = self._run_validate(col_dir, aud_dir)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("Layer 2", res.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
