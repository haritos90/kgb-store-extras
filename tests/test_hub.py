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
        cls.cm = load_module("scripts.catalog_match", ROOT / "scripts" / "catalog_match.py")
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
            ("unknown genre", "kgb-hub\t1\n" + good_s + good_g.replace("\tracing\t", "\thorror\t") + good_r),
            ("alias genre not canonicalized", "kgb-hub\t1\n" + good_s + good_g.replace("\tracing\t", "\tdriving\t") + good_r),
            ("duplicate genre", "kgb-hub\t1\n" + good_s + good_g.replace("\tracing\t", "\tracing|racing\t") + good_r),
            ("shelf item_count > 500", "kgb-hub\t1\nS\ttop\tspotlight\tTop\tSub\t\t0\t501\n" + good_g + good_r),
            (
                "shelf platform_filter mismatch",
                "kgb-hub\t1\nS\ttop\tspotlight\tTop\tSub\tnds\t0\t1\n" + good_g + good_r,
            ),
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

            # Inflated hub payload exceeding tightened 384 KiB cap must be rejected.
            oversized = Path(tmp) / "oversized.hub.tsv.gz"
            oversized.write_bytes(gzip.compress(b"kgb-hub\t1\n" + (b"A" * 393_217), compresslevel=9, mtime=0))
            with self.assertRaises(ValueError):
                self.v2.verify_hub_file(oversized)

    def test_genre_allowlist_aliases_and_catalog_sanitization(self):
        self.assertEqual(len(self.v2.ALLOWED_HUB_GENRES), 21)
        self.assertTrue(set(self.mod.GENRE_TO_MOODS).issubset(self.v2.ALLOWED_HUB_GENRES))
        self.assertTrue(set(self.mod.GENRE_LABELS).issubset(self.v2.ALLOWED_HUB_GENRES))

        self.assertEqual(
            self.cm._clean_genres("role_playing|driving|shmup|rhythm|tactical|life|card|horror|unknown_slug"),
            "rpg|racing|shooter|music|strategy|lifestyle|board",
        )
        # Disallowed bidi/control chars stripped and hyphenated ', The' normalized.
        self.assertEqual(
            self.cm.strip_display_title("Amazing Spider-Man, The - Web of Fire\u202e (USA)"),
            "The Amazing Spider-Man - Web of Fire",
        )
        self.assertEqual(self.cm.strip_display_title("Pac-Man, The (USA)"), "The Pac-Man")
        self.assertEqual(self.cm._clean_publisher("Harbor\u200b Labs\x07™"), "Harbor Labs")

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # Non-ASCII digits and overflow release days must not crash catalog loaders.
            g3ds = base / "games.tsv"
            g3ds.write_text(
                "title\tkind\tupdate\tdlc\treleased\tgenres\tfeatures\tlanguages\tplatform\tname\tpublisher\tproduct\n"
                "00040000FFF00100\tgame\t\t\t999999999999\trole_playing|bogus\t\ten\tcard\tSky-Quest, The\tNorth\u202eLab\tCTR-P-SQ1E\n"
                "00040000FFF00200\tgame\t\t\t١٥٥٠٠\taction\t\ten\tcard\tPulse Runner\tNorthLab\tCTR-P-PR1E\n",
                encoding="utf-8",
            )
            items_3ds = self.cm.load_3ds_catalog(g3ds)
            self.assertEqual(len(items_3ds), 2)
            self.assertIsNone(items_3ds[0].year)
            self.assertEqual(items_3ds[0].genres, "rpg")
            self.assertEqual(items_3ds[0].clean_name, "The Sky-Quest")
            self.assertEqual(items_3ds[0].publisher, "NorthLab")
            self.assertIsNone(items_3ds[1].year)

            # Bounded gzip catalog loader rejects 17-member gzip stream.
            bad_gz = base / "bad.tsv.gz"
            empty_member = gzip.compress(b"", compresslevel=9, mtime=0)
            bad_gz.write_bytes(gzip.compress(b"crc\tname\n11112222\tTest\n", compresslevel=9, mtime=0) + empty_member * 16)
            with self.assertRaises(ValueError):
                self.cm.load_retro_catalog("gba", bad_gz)

            # Non-ASCII players digits ignored cleanly.
            retro_tsv = base / "gba.tsv"
            retro_tsv.write_text(
                "code\tcrc\tsize\tname\tregion\trev\ttags\tyear\tpublisher\tgenres\tplayers\tkinds\n"
                "AB1E\t11223344\t1024\tWave Racer (USA)\tUSA\t\t\t2001\tLab\tdriving\t٢\tbts\n",
                encoding="utf-8",
            )
            items_gba = self.cm.load_retro_catalog("gba", retro_tsv)
            self.assertIsNone(items_gba[0].players)
            self.assertEqual(items_gba[0].genres, "racing")

    def test_load_ranks_v2_hex_masks_tie_breakers_and_max_games_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ranks_dir = base / "ranks" / "v2"
            ranks_dir.mkdir(parents=True)

            # Hex-prefixed signal_src and badges_mask must parse cleanly.
            ranks_raw = (
                self.v2.RANKS_V2_HEADER
                + "\n00040000FFF00100\t1\t5000\t2000\t\t\t\t\t\t0x05\t0x0f\n"
                + "00040000FFF00200\t2\t5000\t2000\t\t\t\t\t\t0x05\t0x0f\n"
                + "00040000FFF00300\t3\t4000\t1000\t\t\t\t\t\t1\t1\n"
            ).encode("utf-8")
            ranks_3ds = ranks_dir / "3ds.ranks.tsv.gz"
            ranks_3ds.write_bytes(gzip.compress(ranks_raw, compresslevel=9, mtime=0))
            loaded = self.mod.load_ranks_v2_table(ranks_3ds)
            self.assertEqual(loaded["00040000FFF00100"].signal_src, 0x05)
            self.assertEqual(loaded["00040000FFF00100"].badges_mask, 0x0F)

            # Bounded gzip in load_ranks_v2_table rejects 17-member gzip archive.
            bad_ranks = ranks_dir / "bad.ranks.tsv.gz"
            empty_member = gzip.compress(b"", compresslevel=9, mtime=0)
            bad_ranks.write_bytes(gzip.compress(ranks_raw, compresslevel=9, mtime=0) + empty_member * 16)
            with self.assertRaises(ValueError):
                self.mod.load_ranks_v2_table(bad_ranks)
            bad_ranks.unlink()

            # Tied same-title entries across different stems must choose USA over Europe regardless of order.
            g_eur = self.cm.CatalogItem(
                platform="3ds",
                key="00040000FFF00100",
                name="Star Pilot",
                clean_name="Star Pilot",
                norm_name="star pilot",
                stem3="SP1",
                region="Europe",
                year=2013,
                publisher="Lab",
                genres="action",
                players=1,
                is_multiplayer=False,
                is_new_3ds=False,
                is_retail=True,
                kind="game",
            )
            g_usa = self.cm.CatalogItem(
                platform="3ds",
                key="00040000FFF00200",
                name="Star Pilot",
                clean_name="Star Pilot",
                norm_name="star pilot",
                stem3="SP2",
                region="USA",
                year=2013,
                publisher="Lab",
                genres="action",
                players=1,
                is_multiplayer=False,
                is_new_3ds=False,
                is_retail=True,
                kind="game",
            )
            pick_a = self.mod.select_platform_hub_games("3ds", [g_eur, g_usa], loaded, [], 10)
            pick_b = self.mod.select_platform_hub_games("3ds", [g_usa, g_eur], loaded, [], 10)
            self.assertEqual([g.key for g in pick_a], ["00040000FFF00200"])
            self.assertEqual([g.key for g in pick_b], ["00040000FFF00200"])

            # Pass 1 trimming must never exceed max_games even when max_games < 6 * platforms.
            games_tsv = base / "games.tsv"
            games_tsv.write_text(
                "title\tkind\tupdate\tdlc\treleased\tgenres\tfeatures\tlanguages\tplatform\tname\tpublisher\tproduct\n"
                "00040000FFF00100\tgame\t\t\t15500\tracing\t\ten\tcard\tAlpha Kart\tLab\tCTR-P-AK1E\n"
                "00040000FFF00300\tgame\t\t\t15600\taction\t\ten\tcard\tBeta Quest\tLab\tCTR-P-BQ1E\n",
                encoding="utf-8",
            )
            retro_dir = base / "retro"
            retro_dir.mkdir()
            (retro_dir / "nds.tsv").write_text(
                "code\tcrc\tsize\tname\tregion\trev\ttags\tyear\tpublisher\tgenres\tplayers\tkinds\n"
                "ND1E\taabbccdd\t1024\tDelta DS (USA)\tUSA\t\t\t2008\tLab\tpuzzle\t1\tbts\n",
                encoding="utf-8",
            )
            (retro_dir / "dsi.tsv").write_text(
                "code\tcrc\tsize\tname\tregion\trev\ttags\tyear\tpublisher\tgenres\tplayers\tkinds\n"
                "DS1E\t11223344\t1024\tEcho DSi (USA)\tUSA\t\t\t2010\tLab\tpuzzle\t1\tbts\n",
                encoding="utf-8",
            )
            for plat, key in (("nds", "aabbccdd"), ("dsi", "11223344")):
                r_raw = (self.v2.RANKS_V2_HEADER + f"\n{key}\t1\t3000\t\t\t\t\t\t\t16\t0\n").encode("utf-8")
                (ranks_dir / f"{plat}.ranks.tsv.gz").write_bytes(gzip.compress(r_raw, compresslevel=9, mtime=0))

            out_hub = base / "tiny.hub.tsv.gz"
            stats = self.mod.build_hub(
                games_tsv=games_tsv,
                retro_dir=retro_dir,
                ranks_v2_dir=ranks_dir,
                mood_tags_path=None,
                out_path=out_hub,
                max_games=2,
            )
            self.assertEqual(stats["games"], 2)

            # Combined ds-essentials shelf must have empty platform_filter when containing nds + dsi.
            out_full = base / "full.hub.tsv.gz"
            self.mod.build_hub(
                games_tsv=games_tsv,
                retro_dir=retro_dir,
                ranks_v2_dir=ranks_dir,
                mood_tags_path=None,
                out_path=out_full,
                max_games=10,
            )
            full_lines = gzip.decompress(out_full.read_bytes()).decode("utf-8").splitlines()
            ds_shelves = [ln.split("\t") for ln in full_lines if ln.startswith("S\tds-essentials\t")]
            self.assertEqual(len(ds_shelves), 1)
            self.assertEqual(ds_shelves[0][5], "")

    def test_committed_discovery_hub_meets_bounds_and_covers_all_26_platforms(self):
        hub_path = ROOT / "discovery.hub.tsv.gz"
        self.assertTrue(hub_path.is_file(), "committed discovery.hub.tsv.gz missing")
        _, raw_b, packed_b, game_count, _ = self.v2.verify_hub_file(hub_path)
        self.assertLessEqual(packed_b, 98_304, f"packed hub {packed_b} exceeds 96 KiB")
        self.assertLessEqual(raw_b, 393_216)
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
