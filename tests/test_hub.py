#!/usr/bin/env python3
"""Unit and integration tests for scripts/build_hub.py (`discovery.hub.tsv.gz`)."""

import gzip
import hashlib
import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD_RANKS_V2 = ROOT / "scripts" / "build_ranks_v2.py"
BUILD_HUB = ROOT / "scripts" / "build_hub.py"
V2_COMMON = ROOT / "scripts" / "v2_common.py"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class TestBuildHub(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.v2 = load_module("scripts.v2_common", V2_COMMON)
        cls.mod = load_module("scripts.build_hub", BUILD_HUB)

    def test_synthetic_hub_wire_contract_and_determinism(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            games_tsv = base / "games.tsv"
            games_tsv.write_text(
                "title\tkind\tupdate\tdlc\treleased\tgenres\tfeatures\tlanguages\tplatform\tname\tpublisher\tproduct\n"
                "00040000FFF00100\tgame\t\t\t15500\tracing\tonline\ten\tcard_download\tHarbor Kart 7\tHarbor Labs\tCTR-P-HK7E\n"
                "00040000FFF00101\tgame\t\t\t15500\tracing\tonline\tja\tcard_download\tハーバーカート７\tHarbor Labs\tCTR-P-HK7J\n"
                "00040000FFF00200\tgame\t\t\t16000\trpg\tnew_3ds_only\ten\tcard_download\tLantern Quest\tNorthlight\tKTR-P-LQ1E\n",
                encoding="utf-8",
            )
            retro_dir = base / "retro"
            retro_dir.mkdir()
            (retro_dir / "gba.tsv").write_text(
                "code\tcrc\tsize\tname\tregion\trev\ttags\tyear\tpublisher\tgenres\tplayers\tkinds\n"
                "CH1E\taabbccdd\t8388608\tCobalt Horizon (USA)\tUSA\t\t\t2003\tQuarrix\trpg\t1\tbts\n",
                encoding="utf-8",
            )
            ra_raw = (
                b"key\tra_game_id\tplayers\tachievements\tpoints\ttrue_ratio\thardcore_players\n"
                b"aabbccdd\t100\t1200\t50\t600\t1.80\t900\n"
            )
            (retro_dir / "gba.ranks.tsv.gz").write_bytes(gzip.compress(ra_raw, compresslevel=9, mtime=0))

            sales_ir = base / "sales_ir.tsv"
            sales_ir.write_text(
                "platform\tmatch_kind\tmatch_value\tcanonical_title\tsales_k\tir_source\tas_of_year\n"
                "3ds\tstem3\tHK7\tHarbor Kart 7\t12000\tsample-ir\t2024\n",
                encoding="utf-8",
            )
            mood_tags = base / "mood_tags.tsv"
            mood_tags.write_text(
                "platform\tmatch_kind\tmatch_value\tmoods\tblurb\n"
                "3ds\tstem3\tHK7\tspeed|co_op_party\tFast kart racer with glide tracks.\n"
                "gba\tname_exact\tCobalt Horizon\tepic_story|portable_gem\tPocket fantasy RPG classic.\n",
                encoding="utf-8",
            )

            ranks_dir = base / "ranks" / "v2"
            res_r = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(BUILD_RANKS_V2),
                    "--games-tsv",
                    str(games_tsv),
                    "--retro-dir",
                    str(retro_dir),
                    "--sales-ir",
                    str(sales_ir),
                    "--mood-tags",
                    str(mood_tags),
                    "--platforms",
                    "3ds,gba",
                    "--out-dir",
                    str(ranks_dir),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_r.returncode, 0, msg=res_r.stderr)

            hub1 = base / "hub1.tsv.gz"
            hub2 = base / "hub2.tsv.gz"
            for out_hub in (hub1, hub2):
                res_h = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-B",
                        str(BUILD_HUB),
                        "--games-tsv",
                        str(games_tsv),
                        "--retro-dir",
                        str(retro_dir),
                        "--ranks-v2-dir",
                        str(ranks_dir),
                        "--mood-tags",
                        str(mood_tags),
                        "--out",
                        str(out_hub),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(res_h.returncode, 0, msg=res_h.stderr)

            self.assertEqual(hub1.read_bytes(), hub2.read_bytes())
            _, _, packed_b, game_count, _ = self.v2.verify_hub_file(hub1)
            self.assertLessEqual(packed_b, self.v2.MAX_HUB_PACKED_BYTES)
            # Regional HK7J must deduplicate with HK7E -> 3 unique games total (HK7E, LQ1E, aabbccdd).
            self.assertEqual(game_count, 3)

            lines = gzip.decompress(hub1.read_bytes()).decode("utf-8").splitlines()
            self.assertEqual(lines[0], "kgb-hub\t1")
            g_rows = [ln.split("\t") for ln in lines if ln.startswith("G\t")]
            self.assertEqual(len(g_rows), 3)
            for idx, cols in enumerate(g_rows):
                self.assertEqual(len(cols), 14)
                self.assertEqual(cols[1], str(idx))
                expected_hash = hashlib.sha256(cols[3].strip().upper().encode("ascii")).hexdigest()[:16]
                self.assertEqual(cols[13], expected_hash)
            # Verify English USA copy won over Japanese copy for stem HK7.
            hk7_rows = [cols for cols in g_rows if cols[2] == "3ds" and "Harbor" in cols[4]]
            self.assertEqual(len(hk7_rows), 1)
            self.assertEqual(hk7_rows[0][3], "00040000FFF00100")

    def test_rejects_malformed_and_oversized_hub_payloads(self):
        good_s = "S\ttop\tspotlight\tTop Picks\tNotable picks\t\t0\t1\n"
        good_g = f"G\t0\t3ds\t00040000FFF00100\tHarbor Kart\t2011\tHarbor\tracing\t1000\t\t\t1\t128\t{self.v2.icon_hash_hex('00040000FFF00100')}\n"
        good_r = "R\ttop\t1\t0\tFast kart racer.\n"

        bad_cases = (
            ("bad header", "kgb-hub\t2\n" + good_s + good_g + good_r),
            ("invalid shelf kind", "kgb-hub\t1\nS\ttop\tunknown\tTop\tSub\t\t0\t1\n" + good_g + good_r),
            ("mismatched item_count", "kgb-hub\t1\nS\ttop\tspotlight\tTop\tSub\t\t0\t2\n" + good_g + good_r),
            ("non-dense G idx", "kgb-hub\t1\n" + good_s + good_g.replace("G\t0\t", "G\t1\t") + good_r),
            ("out of bounds game_idx", "kgb-hub\t1\n" + good_s + good_g + "R\ttop\t1\t5\tBlurb.\n"),
            ("blurb > 64 bytes", "kgb-hub\t1\n" + good_s + good_g + "R\ttop\t1\t0\t" + ("X" * 65) + "\n"),
            ("angle bracket in blurb", "kgb-hub\t1\n" + good_s + good_g + "R\ttop\t1\t0\tBad <tag>.\n"),
            ("bad icon hash", "kgb-hub\t1\n" + good_s + good_g.replace(self.v2.icon_hash_hex("00040000FFF00100"), "ZZZZ") + good_r),
            ("R before G", "kgb-hub\t1\n" + good_s + good_r + good_g),
            (
                "too many shelves (> 32)",
                "kgb-hub\t1\n"
                + "".join(f"S\ts{i:02d}\tspotlight\tShelf {i}\tSub\t\t0\t1\n" for i in range(33))
                + good_g
                + "".join(f"R\ts{i:02d}\t1\t0\tPick.\n" for i in range(33)),
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            for label, payload in bad_cases:
                with self.subTest(case=label):
                    p = Path(tmp) / "discovery.hub.tsv.gz"
                    p.write_bytes(gzip.compress(payload.encode("utf-8"), compresslevel=9, mtime=0))
                    with self.assertRaises(ValueError):
                        self.v2.verify_hub_file(p)

    def test_committed_discovery_hub_meets_bounds_and_covers_all_26_platforms(self):
        hub_path = ROOT / "discovery.hub.tsv.gz"
        self.assertTrue(hub_path.is_file(), "committed discovery.hub.tsv.gz missing")
        _, raw_b, packed_b, game_count, _ = self.v2.verify_hub_file(hub_path)
        self.assertLessEqual(packed_b, 98_304, f"packed hub {packed_b} exceeds 96 KiB")
        self.assertLessEqual(raw_b, 524_288)
        self.assertGreaterEqual(game_count, 600)
        self.assertLessEqual(game_count, 1_200)

        lines = gzip.decompress(hub_path.read_bytes()).decode("utf-8").splitlines()
        s_rows = [ln.split("\t") for ln in lines if ln.startswith("S\t")]
        g_rows = [ln.split("\t") for ln in lines if ln.startswith("G\t")]
        r_rows = [ln.split("\t") for ln in lines if ln.startswith("R\t")]

        self.assertGreaterEqual(len(s_rows), 10)
        self.assertLessEqual(len(s_rows), 32)
        self.assertLessEqual(len(r_rows), 4_096)

        platforms = {cols[2] for cols in g_rows}
        self.assertEqual(platforms, set(self.v2.STORE_PLATFORMS_26))
        for cols in g_rows:
            self.assertEqual(cols[13], self.v2.icon_hash_hex(cols[3]))
        for cols in r_rows:
            self.assertLessEqual(len(cols[4].encode("utf-8")), 64)


if __name__ == "__main__":
    unittest.main(verbosity=2)
