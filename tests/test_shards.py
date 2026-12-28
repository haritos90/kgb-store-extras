#!/usr/bin/env python3
"""Unit and integration tests for scripts/build_shards.py."""

import gzip
import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
BUILD_SHARDS = ROOT / "scripts" / "build_shards.py"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def parse_shard(path: Path, expected_platform: str):
    compressed = path.read_bytes()
    if len(compressed) > 16_384:
        raise AssertionError(f"compressed shard too large: {len(compressed)}")
    raw = zlib.decompress(compressed)
    if len(raw) > 32_768:
        raise AssertionError(f"raw shard too large: {len(raw)}")
    lines = raw.decode("utf-8").splitlines()
    if not lines or lines[0] != f"kgb-desc\t1\t{expected_platform}":
        raise AssertionError(f"bad shard header in {path}: {lines[:1]}")
    index_rows = {}
    texts = {}
    seen_text = False
    prev_key = ""
    for line in lines[1:]:
        cols = line.split("\t")
        if cols[0] == "I":
            if seen_text:
                raise AssertionError("index record appeared after text pool")
            if len(cols) != 6:
                raise AssertionError(f"bad index columns: {cols}")
            _, key, text_idx, shot_folder, shot_count, shot_id = cols
            if prev_key and key <= prev_key:
                raise AssertionError(f"index keys not strictly sorted: {prev_key} >= {key}")
            prev_key = key
            index_rows[key] = (text_idx, shot_folder, shot_count, shot_id)
        elif cols[0] == "T":
            seen_text = True
            if len(cols) != 5:
                raise AssertionError(f"bad text columns: {cols}")
            _, tidx, source, lang, text = cols
            texts[tidx] = (source, lang, text)
        else:
            raise AssertionError(f"unknown record type: {cols[0]}")
    return index_rows, texts


def shard_file(desc_dir: Path, shard_key: str) -> Path:
    bucket = zlib.crc32(shard_key.encode("ascii")) & 0xFF
    return desc_dir / f"{bucket:02x}.z"


