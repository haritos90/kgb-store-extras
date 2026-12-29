#!/usr/bin/env python3
"""Convert a sparse ghost-land/3dsdb checkout + games.tsv into games.json and media-manifest.json.

Reads only local files (no network access) so CI and offline builds can feed
deterministic 3dsdb metadata and screenshot pointers into scripts/build_shards.py
without downloading image blobs.
"""

import argparse
import collections
import importlib.util
import json
import os
import re
import stat
import sys
from pathlib import Path


def _load_sibling(name: str):
    mod_name = f"scripts.{name}"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    path = Path(__file__).resolve().with_name(f"{name}.py")
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


common = _load_sibling("common")
build_shards = _load_sibling("build_shards")

FOLDER_PRIORITY = (
    "base",
    "virtual-console",
    "dsiware",
    "digital-demos",
    "kiosk-demos",
    "region-free",
    "unknown-other",
)
FOLDER_RANK = {folder: idx for idx, folder in enumerate(FOLDER_PRIORITY)}
META_PATH_RE = re.compile(r"^db/3ds/([^/]+)/([0-9A-F]{16})/meta\.json$")
SHOT_PATH_RE = re.compile(r"^db/3ds/([^/]+)/([0-9A-F]{16})/screenshots/screenshot_([1-9]\d*)\.jpg$")
TID_DIR_RE = re.compile(r"^db/3ds/([^/]+)/([0-9A-F]{16})$")
MAX_META_JSON_BYTES = 262_144
SOURCE_3DSDB = "3dsdb"
DISAGREE_FLAG = build_shards.DISAGREE_FLAG
LISTED_KINDS = build_shards.LISTED_KINDS


def _iter_tree_paths(dsdb_dir: Path, tree_list: Path | None) -> list[str]:
    if tree_list is not None:
        raw_bytes = tree_list.read_bytes()
        if b"\x00" in raw_bytes:
            return [
                entry.decode("utf-8", errors="surrogateescape")
                for entry in raw_bytes.split(b"\x00")
                if entry
            ]
        raw = raw_bytes.decode("utf-8")
        return [line.strip() for line in common.split_lf_lines(raw, context=str(tree_list)) if line.strip()]
    db_root = dsdb_dir / "db" / "3ds"
    if not db_root.is_dir():
        return []
    paths: list[str] = []
    for p in sorted(db_root.rglob("*")):
        rel = p.relative_to(dsdb_dir).as_posix()
        if p.is_symlink():
            m_dir = TID_DIR_RE.match(rel)
            if m_dir and m_dir.group(1) in FOLDER_RANK:
                raise ValueError(f"refusing symlink directory in 3dsdb: {p}")
            paths.append(rel)
        elif p.is_file():
            paths.append(rel)
    return paths


def _read_bounded_meta_json(
    dsdb_dir: Path,
    dsdb_root_real: Path,
    folder: str,
    tid: str,
) -> bytes | None:
    """Safely read `db/3ds/<folder>/<tid>/meta.json` rejecting symlinks, escapes, and oversized files."""
    cur = dsdb_dir
    st: os.stat_result | None = None
    for part in ("db", "3ds", folder, tid, "meta.json"):
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"refusing symlink in 3dsdb path for {tid}: {cur}")
    assert st is not None
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"refusing non-regular meta.json for {tid}: {cur}")
    resolved = Path(os.path.realpath(cur))
    if not resolved.is_relative_to(dsdb_root_real):
        raise ValueError(f"meta.json for {tid} escapes 3dsdb root: {cur}")
    if st.st_size > MAX_META_JSON_BYTES:
        raise ValueError(f"meta.json for {tid} exceeds {MAX_META_JSON_BYTES} bytes ({st.st_size} bytes)")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(cur, flags)
    try:
        fh = os.fdopen(fd, "rb")
    except Exception:
        os.close(fd)
        raise
    with fh:
        data = fh.read(MAX_META_JSON_BYTES + 1)
    if len(data) > MAX_META_JSON_BYTES:
        raise ValueError(f"meta.json for {tid} exceeds {MAX_META_JSON_BYTES} bytes")
    return data


def _contiguous_shot_count(nums: set[int]) -> int:
    count = 0
    while (count + 1) in nums and count < common.MAX_SHOTS:
        count += 1
    return count


