#!/usr/bin/env python3
"""Deterministic master store manifest builder (`store.index.tsv`).

Verifies every 256-shard set, screenshot pointer table, collections archive,
and optional ranks sidecar, then emits a compact sorted 7-column TSV ready for
Ed25519 signing at publish time. Never accesses signing keys or the network.
"""

import argparse
import importlib.util
import os
import sys
import time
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
v2 = common.load_sibling(__file__, "v2_common")

MANIFEST_HEADER = common.MANIFEST_HEADER
INDEX_HEADER = "kind\tkey\tsha256\traw_bytes\tpacked_bytes\tcount\textra"
RANKS_HEADER = (
    "game_key\tpop_rank\tcritic_score\tra_players\t"
    "ra_achievements\tra_points\tra_ratio_x100\tbadges_mask"
)
RETRO_RANKS_HEADER = "key\tra_game_id\tplayers\tachievements\tpoints\ttrue_ratio\thardcore_players"
SHOTS_HEADERS = {
    "3ds": "title\tfolder\tcount",
    "dsi": "code\tfolder\tcount\ttitle",
}
SECTION_ORDER = {
    "meta": 0,
    "desc": 1,
    "shots": 2,
    "collections": 3,
    "ranks": 4,
}
SECTION_ORDER_V2 = {
    "meta": 0,
    "desc": 1,
    "desc_pack": 2,
    "shots": 3,
    "collections": 4,
    "hub": 5,
    "ranks": 6,
}


def validate_dsdb_url_template(template: str) -> None:
    """Validate canonical HTTPS 3dsdb screenshot URL template matching Rust `StoreIndex`."""
    if not template:
        raise ValueError("dsdb_url_template must be non-empty")
    common.validate_plain_text(template, context="dsdb_url_template", allow_lf_tab=False)
    sample_url = (
        template.replace("{commit}", "0" * 40)
        .replace("{folder}", "base")
        .replace("{id}", "0" * 16)
        .replace("{n}", "1")
    )
    common.validate_https_url(sample_url, context="dsdb_url_template")
    if template != common.DSDB_URL_TEMPLATE:
        raise ValueError(
            f"non-canonical dsdb_url_template: expected {common.DSDB_URL_TEMPLATE!r}, got {template!r}"
        )


def parse_extra_pairs(extra: str, *, context: str = "extra") -> list[tuple[str, str]]:
    """Parse semicolon-delimited `key=val` pairs while strictly rejecting duplicate keys."""
    if not extra:
        return []
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item in extra.split(";"):
        if "=" not in item:
            raise ValueError(f"{context}: malformed extra item {item!r}")
        name, val = item.split("=", 1)
        if not name or not val:
            raise ValueError(f"{context}: empty key or value in {item!r}")
        common.validate_plain_text(name, context=f"{context} key", allow_lf_tab=False)
        common.validate_plain_text(val, context=f"{context} value", allow_lf_tab=False)
        if name in seen:
            raise ValueError(f"{context}: duplicate extra key {name!r}")
        seen.add(name)
        pairs.append((name, val))
    return pairs


def validate_rel_path(path: str, *, context: str = "path") -> str:
    """Validate a safe relative artifact path matching Rust `index::validate_rel_path`."""
    if not path or len(path) > common.MAX_PATH_LEN or path.startswith("/") or path.endswith("/"):
        raise ValueError(f"{context}: invalid relative path {path!r}")
    for segment in path.split("/"):
        if not segment or segment in (".", ".."):
            raise ValueError(f"{context}: invalid path segment in {path!r}")
        for ch in segment:
            if not (ch.isascii() and (ch.isalnum() or ch in "._-")):
                raise ValueError(f"{context}: disallowed character {ch!r} in path {path!r}")
    return path


def _verify_shard_body(
    lines: list[str],
    platform: str,
    shard_path: Path,
) -> tuple[int, int, int, int]:
    """Validate inflated shard TSV rows matching Rust `shard::validate_body`."""
    expected_header = f"kgb-desc\t{common.SCHEMA_VERSION}\t{platform}"
    if not lines or lines[0] != expected_header:
        raise ValueError(f"{shard_path}: bad shard header {lines[:1]}")

    seen_text = False
    prev_key = ""
    max_text_idx = -1
    shard_keys = 0
    shard_texts = 0
    with_desc = 0
    with_shots = 0

    for lineno, line in enumerate(lines[1:], start=2):
        if line.startswith("I\t"):
            if seen_text:
                raise ValueError(f"{shard_path}:{lineno}: I record appeared after T record")
            cols = line.split("\t")
            if len(cols) != 6:
                raise ValueError(f"{shard_path}:{lineno}: malformed I record")
            _, key, text_col, folder_col, count_col, shot_id_col = cols
            common.validate_ascii_graphic_key(key, max_len=common.MAX_KEY_LEN, context=f"{shard_path}:{lineno}")
            if prev_key:
                if key == prev_key:
                    raise ValueError(f"{shard_path}:{lineno}: duplicate key {key!r}")
                if key < prev_key:
                    raise ValueError(f"{shard_path}:{lineno}: unsorted key {key!r}")
            prev_key = key

            has_text = False
            if text_col:
                tidx = common.parse_canon_uint(
                    text_col,
                    max_val=common.U32_MAX,
                    context=f"{shard_path}:{lineno} text_idx",
                )
                max_text_idx = max(max_text_idx, tidx)
                has_text = True
                with_desc += 1

            has_shots = False
            if folder_col or count_col or shot_id_col:
                if folder_col not in common.ALLOWED_SHOT_FOLDERS:
                    raise ValueError(f"{shard_path}:{lineno}: invalid shot folder {folder_col!r}")
                common.parse_canon_uint(
                    count_col,
                    min_val=1,
                    max_val=common.MAX_SHOTS,
                    context=f"{shard_path}:{lineno} shot_count",
                )
                target_id = shot_id_col or key
                if not common.TITLE_ID_RE.match(target_id):
                    raise ValueError(f"{shard_path}:{lineno}: invalid shot target_id {target_id!r}")
                has_shots = True
                with_shots += 1

            if not has_text and not has_shots:
                raise ValueError(f"{shard_path}:{lineno}: I record has neither description nor shots")
            shard_keys += 1
        elif line.startswith("T\t"):
            seen_text = True
            cols = line.split("\t")
            if len(cols) != 5:
                raise ValueError(f"{shard_path}:{lineno}: malformed T record")
            _, idx_col, source, lang, escaped = cols
            idx = common.parse_canon_uint(idx_col, max_val=common.U32_MAX, context=f"{shard_path}:{lineno} text_idx")
            if idx != shard_texts:
                raise ValueError(f"{shard_path}:{lineno}: non-dense text_idx {idx} != {shard_texts}")
            common.validate_slug_ascii(source, common.MAX_SOURCE_LEN, context=f"{shard_path}:{lineno} source")
            if lang and not common.LANG_RE.match(lang):
                raise ValueError(f"{shard_path}:{lineno}: invalid lang {lang!r}")
            unescaped = common.unescape_tsv_text(escaped)
            if not unescaped:
                raise ValueError(f"{shard_path}:{lineno}: empty text pool entry")
            if len(unescaped.encode("utf-8")) > common.MAX_TEXT_BYTES:
                raise ValueError(f"{shard_path}:{lineno}: description exceeds {common.MAX_TEXT_BYTES} bytes")
            shard_texts += 1
        else:
            raise ValueError(f"{shard_path}:{lineno}: unexpected shard line {line[:32]!r}")

    if max_text_idx >= shard_texts:
        raise ValueError(f"{shard_path}: text_idx {max_text_idx} out of bounds for {shard_texts} texts")
    return shard_keys, shard_texts, with_desc, with_shots


