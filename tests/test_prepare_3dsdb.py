#!/usr/bin/env python3
"""Unit and end-to-end pipeline tests for scripts/prepare_3dsdb.py."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
PREPARE_3DSDB = ROOT / "scripts" / "prepare_3dsdb.py"
BUILD_SHARDS = ROOT / "scripts" / "build_shards.py"
BUILD_COLLECTIONS = ROOT / "scripts" / "build_collections.py"
BUILD_INDEX = ROOT / "scripts" / "build_index.py"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    if res.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed:\n{res.stderr}")
    return res


def _create_sample_3dsdb_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Sample Builder")
    _git(repo, "config", "user.email", "builder@example.org")
    _git(repo, "config", "uploadpack.allowFilter", "true")

    def write_meta(folder: str, tid: str, payload: dict | str) -> None:
        path = repo / "db" / "3ds" / folder / tid / "meta.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(payload, str):
            path.write_text(payload, encoding="utf-8")
        else:
            path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    def write_shots(folder: str, tid: str, nums: tuple[int, ...]) -> None:
        sdir = repo / "db" / "3ds" / folder / tid / "screenshots"
        sdir.mkdir(parents=True, exist_ok=True)
        for num in nums:
            (sdir / f"screenshot_{num}.jpg").write_bytes(b"\xff\xd8\xff\xd9")

    write_meta(
        "base",
        "00040000FFF00100",
        {
            "tid": "00040000FFF00100",
            "name": "Starlight Quest",
            "product_code": "CTR-P-S01E",
            "description": "Explore crystal worlds &amp; sky islands.<br>Team up with friends.",
        },
    )
    write_shots("base", "00040000FFF00100", (1, 2, 3))

    write_meta(
        "base",
        "00040000FFF00200",
        {
            "tid": "00040000FFF00200",
            "name": "スターライトクエスト",
            "formal_name": "Starlight Quest",
            "product_code": "CTR-P-S01J",
            "description": "星の世界を冒険するアクションゲームです。",
        },
    )
    write_shots("base", "00040000FFF00200", (1, 2))

    write_meta(
        "digital-demos",
        "00040000FFF00300",
        {
            "tid": "00040000FFF00300",
            "name": "Starlight Quest Demo",
            "product_code": "CTR-B-S01E",
            "description": "",
        },
    )

    # Mismatched product serial vs games.tsv (CTR-P-G02E) must be flagged and excluded.
    write_meta(
        "base",
        "00040000FFF00500",
        {
            "tid": "00040000FFF00500",
            "name": "Wrong Game Record",
            "product_code": "CTR-P-ZZ9E",
            "description": "Wrong game blurb from mismatched 3dsdb entry.",
        },
    )
    write_shots("base", "00040000FFF00500", (1,))

    # Non-contiguous screenshot numbering (1, 3) must truncate cleanly to contiguous prefix (1).
    write_meta(
        "virtual-console",
        "00040000FFF00A00",
        {
            "tid": "00040000FFF00A00",
            "name": "Retro Hopper",
            "product_code": "CTR-N-V03E",
            "description": "",
        },
    )
    write_shots("virtual-console", "00040000FFF00A00", (1, 3))

    # Corrupt single meta.json must warn and skip without aborting the whole build.
    write_meta("base", "00040000FFF00800", "{not-valid-json")
    write_shots("base", "00040000FFF00800", (1,))

    # DSiWare title with description and screenshots.
    write_meta(
        "dsiware",
        "000480044B533145",
        {
            "tid": "000480044B533145",
            "name": "Pocket Sketch",
            "product_code": "TWL-N-KS1E",
            "description": "Draw crisp pixel art and share creations.",
        },
    )
    write_shots("dsiware", "000480044B533145", (1, 2))

    # Non-allowed folder (updates) must be excluded from sparse checkout and processing.
    write_meta(
        "updates",
        "0004000EFFF00100",
        {
            "tid": "0004000EFFF00100",
            "name": "Starlight Quest Update",
            "product_code": "CTR-P-S01E",
            "description": "Update record.",
        },
    )

    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "init sample 3dsdb")
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


class TestPrepare3dsdb(unittest.TestCase):
    def test_sparse_clone_prepare_build_and_ed25519_sign_pipeline(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            upstream = base / "upstream-3dsdb"
            commit = _create_sample_3dsdb_repo(upstream)
            self.assertEqual(len(commit), 40)

            clone_dir = base / "3dsdb-sparse"
            env = dict(os.environ)
            env["GIT_TERMINAL_PROMPT"] = "0"
            clone = subprocess.run(
                [
                    "git",
                    "clone",
                    "--quiet",
                    "--depth",
                    "1",
                    "--filter=blob:none",
                    "--no-checkout",
                    "--single-branch",
                    f"file://{upstream}",
                    str(clone_dir),
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(clone.returncode, 0, msg=clone.stderr)

            tree_list = base / "3dsdb-tree.txt"
            tree_out = _git(clone_dir, "ls-tree", "-r", "--name-only", "HEAD", "--", "db/3ds").stdout
            tree_list.write_text(tree_out, encoding="utf-8")

            _git(
                clone_dir,
                "sparse-checkout",
                "set",
                "--no-cone",
                "/db/3ds/base/*/meta.json",
                "/db/3ds/digital-demos/*/meta.json",
                "/db/3ds/dsiware/*/meta.json",
                "/db/3ds/kiosk-demos/*/meta.json",
                "/db/3ds/region-free/*/meta.json",
                "/db/3ds/unknown-other/*/meta.json",
                "/db/3ds/virtual-console/*/meta.json",
            )
            _git(clone_dir, "checkout", "--quiet", "HEAD")

            # Sparse checkout fetches meta.json only and downloads zero .jpg blobs.
            checked_out_jpgs = list(clone_dir.rglob("*.jpg"))
            self.assertEqual(checked_out_jpgs, [])
            self.assertFalse((clone_dir / "db" / "3ds" / "updates").exists())
            self.assertTrue((clone_dir / "db" / "3ds" / "base" / "00040000FFF00100" / "meta.json").is_file())

            games_json_1 = base / "games1.json"
            manifest_1 = base / "media1.json"
            games_json_2 = base / "games2.json"
            manifest_2 = base / "media2.json"

            for out_g, out_m in ((games_json_1, manifest_1), (games_json_2, manifest_2)):
                res = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-B",
                        str(PREPARE_3DSDB),
                        "--3dsdb-dir",
                        str(clone_dir),
                        "--tree-list",
                        str(tree_list),
                        "--commit",
                        commit,
                        "--games-tsv",
                        str(FIXTURES / "games.tsv"),
                        "--out-games-json",
                        str(out_g),
                        "--out-media-manifest",
                        str(out_m),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(res.returncode, 0, msg=res.stderr)

            # Byte-for-byte determinism across runs.
            self.assertEqual(games_json_1.read_bytes(), games_json_2.read_bytes())
            self.assertEqual(manifest_1.read_bytes(), manifest_2.read_bytes())

            catalogue = json.loads(games_json_1.read_text(encoding="utf-8"))
            self.assertEqual(catalogue["sources"]["3dsdb"]["commit"], commit)
            titles = catalogue["titles"]

            # Serial mismatch flagged and 3dsdb description untrusted.
            mismatch = titles["00040000FFF00500"]
            self.assertIn("product_serial_sources_disagree", mismatch["quality_flags"])
            self.assertIsNone(mismatch["description"])

            # Non-contiguous screenshots (1, 3) truncated cleanly to contiguous 1..1.
            vc_media = titles["00040000FFF00A00"]["media"]
            self.assertEqual(len(vc_media), 1)
            self.assertTrue(vc_media[0]["path"].endswith("screenshot_1.jpg"))

            # End-to-end build_shards -> build_collections -> build_index.
            out_dir = base / "out"
            res_shards = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(BUILD_SHARDS),
                    "--out-dir",
                    str(out_dir),
                    "--games-json",
                    str(games_json_1),
                    "--media-manifest",
                    str(manifest_1),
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
                    str(out_dir / "collections.tsv.gz"),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_col.returncode, 0, msg=res_col.stderr)

            index_path = out_dir / "store.index.tsv"
            idx_env = dict(os.environ)
            idx_env["SOURCE_DATE_EPOCH"] = "1700000000"
            res_idx = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(BUILD_INDEX),
                    "--data-dir",
                    str(out_dir),
                    "--3dsdb-commit",
                    commit,
                    "--out",
                    str(index_path),
                ],
                capture_output=True,
                text=True,
                env=idx_env,
                check=False,
            )
            self.assertEqual(res_idx.returncode, 0, msg=res_idx.stderr)

            # Real Ed25519 sign & verify matching update.yml's exact openssl commands.
            priv_key = base / "signing.pem"
            pub_key = base / "store.pub"
            sig_path = out_dir / "store.index.tsv.sig"
            subprocess.run(
                ["openssl", "genpkey", "-algorithm", "ED25519", "-out", str(priv_key)],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["openssl", "pkey", "-in", str(priv_key), "-pubout", "-out", str(pub_key)],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                [
                    "openssl",
                    "pkeyutl",
                    "-sign",
                    "-inkey",
                    str(priv_key),
                    "-rawin",
                    "-in",
                    str(index_path),
                    "-out",
                    str(sig_path),
                ],
                check=True,
                capture_output=True,
            )
            self.assertEqual(sig_path.stat().st_size, 64)
            verify_ok = subprocess.run(
                [
                    "openssl",
                    "pkeyutl",
                    "-verify",
                    "-pubin",
                    "-inkey",
                    str(pub_key),
                    "-rawin",
                    "-in",
                    str(index_path),
                    "-sigfile",
                    str(sig_path),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(verify_ok.returncode, 0, msg=verify_ok.stderr)

            # Tampered index must fail public-key verification.
            tampered = base / "tampered.index.tsv"
            tampered.write_bytes(index_path.read_bytes() + b"\n")
            verify_bad = subprocess.run(
                [
                    "openssl",
                    "pkeyutl",
                    "-verify",
                    "-pubin",
                    "-inkey",
                    str(pub_key),
                    "-rawin",
                    "-in",
                    str(tampered),
                    "-sigfile",
                    str(sig_path),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(verify_bad.returncode, 0)

            # Rebuilding index with the same timestamp reproduces exact SHA-256.
            rechecked = base / "rechecked.index.tsv"
            res_recheck = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(BUILD_INDEX),
                    "--data-dir",
                    str(out_dir),
                    "--3dsdb-commit",
                    commit,
                    "--out",
                    str(rechecked),
                ],
                capture_output=True,
                text=True,
                env=idx_env,
                check=False,
            )
            self.assertEqual(res_recheck.returncode, 0, msg=res_recheck.stderr)
            self.assertEqual(
                hashlib.sha256(index_path.read_bytes()).hexdigest(),
                hashlib.sha256(rechecked.read_bytes()).hexdigest(),
            )

    def test_rejects_bad_commit_and_empty_3dsdb_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            empty_dir = base / "empty-3dsdb"
            empty_dir.mkdir()
            empty_tree = base / "empty-tree.txt"
            empty_tree.write_text("", encoding="utf-8")

            bad_sha = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(PREPARE_3DSDB),
                    "--3dsdb-dir",
                    str(empty_dir),
                    "--tree-list",
                    str(empty_tree),
                    "--commit",
                    "not-a-valid-sha",
                    "--games-tsv",
                    str(FIXTURES / "games.tsv"),
                    "--out-games-json",
                    str(base / "g.json"),
                    "--out-media-manifest",
                    str(base / "m.json"),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(bad_sha.returncode, 0)
            self.assertIn("commit", bad_sha.stderr.lower())

            no_meta = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(PREPARE_3DSDB),
                    "--3dsdb-dir",
                    str(empty_dir),
                    "--tree-list",
                    str(empty_tree),
                    "--commit",
                    "0123456789abcdef0123456789abcdef01234567",
                    "--games-tsv",
                    str(FIXTURES / "games.tsv"),
                    "--out-games-json",
                    str(base / "g.json"),
                    "--out-media-manifest",
                    str(base / "m.json"),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(no_meta.returncode, 0)
            self.assertIn("meta.json", no_meta.stderr.lower())

    def test_rejects_symlinked_and_oversized_meta_json_and_accepts_nul_tree(self):
        commit = "0123456789abcdef0123456789abcdef01234567"

        def run_prepare(dsdb_dir: Path, tree_list: Path | None, out_base: Path) -> subprocess.CompletedProcess[str]:
            cmd = [
                sys.executable,
                "-I",
                "-B",
                str(PREPARE_3DSDB),
                "--3dsdb-dir",
                str(dsdb_dir),
                "--commit",
                commit,
                "--games-tsv",
                str(FIXTURES / "games.tsv"),
                "--out-games-json",
                str(out_base / "games.json"),
                "--out-media-manifest",
                str(out_base / "media.json"),
            ]
            if tree_list is not None:
                cmd.extend(["--tree-list", str(tree_list)])
            return subprocess.run(cmd, capture_output=True, text=True, check=False)

        # 1. Symlinked meta.json pointing outside clone root must be rejected (no file leak).
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            secret = base / "runner-secret.json"
            secret.write_text(
                json.dumps({"product_code": "CTR-P-S01E", "description": "SECRET_RUNNER_LEAK"}),
                encoding="utf-8",
            )
            dsdb = base / "3dsdb"
            tid_dir = dsdb / "db" / "3ds" / "base" / "00040000FFF00100"
            tid_dir.mkdir(parents=True)
            (tid_dir / "meta.json").symlink_to(secret)
            tree = base / "tree.txt"
            tree.write_text("db/3ds/base/00040000FFF00100/meta.json\n", encoding="utf-8")

            for use_tree in (tree, None):
                out_dir = base / ("out_tree" if use_tree else "out_walk")
                res = run_prepare(dsdb, use_tree, out_dir)
                self.assertNotEqual(res.returncode, 0, msg=f"expected symlink rejection (tree={use_tree})")
                self.assertIn("symlink", res.stderr.lower())
                self.assertFalse((out_dir / "games.json").exists())

        # 2. Symlinked meta.json pointing inside clone root must also be rejected.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dsdb = base / "3dsdb"
            tid_dir = dsdb / "db" / "3ds" / "base" / "00040000FFF00100"
            tid_dir.mkdir(parents=True)
            target = dsdb / "other.json"
            target.write_text(json.dumps({"product_code": "CTR-P-S01E", "description": "ok"}), encoding="utf-8")
            (tid_dir / "meta.json").symlink_to(target)
            tree = base / "tree.txt"
            tree.write_text("db/3ds/base/00040000FFF00100/meta.json\n", encoding="utf-8")

            res = run_prepare(dsdb, tree, base / "out")
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("symlink", res.stderr.lower())

        # 3. Symlinked parent directory escaping clone root must be rejected.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ext_dir = base / "external-tid"
            ext_dir.mkdir()
            (ext_dir / "meta.json").write_text(
                json.dumps({"product_code": "CTR-P-S01E", "description": "ESCAPED_DIR"}),
                encoding="utf-8",
            )
            dsdb = base / "3dsdb"
            (dsdb / "db" / "3ds" / "base").mkdir(parents=True)
            (dsdb / "db" / "3ds" / "base" / "00040000FFF00100").symlink_to(ext_dir)
            tree = base / "tree.txt"
            tree.write_text("db/3ds/base/00040000FFF00100/meta.json\n", encoding="utf-8")

            for use_tree in (tree, None):
                res = run_prepare(dsdb, use_tree, base / ("out_t" if use_tree else "out_w"))
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("symlink", res.stderr.lower())

        # 4. Oversized meta.json (> 256 KiB) must be rejected.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dsdb = base / "3dsdb"
            tid_dir = dsdb / "db" / "3ds" / "base" / "00040000FFF00100"
            tid_dir.mkdir(parents=True)
            huge_desc = "A" * (262_144 + 1024)
            (tid_dir / "meta.json").write_text(
                json.dumps({"product_code": "CTR-P-S01E", "description": huge_desc}),
                encoding="utf-8",
            )
            tree = base / "tree.txt"
            tree.write_text("db/3ds/base/00040000FFF00100/meta.json\n", encoding="utf-8")

            res = run_prepare(dsdb, tree, base / "out")
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("262144", res.stderr)

        # 5. NUL-delimited tree list handles unrelated exotic filenames containing CR without failing.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dsdb = base / "3dsdb"
            tid_dir = dsdb / "db" / "3ds" / "base" / "00040000FFF00100"
            tid_dir.mkdir(parents=True)
            (tid_dir / "meta.json").write_text(
                json.dumps({"product_code": "CTR-P-S01E", "description": "Valid entry."}),
                encoding="utf-8",
            )
            tree = base / "tree-nul.bin"
            tree.write_bytes(
                b"db/3ds/other/weird\rname.txt\x00db/3ds/base/00040000FFF00100/meta.json\x00"
            )
            res = run_prepare(dsdb, tree, base / "out")
            self.assertEqual(res.returncode, 0, msg=res.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
