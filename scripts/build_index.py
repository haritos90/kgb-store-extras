#!/usr/bin/env python3
"""Deterministic master store manifest builder (`store.index.tsv`).

Verifies every 256-shard set, screenshot pointer table, collections archive,
and optional ranks sidecar, then emits a compact sorted 7-column TSV ready for
Ed25519 signing at publish time. Never accesses signing keys or the network.
"""

import argparse
import gzip
import importlib.util
import os
import sys
import time
import zlib
from pathlib import Path


def _load_common():
    mod_name = "scripts.common"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    path = Path(__file__).resolve().with_name("common.py")
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


common = _load_common()

MANIFEST_HEADER = ["shard", "raw_bytes", "z_bytes", "keys", "texts", "sha256"]
INDEX_HEADER = "kind\tkey\tsha256\traw_bytes\tpacked_bytes\tcount\textra"
RANKS_HEADER = (
    "game_key\tpop_rank\tcritic_score\tra_players\t"
    "ra_achievements\tra_points\tra_ratio_x100\tbadges_mask"
)
SHOTS_HEADERS = {
    "3ds": "title\tfolder\tcount",
    "dsi": "code\tfolder\tcount\ttitle",
}


def verify_platform_shards(platform_dir: Path) -> tuple[str, int, int, int, str]:
    """Verify all 256 shards against `manifest.tsv` and return index row fields."""
    platform = platform_dir.name
    manifest_path = platform_dir / "manifest.tsv"
    if not manifest_path.is_file():
        raise ValueError(f"missing shard manifest: {manifest_path}")
    manifest_bytes = manifest_path.read_bytes()
    header, rows = common.read_tsv_dicts(manifest_path)
    if header != MANIFEST_HEADER:
        raise ValueError(f"{manifest_path}: unexpected header {header}")
    if len(rows) != common.SHARD_COUNT:
        raise ValueError(f"{manifest_path}: expected {common.SHARD_COUNT} shard rows, got {len(rows)}")

    expected_header = f"kgb-desc\t{common.SCHEMA_VERSION}\t{platform}"
    total_raw = 0
    total_z = 0
    total_keys = 0
    max_raw = 0
    max_z = 0
    with_desc = 0
    with_shots = 0

    for idx, row in enumerate(rows):
        expected_shard = f"{idx:02x}"
        if row["shard"] != expected_shard:
            raise ValueError(f"{manifest_path}: expected shard {expected_shard}, got {row['shard']}")
        shard_path = platform_dir / f"{expected_shard}.z"
        if not shard_path.is_file():
            raise ValueError(f"missing shard file: {shard_path}")
        blob = shard_path.read_bytes()
        expected_z = int(row["z_bytes"])
        expected_raw = int(row["raw_bytes"])
        if len(blob) != expected_z:
            raise ValueError(f"{shard_path}: z_bytes mismatch ({len(blob)} != {expected_z})")
        if len(blob) > common.MAX_SHARD_COMPRESSED_BYTES:
            raise ValueError(f"{shard_path}: compressed size {len(blob)} exceeds limit")
        actual_sha = common.sha256_bytes(blob)
        if actual_sha != row["sha256"]:
            raise ValueError(f"{shard_path}: sha256 mismatch ({actual_sha} != {row['sha256']})")

        raw = zlib.decompress(blob)
        if len(raw) != expected_raw:
            raise ValueError(f"{shard_path}: raw_bytes mismatch ({len(raw)} != {expected_raw})")
        if len(raw) > common.MAX_SHARD_RAW_BYTES:
            raise ValueError(f"{shard_path}: raw size {len(raw)} exceeds limit")

        lines = raw.decode("utf-8").splitlines()
        if not lines or lines[0] != expected_header:
            raise ValueError(f"{shard_path}: bad shard header {lines[:1]}")

        shard_keys = 0
        for line in lines[1:]:
            if line.startswith("I\t"):
                cols = line.split("\t")
                if len(cols) != 6:
                    raise ValueError(f"{shard_path}: malformed I record")
                shard_keys += 1
                if cols[2]:
                    with_desc += 1
                if cols[4]:
                    with_shots += 1
        if shard_keys != int(row["keys"]):
            raise ValueError(f"{shard_path}: key count mismatch ({shard_keys} != {row['keys']})")

        total_raw += len(raw)
        total_z += len(blob)
        total_keys += shard_keys
        max_raw = max(max_raw, len(raw))
        max_z = max(max_z, len(blob))

    extra = (
        f"shards={common.SHARD_COUNT};max_raw={max_raw};max_z={max_z};"
        f"with_desc={with_desc};with_shots={with_shots}"
    )
    return common.sha256_bytes(manifest_bytes), total_raw, total_z, total_keys, extra


def verify_shots_file(shots_path: Path) -> tuple[str, str, int, int, int, str]:
    """Verify a gzipped screenshot pointer table and return index row fields."""
    name = shots_path.name
    if not name.endswith(".shots.tsv.gz"):
        raise ValueError(f"unexpected shots filename: {name}")
    platform = name[: -len(".shots.tsv.gz")]
    packed = shots_path.read_bytes()
    raw = gzip.decompress(packed)
    lines = raw.decode("utf-8").splitlines()
    expected_hdr = SHOTS_HEADERS.get(platform)
    if not lines or (expected_hdr is not None and lines[0] != expected_hdr):
        raise ValueError(f"{shots_path}: invalid shots header {lines[:1]}")
    prev_key = ""
    for line in lines[1:]:
        key = line.split("\t", 1)[0]
        if prev_key and key <= prev_key:
            raise ValueError(f"{shots_path}: rows not strictly sorted at {key!r}")
        prev_key = key
    extra = f"packed_sha256={common.sha256_bytes(packed)};path=shots/{name}"
    return platform, common.sha256_bytes(raw), len(raw), len(packed), len(lines) - 1, extra