def verify_platform_shards(platform_dir: Path) -> tuple[str, int, int, int, str]:
    """Verify all 256 shards against `manifest.tsv` and return index row fields."""
    platform = platform_dir.name
    common.validate_slug_ascii(platform, common.MAX_PLATFORM_LEN, context="desc platform")
    manifest_path = platform_dir / "manifest.tsv"
    if not manifest_path.is_file():
        raise ValueError(f"missing shard manifest: {manifest_path}")
    manifest_bytes = manifest_path.read_bytes()
    rows = common.validate_manifest_bytes(manifest_bytes, context=str(manifest_path))

    total_raw = 0
    total_z = 0
    total_keys = 0
    max_raw = 0
    max_z = 0
    with_desc = 0
    with_shots = 0

    for idx, row in enumerate(rows):
        expected_shard = f"{idx:02x}"
        shard_path = platform_dir / f"{expected_shard}.z"
        if not shard_path.is_file():
            raise ValueError(f"missing shard file: {shard_path}")
        blob = shard_path.read_bytes()
        expected_z = int(row["z_bytes"])
        expected_raw = int(row["raw_bytes"])
        if len(blob) != expected_z:
            raise ValueError(f"{shard_path}: z_bytes mismatch ({len(blob)} != {expected_z})")
        actual_sha = common.sha256_bytes(blob)
        if actual_sha != row["sha256"]:
            raise ValueError(f"{shard_path}: sha256 mismatch ({actual_sha} != {row['sha256']})")

        raw = common.verify_zlib_stream(
            blob,
            max_packed=common.MAX_SHARD_COMPRESSED_BYTES,
            max_raw=common.MAX_SHARD_RAW_BYTES,
            context=str(shard_path),
        )
        if len(raw) != expected_raw:
            raise ValueError(f"{shard_path}: raw_bytes mismatch ({len(raw)} != {expected_raw})")

        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as err:
            raise ValueError(f"{shard_path}: invalid UTF-8: {err}") from None
        lines = common.split_lf_lines(text, context=str(shard_path))
        shard_keys, shard_texts, shard_desc, shard_shots = _verify_shard_body(lines, platform, shard_path)
        if shard_keys != int(row["keys"]):
            raise ValueError(f"{shard_path}: key count mismatch ({shard_keys} != {row['keys']})")
        if shard_texts != int(row["texts"]):
            raise ValueError(f"{shard_path}: text count mismatch ({shard_texts} != {row['texts']})")

        with_desc += shard_desc
        with_shots += shard_shots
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
    common.validate_slug_ascii(platform, common.MAX_PLATFORM_LEN, context=f"{shots_path} platform")
    packed = shots_path.read_bytes()
    raw = common.verify_gzip_stream(
        packed,
        max_packed=common.MAX_SHOTS_PACKED_BYTES,
        max_raw=common.MAX_SHOTS_RAW_BYTES,
        context=str(shots_path),
    )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as err:
        raise ValueError(f"{shots_path}: invalid UTF-8: {err}") from None
    lines = common.split_lf_lines(text, context=str(shots_path))
    expected_hdr = SHOTS_HEADERS.get(platform)
    if not lines or (expected_hdr is not None and lines[0] != expected_hdr):
        raise ValueError(f"{shots_path}: invalid shots header {lines[:1]}")

    prev_key = ""
    for lineno, line in enumerate(lines[1:], start=2):
        cols = line.split("\t")
        if platform == "3ds":
            if len(cols) != 3:
                raise ValueError(f"{shots_path}:{lineno}: expected 3 columns")
            key, folder, count_col = cols
            if not common.TITLE_ID_RE.match(key):
                raise ValueError(f"{shots_path}:{lineno}: invalid 3ds title id {key!r}")
        elif platform == "dsi":
            if len(cols) != 4:
                raise ValueError(f"{shots_path}:{lineno}: expected 4 columns")
            key, folder, count_col, title_id = cols
            if not common.CODE4_RE.match(key):
                raise ValueError(f"{shots_path}:{lineno}: invalid dsi serial {key!r}")
            if not common.TITLE_ID_RE.match(title_id):
                raise ValueError(f"{shots_path}:{lineno}: invalid dsi title id {title_id!r}")
        else:
            key = cols[0]
            folder = cols[1] if len(cols) > 1 else ""
            count_col = cols[2] if len(cols) > 2 else ""

        if prev_key and key <= prev_key:
            raise ValueError(f"{shots_path}:{lineno}: rows not strictly sorted at {key!r}")
        prev_key = key

        if platform in SHOTS_HEADERS:
            if folder not in common.ALLOWED_SHOT_FOLDERS:
                raise ValueError(f"{shots_path}:{lineno}: invalid shot folder {folder!r}")
            common.parse_canon_uint(
                count_col,
                min_val=1,
                max_val=common.MAX_SHOTS,
                context=f"{shots_path}:{lineno} shot count",
            )

    extra = f"packed_sha256={common.sha256_bytes(packed)};path=shots/{name}"
    return platform, common.sha256_bytes(raw), len(raw), len(packed), len(lines) - 1, extra


