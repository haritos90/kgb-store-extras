#!/usr/bin/env python3
"""Unit and integration tests for scripts/build_index.py."""

import gzip
import hashlib
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
BUILD_SHARDS = ROOT / "scripts" / "build_shards.py"
BUILD_COLLECTIONS = ROOT / "scripts" / "build_collections.py"
BUILD_INDEX = ROOT / "scripts" / "build_index.py"
SAMPLE_COMMIT = "0123456789abcdef0123456789abcdef01234567"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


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

    def test_rejects_non_positive_signed_at_and_bad_dsdb_url_template(self):
        idx_mod = load_module("scripts.build_index", BUILD_INDEX)
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            self._build_fixture_data_dir(data_dir)

            for bad_epoch in ("0", "-1"):
                res = self._run_index(data_dir, Path(tmp) / "store.index.tsv", epoch=bad_epoch)
                self.assertNotEqual(res.returncode, 0, msg=f"accepted signed_at={bad_epoch}")
                self.assertIn("signed_at", res.stderr.lower())

            for bad_tpl in (
                "",
                "http://raw.githubusercontent.com/ghost-land/3dsdb/{commit}/db/3ds/{folder}/{id}/screenshots/screenshot_{n}.jpg",
                "https://127.0.0.1/ghost-land/3dsdb/{commit}/db/3ds/{folder}/{id}/screenshots/screenshot_{n}.jpg",
                "https://example.org/{commit}/db/3ds/{folder}/{id}/screenshots/screenshot_{n}.jpg",
                "https://raw.githubusercontent.com/ghost-land/3dsdb/{commit}/../db/3ds/{folder}/{id}/screenshots/screenshot_{n}.jpg",
                "https://raw.githubusercontent.com/ghost-land/3dsdb/{commit}/db/3ds/{folder}/{id}/screenshots/screenshot_{n}.jpg\u202e",
            ):
                with self.subTest(template=bad_tpl), self.assertRaises(ValueError):
                    idx_mod.build_index_text(data_dir, SAMPLE_COMMIT, 1700000000, dsdb_url_template=bad_tpl)

    def test_rejects_duplicate_extra_keys_and_unsorted_sections(self):
        idx_mod = load_module("scripts.build_index", BUILD_INDEX)
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            self._build_fixture_data_dir(data_dir)
            valid_text = idx_mod.build_index_text(data_dir, SAMPLE_COMMIT, 1700000000)
            idx_mod.validate_store_index_text(valid_text)

            # Duplicate extra keys in desc, shots, collections, ranks.
            dup_desc = valid_text.replace("shards=256;", "shards=256;shards=256;", 1)
            with self.assertRaises(ValueError):
                idx_mod.validate_store_index_text(dup_desc)

            dup_shots = valid_text.replace("path=shots/3ds.shots.tsv.gz", "path=shots/3ds.shots.tsv.gz;path=shots/3ds.shots.tsv.gz", 1)
            with self.assertRaises(ValueError):
                idx_mod.validate_store_index_text(dup_shots)

            dup_col = valid_text.replace("path=collections.tsv.gz", "path=collections.tsv.gz;path=collections.tsv.gz", 1)
            with self.assertRaises(ValueError):
                idx_mod.validate_store_index_text(dup_col)

            dup_ranks = valid_text.replace("path=ranks/3ds.ranks.tsv.gz", "path=ranks/3ds.ranks.tsv.gz;path=ranks/3ds.ranks.tsv.gz", 1)
            with self.assertRaises(ValueError):
                idx_mod.validate_store_index_text(dup_ranks)

            # Control / bidi characters in meta row rejected.
            bidi_meta = valid_text.replace("meta\tsigned_at\t1700000000\t0\t0\t0\t", "meta\tsigned_at\t1700000000\t0\t0\t0\t\u202e", 1)
            with self.assertRaises(ValueError):
                idx_mod.validate_store_index_text(bidi_meta)

            # Out-of-order sections (ranks before desc) rejected.
            lines = valid_text.splitlines()
            i_desc = next(i for i, ln in enumerate(lines) if ln.startswith("desc\t"))
            i_ranks = next(i for i, ln in enumerate(lines) if ln.startswith("ranks\t"))
            bad_sec = list(lines)
            bad_sec[i_desc], bad_sec[i_ranks] = bad_sec[i_ranks], bad_sec[i_desc]
            with self.assertRaises(ValueError):
                idx_mod.validate_store_index_text("\n".join(bad_sec) + "\n")

            # signed_at == 0 in raw index text.
            zero_ts = valid_text.replace("meta\tsigned_at\t1700000000", "meta\tsigned_at\t0", 1)
            with self.assertRaises(ValueError):
                idx_mod.validate_store_index_text(zero_ts)

            # Unsorted desc platform rows (swap 3ds and dsi).
            lines = valid_text.splitlines()
            i3 = next(i for i, ln in enumerate(lines) if ln.startswith("desc\t3ds\t"))
            id_ = next(i for i, ln in enumerate(lines) if ln.startswith("desc\tdsi\t"))
            swapped = list(lines)
            swapped[i3], swapped[id_] = swapped[id_], swapped[i3]
            with self.assertRaises(ValueError):
                idx_mod.validate_store_index_text("\n".join(swapped) + "\n")

            # Platform slug sorting with hyphenated platform names ('gb' must precede 'gb-plus').
            ranks_dir = data_dir / "ranks"
            sample_ranks = gzip.compress(
                b"game_key\tpop_rank\tcritic_score\tra_players\tra_achievements\tra_points\tra_ratio_x100\tbadges_mask\n"
                b"ABCD\t1\t90\t10\t5\t25\t120\t0x1\n",
                compresslevel=9,
                mtime=0,
            )
            (ranks_dir / "gb.ranks.tsv.gz").write_bytes(sample_ranks)
            (ranks_dir / "gb-plus.ranks.tsv.gz").write_bytes(sample_ranks)
            text_with_hyphen = idx_mod.build_index_text(data_dir, SAMPLE_COMMIT, 1700000000)
            ranks_keys = [ln.split("\t")[1] for ln in text_with_hyphen.splitlines()[1:] if ln.startswith("ranks\t")]
            self.assertEqual(ranks_keys, ["3ds", "gb", "gb-plus"])

    def test_validates_ranks_sidecar_and_shard_integrity_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp) / "data"
            self._build_fixture_data_dir(data_dir)
            ranks_path = data_dir / "ranks" / "3ds.ranks.tsv.gz"

            # Valid RetroGamesInfo ranks sidecar with canonical decimals passes.
            retro_valid = (
                b"key\tra_game_id\tplayers\tachievements\tpoints\ttrue_ratio\thardcore_players\n"
                b"AAA\t42\t1000\t20\t200\t2.05\t500\n"
                b"BBB\t43\t\t0\t0\t0.00\t\n"
            )
            ranks_path.write_bytes(gzip.compress(retro_valid, compresslevel=9, mtime=0))
            res_ok = self._run_index(data_dir, Path(tmp) / "ok.index.tsv")
            self.assertEqual(res_ok.returncode, 0, msg=res_ok.stderr)

            bad_ranks_payloads = [
                # Unsorted keys
                b"game_key\tpop_rank\tcritic_score\tra_players\tra_achievements\tra_points\tra_ratio_x100\tbadges_mask\nBBB\t1\t90\t0\t0\t0\t0\t0\nAAA\t2\t80\t0\t0\t0\t0\t0\n",
                # Duplicate keys
                b"game_key\tpop_rank\tcritic_score\tra_players\tra_achievements\tra_points\tra_ratio_x100\tbadges_mask\nAAA\t1\t90\t0\t0\t0\t0\t0\nAAA\t2\t80\t0\t0\t0\t0\t0\n",
                # pop_rank == 0
                b"game_key\tpop_rank\tcritic_score\tra_players\tra_achievements\tra_points\tra_ratio_x100\tbadges_mask\nAAA\t0\t90\t0\t0\t0\t0\t0\n",
                # Non-canonical leading zero
                b"game_key\tpop_rank\tcritic_score\tra_players\tra_achievements\tra_points\tra_ratio_x100\tbadges_mask\nAAA\t01\t90\t0\t0\t0\t0\t0\n",
                # Bad hex badges_mask
                b"game_key\tpop_rank\tcritic_score\tra_players\tra_achievements\tra_points\tra_ratio_x100\tbadges_mask\nAAA\t1\t90\t0\t0\t0\t0\t0xGG\n",
                # RetroGamesInfo ra_game_id == 0
                b"key\tra_game_id\tplayers\tachievements\tpoints\ttrue_ratio\thardcore_players\nAAA\t0\t10\t1\t10\t1.00\t5\n",
                # RetroGamesInfo malformed decimals and u32 scaling overflow
                b"key\tra_game_id\tplayers\tachievements\tpoints\ttrue_ratio\thardcore_players\nAAA\t1\t10\t1\t10\t2.\t5\n",
                b"key\tra_game_id\tplayers\tachievements\tpoints\ttrue_ratio\thardcore_players\nAAA\t1\t10\t1\t10\t.5\t5\n",
                b"key\tra_game_id\tplayers\tachievements\tpoints\ttrue_ratio\thardcore_players\nAAA\t1\t10\t1\t10\t01.00\t5\n",
                b"key\tra_game_id\tplayers\tachievements\tpoints\ttrue_ratio\thardcore_players\nAAA\t1\t10\t1\t10\t42949673.00\t5\n",
                # Disallowed bidi char in key
                "game_key\tpop_rank\tcritic_score\tra_players\tra_achievements\tra_points\tra_ratio_x100\tbadges_mask\nAAA\u202e\t1\t90\t0\t0\t0\t0\t0\n".encode("utf-8"),
            ]
            for idx_num, payload in enumerate(bad_ranks_payloads):
                ranks_path.write_bytes(gzip.compress(payload, compresslevel=9, mtime=0))
                res = self._run_index(data_dir, Path(tmp) / f"bad_{idx_num}.index.tsv")
                self.assertNotEqual(res.returncode, 0, msg=f"accepted malformed ranks case #{idx_num}")

            # Restore valid ranks, then tamper shard 00.z with bidi text + updated manifest pin.
            ranks_path.write_bytes(gzip.compress(retro_valid, compresslevel=9, mtime=0))
            pdir = data_dir / "desc" / "3ds"
            bad_shard_raw = (
                "kgb-desc\t1\t3ds\n"
                "I\t00040000FFF00100\t0\t\t\t\n"
                "T\t0\t3dsdb\ten\tBad\u202etext\n"
            ).encode("utf-8")
            bad_shard_z = zlib.compress(bad_shard_raw, 9)
            (pdir / "00.z").write_bytes(bad_shard_z)
            mpath = pdir / "manifest.tsv"
            mlines = mpath.read_text(encoding="utf-8").splitlines()
            mlines[1] = f"00\t{len(bad_shard_raw)}\t{len(bad_shard_z)}\t1\t1\t{hashlib.sha256(bad_shard_z).hexdigest()}"
            mpath.write_text("\n".join(mlines) + "\n", encoding="utf-8")
            res_bidi = self._run_index(data_dir, Path(tmp) / "bad_shard.index.tsv")
            self.assertNotEqual(res_bidi.returncode, 0, msg="accepted shard containing bidi char")

            # Tamper shard 00.z with trailing garbage byte + updated manifest pin.
            good_raw = b"kgb-desc\t1\t3ds\n"
            trailing_z = zlib.compress(good_raw, 9) + b"\x00"
            (pdir / "00.z").write_bytes(trailing_z)
            mlines[1] = f"00\t{len(good_raw)}\t{len(trailing_z)}\t0\t0\t{hashlib.sha256(trailing_z).hexdigest()}"
            mpath.write_text("\n".join(mlines) + "\n", encoding="utf-8")
            res_trail = self._run_index(data_dir, Path(tmp) / "trailing_shard.index.tsv")
            self.assertNotEqual(res_trail.returncode, 0, msg="accepted shard with trailing bytes")

            # Restore valid shard 00.z and test gzip member-limit (17 members) rejection on ranks.
            valid_z = zlib.compress(good_raw, 9)
            (pdir / "00.z").write_bytes(valid_z)
            mlines[1] = f"00\t{len(good_raw)}\t{len(valid_z)}\t0\t0\t{hashlib.sha256(valid_z).hexdigest()}"
            mpath.write_text("\n".join(mlines) + "\n", encoding="utf-8")
            empty_gz_member = gzip.compress(b"", compresslevel=9, mtime=0)
            ranks_path.write_bytes(
                gzip.compress(retro_valid, compresslevel=9, mtime=0) + (empty_gz_member * 16)
            )
            res_gz_dos = self._run_index(data_dir, Path(tmp) / "gz_members.index.tsv")
            self.assertNotEqual(res_gz_dos.returncode, 0, msg="accepted 17-member gzip ranks archive")

    def test_dual_v1_frozen_and_v2_manifest_generation_and_validation(self):
        idx_mod = load_module("scripts.build_index", BUILD_INDEX)
        v2_mod = load_module("scripts.v2_common", ROOT / "scripts" / "v2_common.py")
        pack_mod = load_module("scripts.build_desc_pack", ROOT / "scripts" / "build_desc_pack.py")

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            data_dir = base / "data"
            self._build_fixture_data_dir(data_dir)
            # Remove legacy v1 ranks file so we can prove v1 ignores ranks/v2 completely.
            (data_dir / "ranks" / "3ds.ranks.tsv.gz").unlink()

            # Build KGBD1-Z32 packs for all 3 fixture platforms.
            for plat in ("3ds", "dsi", "nds"):
                pack_mod.build_platform_pack(data_dir / "desc" / plat, data_dir / "desc" / f"{plat}.kgbd")

            # Add valid v2 ranks table under ranks/v2/.
            ranks_v2_raw = (
                v2_mod.RANKS_V2_HEADER
                + "\n00040000FFF00100\t1\t5600\t10000\t\t\t\t\t\t1\t7\n"
            ).encode("utf-8")
            ranks_v2_path = data_dir / "ranks" / "v2" / "3ds.ranks.tsv.gz"
            ranks_v2_path.parent.mkdir(parents=True, exist_ok=True)
            ranks_v2_path.write_bytes(gzip.compress(ranks_v2_raw, compresslevel=9, mtime=0))

            # Add valid discovery.hub.tsv.gz.
            ihash = v2_mod.icon_hash_hex("00040000FFF00100")
            hub_raw = (
                "kgb-hub\t1\n"
                "S\ttop\tspotlight\tTop Picks\tNotable games\t\t0\t1\n"
                f"G\t0\t3ds\t00040000FFF00100\tHarbor Quest\t2012\tHarbor Labs\taction\t10000\t\t\t7\t4\t{ihash}\n"
                "R\ttop\t1\t0\tClassic handheld action adventure.\n"
            ).encode()
            (data_dir / "discovery.hub.tsv.gz").write_bytes(gzip.compress(hub_raw, compresslevel=9, mtime=0))

            out_v1 = base / "store.index.tsv"
            out_v2 = base / "store.index.v2.tsv"
            env = {**os.environ, "SOURCE_DATE_EPOCH": "1700000000"}
            res = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(BUILD_INDEX),
                    "--data-dir",
                    str(data_dir),
                    "--3dsdb-commit",
                    SAMPLE_COMMIT,
                    "--out",
                    str(out_v1),
                    "--out-v2",
                    str(out_v2),
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)

            # v1 MUST have schema_version=1 and ZERO desc_pack, hub, or ranks/v2 rows!
            v1_text = out_v1.read_text(encoding="utf-8")
            idx_mod.validate_store_index_text(v1_text)
            v1_rows = [ln.split("\t") for ln in v1_text.splitlines()[1:]]
            v1_kinds = {r[0] for r in v1_rows}
            self.assertEqual(v1_kinds, {"meta", "desc", "shots", "collections"})
            self.assertNotIn("desc_pack", v1_kinds)
            self.assertNotIn("hub", v1_kinds)
            self.assertNotIn("ranks/v2/", v1_text)

            # v2 MUST have schema_version=2 and pin desc, desc_pack, shots, collections, hub, ranks/v2!
            v2_text = out_v2.read_text(encoding="utf-8")
            idx_mod.validate_store_index_v2_text(v2_text)
            v2_rows = [ln.split("\t") for ln in v2_text.splitlines()[1:]]
            v2_by_pair = {(r[0], r[1]): r for r in v2_rows}
            self.assertEqual(v2_by_pair[("meta", "schema_version")][2], "2")
            self.assertEqual([r[1] for r in v2_rows if r[0] == "desc_pack"], ["3ds", "dsi", "nds"])
            self.assertIn("format=kgbd1z32;", v2_by_pair[("desc_pack", "3ds")][6])
            self.assertIn("max_block_z=", v2_by_pair[("desc_pack", "3ds")][6])
            self.assertNotIn("max_raw=", v2_by_pair[("desc_pack", "3ds")][6])
            self.assertIn("path=desc/3ds.kgbd", v2_by_pair[("desc_pack", "3ds")][6])
            self.assertIn("path=discovery.hub.tsv.gz", v2_by_pair[("hub", "all")][6])
            self.assertIn("schema=2;", v2_by_pair[("ranks", "3ds")][6])
            self.assertIn("path=ranks/v2/3ds.ranks.tsv.gz", v2_by_pair[("ranks", "3ds")][6])

            # Cross-version validators must reject mismatched manifests!
            with self.assertRaises(ValueError):
                idx_mod.validate_store_index_text(v2_text)
            with self.assertRaises(ValueError):
                idx_mod.validate_store_index_v2_text(v1_text)

            # Negative tests for v2 per-kind numeric caps, max_block_z, and desc with_desc/with_shots.
            dp_row = "\t".join(v2_by_pair[("desc_pack", "3ds")])
            desc_row = "\t".join(v2_by_pair[("desc", "3ds")])
            hub_row = "\t".join(v2_by_pair[("hub", "all")])
            ranks_row = "\t".join(v2_by_pair[("ranks", "3ds")])

            def replace_col(row_str: str, idx_col: int, new_val: str) -> str:
                parts = row_str.split("\t")
                parts[idx_col] = new_val
                return "\t".join(parts)

            v2_bad_cases = (
                ("desc_pack count > 65536", v2_text.replace(dp_row, replace_col(dp_row, 5, "65537"), 1)),
                ("desc_pack packed > 8 MiB", v2_text.replace(dp_row, replace_col(dp_row, 4, "8388609"), 1)),
                ("desc_pack blocks > 4096", v2_text.replace("blocks=1;", "blocks=4097;", 1)),
                (
                    "desc_pack max_block_z > 32768",
                    v2_text.replace(dp_row, dp_row.replace("max_block_z=", "max_block_z=32769;bogus="), 1),
                ),
                (
                    "desc_pack legacy max_raw key",
                    v2_text.replace(dp_row, dp_row.replace("max_block_z=", "max_raw="), 1),
                ),
                ("hub count > 1500", v2_text.replace(hub_row, replace_col(hub_row, 5, "1501"), 1)),
                ("hub packed > 98304", v2_text.replace(hub_row, replace_col(hub_row, 4, "98305"), 1)),
                ("hub raw > 393216", v2_text.replace(hub_row, replace_col(hub_row, 3, "393217"), 1)),
                ("ranks count > 32768", v2_text.replace(ranks_row, replace_col(ranks_row, 5, "32769"), 1)),
                ("ranks packed > 262144", v2_text.replace(ranks_row, replace_col(ranks_row, 4, "262145"), 1)),
                ("ranks raw > 1048576", v2_text.replace(ranks_row, replace_col(ranks_row, 3, "1048577"), 1)),
                ("v2 desc invalid with_desc", v2_text.replace(desc_row, desc_row.replace("with_desc=", "with_desc=01"), 1)),
                (
                    "v2 desc invalid with_shots",
                    v2_text.replace(desc_row, desc_row.replace("with_shots=", "with_shots=bad"), 1),
                ),
            )
            for label, bad_v2 in v2_bad_cases:
                with self.subTest(case=label), self.assertRaises(ValueError):
                    idx_mod.validate_store_index_v2_text(bad_v2)

    def test_committed_v1_and_v2_indexes_reproduce_identically(self):
        idx_mod = load_module("scripts.build_index", BUILD_INDEX)
        v1_text = (ROOT / "store.index.tsv").read_text(encoding="utf-8")
        v2_text = (ROOT / "store.index.v2.tsv").read_text(encoding="utf-8")
        idx_mod.validate_store_index_text(v1_text)
        idx_mod.validate_store_index_v2_text(v2_text)

        meta = {ln.split("\t")[1]: ln.split("\t")[2] for ln in v1_text.splitlines()[1:] if ln.startswith("meta\t")}
        rebuilt_v1 = idx_mod.build_index_text(ROOT, meta["3dsdb_commit"], int(meta["signed_at"]))
        rebuilt_v2 = idx_mod.build_index_v2_text(ROOT, meta["3dsdb_commit"], int(meta["signed_at"]))
        self.assertEqual(rebuilt_v1, v1_text)
        self.assertEqual(rebuilt_v2, v2_text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