def verify_collections_file(collections_path: Path) -> tuple[str, int, int, int, str]:
    """Verify `collections.tsv.gz` structure and return index row fields."""
    packed = collections_path.read_bytes()
    raw = gzip.decompress(packed)
    lines = raw.decode("utf-8").splitlines()
    expected_hdr = f"kgb-collections\t{common.SCHEMA_VERSION}"
    if not lines or lines[0] != expected_hdr:
        raise ValueError(f"{collections_path}: invalid collections header {lines[:1]}")
    col_count = 0
    entry_count = 0
    for line in lines[1:]:
        if line.startswith("C\t"):
            col_count += 1
        elif line.startswith("M\t"):
            entry_count += 1
        else:
            raise ValueError(f"{collections_path}: unexpected record line {line[:32]!r}")
    extra = (
        f"entries={entry_count};packed_sha256={common.sha256_bytes(packed)};"
        "path=collections.tsv.gz"
    )
    return common.sha256_bytes(raw), len(raw), len(packed), col_count, extra


def verify_ranks_file(ranks_path: Path) -> tuple[str, str, int, int, int, str]:
    """Verify a gzipped per-platform ranks sidecar and return index row fields."""
    name = ranks_path.name
    if not name.endswith(".ranks.tsv.gz"):
        raise ValueError(f"unexpected ranks filename: {name}")
    platform = name[: -len(".ranks.tsv.gz")]
    packed = ranks_path.read_bytes()
    raw = gzip.decompress(packed)
    lines = raw.decode("utf-8").splitlines()
    if not lines or lines[0] != RANKS_HEADER:
        raise ValueError(f"{ranks_path}: invalid ranks header {lines[:1]}")
    extra = f"packed_sha256={common.sha256_bytes(packed)};path=ranks/{name}"
    return platform, common.sha256_bytes(raw), len(raw), len(packed), len(lines) - 1, extra


def build_index_text(data_dir: Path, dsdb_commit: str, signed_at: int) -> str:
    """Inspect and verify all artifacts under `data_dir` and render `store.index.tsv`."""
    if not common.COMMIT_RE.match(dsdb_commit):
        raise ValueError(f"invalid --3dsdb-commit SHA (expected 40 lowercase hex chars): {dsdb_commit!r}")
    if signed_at < 0:
        raise ValueError(f"signed_at must be non-negative: {signed_at}")

    rows = [
        INDEX_HEADER,
        f"meta\tschema_version\t{common.SCHEMA_VERSION}\t0\t0\t0\t",
        f"meta\tsigned_at\t{signed_at}\t0\t0\t0\t",
        f"meta\t3dsdb_commit\t{dsdb_commit}\t0\t0\t0\t{common.DSDB_URL_TEMPLATE}",
    ]

    artifact_count = 0

    desc_root = data_dir / "desc"
    if desc_root.is_dir():
        for pdir in sorted(p for p in desc_root.iterdir() if p.is_dir()):
            msha, raw_b, z_b, keys, extra = verify_platform_shards(pdir)
            rows.append(f"desc\t{pdir.name}\t{msha}\t{raw_b}\t{z_b}\t{keys}\t{extra}")
            artifact_count += 1

    shots_root = data_dir / "shots"
    if shots_root.is_dir():
        for spath in sorted(shots_root.glob("*.shots.tsv.gz")):
            plat, rsha, raw_b, gz_b, count, extra = verify_shots_file(spath)
            rows.append(f"shots\t{plat}\t{rsha}\t{raw_b}\t{gz_b}\t{count}\t{extra}")
            artifact_count += 1

    collections_path = data_dir / "collections.tsv.gz"
    if collections_path.is_file():
        rsha, raw_b, gz_b, count, extra = verify_collections_file(collections_path)
        rows.append(f"collections\tall\t{rsha}\t{raw_b}\t{gz_b}\t{count}\t{extra}")
        artifact_count += 1

    ranks_root = data_dir / "ranks"
    if ranks_root.is_dir():
        for rpath in sorted(ranks_root.glob("*.ranks.tsv.gz")):
            plat, rsha, raw_b, gz_b, count, extra = verify_ranks_file(rpath)
            rows.append(f"ranks\t{plat}\t{rsha}\t{raw_b}\t{gz_b}\t{count}\t{extra}")
            artifact_count += 1

    if artifact_count == 0:
        raise ValueError(f"no artifacts found under {data_dir}")

    return "\n".join(rows) + "\n"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build deterministic store.index.tsv manifest.")
    parser.add_argument("--data-dir", type=Path, required=True, help="Directory holding desc/, shots/, collections.tsv.gz, ranks/")
    parser.add_argument("--3dsdb-commit", dest="dsdb_commit", required=True, help="Pinned 40-hex ghost-land/3dsdb commit SHA")
    parser.add_argument("--signed-at", type=int, help="UTC epoch timestamp (defaults to SOURCE_DATE_EPOCH or current UTC time)")
    parser.add_argument("--out", type=Path, required=True, help="Output path for store.index.tsv")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.signed_at is not None:
        signed_at = args.signed_at
    elif "SOURCE_DATE_EPOCH" in os.environ:
        signed_at = int(os.environ["SOURCE_DATE_EPOCH"])
    else:
        signed_at = int(time.time())

    text = build_index_text(args.data_dir, args.dsdb_commit, signed_at)
    data = text.encode("utf-8")
    common.write_bytes_atomic(args.out, data)
    print(f"store.index.tsv: {len(text.splitlines()) - 1} rows, {len(data)}B, sha256={common.sha256_bytes(data)}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ValueError as err:
        print(f"error: {err}", file=sys.stderr)
        raise SystemExit(1) from None