def verify_collections_file(collections_path: Path) -> tuple[str, int, int, int, str]:
    """Verify `collections.tsv.gz` structure with Rust `Collections::parse_gz` parity."""
    packed = collections_path.read_bytes()
    raw = common.verify_gzip_stream(
        packed,
        max_packed=common.MAX_COLLECTIONS_PACKED_BYTES,
        max_raw=common.MAX_COLLECTIONS_RAW_BYTES,
        context=str(collections_path),
    )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as err:
        raise ValueError(f"{collections_path}: invalid UTF-8: {err}") from None
    lines = common.split_lf_lines(text, context=str(collections_path))
    expected_hdr = f"kgb-collections\t{common.SCHEMA_VERSION}"
    if not lines or lines[0] != expected_hdr:
        raise ValueError(f"{collections_path}: invalid collections header {lines[:1]}")

    col_expected: dict[str, int] = {}
    col_keys: dict[str, set[str]] = {}
    col_ranks: dict[str, list[int]] = {}
    col_seen_hm: dict[str, bool] = {}
    col_entry_counts: dict[str, int] = {}
    entry_count = 0

    for lineno, line in enumerate(lines[1:], start=2):
        if line.startswith("C\t"):
            if len(col_expected) >= common.MAX_COLLECTIONS:
                raise ValueError(f"{collections_path}:{lineno}: collection count exceeds {common.MAX_COLLECTIONS}")
            cols = line.split("\t")
            if len(cols) != 8:
                raise ValueError(f"{collections_path}:{lineno}: malformed C record")
            _, cid, platform, category, title, creator, source_url, expected_col = cols
            common.validate_slug_ascii(cid, common.MAX_ID_LEN, context=f"{collections_path}:{lineno} id")
            if cid in col_expected:
                raise ValueError(f"{collections_path}:{lineno}: duplicate collection id {cid!r}")
            common.validate_slug_ascii(platform, common.MAX_PLATFORM_LEN, context=f"{collections_path}:{lineno} platform")
            common.validate_slug_ascii(category, common.MAX_CATEGORY_LEN, context=f"{collections_path}:{lineno} category")
            common.validate_collection_text(
                title,
                required=True,
                max_chars=common.MAX_TITLE_LEN,
                context=f"{collections_path}:{lineno} title",
            )
            common.validate_collection_text(
                creator,
                required=True,
                max_chars=common.MAX_CREATOR_LEN,
                context=f"{collections_path}:{lineno} creator",
            )
            common.validate_https_url(source_url, context=f"{collections_path}:{lineno} source_url")
            expected = common.parse_canon_uint(
                expected_col,
                min_val=1,
                max_val=common.MAX_ENTRIES_PER_COLLECTION,
                context=f"{collections_path}:{lineno} expected_count",
            )
            col_expected[cid] = expected
            col_keys[cid] = set()
            col_ranks[cid] = []
            col_seen_hm[cid] = False
            col_entry_counts[cid] = 0
        elif line.startswith("M\t"):
            if entry_count >= common.MAX_TOTAL_ENTRIES:
                raise ValueError(f"{collections_path}:{lineno}: total entries exceed {common.MAX_TOTAL_ENTRIES}")
            cols = line.split("\t")
            if len(cols) != 5:
                raise ValueError(f"{collections_path}:{lineno}: malformed M record")
            _, cid, rank_col, key, note = cols
            if cid not in col_expected:
                raise ValueError(f"{collections_path}:{lineno}: unknown collection id {cid!r}")
            if col_entry_counts[cid] >= common.MAX_ENTRIES_PER_COLLECTION:
                raise ValueError(
                    f"{collections_path}:{lineno}: {cid} exceeds {common.MAX_ENTRIES_PER_COLLECTION} entries"
                )
            common.validate_ascii_graphic_key(
                key,
                max_len=common.MAX_KEY_LEN,
                forbid_angle=True,
                context=f"{collections_path}:{lineno} key",
            )
            if key in col_keys[cid]:
                raise ValueError(f"{collections_path}:{lineno}: duplicate key {key!r} in {cid}")
            col_keys[cid].add(key)
            common.validate_collection_text(
                note,
                required=False,
                max_chars=common.MAX_NOTE_LEN,
                context=f"{collections_path}:{lineno} note",
            )
            if rank_col == "HM":
                col_seen_hm[cid] = True
            else:
                if col_seen_hm[cid]:
                    raise ValueError(f"{collections_path}:{lineno}: HM must appear after ranked entries in {cid}")
                slot = common.parse_canon_uint(
                    rank_col,
                    min_val=1,
                    max_val=common.MAX_ENTRIES_PER_COLLECTION,
                    context=f"{collections_path}:{lineno} slot_rank",
                )
                col_ranks[cid].append(slot)
            col_entry_counts[cid] += 1
            entry_count += 1
        else:
            raise ValueError(f"{collections_path}:{lineno}: unexpected record line {line[:32]!r}")

    for cid, expected in col_expected.items():
        if col_entry_counts[cid] == 0:
            raise ValueError(f"{collections_path}: collection {cid!r} has zero entries")
        if sorted(col_ranks[cid]) != list(range(1, expected + 1)):
            raise ValueError(
                f"{collections_path}: collection {cid!r} ranks {sorted(col_ranks[cid])} != 1..{expected}"
            )

    extra = (
        f"entries={entry_count};packed_sha256={common.sha256_bytes(packed)};"
        "path=collections.tsv.gz"
    )
    return common.sha256_bytes(raw), len(raw), len(packed), len(col_expected), extra


def _parse_opt_uint(text: str, *, max_val: int, context: str) -> int | None:
    if not text:
        return None
    return common.parse_canon_uint(text, min_val=0, max_val=max_val, context=context)


def _parse_opt_decimal_x100(text: str, *, context: str) -> int | None:
    """Parse optional non-negative decimal scaled by 100 matching Rust `ranks::parse_opt_decimal_x100`."""
    if not text:
        return None
    if "." in text:
        whole_str, frac_part = text.split(".", 1)
        if not frac_part or not frac_part.isascii() or not frac_part.isdigit():
            raise ValueError(f"{context}: invalid decimal {text!r}")
        if len(frac_part) == 1:
            frac = int(frac_part) * 10
        elif len(frac_part) == 2:
            frac = int(frac_part)
        else:
            raise ValueError(f"{context}: decimal precision > 2 digits in {text!r}")
    else:
        whole_str = text
        frac = 0
    whole = common.parse_canon_uint(whole_str, min_val=0, max_val=common.U32_MAX, context=context)
    scaled = whole * 100 + frac
    if scaled > common.U32_MAX:
        raise ValueError(f"{context}: scaled decimal overflows u32 in {text!r}")
    return scaled


def _parse_badges_mask(text: str, *, context: str) -> int:
    """Parse optional decimal or `0x`-hex u32 mask matching Rust `ranks::parse_badges_mask`."""
    if not text:
        return 0
    if text.startswith(("0x", "0X")):
        hex_part = text[2:]
        if not hex_part or len(hex_part) > 8 or any(ch not in "0123456789abcdefABCDEF" for ch in hex_part):
            raise ValueError(f"{context}: invalid hex badges_mask {text!r}")
        return int(hex_part, 16)
    return common.parse_canon_uint(text, min_val=0, max_val=common.U32_MAX, context=context)