def tree_hashes(root: Path) -> dict[str, str]:
    out = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            rel = path.relative_to(root).as_posix()
            out[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


class TestBuildShards(unittest.TestCase):
    def _run_builder(self, out_dir: Path, *, games_json=None, media_manifest=None, extra_args=()):
        cmd = [
            sys.executable,
            "-I",
            "-B",
            str(BUILD_SHARDS),
            "--out-dir",
            str(out_dir),
            "--games-json",
            str(games_json or (FIXTURES / "games.json")),
            "--media-manifest",
            str(media_manifest or (FIXTURES / "media-manifest.json")),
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
            *extra_args,
        ]
        return subprocess.run(cmd, capture_output=True, text=True, check=False)

    def test_full_pipeline_3ds_nds_dsi_and_determinism(self):
        with tempfile.TemporaryDirectory() as tmp:
            out1 = Path(tmp) / "run1"
            out2 = Path(tmp) / "run2"
            res1 = self._run_builder(out1)
            self.assertEqual(res1.returncode, 0, msg=res1.stderr)
            res2 = self._run_builder(out2)
            self.assertEqual(res2.returncode, 0, msg=res2.stderr)

            # Byte-for-byte determinism across all 768 shards, manifests, and shot tables.
            self.assertEqual(tree_hashes(out1), tree_hashes(out2))

            # Every platform emits all 256 shards plus manifest.tsv.
            for platform in ("3ds", "nds", "dsi"):
                pdir = out1 / "desc" / platform
                shards = sorted(p.name for p in pdir.glob("*.z"))
                self.assertEqual(len(shards), 256)
                self.assertEqual(shards[0], "00.z")
                self.assertEqual(shards[-1], "ff.z")
                manifest_lines = (pdir / "manifest.tsv").read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(manifest_lines), 257)
                self.assertEqual(manifest_lines[0], "shard\traw_bytes\tz_bytes\tkeys\ttexts\tsha256")
                for line in manifest_lines[1:]:
                    sh, raw_b, z_b, _keys, _texts, digest = line.split("\t")
                    blob = (pdir / f"{sh}.z").read_bytes()
                    self.assertEqual(len(blob), int(z_b))
                    self.assertEqual(len(zlib.decompress(blob)), int(raw_b))
                    self.assertEqual(hashlib.sha256(blob).hexdigest(), digest)

            # 3DS: S01 US, JP, and same-stem Demo co-locate and share ONE English text entry.
            s01_idx, s01_texts = parse_shard(shard_file(out1 / "desc" / "3ds", "S01"), "3ds")
            self.assertIn("00040000FFF00100", s01_idx)
            self.assertIn("00040000FFF00200", s01_idx)
            self.assertIn("00040000FFF00300", s01_idx)
            self.assertNotIn("00040000FFF00900", s01_idx)  # CTR-H kiosk must not join S01!
            self.assertNotIn("0004000EFFF00100", s01_idx)  # addon must be ignored!

            t_us, f_us, c_us, sid_us = s01_idx["00040000FFF00100"]
            t_jp, f_jp, c_jp, sid_jp = s01_idx["00040000FFF00200"]
            t_dm, f_dm, c_dm, sid_dm = s01_idx["00040000FFF00300"]
            self.assertEqual(t_us, t_jp)
            self.assertEqual(t_us, t_dm)
            self.assertEqual((f_us, c_us, sid_us), ("base", "3", ""))
            self.assertEqual((f_jp, c_jp, sid_jp), ("base", "2", ""))
            self.assertEqual((f_dm, c_dm, sid_dm), ("", "", ""))
            src, lang, text = s01_texts[t_us]
            self.assertEqual((src, lang), ("3dsdb", "en"))
            self.assertIn("Explore crystal worlds & sky islands.\\nTeam up", text)

            # Demo with different stem (D01) inherits full game English description via normalized name.
            d01_idx, d01_texts = parse_shard(shard_file(out1 / "desc" / "3ds", "D01"), "3ds")
            t_d01, _, _, _ = d01_idx["00040000FFF00400"]
            self.assertEqual(d01_texts[t_d01][0], "3dsdb")
            self.assertEqual(d01_texts[t_d01][1], "en")
            self.assertIn("Explore crystal worlds", d01_texts[t_d01][2])

            # G02: serial-mismatch artwork is excluded, and GameTDB fills both US and JP sibling!
            g02_idx, g02_texts = parse_shard(shard_file(out1 / "desc" / "3ds", "G02"), "3ds")
            t_g_us, f_g_us, c_g_us, _ = g02_idx["00040000FFF00500"]
            t_g_jp, f_g_jp, c_g_jp, _ = g02_idx["00040000FFF00600"]
            self.assertEqual(t_g_us, t_g_jp)
            self.assertEqual((f_g_us, c_g_us), ("", ""))  # artwork filtered on serial mismatch
            self.assertEqual((f_g_jp, c_g_jp), ("", ""))
            self.assertEqual(g02_texts[t_g_us][:2], ("gametdb", "en"))
            self.assertIn("frozen canyons", g02_texts[t_g_us][2])

            # AT8: ALONE title AT8J must NOT lend its text to AT8E, and stub GameTDB is ignored.
            at8_idx, at8_texts = parse_shard(shard_file(out1 / "desc" / "3ds", "AT8"), "3ds")
            t_at8j, _, _, _ = at8_idx["00040000FFF00700"]
            t_at8e, f_at8e, c_at8e, _ = at8_idx["00040000FFF00800"]
            self.assertEqual(at8_texts[t_at8j][:2], ("3dsdb", "ja"))
            self.assertEqual(t_at8e, "")
            self.assertEqual((f_at8e, c_at8e), ("base", "1"))

            # Virtual console filled from GameTDB with virtual-console screenshot folder.
            v03_idx, v03_texts = parse_shard(shard_file(out1 / "desc" / "3ds", "V03"), "3ds")
            t_v03, f_v03, c_v03, _ = v03_idx["00040000FFF00A00"]
            self.assertEqual(v03_texts[t_v03][:2], ("gametdb", "en"))
            self.assertEqual((f_v03, c_v03), ("virtual-console", "1"))

            # NDS: A1NE and A1NJ co-locate in shard A1N with shared GameTDB EN synopsis; A2NE stub skipped.
            a1n_idx, a1n_texts = parse_shard(shard_file(out1 / "desc" / "nds", "A1N"), "nds")
            self.assertEqual(a1n_idx["A1NE"][0], a1n_idx["A1NJ"][0])
            self.assertEqual(a1n_texts[a1n_idx["A1NE"][0]][:2], ("gametdb", "en"))
            a2n_idx, _ = parse_shard(shard_file(out1 / "desc" / "nds", "A2N"), "nds")
            self.assertNotIn("A2NE", a2n_idx)

            # DSi: KS1E gets 3dsdb desc + 3dsdb shots; KS2E gets GameTDB desc + 3dsdb shots; KS3E gets GameTDB desc only.
            ks1_idx, ks1_texts = parse_shard(shard_file(out1 / "desc" / "dsi", "KS1"), "dsi")
            t_ks1, f_ks1, c_ks1, sid_ks1 = ks1_idx["KS1E"]
            self.assertEqual(ks1_texts[t_ks1][:2], ("3dsdb", "en"))
            self.assertEqual((f_ks1, c_ks1, sid_ks1), ("dsiware", "2", "000480044B533145"))

            ks2_idx, ks2_texts = parse_shard(shard_file(out1 / "desc" / "dsi", "KS2"), "dsi")
            t_ks2, f_ks2, c_ks2, sid_ks2 = ks2_idx["KS2E"]
            self.assertEqual(ks2_texts[t_ks2][:2], ("gametdb", "en"))
            self.assertEqual((f_ks2, c_ks2, sid_ks2), ("dsiware", "1", "000480044B533245"))

            ks3_idx, ks3_texts = parse_shard(shard_file(out1 / "desc" / "dsi", "KS3"), "dsi")
            t_ks3, f_ks3, c_ks3, sid_ks3 = ks3_idx["KS3E"]
            self.assertEqual(ks3_texts[t_ks3][:2], ("gametdb", "en"))
            self.assertEqual((f_ks3, c_ks3, sid_ks3), ("", "", ""))

            # Compact screenshot pointer tables emitted with deterministic mtime=0 gzip.
            shots_3ds_gz = (out1 / "shots" / "3ds.shots.tsv.gz").read_bytes()
            self.assertEqual(shots_3ds_gz[4:8], b"\x00\x00\x00\x00")
            shots_3ds = gzip.decompress(shots_3ds_gz).decode("utf-8").splitlines()
            self.assertEqual(shots_3ds[0], "title\tfolder\tcount")
            self.assertIn("00040000FFF00100\tbase\t3", shots_3ds)
            self.assertNotIn("00040000FFF00500\tbase\t1", shots_3ds)  # serial mismatch excluded

            shots_dsi_gz = (out1 / "shots" / "dsi.shots.tsv.gz").read_bytes()
            self.assertEqual(shots_dsi_gz[4:8], b"\x00\x00\x00\x00")
            shots_dsi = gzip.decompress(shots_dsi_gz).decode("utf-8").splitlines()
            self.assertEqual(shots_dsi[0], "code\tfolder\tcount\ttitle")
            self.assertIn("KS1E\tdsiware\t2\t000480044B533145", shots_dsi)
            self.assertIn("KS2E\tdsiware\t1\t000480044B533245", shots_dsi)

    def test_malformed_screenshot_gap_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_games = json.loads((FIXTURES / "games.json").read_text(encoding="utf-8"))
            bad_games["titles"]["00040000FFF00100"]["media"] = [
                {"role": "screenshot", "source": "3dsdb", "status": "available", "path": "assets/3dsdb/00040000FFF00100/screenshots/screenshot_1.jpg"},
                {"role": "screenshot", "source": "3dsdb", "status": "available", "path": "assets/3dsdb/00040000FFF00100/screenshots/screenshot_3.jpg"},
            ]
            bad_path = Path(tmp) / "bad_games.json"
            bad_path.write_text(json.dumps(bad_games), encoding="utf-8")
            res = self._run_builder(Path(tmp) / "out", games_json=bad_path)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("numbered", res.stderr)

    def test_mismatched_media_manifest_commit_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_mm = json.loads((FIXTURES / "media-manifest.json").read_text(encoding="utf-8"))
            bad_mm["source_commit"] = "ffffffffffffffffffffffffffffffffffffffff"
            bad_mm_path = Path(tmp) / "bad_manifest.json"
            bad_mm_path.write_text(json.dumps(bad_mm), encoding="utf-8")
            res = self._run_builder(Path(tmp) / "out", media_manifest=bad_mm_path)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("commit", res.stderr.lower())

    def test_mismatched_metadata_url_title_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_games = json.loads((FIXTURES / "games.json").read_text(encoding="utf-8"))
            bad_games["titles"]["00040000FFF00100"]["sources"]["3dsdb"]["metadata_url"] = (
                "https://raw.githubusercontent.com/ghost-land/3dsdb/"
                "0123456789abcdef0123456789abcdef01234567/db/3ds/base/00040000FFF99900/meta.json"
            )
            bad_path = Path(tmp) / "bad_url_games.json"
            bad_path.write_text(json.dumps(bad_games), encoding="utf-8")
            res = self._run_builder(Path(tmp) / "out", games_json=bad_path)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("filed under", res.stderr)

    def test_tsv_escaping_roundtrip(self):
        common = load_module("scripts.common", ROOT / "scripts" / "common.py")
        sample = "Line 1\nLine 2\twith\\slash and \\n literal"
        escaped = common.escape_tsv_text(sample)
        self.assertNotIn("\n", escaped)
        self.assertNotIn("\t", escaped)
        self.assertEqual(common.unescape_tsv_text(escaped), sample)

    def test_shard_size_limit_enforcement(self):
        common = load_module("scripts.common", ROOT / "scripts" / "common.py")
        builder = load_module("scripts.build_shards", BUILD_SHARDS)
        oversized = [(f"00040000FFF{i:05X}", "3dsdb", "en", f"Paragraph {i} " + ("word " * 700), "", 0, "") for i in range(12)]
        with self.assertRaises(ValueError):
            builder.pack_shard_payload("3ds", oversized, max_raw_bytes=common.MAX_SHARD_RAW_BYTES)

    def test_rejects_disallowed_control_bidi_invisible_and_line_sep_chars(self):
        common = load_module("scripts.common", ROOT / "scripts" / "common.py")
        builder = load_module("scripts.build_shards", BUILD_SHARDS)

        # Normal printable UTF-8 (accented Latin, CJK, Cyrillic, plus \n and \t) passes.
        utf8_desc = "Pokémon — Café résumé\n日本語テスト\t한글 中文 Привет"
        raw, packed, keys, texts = builder.pack_shard_payload(
            "3ds",
            [("00040000FFF00100", "3dsdb", "en", utf8_desc, "base", 2, "")],
        )
        self.assertEqual((keys, texts), (1, 1))
        self.assertEqual(common.verify_zlib_stream(packed), raw)

        disallowed_samples = [
            ("NUL", "\x00"),
            ("BEL", "\x07"),
            ("ESC", "\x1b"),
            ("CR", "\r"),
            ("DEL", "\x7f"),
            ("C1_80", "\u0080"),
            ("C1_NEL", "\u0085"),
            ("C1_CSI", "\u009b"),
            ("C1_9F", "\u009f"),
            ("SOFT_HYPHEN", "\u00ad"),
            ("ALM", "\u061c"),
            ("ZWSP", "\u200b"),
            ("ZWNJ", "\u200c"),
            ("ZWJ", "\u200d"),
            ("LRM", "\u200e"),
            ("RLM", "\u200f"),
            ("LSEP", "\u2028"),
            ("PSEP", "\u2029"),
            ("LRE", "\u202a"),
            ("RLO", "\u202e"),
            ("LRI", "\u2066"),
            ("PDI", "\u2069"),
            ("BOM", "\ufeff"),
        ]
        for label, bad_ch in disallowed_samples:
            with self.subTest(desc_char=label), self.assertRaises(ValueError):
                builder.pack_shard_payload(
                    "3ds",
                    [("00040000FFF00100", "3dsdb", "en", f"Safe{bad_ch}text", "", 0, "")],
                )
            with self.subTest(unescape_char=label), self.assertRaises(ValueError):
                common.unescape_tsv_text(f"Safe{bad_ch}text")

        # Disallowed characters or whitespace in keys, duplicate keys, bad escapes.
        for bad_key in ("", "BAD KEY", "BAD\tKEY", "BAD\u202eKEY", "BAD\u009bKEY", "BAD\u2028KEY", "café"):
            with self.subTest(bad_key=bad_key), self.assertRaises(ValueError):
                builder.pack_shard_payload(
                    "3ds",
                    [(bad_key, "3dsdb", "en", "Clean description text", "", 0, "")],
                )

        with self.assertRaises(ValueError):
            builder.pack_shard_payload(
                "3ds",
                [
                    ("00040000FFF00100", "3dsdb", "en", "First", "", 0, ""),
                    ("00040000FFF00100", "3dsdb", "en", "Second", "", 0, ""),
                ],
            )

        for bad_escape in ("trailing\\", "bad\\xescape", "bad\\rescape"):
            with self.subTest(bad_escape=bad_escape), self.assertRaises(ValueError):
                common.unescape_tsv_text(bad_escape)

    def test_zlib_framing_and_manifest_size_verification(self):
        common = load_module("scripts.common", ROOT / "scripts" / "common.py")
        builder = load_module("scripts.build_shards", BUILD_SHARDS)

        raw, packed, _, _ = builder.pack_shard_payload(
            "3ds",
            [("00040000FFF00100", "3dsdb", "en", "Valid description.", "base", 1, "")],
        )
        self.assertEqual(common.verify_zlib_stream(packed), raw)

        # FDICT bit set (0x78 0xBB has valid FCHECK: (0x78*256 + 0xBB) % 31 == 0, FDICT=1).
        fdict_stream = bytes([0x78, 0xBB, 0x00, 0x00, 0x00, 0x01, 0x03, 0x00, 0x00, 0x00, 0x00, 0x01])
        with self.assertRaises(ValueError):
            common.verify_zlib_stream(fdict_stream)

        # Trailing garbage bytes after valid zlib trailer.
        with self.assertRaises(ValueError):
            common.verify_zlib_stream(packed + b"\x00")

        # Corrupt Adler-32 checksum.
        bad_adler = bytearray(packed)
        bad_adler[-1] ^= 0x01
        with self.assertRaises(ValueError):
            common.verify_zlib_stream(bytes(bad_adler))

        # Truncated zlib stream.
        with self.assertRaises(ValueError):
            common.verify_zlib_stream(packed[:-1])

        # Manifest size bound and disallowed character check.
        oversized_manifest = b"shard\traw_bytes\tz_bytes\tkeys\ttexts\tsha256\n" + (b"x" * common.MAX_MANIFEST_BYTES)
        with self.assertRaises(ValueError):
            common.validate_manifest_bytes(oversized_manifest)

        bad_manifest = (
            "shard\traw_bytes\tz_bytes\tkeys\ttexts\tsha256\n"
            + "00\t10\t10\t0\t0\t" + ("a" * 63) + "\u202e\n"
        ).encode("utf-8")
        with self.assertRaises(ValueError):
            common.validate_manifest_bytes(bad_manifest)


if __name__ == "__main__":
    unittest.main(verbosity=2)
