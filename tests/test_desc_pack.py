#!/usr/bin/env python3
"""Unit and round-trip tests for scripts/build_desc_pack.py (`KGBD1-Z32`)."""

import hashlib
import importlib.util
import random
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
BUILD_DESC_PACK = ROOT / "scripts" / "build_desc_pack.py"
V2_COMMON = ROOT / "scripts" / "v2_common.py"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class TestBuildDescPack(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.v2 = load_module("scripts.v2_common", V2_COMMON)
        cls.mod = load_module("scripts.build_desc_pack", BUILD_DESC_PACK)

    def test_exact_binary_layout_dedup_shots_only_and_determinism(self):
        DescEntry = self.mod.DescEntry
        entries = [
            DescEntry("00040000FFF00100", "3dsdb", "en", "Shared adventure text.\nSecond line.", "base", 3, ""),
            DescEntry("00040000FFF00200", "3dsdb", "en", "Shared adventure text.\nSecond line.", "virtual-console", 2, ""),
            DescEntry("00040000FFF00300", "", "", "", "digital-demos", 1, ""),
            DescEntry("ABCD", "gametdb", "ja", "日本語テスト説明文", "dsiware", 4, "00048004FFF00400"),
            DescEntry("WXYZ", "", "", "", "dsiware", 2, "00048004FFF00500"),
            DescEntry("EFGH", "wikipedia", "fr", "Description concise.", "", 0, ""),
        ]
        blob1, stats1 = self.mod.pack_desc_entries(entries)
        blob2, stats2 = self.mod.pack_desc_entries(list(reversed(entries)))
        self.assertEqual(blob1, blob2)
        self.assertEqual(stats1, stats2)

        # Verify exact 32-byte little-endian header fields and CRC32.
        magic, flags, entry_size, entry_count, block_count, bt_off, data_off, hdr_crc = struct.unpack_from(
            "<8sHHIIIII", blob1, 0
        )
        self.assertEqual(magic, b"KGBD1Z32")
        self.assertEqual(flags, 0)
        self.assertEqual(entry_size, 20)
        self.assertEqual(entry_count, len(entries))
        self.assertEqual(block_count, 1)
        self.assertEqual(bt_off, 32 + len(entries) * 20)
        self.assertEqual(data_off, bt_off + block_count * 16)
        self.assertEqual(hdr_crc, zlib.crc32(blob1[:28]) & 0xFFFF_FFFF)

        # Verify global deduplication: 6 entries -> 1 shots-only (no record) + 4 unique records (2 shared).
        self.assertEqual(stats1["unique_records"], 4)
        self.assertEqual(stats1["with_desc"], 4)
        self.assertEqual(stats1["with_shots"], 5)

        # Verify sorted (key_hash, key_crc32) and exact ShotFolder as u8 + 1 encoding.
        seen_locs = {}
        prev_pair = None
        for idx in range(entry_count):
            kh, bidx, boff, rlen, sfolder, scnt, kcrc = struct.unpack_from("<QHHHBBI", blob1, 32 + idx * 20)
            pair = (kh, kcrc)
            if prev_pair is not None:
                self.assertLess(prev_pair, pair)
            prev_pair = pair
            seen_locs[pair] = (bidx, boff, rlen, sfolder, scnt)

        p1 = self.v2.desc_pack_key_hashes("00040000FFF00100")
        p2 = self.v2.desc_pack_key_hashes("00040000FFF00200")
        p3 = self.v2.desc_pack_key_hashes("00040000FFF00300")
        self.assertEqual(seen_locs[p1][:3], seen_locs[p2][:3])
        self.assertEqual(seen_locs[p1][3], 1)  # base = ShotFolder(0) + 1
        self.assertEqual(seen_locs[p2][3], 7)  # virtual-console = ShotFolder(6) + 1
        self.assertEqual(seen_locs[p3], (0xFFFF, 0, 0, 2, 1))  # digital-demos = 2, shots-only

        # Verify SHA-256 BE u64 key_hash matches manual calculation.
        manual_kh = int.from_bytes(hashlib.sha256(b"00040000FFF00100").digest()[:8], "big")
        self.assertEqual(p1[0], manual_kh)

        # Verify full round-trip including lowercase query normalization and missing key.
        self.mod.verify_round_trip(blob1, entries)
        self.assertIsNotNone(self.mod.lookup_desc_pack(blob1, "abcd"))
        self.assertIsNone(self.mod.lookup_desc_pack(blob1, "NONEXISTENT"))

    def test_multi_block_splitting_and_crc_validation(self):
        DescEntry = self.mod.DescEntry
        entries = [
            DescEntry(f"KEY{i:04d}", "gametdb", "en", f"Title #{i}: " + ("A" * 2000), "", 0, "")
            for i in range(40)
        ]
        blob, stats = self.mod.pack_desc_entries(entries)
        self.assertGreaterEqual(stats["block_count"], 3)
        self.assertLessEqual(stats["max_raw"], 32_768)
        self.assertLessEqual(stats["max_block_z"], 32_768)
        self.mod.verify_round_trip(blob, entries)

    def test_golden_shot_folder_encoding_all_variants(self):
        DescEntry = self.mod.DescEntry
        # Canonical wire vector: 0=none, 1..=7 = ShotFolder as u8 + 1.
        golden = [
            ("00040000AAA00000", "", 0, 0),
            ("00040000AAA00001", "base", 1, 1),
            ("00040000AAA00002", "digital-demos", 2, 2),
            ("00040000AAA00003", "dsiware", 3, 3),
            ("00040000AAA00004", "kiosk-demos", 4, 4),
            ("00040000AAA00005", "region-free", 5, 5),
            ("00040000AAA00006", "unknown-other", 6, 6),
            ("00040000AAA00007", "virtual-console", 7, 7),
        ]
        entries = [
            DescEntry(tid, "3dsdb", "en", f"Golden text for {folder or 'none'}.", folder, count, "")
            for tid, folder, count, _ in golden
        ]
        blob, _ = self.mod.pack_desc_entries(entries)

        by_pair = {}
        for idx in range(len(entries)):
            kh, _bidx, _boff, _rlen, sfolder, scnt, kcrc = struct.unpack_from("<QHHHBBI", blob, 32 + idx * 20)
            by_pair[(kh, kcrc)] = (sfolder, scnt)

        for tid, _folder, count, want_u8 in golden:
            pair = self.v2.desc_pack_key_hashes(tid)
            self.assertEqual(by_pair[pair], (want_u8, count), msg=f"mismatch for {tid}")
        self.mod.verify_round_trip(blob, entries)

    def test_splits_blocks_when_compressed_size_exceeds_limit_and_enforces_pack_caps(self):
        self.assertEqual(self.v2.MAX_DESC_PACK_ENTRIES, 65_536)
        self.assertEqual(self.v2.MAX_DESC_PACK_BLOCKS, 4_096)
        self.assertEqual(self.v2.MAX_DESC_PACK_BLOCK_Z, 32_768)

        DescEntry = self.mod.DescEntry
        rng = random.Random(42)
        alphabet = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 "
        entries = [
            DescEntry(
                f"00040000BBB0{i:04X}",
                "gametdb",
                "en",
                "".join(rng.choice(alphabet) for _ in range(1800)),
                "",
                0,
                "",
            )
            for i in range(10)
        ]
        # Force compressed-block split by setting a tighter z_len cap than raw_len.
        with mock.patch.object(self.v2, "MAX_DESC_PACK_BLOCK_Z", 4_096):
            blob, stats = self.mod.pack_desc_entries(entries)
            self.assertGreaterEqual(stats["block_count"], 3)
            self.assertLessEqual(stats["max_block_z"], 4_096)
            self.mod.verify_round_trip(blob, entries)

    def test_rejects_non_title_id_shot_target_when_shot_count_nonzero(self):
        DescEntry = self.mod.DescEntry
        with self.assertRaises(ValueError):
            self.mod.pack_desc_entries(
                [DescEntry("ABCD", "gametdb", "en", "Sample description.", "base", 1, "")]
            )
        # Passing an explicit 16-hex shot_id for a 4-char serial must succeed.
        blob, stats = self.mod.pack_desc_entries(
            [DescEntry("ABCD", "gametdb", "en", "Sample description.", "dsiware", 1, "00048004FFF00100")]
        )
        self.assertEqual(stats["with_shots"], 1)
        self.assertIsNotNone(self.mod.lookup_desc_pack(blob, "ABCD"))

    def test_corrupted_header_block_and_trailing_bytes_rejected(self):
        DescEntry = self.mod.DescEntry
        blob, _ = self.mod.pack_desc_entries(
            [DescEntry("00040000FFF00100", "gametdb", "en", "Sample description.", "base", 1, "")]
        )

        # Bad magic.
        bad_magic = b"BADMAGIC" + blob[8:]
        with self.assertRaises(ValueError):
            self.v2.verify_desc_pack_bytes(bad_magic)

        # Flipped header CRC32.
        bad_hcrc = bytearray(blob)
        bad_hcrc[31] ^= 0xFF
        with self.assertRaises(ValueError):
            self.v2.verify_desc_pack_bytes(bytes(bad_hcrc))

        # Trailing garbage byte.
        with self.assertRaises(ValueError):
            self.v2.verify_desc_pack_bytes(blob + b"\x00")

        # Flipped block data byte (fails zlib Adler-32 / raw CRC32).
        bad_blk = bytearray(blob)
        bad_blk[-1] ^= 0xFF
        with self.assertRaises(ValueError):
            self.v2.verify_desc_pack_bytes(bytes(bad_blk))

    def test_cli_builds_and_verifies_workspace_kgbd_packs_round_trip(self):
        desc_dir = ROOT / "desc"
        with tempfile.TemporaryDirectory() as tmp:
            for sys_name in ("3ds", "dsi", "nds"):
                shards_dir = desc_dir / sys_name
                committed_pack = desc_dir / f"{sys_name}.kgbd"
                self.assertTrue(committed_pack.is_file(), f"missing committed {committed_pack}")

                out_pack = Path(tmp) / f"{sys_name}.kgbd"
                res = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-B",
                        str(BUILD_DESC_PACK),
                        "--shards-dir",
                        str(shards_dir),
                        "--out",
                        str(out_pack),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr)
                # Committed .kgbd must match fresh deterministic rebuild byte-for-byte!
                self.assertEqual(out_pack.read_bytes(), committed_pack.read_bytes())

                # Verify EVERY key in the 256 .z shards matches the .kgbd pack identically.
                entries = self.mod.load_entries_from_shards(shards_dir)
                self.mod.verify_round_trip(committed_pack.read_bytes(), entries)


if __name__ == "__main__":
    unittest.main(verbosity=2)