def verify_ranks_file(ranks_path: Path) -> tuple[str, str, int, int, int, str]:
    """Verify a gzipped per-platform ranks sidecar matching Rust `RanksTable::parse_gz`."""
    name = ranks_path.name
    if not name.endswith(".ranks.tsv.gz"):
        raise ValueError(f"unexpected ranks filename: {name}")
    platform = name[: -len(".ranks.tsv.gz")]
    common.validate_slug_ascii(platform, common.MAX_PLATFORM_LEN, context=f"{ranks_path} platform")
    packed = ranks_path.read_bytes()
    raw = common.verify_gzip_stream(
        packed,
        max_packed=common.MAX_RANKS_PACKED_BYTES,
        max_raw=common.MAX_RANKS_RAW_BYTES,
        context=str(ranks_path),
    )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as err:
        raise ValueError(f"{ranks_path}: invalid UTF-8: {err}") from None
    lines = common.split_lf_lines(text, context=str(ranks_path))
    if not lines or lines[0] not in (RANKS_HEADER, RETRO_RANKS_HEADER):
        raise ValueError(f"{ranks_path}: invalid ranks header {lines[:1]}")

    is_retro = lines[0] == RETRO_RANKS_HEADER
    row_lines = lines[1:]
    if len(row_lines) > common.MAX_RANKS_ROWS:
        raise ValueError(f"{ranks_path}: {len(row_lines)} rows exceed limit {common.MAX_RANKS_ROWS}")

    prev_key = ""
    for lineno, line in enumerate(row_lines, start=2):
        cols = line.split("\t")
        if is_retro:
            if len(cols) != 7:
                raise ValueError(f"{ranks_path}:{lineno}: expected 7 columns, got {len(cols)}")
            key, game_id_col, players_col, ach_col, points_col, ratio_col, hc_col = cols
            common.validate_ascii_graphic_key(key, max_len=common.MAX_KEY_LEN, context=f"{ranks_path}:{lineno}")
            common.parse_canon_uint(
                game_id_col,
                min_val=1,
                max_val=common.U32_MAX,
                context=f"{ranks_path}:{lineno} ra_game_id",
            )
            _parse_opt_uint(players_col, max_val=common.U32_MAX, context=f"{ranks_path}:{lineno} players")
            common.parse_canon_uint(
                ach_col,
                min_val=0,
                max_val=common.U16_MAX,
                context=f"{ranks_path}:{lineno} achievements",
            )
            common.parse_canon_uint(
                points_col,
                min_val=0,
                max_val=common.U32_MAX,
                context=f"{ranks_path}:{lineno} points",
            )
            _parse_opt_decimal_x100(ratio_col, context=f"{ranks_path}:{lineno} true_ratio")
            _parse_opt_uint(hc_col, max_val=common.U32_MAX, context=f"{ranks_path}:{lineno} hardcore_players")
        else:
            if len(cols) != 8:
                raise ValueError(f"{ranks_path}:{lineno}: expected 8 columns, got {len(cols)}")
            key, pop_col, critic_col, players_col, ach_col, points_col, ratio_col, badges_col = cols
            common.validate_ascii_graphic_key(key, max_len=common.MAX_KEY_LEN, context=f"{ranks_path}:{lineno}")
            pop_rank = _parse_opt_uint(pop_col, max_val=common.U32_MAX, context=f"{ranks_path}:{lineno} pop_rank")
            if pop_rank == 0:
                raise ValueError(f"{ranks_path}:{lineno}: pop_rank must be >= 1 when present")
            _parse_opt_uint(critic_col, max_val=common.U16_MAX, context=f"{ranks_path}:{lineno} critic_score")
            _parse_opt_uint(players_col, max_val=common.U32_MAX, context=f"{ranks_path}:{lineno} ra_players")
            _parse_opt_uint(ach_col, max_val=common.U16_MAX, context=f"{ranks_path}:{lineno} ra_achievements")
            _parse_opt_uint(points_col, max_val=common.U32_MAX, context=f"{ranks_path}:{lineno} ra_points")
            _parse_opt_uint(ratio_col, max_val=common.U32_MAX, context=f"{ranks_path}:{lineno} ra_ratio_x100")
            _parse_badges_mask(badges_col, context=f"{ranks_path}:{lineno} badges_mask")

        if prev_key:
            if key == prev_key:
                raise ValueError(f"{ranks_path}:{lineno}: duplicate rank key {key!r}")
            if key < prev_key:
                raise ValueError(f"{ranks_path}:{lineno}: unsorted rank key {key!r}")
        prev_key = key

    extra = f"packed_sha256={common.sha256_bytes(packed)};path=ranks/{name}"
    return platform, common.sha256_bytes(raw), len(raw), len(packed), len(row_lines), extra


