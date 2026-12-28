#!/usr/bin/env python3
"""Unit and integration tests for scripts/build_index.py."""

import gzip
import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
BUILD_SHARDS = ROOT / "scripts" / "build_shards.py"
BUILD_COLLECTIONS = ROOT / "scripts" / "build_collections.py"
BUILD_INDEX = ROOT / "scripts" / "build_index.py"
SAMPLE_COMMIT = "0123456789abcdef0123456789abcdef01234567"


class TestBuildIndex(unittest.TestCase):
    def _build_fixture_data_dir(self, data_dir: Path) -> None:
        res_shards = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(BUILD_SHARDS),
                "--out-dir",
                str(data_dir),
                "--games-json",
                str(FIXTURES / "games.json"),
                "--media-manifest",
                str(FIXTURES / "media-manifest.json"),
                "--games-tsv",
                str(FIXTURES / "games.tsv"),
                "--gametdb-3ds",
                str(FIXTURES / "3dstdb.xml"),
                "--gametdb-ds",
                str(FIXTURES / "dstdb.xml"),
                "--nds-tsv",
                str(FIXTURES / "nds.tsv"),
                "--dsi-tsv",
                str(FIXTURES / "dsi.tsv"),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_shards.returncode, 0, msg=res_shards.stderr)

        res_col = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(BUILD_COLLECTIONS),
                "--collections-dir",
                str(FIXTURES / "collections"),
                "--audit-dir",
                str(FIXTURES / "audit"),
                "--games-tsv",
                str(FIXTURES / "games.tsv"),
                "--retro-dir",
                str(FIXTURES),
                "--out",
                str(data_dir / "collections.tsv.gz"),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_col.returncode, 0, msg=res_col.stderr)

        ranks_raw = (
            b"game_key\tpop_rank\tcritic_score\tra_players\tra_achievements\tra_points\tra_ratio_x100\tbadges_mask\n"
            b"00040000FFF00100\t1\t91\t0\t0\t0\t0\t1\n"
        )
        ranks_path = data_dir / "ranks" / "3ds.ranks.tsv.gz"
        ranks_path.parent.mkdir(parents=True, exist_ok=True)
        ranks_path.write_bytes(gzip.compress(ranks_raw, compresslevel=9, mtime=0))

    def _run_index(self, data_dir: Path, out_file: Path, *, commit: str = SAMPLE_COMMIT, epoch: str = "1700000000"):
        env = dict(os.environ)
        env["SOURCE_DATE_EPOCH"] = epoch
        return subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(BUILD_INDEX),
                "--data-dir",
                str(data_dir),
                "--3dsdb-commit",
                commit,
                "--out",
                str(out_file),
            ],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    def test_deterministic_index_pins_all_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            data_dir = base / "data"
            self._build_fixture_data_dir(data_dir)

            idx1 = base / "store1.index.tsv"
            idx2 = base / "store2.index.tsv"
            r1 = self._run_index(data_dir, idx1)
            r2 = self._run_index(data_dir, idx2)
            self.assertEqual(r1.returncode, 0, msg=r1.stderr)
            self.assertEqual(r2.returncode, 0, msg=r2.stderr)

            b1 = idx1.read_bytes()
            b2 = idx2.read_bytes()
            self.assertEqual(b1, b2)

            lines = b1.decode("utf-8").splitlines()
            self.assertEqual(lines[0], "kind\tkey\tsha256\traw_bytes\tpacked_bytes\tcount\textra")
            rows = [line.split("\t") for line in lines[1:]]
            self.assertTrue(all(len(cols) == 7 for cols in rows))

            by_pair = {(cols[0], cols[1]): cols for cols in rows}
            self.assertEqual(by_pair[("meta", "schema_version")][2], "1")
            self.assertEqual(by_pair[("meta", "signed_at")][2], "1700000000")
            self.assertEqual(by_pair[("meta", "3dsdb_commit")][2], SAMPLE_COMMIT)
            self.assertIn("{commit}/db/3ds/{folder}/{id}/screenshots/screenshot_{n}.jpg", by_pair[("meta", "3dsdb_commit")][6])

            # Check desc order and exact manifest sha256 pin.
            desc_keys = [cols[1] for cols in rows if cols[0] == "desc"]
            self.assertEqual(desc_keys, ["3ds", "dsi", "nds"])
            for plat in desc_keys:
                mhash = hashlib.sha256((data_dir / "desc" / plat / "manifest.tsv").read_bytes()).hexdigest()
                self.assertEqual(by_pair[("desc", plat)][2], mhash)
                self.assertIn("shards=256;", by_pair[("desc", plat)][6])

            # Check shots pin both unpacked and packed hashes.
            shots_keys = [cols[1] for cols in rows if cols[0] == "shots"]
            self.assertEqual(shots_keys, ["3ds", "dsi"])
            s3_packed = (data_dir / "shots" / "3ds.shots.tsv.gz").read_bytes()
            s3_raw = gzip.decompress(s3_packed)
            self.assertEqual(by_pair[("shots", "3ds")][2], hashlib.sha256(s3_raw).hexdigest())
            self.assertIn(f"packed_sha256={hashlib.sha256(s3_packed).hexdigest()}", by_pair[("shots", "3ds")][6])

            # Check collections row.
            c_packed = (data_dir / "collections.tsv.gz").read_bytes()
            c_raw = gzip.decompress(c_packed)
            self.assertEqual(by_pair[("collections", "all")][2], hashlib.sha256(c_raw).hexdigest())
            self.assertEqual(by_pair[("collections", "all")][5], "2")
            self.assertIn("entries=5;", by_pair[("collections", "all")][6])
            self.assertIn(f"packed_sha256={hashlib.sha256(c_packed).hexdigest()}", by_pair[("collections", "all")][6])

            # Check ranks row.
            rk_packed = (data_dir / "ranks" / "3ds.ranks.tsv.gz").read_bytes()
            rk_raw = gzip.decompress(rk_packed)
            self.assertEqual(by_pair[("ranks", "3ds")][2], hashlib.sha256(rk_raw).hexdigest())
            self.assertEqual(by_pair[("ranks", "3ds")][5], "1")

    def test_corrupted_shard_fails_manifest_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            self._build_fixture_data_dir(data_dir)
            shard0 = data_dir / "desc" / "3ds" / "00.z"
            original = bytearray(shard0.read_bytes())
            # Same-length bit flip must trigger sha256 mismatch.
            original[-1] ^= 0x01
            shard0.write_bytes(bytes(original))
            res = self._run_index(data_dir, Path(tmp) / "store.index.tsv")
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("sha256 mismatch", res.stderr.lower())

            # Altered length must trigger z_bytes mismatch.
            shard0.write_bytes(bytes(original) + b"\x00")
            res2 = self._run_index(data_dir, Path(tmp) / "store.index.tsv")
            self.assertNotEqual(res2.returncode, 0)
            self.assertIn("z_bytes mismatch", res2.stderr.lower())

    def test_missing_shard_fails_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            self._build_fixture_data_dir(data_dir)
            (data_dir / "desc" / "nds" / "ff.z").unlink()
            res = self._run_index(data_dir, Path(tmp) / "store.index.tsv")
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("missing shard", res.stderr.lower())

    def test_invalid_commit_and_bad_ranks_header_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            self._build_fixture_data_dir(data_dir)
            res = self._run_index(data_dir, Path(tmp) / "store.index.tsv", commit="not-a-sha")
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("commit", res.stderr.lower())

            bad_ranks = data_dir / "ranks" / "3ds.ranks.tsv.gz"
            bad_ranks.write_bytes(gzip.compress(b"wrong\theader\n", compresslevel=9, mtime=0))
            res2 = self._run_index(data_dir, Path(tmp) / "store.index.tsv")
            self.assertNotEqual(res2.returncode, 0)
            self.assertIn("ranks", res2.stderr.lower())


if __name__ == "__main__":
    unittest.main(verbosity=2)
