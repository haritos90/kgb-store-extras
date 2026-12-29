#!/usr/bin/env python3
"""Unit and integration tests for scripts/build_ranks_v2.py (`ranks/v2`)."""

import gzip
import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD_RANKS_V2 = ROOT / "scripts" / "build_ranks_v2.py"
V2_COMMON = ROOT / "scripts" / "v2_common.py"
CATALOG_MATCH = ROOT / "scripts" / "catalog_match.py"


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class TestBuildRanksV2(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.v2 = load_module("scripts.v2_common", V2_COMMON)
        cls.cm = load_module("scripts.catalog_match", CATALOG_MATCH)
        cls.mod = load_module("scripts.build_ranks_v2", BUILD_RANKS_V2)

    def test_synthetic_multi_signal_fusion_and_determinism(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            games_tsv = base / "games.tsv"
            games_tsv.write_text(
                "title\tkind\tupdate\tdlc\treleased\tgenres\tfeatures\tlanguages\tplatform\tname\tpublisher\tproduct\n"
                "00040000FFF00100\tgame\t\t\t15500\tracing\tonline\ten\tcard_download\tHarbor Kart 7\tHarbor Labs\tCTR-P-HK7E\n"
                "00040000FFF00200\tgame\t\t\t16000\trpg\tnew_3ds_only\ten\tcard_download\tLantern Quest\tNorthlight\tKTR-P-LQ1E\n",
                encoding="utf-8",
            )
            retro_dir = base / "retro"
            retro_dir.mkdir()
            (retro_dir / "gba.tsv").write_text(
                "code\tcrc\tsize\tname\tregion\trev\ttags\tyear\tpublisher\tgenres\tplayers\tkinds\n"
                "CH1E\taabbccdd\t8388608\tCobalt Horizon (USA)\tUSA\t\t\t2003\tQuarrix\trpg\t1\tbts\n"
                "DR2E\t11223344\t4194304\tDrift Runner (USA)\tUSA\t\t\t2002\tHarbor Labs\tracing\t2\tbts\n",
                encoding="utf-8",
            )
            ra_raw = (
                b"key\tra_game_id\tplayers\tachievements\tpoints\ttrue_ratio\thardcore_players\n"
                b"11223344\t200\t500\t30\t250\t2.75\t400\n"
                b"aabbccdd\t100\t1200\t50\t600\t1.80\t900\n"
            )
            (retro_dir / "gba.ranks.tsv.gz").write_bytes(gzip.compress(ra_raw, compresslevel=9, mtime=0))

            sales_ir = base / "sales_ir.tsv"
            sales_ir.write_text(
                "platform\tmatch_kind\tmatch_value\tcanonical_title\tsales_k\tir_source\tas_of_year\n"
                "3ds\tstem3\tHK7\tHarbor Kart 7\t12000\tsample-ir\t2024\n"
                "gba\tname_exact\tCobalt Horizon\tCobalt Horizon\t2500\tsample-ir\t2024\n",
                encoding="utf-8",
            )
            mood_tags = base / "mood_tags.tsv"
            mood_tags.write_text(
                "platform\tmatch_kind\tmatch_value\tmoods\tblurb\n"
                "3ds\tstem3\tLQ1\tepic_story|portable_gem\tNew 3DS fantasy journey.\n",
                encoding="utf-8",
            )
            wiki_views = base / "wiki.tsv"
            wiki_views.write_text(
                "platform\tgame_key\twiki_views_30d\n"
                "3ds\t00040000FFF00200\t45000\n",
                encoding="utf-8",
            )

            out1 = base / "out1"
            out2 = base / "out2"
            for out_dir in (out1, out2):
                res = subprocess.run(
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
                        "--wiki-views",
                        str(wiki_views),
                        "--platforms",
                        "3ds,gba",
                        "--out-dir",
                        str(out_dir),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr)

            for plat in ("3ds", "gba"):
                p1 = out1 / f"{plat}.ranks.tsv.gz"
                p2 = out2 / f"{plat}.ranks.tsv.gz"
                self.assertEqual(p1.read_bytes(), p2.read_bytes())
                self.v2.verify_ranks_v2_file(p1)

            # Inspect exact 11-column rows and bitmasks on 3ds and gba.
            rows_3ds = gzip.decompress((out1 / "3ds.ranks.tsv.gz").read_bytes()).decode().splitlines()
            self.assertEqual(rows_3ds[0], self.v2.RANKS_V2_HEADER)
            r1 = rows_3ds[1].split("\t")
            r2 = rows_3ds[2].split("\t")
            self.assertEqual(r1[0], "00040000FFF00100")
            self.assertEqual(r1[1], "1")
            self.assertEqual(r1[3], "12000")
            self.assertTrue(int(r1[10]) & self.v2.BADGE_MILLION_SELLER)
            self.assertTrue(int(r1[10]) & self.v2.BADGE_MULTI_MILLION)
            self.assertTrue(int(r1[10]) & self.v2.BADGE_MULTIPLAYER)

            self.assertEqual(r2[0], "00040000FFF00200")
            self.assertEqual(r2[4], "45000")
            self.assertTrue(int(r2[9]) & self.v2.SIGNAL_WIKIMEDIA)
            self.assertTrue(int(r2[10]) & self.v2.BADGE_NEW_3DS)

            rows_gba = gzip.decompress((out1 / "gba.ranks.tsv.gz").read_bytes()).decode().splitlines()
            by_key = {ln.split("\t")[0]: ln.split("\t") for ln in rows_gba[1:]}
            self.assertEqual(by_key["aabbccdd"][1], "1")
            self.assertEqual(by_key["aabbccdd"][3], "2500")
            self.assertEqual(by_key["aabbccdd"][5], "1200")
            self.assertEqual(by_key["aabbccdd"][6], "50")
            self.assertEqual(by_key["11223344"][8], "275")
            self.assertTrue(int(by_key["11223344"][10]) & self.v2.BADGE_HARDCORE_CHALLENGE)

    def test_rejects_malformed_ranks_v2_files(self):
        hdr = self.v2.RANKS_V2_HEADER + "\n"
        bad_cases = (
            ("wrong header", "game_key\tpop_rank\nAAA\t1\n"),
            ("wrong col count", hdr + "AAA\t1\t500\n"),
            ("pop_rank zero", hdr + "AAA\t0\t500\t\t\t\t\t\t\t1\t0\n"),
            ("pop_score > 10000", hdr + "AAA\t1\t10001\t\t\t\t\t\t\t1\t0\n"),
            ("sales_k zero", hdr + "AAA\t1\t500\t0\t\t\t\t\t\t1\t0\n"),
            ("wiki_views zero", hdr + "AAA\t1\t500\t\t0\t\t\t\t\t2\t0\n"),
            ("signal_src > 255", hdr + "AAA\t1\t500\t\t\t\t\t\t\t256\t0\n"),
            ("unsorted keys", hdr + "BBB\t1\t500\t\t\t\t\t\t\t1\t0\nAAA\t2\t400\t\t\t\t\t\t\t1\t0\n"),
            ("duplicate keys", hdr + "AAA\t1\t500\t\t\t\t\t\t\t1\t0\nAAA\t2\t400\t\t\t\t\t\t\t1\t0\n"),
            ("leading zero", hdr + "AAA\t01\t500\t\t\t\t\t\t\t1\t0\n"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            for label, content in bad_cases:
                with self.subTest(case=label):
                    p = Path(tmp) / "gba.ranks.tsv.gz"
                    p.write_bytes(gzip.compress(content.encode("utf-8"), compresslevel=9, mtime=0))
                    with self.assertRaises(ValueError):
                        self.v2.verify_ranks_v2_file(p)

    def test_ra_fallback_case_dedup_curated_signal_and_strict_ranks_parsing(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            catalog = [
                self.cm.CatalogItem(
                    platform="gba",
                    key="aabbccdd",
                    name="Cobalt Horizon (USA)",
                    clean_name="Cobalt Horizon",
                    norm_name="cobalt horizon",
                    stem3="CH1",
                    region="USA",
                    year=2003,
                    publisher="Quarrix",
                    genres="rpg",
                    players=1,
                    is_multiplayer=False,
                    is_new_3ds=False,
                    is_retail=True,
                    kind="game",
                )
            ]
            # Uppercase AABBCCDD collides case-insensitively with catalog key; deadbeef is RA-only + curated.
            ra_map = {
                "AABBCCDD": self.mod.RetroRaMetric(players=1000, achievements=40, points=400, ratio_x100=150),
                "deadbeef": self.mod.RetroRaMetric(players=300, achievements=20, points=200, ratio_x100=120),
                "DEADBEEF": self.mod.RetroRaMetric(players=300, achievements=20, points=200, ratio_x100=120),
            }
            out_path = base / "gba.ranks.tsv.gz"
            self.mod.build_platform_ranks_v2(
                "gba",
                catalog,
                ra_map,
                [],
                [],
                {},
                {"DEADBEEF"},
                out_path,
            )
            lines = gzip.decompress(out_path.read_bytes()).decode("utf-8").splitlines()
            by_key = {ln.split("\t")[0]: ln.split("\t") for ln in lines[1:]}
            # Must contain exactly 2 unique keys: catalog lowercase aabbccdd and one deadbeef/DEADBEEF.
            self.assertEqual(len(by_key), 2)
            self.assertIn("aabbccdd", by_key)
            self.assertNotIn("AABBCCDD", by_key)
            fallback_key = next(k for k in by_key if k != "aabbccdd")
            sig_src = int(by_key[fallback_key][9])
            self.assertTrue(sig_src & self.v2.SIGNAL_RA)
            self.assertTrue(sig_src & self.v2.SIGNAL_CURATED)

            # Strict ASCII-digit parsing and size cap on uncompressed .ranks.tsv.
            hdr = "key\tra_game_id\tplayers\tachievements\tpoints\ttrue_ratio\thardcore_players\n"
            bad_ra_tsv = (
                ("non-ascii players", hdr + "AAA\t10\t١٠٠\t10\t100\t1.50\t50\n"),
                ("superscript digit", hdr + "AAA\t10\t100\t²\t100\t1.50\t50\n"),
                ("trailing dot ratio", hdr + "AAA\t10\t100\t10\t100\t2.\t50\n"),
                ("leading dot ratio", hdr + "AAA\t10\t100\t10\t100\t.5\t50\n"),
                ("3-digit frac ratio", hdr + "AAA\t10\t100\t10\t100\t1.234\t50\n"),
                ("leading zero ratio", hdr + "AAA\t10\t100\t10\t100\t01.00\t50\n"),
                ("overflow ratio", hdr + "AAA\t10\t100\t10\t100\t42949673.00\t50\n"),
                ("leading zero ach", hdr + "AAA\t10\t100\t01\t100\t1.50\t50\n"),
                ("oversized .ranks.tsv", hdr + ("A" * 1_048_577)),
            )
            for label, body in bad_ra_tsv:
                with self.subTest(case=label):
                    rdir = base / f"bad_{label.replace(' ', '_')}"
                    rdir.mkdir()
                    (rdir / "gba.ranks.tsv").write_text(body, encoding="utf-8")
                    with self.assertRaises(ValueError):
                        self.mod.load_retro_ra_ranks(rdir, "gba")

    def test_committed_seed_tables_and_all_26_ranks_v2_validate(self):
        sales = self.cm.load_sales_ir(ROOT / "data" / "sales_ir.tsv")
        moods = self.cm.load_mood_tags(ROOT / "data" / "mood_tags.tsv")
        self.assertGreaterEqual(len(sales), 200)
        self.assertGreaterEqual(len(moods), 150)

        ranks_dir = ROOT / "ranks" / "v2"
        files = sorted(ranks_dir.glob("*.ranks.tsv.gz"))
        platforms = {p.name[: -len(".ranks.tsv.gz")] for p in files}
        self.assertEqual(platforms, set(self.v2.STORE_PLATFORMS_26))
        for p in files:
            _, _, _, _, count, extra = self.v2.verify_ranks_v2_file(p)
            self.assertGreater(count, 0, msg=f"{p} has 0 rows")
            self.assertIn("schema=2;", extra)


if __name__ == "__main__":
    unittest.main(verbosity=2)