def validate_store_index_text(text: str) -> None:
    """Validate rendered `store.index.tsv` with full Rust `StoreIndex::parse` parity."""
    raw_bytes = text.encode("utf-8")
    if len(raw_bytes) > common.MAX_INDEX_BYTES:
        raise ValueError(f"store.index.tsv size {len(raw_bytes)} exceeds limit {common.MAX_INDEX_BYTES}")
    lines = common.split_lf_lines(text, context="store.index.tsv")
    if not lines or lines[0] != INDEX_HEADER:
        raise ValueError(f"store.index.tsv: bad header {lines[:1]}")

    seen_meta: set[str] = set()
    prev_section = -1
    prev_platform: dict[str, str] = {}
    seen_collections = False

    for lineno, line in enumerate(lines[1:], start=2):
        cols = line.split("\t")
        if len(cols) != 7:
            raise ValueError(f"store.index.tsv:{lineno}: expected 7 columns, got {len(cols)}")
        kind, key, hash_or_val, raw_col, packed_col, count_col, extra = cols
        if kind not in SECTION_ORDER:
            raise ValueError(f"store.index.tsv:{lineno}: unknown kind {kind!r}")
        sec = SECTION_ORDER[kind]
        if sec < prev_section:
            raise ValueError(f"store.index.tsv:{lineno}: section {kind!r} out of canonical order")
        prev_section = sec

        common.parse_canon_uint(raw_col, max_val=common.U64_MAX, context=f"store.index.tsv:{lineno} raw_bytes")
        common.parse_canon_uint(packed_col, max_val=common.U64_MAX, context=f"store.index.tsv:{lineno} packed_bytes")
        common.parse_canon_uint(count_col, max_val=common.U32_MAX, context=f"store.index.tsv:{lineno} count")

        if kind == "meta":
            common.validate_plain_text(hash_or_val, context=f"store.index.tsv:{lineno} meta value", allow_lf_tab=False)
            common.validate_plain_text(extra, context=f"store.index.tsv:{lineno} meta extra", allow_lf_tab=False)
            if key in seen_meta:
                raise ValueError(f"store.index.tsv:{lineno}: duplicate meta key {key!r}")
            seen_meta.add(key)
            if key == "schema_version":
                ver = common.parse_canon_uint(hash_or_val, max_val=common.U32_MAX, context=f"store.index.tsv:{lineno}")
                if ver != common.SCHEMA_VERSION:
                    raise ValueError(f"store.index.tsv:{lineno}: unsupported schema_version {ver}")
            elif key == "signed_at":
                common.parse_canon_uint(
                    hash_or_val,
                    min_val=1,
                    max_val=common.U64_MAX,
                    context=f"store.index.tsv:{lineno} signed_at",
                )
            elif key == "3dsdb_commit":
                if not common.COMMIT_RE.match(hash_or_val):
                    raise ValueError(f"store.index.tsv:{lineno}: invalid 3dsdb_commit {hash_or_val!r}")
                if extra:
                    validate_dsdb_url_template(extra)
            else:
                common.validate_slug_ascii(key, 32, context=f"store.index.tsv:{lineno} meta key")
        elif kind == "desc":
            common.validate_slug_ascii(key, common.MAX_PLATFORM_LEN, context=f"store.index.tsv:{lineno} platform")
            prev = prev_platform.get(kind, "")
            if prev and key <= prev:
                raise ValueError(f"store.index.tsv:{lineno}: desc platform {key!r} not strictly ascending")
            prev_platform[kind] = key
            if not common.SHA256_HEX_RE.match(hash_or_val):
                raise ValueError(f"store.index.tsv:{lineno}: invalid sha256 {hash_or_val!r}")
            pairs = dict(parse_extra_pairs(extra, context=f"store.index.tsv:{lineno} extra"))
            shards = common.parse_canon_uint(
                pairs.get("shards", ""),
                max_val=common.U32_MAX,
                context=f"store.index.tsv:{lineno} shards",
            )
            max_raw = common.parse_canon_uint(
                pairs.get("max_raw", ""),
                max_val=common.MAX_SHARD_RAW_BYTES,
                context=f"store.index.tsv:{lineno} max_raw",
            )
            max_z = common.parse_canon_uint(
                pairs.get("max_z", ""),
                max_val=common.MAX_SHARD_COMPRESSED_BYTES,
                context=f"store.index.tsv:{lineno} max_z",
            )
            if "with_desc" in pairs:
                common.parse_canon_uint(pairs["with_desc"], max_val=common.U32_MAX, context=f"store.index.tsv:{lineno}")
            if "with_shots" in pairs:
                common.parse_canon_uint(pairs["with_shots"], max_val=common.U32_MAX, context=f"store.index.tsv:{lineno}")
            if shards != common.SHARD_COUNT or max_raw > common.MAX_SHARD_RAW_BYTES or max_z > common.MAX_SHARD_COMPRESSED_BYTES:
                raise ValueError(f"store.index.tsv:{lineno}: desc shard limits out of bounds")
        elif kind in ("shots", "ranks"):
            common.validate_slug_ascii(key, common.MAX_PLATFORM_LEN, context=f"store.index.tsv:{lineno} platform")
            prev = prev_platform.get(kind, "")
            if prev and key <= prev:
                raise ValueError(f"store.index.tsv:{lineno}: {kind} platform {key!r} not strictly ascending")
            prev_platform[kind] = key
            if not common.SHA256_HEX_RE.match(hash_or_val):
                raise ValueError(f"store.index.tsv:{lineno}: invalid sha256 {hash_or_val!r}")
            pairs = dict(parse_extra_pairs(extra, context=f"store.index.tsv:{lineno} extra"))
            if "path" not in pairs:
                raise ValueError(f"store.index.tsv:{lineno}: missing path in extra")
            validate_rel_path(pairs["path"], context=f"store.index.tsv:{lineno} path")
            if "packed_sha256" in pairs and not common.SHA256_HEX_RE.match(pairs["packed_sha256"]):
                raise ValueError(f"store.index.tsv:{lineno}: invalid packed_sha256")
        elif kind == "collections":
            if key != "all":
                raise ValueError(f"store.index.tsv:{lineno}: collections key must be 'all', got {key!r}")
            if seen_collections:
                raise ValueError(f"store.index.tsv:{lineno}: duplicate collections row")
            seen_collections = True
            if not common.SHA256_HEX_RE.match(hash_or_val):
                raise ValueError(f"store.index.tsv:{lineno}: invalid sha256 {hash_or_val!r}")
            pairs = dict(parse_extra_pairs(extra, context=f"store.index.tsv:{lineno} extra"))
            if "path" not in pairs:
                raise ValueError(f"store.index.tsv:{lineno}: missing path in extra")
            validate_rel_path(pairs["path"], context=f"store.index.tsv:{lineno} path")
            if "packed_sha256" in pairs and not common.SHA256_HEX_RE.match(pairs["packed_sha256"]):
                raise ValueError(f"store.index.tsv:{lineno}: invalid packed_sha256")
            if "entries" in pairs:
                common.parse_canon_uint(pairs["entries"], max_val=common.U32_MAX, context=f"store.index.tsv:{lineno}")

    for req_meta in ("schema_version", "signed_at", "3dsdb_commit"):
        if req_meta not in seen_meta:
            raise ValueError(f"store.index.tsv: missing required meta row {req_meta!r}")


def build_index_text(
    data_dir: Path,
    dsdb_commit: str,
    signed_at: int,
    *,
    dsdb_url_template: str = common.DSDB_URL_TEMPLATE,
) -> str:
    """Inspect and verify all artifacts under `data_dir` and render `store.index.tsv`."""
    if not common.COMMIT_RE.match(dsdb_commit):
        raise ValueError(f"invalid --3dsdb-commit SHA (expected 40 lowercase hex chars): {dsdb_commit!r}")
    if isinstance(signed_at, bool) or not isinstance(signed_at, int) or signed_at <= 0 or signed_at > common.U64_MAX:
        raise ValueError(f"signed_at must be a positive 64-bit integer (> 0): {signed_at}")
    validate_dsdb_url_template(dsdb_url_template)

    rows = [
        INDEX_HEADER,
        f"meta\tschema_version\t{common.SCHEMA_VERSION}\t0\t0\t0\t",
        f"meta\tsigned_at\t{signed_at}\t0\t0\t0\t",
        f"meta\t3dsdb_commit\t{dsdb_commit}\t0\t0\t0\t{dsdb_url_template}",
    ]

    artifact_count = 0

    desc_root = data_dir / "desc"
    if desc_root.is_dir():
        for pdir in sorted((p for p in desc_root.iterdir() if p.is_dir()), key=lambda p: p.name):
            msha, raw_b, z_b, keys, extra = verify_platform_shards(pdir)
            rows.append(f"desc\t{pdir.name}\t{msha}\t{raw_b}\t{z_b}\t{keys}\t{extra}")
            artifact_count += 1

    shots_root = data_dir / "shots"
    if shots_root.is_dir():
        for spath in sorted(
            shots_root.glob("*.shots.tsv.gz"),
            key=lambda p: p.name[: -len(".shots.tsv.gz")],
        ):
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
        for rpath in sorted(
            ranks_root.glob("*.ranks.tsv.gz"),
            key=lambda p: p.name[: -len(".ranks.tsv.gz")],
        ):
            plat, rsha, raw_b, gz_b, count, extra = verify_ranks_file(rpath)
            rows.append(f"ranks\t{plat}\t{rsha}\t{raw_b}\t{gz_b}\t{count}\t{extra}")
            artifact_count += 1

    if artifact_count == 0:
        raise ValueError(f"no artifacts found under {data_dir}")

    text = "\n".join(rows) + "\n"
    validate_store_index_text(text)
    return text