def prepare_catalogue(
    dsdb_dir: Path,
    games_tsv: Path,
    commit: str,
    *,
    tree_list: Path | None = None,
) -> tuple[dict, dict, dict[str, int]]:
    """Build deterministic `(games_json, media_manifest, stats)` dicts from local 3dsdb files."""
    if not common.COMMIT_RE.match(commit):
        raise ValueError(f"invalid --commit SHA (expected 40 lowercase hex chars): {commit!r}")
    if frozenset(FOLDER_PRIORITY) != common.ALLOWED_SHOT_FOLDERS:
        raise ValueError("FOLDER_PRIORITY out of sync with common.ALLOWED_SHOT_FOLDERS")

    _, all_rows = common.read_tsv_dicts(games_tsv)
    listed_rows = [row for row in all_rows if row.get("kind") in LISTED_KINDS]
    if not listed_rows:
        raise ValueError(f"no listed titles found in {games_tsv}")

    meta_folders: dict[str, list[str]] = collections.defaultdict(list)
    shot_folders: dict[str, list[str]] = collections.defaultdict(list)
    shots_by_folder_tid: dict[tuple[str, str], set[int]] = collections.defaultdict(set)

    for rel in _iter_tree_paths(dsdb_dir, tree_list):
        m_meta = META_PATH_RE.match(rel)
        if m_meta:
            folder, tid = m_meta.group(1), m_meta.group(2)
            if folder in FOLDER_RANK:
                meta_folders[tid].append(folder)
            continue
        m_shot = SHOT_PATH_RE.match(rel)
        if m_shot:
            folder, tid, num_str = m_shot.group(1), m_shot.group(2), m_shot.group(3)
            if folder in FOLDER_RANK:
                num = int(num_str)
                shots_by_folder_tid[(folder, tid)].add(num)
                shot_folders[tid].append(folder)

    dsdb_root_real = Path(os.path.realpath(dsdb_dir))
    raw_base_url = f"https://raw.githubusercontent.com/ghost-land/3dsdb/{commit}/"
    titles_out: dict[str, dict] = {}
    manifest_titles: dict[str, list[dict]] = {}

    matched_meta = 0
    bad_meta = 0
    with_shots = 0
    serial_disagrees = 0

    for row in sorted(listed_rows, key=lambda item: item["title"]):
        tid = row["title"]
        kind = row["kind"]
        tsv_name = (row.get("name") or "").strip()
        tsv_product = (row.get("product") or "").strip()

        chosen_folder = ""
        if meta_folders.get(tid):
            chosen_folder = min(set(meta_folders[tid]), key=lambda f: FOLDER_RANK[f])
        elif shot_folders.get(tid):
            chosen_folder = min(set(shot_folders[tid]), key=lambda f: FOLDER_RANK[f])

        meta_obj: dict | None = None
        if chosen_folder:
            raw_meta = _read_bounded_meta_json(dsdb_dir, dsdb_root_real, chosen_folder, tid)
            if raw_meta is not None:
                try:
                    loaded = json.loads(raw_meta.decode("utf-8"))
                    if isinstance(loaded, dict):
                        meta_obj = loaded
                        matched_meta += 1
                    else:
                        bad_meta += 1
                        print(f"warning: ignoring non-object meta.json for {tid}", file=sys.stderr)
                except (UnicodeDecodeError, json.JSONDecodeError) as err:
                    bad_meta += 1
                    print(f"warning: ignoring malformed meta.json for {tid}: {err}", file=sys.stderr)

        meta_product = ""
        meta_desc = ""
        if meta_obj is not None:
            raw_prod = meta_obj.get("product_code")
            if isinstance(raw_prod, str):
                meta_product = raw_prod.strip()
            raw_desc = meta_obj.get("description")
            if isinstance(raw_desc, str):
                meta_desc = raw_desc

        stem_tsv = build_shards.lending_stem(tsv_product)
        stem_meta = build_shards.lending_stem(meta_product)
        serial_disagree = bool(stem_tsv and stem_meta and stem_tsv != stem_meta)
        if serial_disagree:
            serial_disagrees += 1

        alt_names: list[dict[str, str]] = []
        if meta_obj is not None and not serial_disagree:
            seen_alt = {tsv_name} if tsv_name else set()
            for field in ("name", "formal_name"):
                cand = meta_obj.get(field)
                if isinstance(cand, str):
                    cleaned_cand = cand.strip()
                    if cleaned_cand and cleaned_cand not in seen_alt:
                        seen_alt.add(cleaned_cand)
                        alt_names.append({"name": cleaned_cand, "source": SOURCE_3DSDB})

        shot_count = _contiguous_shot_count(shots_by_folder_tid.get((chosen_folder, tid), set())) if chosen_folder else 0
        media_list = [
            {
                "role": "screenshot",
                "source": SOURCE_3DSDB,
                "status": "available",
                "path": f"assets/3dsdb/{tid}/screenshots/screenshot_{n}.jpg",
            }
            for n in range(1, shot_count + 1)
        ]
        if media_list:
            with_shots += 1
            manifest_titles[tid] = media_list

        sources = (
            {SOURCE_3DSDB: {"metadata_url": f"{raw_base_url}db/3ds/{chosen_folder}/{tid}/meta.json"}}
            if chosen_folder
            else {}
        )
        metadata_3dsdb = (
            {"product_code": meta_product, "description": meta_desc}
            if meta_obj is not None
            else None
        )
        description = (
            {"source": SOURCE_3DSDB, "text": meta_desc}
            if (meta_obj is not None and meta_desc.strip() and not serial_disagree)
            else None
        )

        titles_out[tid] = {
            "title_id": tid,
            "kind": kind,
            "name": tsv_name,
            "alternative_names": alt_names,
            "product_code": tsv_product,
            "quality_flags": [DISAGREE_FLAG] if serial_disagree else [],
            "relationships": {"base_titles": []},
            "sources": sources,
            "description": description,
            "metadata_3dsdb": metadata_3dsdb,
            "media": media_list,
        }

    if matched_meta == 0:
        raise ValueError(f"no valid 3dsdb meta.json records matched listed titles under {dsdb_dir}")

    games_json = {
        "schema_version": "1.0.0",
        "sources": {
            SOURCE_3DSDB: {
                "url": "https://github.com/ghost-land/3dsdb",
                "commit": commit,
                "raw_base_url": raw_base_url,
            }
        },
        "titles": titles_out,
    }
    media_manifest = {
        "schema_version": "1.0.0",
        "source_commit": commit,
        "titles": manifest_titles,
    }
    stats = {
        "listed": len(listed_rows),
        "matched_meta": matched_meta,
        "bad_meta": bad_meta,
        "with_shots": with_shots,
        "serial_disagree": serial_disagrees,
    }
    return games_json, media_manifest, stats


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build deterministic games.json and media-manifest.json from a sparse ghost-land/3dsdb checkout."
    )
    parser.add_argument("--3dsdb-dir", dest="dsdb_dir", type=Path, required=True, help="Path to 3dsdb checkout")
    parser.add_argument("--tree-list", type=Path, help="Optional git ls-tree path list under db/3ds")
    parser.add_argument("--commit", required=True, help="Exact 40-hex ghost-land/3dsdb commit SHA")
    parser.add_argument("--games-tsv", type=Path, required=True, help="Path to 3ds-games-info games.tsv")
    parser.add_argument("--out-games-json", type=Path, required=True, help="Output path for games.json")
    parser.add_argument("--out-media-manifest", type=Path, required=True, help="Output path for media-manifest.json")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    games_json, media_manifest, stats = prepare_catalogue(
        args.dsdb_dir,
        args.games_tsv,
        args.commit,
        tree_list=args.tree_list,
    )
    games_bytes = (json.dumps(games_json, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    manifest_bytes = (json.dumps(media_manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    common.write_bytes_atomic(args.out_games_json, games_bytes)
    common.write_bytes_atomic(args.out_media_manifest, manifest_bytes)
    print(
        f"3dsdb: commit={args.commit} listed={stats['listed']} matched_meta={stats['matched_meta']} "
        f"bad_meta={stats['bad_meta']} with_shots={stats['with_shots']} serial_disagree={stats['serial_disagree']}"
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError) as err:
        print(f"error: {err}", file=sys.stderr)
        raise SystemExit(1) from None