def verify_desc_pack_file(pack_path: Path) -> tuple[str, str, int, int, int, str]:
    """Verify a `desc/<sys>.kgbd` solid description pack and return index row fields."""
    name = pack_path.name
    if not name.endswith(".kgbd"):
        raise ValueError(f"unexpected desc pack filename: {name}")
    platform = name[: -len(".kgbd")]
    common.validate_slug_ascii(platform, common.MAX_PLATFORM_LEN, context=f"{pack_path} platform")
    st = pack_path.stat()
    if st.st_size > v2.MAX_DESC_PACK_BYTES:
        raise ValueError(f"{pack_path}: size {st.st_size} exceeds limit {v2.MAX_DESC_PACK_BYTES}")
    blob = pack_path.read_bytes()
    stats = v2.verify_desc_pack_bytes(blob, context=str(pack_path))
    extra = (
        f"format=kgbd1z32;blocks={stats['block_count']};max_block_z={stats['max_block_z']};"
        f"with_desc={stats['with_desc']};with_shots={stats['with_shots']};path=desc/{name}"
    )
    return (
        platform,
        stats["sha256"],
        stats["raw_bytes"],
        stats["packed_bytes"],
        stats["entry_count"],
        extra,
    )


def validate_store_index_v2_text(text: str) -> None:
    """Validate rendered `store.index.v2.tsv` (`schema_version=2`)."""
    raw_bytes = text.encode("utf-8")
    if len(raw_bytes) > common.MAX_INDEX_BYTES:
        raise ValueError(f"store.index.v2.tsv size {len(raw_bytes)} exceeds limit {common.MAX_INDEX_BYTES}")
    lines = common.split_lf_lines(text, context="store.index.v2.tsv")
    if not lines or lines[0] != INDEX_HEADER:
        raise ValueError(f"store.index.v2.tsv: bad header {lines[:1]}")

    seen_meta: set[str] = set()
    prev_section = -1
    prev_platform: dict[str, str] = {}
    seen_collections = False
    seen_hub = False
    artifact_rows = 0

    for lineno, line in enumerate(lines[1:], start=2):
        cols = line.split("\t")
        if len(cols) != 7:
            raise ValueError(f"store.index.v2.tsv:{lineno}: expected 7 columns, got {len(cols)}")
        kind, key, hash_or_val, raw_col, packed_col, count_col, extra = cols
        if kind not in SECTION_ORDER_V2:
            raise ValueError(f"store.index.v2.tsv:{lineno}: unknown kind {kind!r}")
        sec = SECTION_ORDER_V2[kind]
        if sec < prev_section:
            raise ValueError(f"store.index.v2.tsv:{lineno}: section {kind!r} out of canonical order")
        prev_section = sec

        raw_v = common.parse_canon_uint(raw_col, max_val=common.U64_MAX, context=f"store.index.v2.tsv:{lineno} raw_bytes")
        packed_v = common.parse_canon_uint(
            packed_col, max_val=common.U64_MAX, context=f"store.index.v2.tsv:{lineno} packed_bytes"
        )
        count_v = common.parse_canon_uint(count_col, max_val=common.U32_MAX, context=f"store.index.v2.tsv:{lineno} count")

        if kind == "meta":
            common.validate_plain_text(hash_or_val, context=f"store.index.v2.tsv:{lineno} meta value", allow_lf_tab=False)
            common.validate_plain_text(extra, context=f"store.index.v2.tsv:{lineno} meta extra", allow_lf_tab=False)
            if key in seen_meta:
                raise ValueError(f"store.index.v2.tsv:{lineno}: duplicate meta key {key!r}")
            seen_meta.add(key)
            if key == "schema_version":
                ver = common.parse_canon_uint(hash_or_val, max_val=common.U32_MAX, context=f"store.index.v2.tsv:{lineno}")
                if ver != v2.SCHEMA_VERSION_V2:
                    raise ValueError(f"store.index.v2.tsv:{lineno}: expected schema_version 2, got {ver}")
            elif key == "signed_at":
                common.parse_canon_uint(
                    hash_or_val, min_val=1, max_val=common.U64_MAX, context=f"store.index.v2.tsv:{lineno} signed_at"
                )
            elif key == "3dsdb_commit":
                if not common.COMMIT_RE.match(hash_or_val):
                    raise ValueError(f"store.index.v2.tsv:{lineno}: invalid 3dsdb_commit {hash_or_val!r}")
                if extra:
                    validate_dsdb_url_template(extra)
            else:
                common.validate_slug_ascii(key, 32, context=f"store.index.v2.tsv:{lineno} meta key")
        elif kind == "desc":
            common.validate_slug_ascii(key, common.MAX_PLATFORM_LEN, context=f"store.index.v2.tsv:{lineno} platform")
            prev = prev_platform.get(kind, "")
            if prev and key <= prev:
                raise ValueError(f"store.index.v2.tsv:{lineno}: desc platform {key!r} not strictly ascending")
            prev_platform[kind] = key
            if not common.SHA256_HEX_RE.match(hash_or_val):
                raise ValueError(f"store.index.v2.tsv:{lineno}: invalid sha256 {hash_or_val!r}")
            pairs = dict(parse_extra_pairs(extra, context=f"store.index.v2.tsv:{lineno} extra"))
            shards = common.parse_canon_uint(pairs.get("shards", ""), max_val=common.U32_MAX, context=f"v2:{lineno}")
            max_raw = common.parse_canon_uint(pairs.get("max_raw", ""), max_val=common.MAX_SHARD_RAW_BYTES, context=f"v2:{lineno}")
            max_z = common.parse_canon_uint(pairs.get("max_z", ""), max_val=common.MAX_SHARD_COMPRESSED_BYTES, context=f"v2:{lineno}")
            if "with_desc" in pairs:
                common.parse_canon_uint(pairs["with_desc"], max_val=common.U32_MAX, context=f"v2:{lineno} with_desc")
            if "with_shots" in pairs:
                common.parse_canon_uint(pairs["with_shots"], max_val=common.U32_MAX, context=f"v2:{lineno} with_shots")
            if shards != common.SHARD_COUNT or max_raw > common.MAX_SHARD_RAW_BYTES or max_z > common.MAX_SHARD_COMPRESSED_BYTES:
                raise ValueError(f"store.index.v2.tsv:{lineno}: desc shard limits out of bounds")
            artifact_rows += 1
        elif kind == "desc_pack":
            common.validate_slug_ascii(key, common.MAX_PLATFORM_LEN, context=f"store.index.v2.tsv:{lineno} platform")
            prev = prev_platform.get(kind, "")
            if prev and key <= prev:
                raise ValueError(f"store.index.v2.tsv:{lineno}: desc_pack platform {key!r} not strictly ascending")
            prev_platform[kind] = key
            if not common.SHA256_HEX_RE.match(hash_or_val):
                raise ValueError(f"store.index.v2.tsv:{lineno}: invalid desc_pack sha256")
            if packed_v > v2.MAX_DESC_PACK_BYTES:
                raise ValueError(f"store.index.v2.tsv:{lineno}: desc_pack packed_bytes exceeds {v2.MAX_DESC_PACK_BYTES}")
            if count_v > v2.MAX_DESC_PACK_ENTRIES:
                raise ValueError(f"store.index.v2.tsv:{lineno}: desc_pack count exceeds {v2.MAX_DESC_PACK_ENTRIES}")
            pairs = dict(parse_extra_pairs(extra, context=f"store.index.v2.tsv:{lineno} extra"))
            allowed_dp = {"format", "blocks", "max_block_z", "with_desc", "with_shots", "path"}
            if set(pairs) - allowed_dp:
                raise ValueError(f"store.index.v2.tsv:{lineno}: unexpected desc_pack extra keys")
            if pairs.get("format") != "kgbd1z32":
                raise ValueError(f"store.index.v2.tsv:{lineno}: invalid desc_pack format {pairs.get('format')!r}")
            common.parse_canon_uint(pairs.get("blocks", ""), max_val=v2.MAX_DESC_PACK_BLOCKS, context=f"v2:{lineno} blocks")
            common.parse_canon_uint(
                pairs.get("max_block_z", ""), max_val=v2.MAX_DESC_PACK_BLOCK_Z, context=f"v2:{lineno} max_block_z"
            )
            if "with_desc" in pairs:
                common.parse_canon_uint(pairs["with_desc"], max_val=v2.MAX_DESC_PACK_ENTRIES, context=f"v2:{lineno}")
            if "with_shots" in pairs:
                common.parse_canon_uint(pairs["with_shots"], max_val=v2.MAX_DESC_PACK_ENTRIES, context=f"v2:{lineno}")
            if pairs.get("path") != f"desc/{key}.kgbd":
                raise ValueError(f"store.index.v2.tsv:{lineno}: invalid desc_pack path {pairs.get('path')!r}")
            validate_rel_path(pairs["path"], context=f"store.index.v2.tsv:{lineno} path")
            artifact_rows += 1
        elif kind == "shots":
            common.validate_slug_ascii(key, common.MAX_PLATFORM_LEN, context=f"store.index.v2.tsv:{lineno} platform")
            prev = prev_platform.get(kind, "")
            if prev and key <= prev:
                raise ValueError(f"store.index.v2.tsv:{lineno}: shots platform {key!r} not strictly ascending")
            prev_platform[kind] = key
            if not common.SHA256_HEX_RE.match(hash_or_val):
                raise ValueError(f"store.index.v2.tsv:{lineno}: invalid shots sha256")
            if packed_v > common.MAX_SHOTS_PACKED_BYTES or raw_v > common.MAX_SHOTS_RAW_BYTES:
                raise ValueError(f"store.index.v2.tsv:{lineno}: shots size out of bounds")
            pairs = dict(parse_extra_pairs(extra, context=f"store.index.v2.tsv:{lineno} extra"))
            if pairs.get("path") != f"shots/{key}.shots.tsv.gz":
                raise ValueError(f"store.index.v2.tsv:{lineno}: invalid shots path {pairs.get('path')!r}")
            if not common.SHA256_HEX_RE.match(pairs.get("packed_sha256", "")):
                raise ValueError(f"store.index.v2.tsv:{lineno}: invalid packed_sha256")
            artifact_rows += 1
        elif kind == "collections":
            if key != "all" or seen_collections:
                raise ValueError(f"store.index.v2.tsv:{lineno}: invalid or duplicate collections row")
            seen_collections = True
            if not common.SHA256_HEX_RE.match(hash_or_val):
                raise ValueError(f"store.index.v2.tsv:{lineno}: invalid collections sha256")
            if (
                count_v > common.MAX_COLLECTIONS
                or packed_v > common.MAX_COLLECTIONS_PACKED_BYTES
                or raw_v > common.MAX_COLLECTIONS_RAW_BYTES
            ):
                raise ValueError(f"store.index.v2.tsv:{lineno}: collections size or count out of bounds")
            pairs = dict(parse_extra_pairs(extra, context=f"store.index.v2.tsv:{lineno} extra"))
            if pairs.get("path") != "collections.tsv.gz":
                raise ValueError(f"store.index.v2.tsv:{lineno}: invalid collections path")
            if not common.SHA256_HEX_RE.match(pairs.get("packed_sha256", "")):
                raise ValueError(f"store.index.v2.tsv:{lineno}: invalid packed_sha256")
            if "entries" in pairs:
                common.parse_canon_uint(pairs["entries"], max_val=common.MAX_TOTAL_ENTRIES, context=f"v2:{lineno}")
            artifact_rows += 1
        elif kind == "hub":
            if key != "all" or seen_hub:
                raise ValueError(f"store.index.v2.tsv:{lineno}: invalid or duplicate hub row")
            seen_hub = True
            if not common.SHA256_HEX_RE.match(hash_or_val):
                raise ValueError(f"store.index.v2.tsv:{lineno}: invalid hub sha256")
            if count_v > v2.MAX_HUB_GAMES or packed_v > v2.MAX_HUB_PACKED_BYTES or raw_v > v2.MAX_HUB_RAW_BYTES:
                raise ValueError(f"store.index.v2.tsv:{lineno}: hub size or count out of bounds")
            pairs = dict(parse_extra_pairs(extra, context=f"store.index.v2.tsv:{lineno} extra"))
            if pairs.get("path") != "discovery.hub.tsv.gz":
                raise ValueError(f"store.index.v2.tsv:{lineno}: invalid hub path {pairs.get('path')!r}")
            if not common.SHA256_HEX_RE.match(pairs.get("packed_sha256", "")):
                raise ValueError(f"store.index.v2.tsv:{lineno}: invalid hub packed_sha256")
            common.parse_canon_uint(pairs.get("shelves", ""), max_val=v2.MAX_HUB_SHELVES, context=f"v2:{lineno} shelves")
            common.parse_canon_uint(pairs.get("rows", ""), max_val=v2.MAX_HUB_ROWS, context=f"v2:{lineno} rows")
            artifact_rows += 1
        elif kind == "ranks":
            common.validate_slug_ascii(key, common.MAX_PLATFORM_LEN, context=f"store.index.v2.tsv:{lineno} platform")
            prev = prev_platform.get(kind, "")
            if prev and key <= prev:
                raise ValueError(f"store.index.v2.tsv:{lineno}: ranks platform {key!r} not strictly ascending")
            prev_platform[kind] = key
            if not common.SHA256_HEX_RE.match(hash_or_val):
                raise ValueError(f"store.index.v2.tsv:{lineno}: invalid ranks sha256")
            if (
                count_v > common.MAX_RANKS_ROWS
                or packed_v > common.MAX_RANKS_PACKED_BYTES
                or raw_v > common.MAX_RANKS_RAW_BYTES
            ):
                raise ValueError(f"store.index.v2.tsv:{lineno}: ranks size or count out of bounds")
            pairs = dict(parse_extra_pairs(extra, context=f"store.index.v2.tsv:{lineno} extra"))
            if pairs.get("schema") != "2":
                raise ValueError(f"store.index.v2.tsv:{lineno}: ranks v2 requires schema=2")
            if pairs.get("path") != f"ranks/v2/{key}.ranks.tsv.gz":
                raise ValueError(f"store.index.v2.tsv:{lineno}: invalid ranks v2 path {pairs.get('path')!r}")
            if not common.SHA256_HEX_RE.match(pairs.get("packed_sha256", "")):
                raise ValueError(f"store.index.v2.tsv:{lineno}: invalid ranks packed_sha256")
            artifact_rows += 1

    for req_meta in ("schema_version", "signed_at", "3dsdb_commit"):
        if req_meta not in seen_meta:
            raise ValueError(f"store.index.v2.tsv: missing required meta row {req_meta!r}")
    if artifact_rows == 0:
        raise ValueError("store.index.v2.tsv: contains zero artifact rows")


def build_index_v2_text(
    data_dir: Path,
    dsdb_commit: str,
    signed_at: int,
    *,
    dsdb_url_template: str = common.DSDB_URL_TEMPLATE,
) -> str:
    """Inspect and verify all v1+v2 artifacts under `data_dir` and render `store.index.v2.tsv`."""
    if not common.COMMIT_RE.match(dsdb_commit):
        raise ValueError(f"invalid --3dsdb-commit SHA (expected 40 lowercase hex chars): {dsdb_commit!r}")
    if isinstance(signed_at, bool) or not isinstance(signed_at, int) or signed_at <= 0 or signed_at > common.U64_MAX:
        raise ValueError(f"signed_at must be a positive 64-bit integer (> 0): {signed_at}")
    validate_dsdb_url_template(dsdb_url_template)

    rows = [
        INDEX_HEADER,
        f"meta\tschema_version\t{v2.SCHEMA_VERSION_V2}\t0\t0\t0\t",
        f"meta\tsigned_at\t{signed_at}\t0\t0\t0\t",
        f"meta\t3dsdb_commit\t{dsdb_commit}\t0\t0\t0\t{dsdb_url_template}",
    ]

    artifact_count = 0

    desc_root = data_dir / "desc"
    if desc_root.is_dir():
        for pdir in sorted((p for p in desc_root.iterdir() if p.is_dir()), key=lambda p: p.name):
            msha, raw_b, z_b, keys, extra = verify_platform_shards(pdir)
            rows.append(f"desc\t{pdir.name}\t{msha}\t{raw_b}\t{z_b}\t{keys}\t{extra}")
            artifact_count += 1
        for pack_path in sorted(desc_root.glob("*.kgbd"), key=lambda p: p.name[: -len(".kgbd")]):
            plat, fsha, raw_b, packed_b, count, extra = verify_desc_pack_file(pack_path)
            rows.append(f"desc_pack\t{plat}\t{fsha}\t{raw_b}\t{packed_b}\t{count}\t{extra}")
            artifact_count += 1

    shots_root = data_dir / "shots"
    if shots_root.is_dir():
        for spath in sorted(
            shots_root.glob("*.shots.tsv.gz"),
            key=lambda p: p.name[: -len(".shots.tsv.gz")],
        ):
            plat, rsha, raw_b, gz_b, count, extra = verify_shots_file(spath)
            rows.append(f"shots\t{plat}\t{rsha}\t{raw_b}\t{gz_b}\t{count}\t{extra}")
            artifact_count += 1

    collections_path = data_dir / "collections.tsv.gz"
    if collections_path.is_file():
        rsha, raw_b, gz_b, count, extra = verify_collections_file(collections_path)
        rows.append(f"collections\tall\t{rsha}\t{raw_b}\t{gz_b}\t{count}\t{extra}")
        artifact_count += 1

    hub_path = data_dir / "discovery.hub.tsv.gz"
    if hub_path.is_file():
        rsha, raw_b, gz_b, count, extra = v2.verify_hub_file(hub_path)
        rows.append(f"hub\tall\t{rsha}\t{raw_b}\t{gz_b}\t{count}\t{extra}")
        artifact_count += 1

    ranks_v2_root = data_dir / "ranks" / "v2"
    if ranks_v2_root.is_dir():
        for rpath in sorted(
            ranks_v2_root.glob("*.ranks.tsv.gz"),
            key=lambda p: p.name[: -len(".ranks.tsv.gz")],
        ):
            plat, rsha, raw_b, gz_b, count, extra = v2.verify_ranks_v2_file(rpath)
            rows.append(f"ranks\t{plat}\t{rsha}\t{raw_b}\t{gz_b}\t{count}\t{extra}")
            artifact_count += 1

    if artifact_count == 0:
        raise ValueError(f"no artifacts found under {data_dir}")

    text = "\n".join(rows) + "\n"
    validate_store_index_v2_text(text)
    return text


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build deterministic store.index.tsv (v1) and store.index.v2.tsv (v2).")
    parser.add_argument("--data-dir", type=Path, required=True, help="Directory holding desc/, shots/, collections.tsv.gz, discovery.hub.tsv.gz, ranks/")
    parser.add_argument("--3dsdb-commit", dest="dsdb_commit", required=True, help="Pinned 40-hex ghost-land/3dsdb commit SHA")
    parser.add_argument("--signed-at", type=int, help="UTC epoch timestamp (defaults to SOURCE_DATE_EPOCH or current UTC time)")
    parser.add_argument("--out", type=Path, required=True, help="Output path for v1 store.index.tsv")
    parser.add_argument("--out-v2", type=Path, help="Optional output path for v2 store.index.v2.tsv")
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

    if args.out_v2 is not None:
        text_v2 = build_index_v2_text(args.data_dir, args.dsdb_commit, signed_at)
        data_v2 = text_v2.encode("utf-8")
        common.write_bytes_atomic(args.out_v2, data_v2)
        print(
            f"store.index.v2.tsv: {len(text_v2.splitlines()) - 1} rows, {len(data_v2)}B, "
            f"sha256={common.sha256_bytes(data_v2)}"
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ValueError as err:
        print(f"error: {err}", file=sys.stderr)
        raise SystemExit(1) from None
