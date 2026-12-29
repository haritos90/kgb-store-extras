#!/usr/bin/env python3
"""Deterministic `KGBD1-Z32` solid description pack builder (`desc/<sys>.kgbd`).

Reads verified 256-shard description directories (`desc/<sys>/<00..ff>.z` +
`manifest.tsv`), globally deduplicates unique text records across all shards,
packs them into <= 32 KiB RFC 1950 zlib level-9 blocks, and writes one
deterministic binary file per platform with full round-trip verification.
"""

import argparse
import importlib.util
import json
import struct
import sys
import zlib
from dataclasses import dataclass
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
v2 = _load_sibling("v2_common")


@dataclass(frozen=True)
class DescEntry:
    """Normalized description and screenshot metadata for one catalog key."""

    key: str
    source: str
    lang: str
    text: str
    shot_folder: str
    shot_count: int
    shot_id: str


def _parse_shard_entries(platform: str, raw: bytes, shard_path: Path) -> list[DescEntry]:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as err:
        raise ValueError(f"{shard_path}: invalid UTF-8: {err}") from None
    lines = common.split_lf_lines(text, context=str(shard_path))
    expected_hdr = f"kgb-desc\t{common.SCHEMA_VERSION}\t{platform}"
    if not lines or lines[0] != expected_hdr:
        raise ValueError(f"{shard_path}: bad shard header {lines[:1]}")

    index_rows: list[tuple[str, int | None, str, int, str]] = []
    texts: list[tuple[str, str, str]] = []
    seen_text = False
    for lineno, line in enumerate(lines[1:], start=2):
        if line.startswith("I\t"):
            if seen_text:
                raise ValueError(f"{shard_path}:{lineno}: I row after T row")
            cols = line.split("\t")
            if len(cols) != 6:
                raise ValueError(f"{shard_path}:{lineno}: malformed I row")
            _, key, tidx_s, folder, cnt_s, shot_id = cols
            tidx = common.parse_canon_uint(tidx_s, max_val=common.U32_MAX, context=f"{shard_path}:{lineno}") if tidx_s else None
            cnt = common.parse_canon_uint(cnt_s, min_val=1, max_val=common.MAX_SHOTS, context=f"{shard_path}:{lineno}") if cnt_s else 0
            index_rows.append((key, tidx, folder, cnt, shot_id))
        elif line.startswith("T\t"):
            seen_text = True
            cols = line.split("\t")
            if len(cols) != 5:
                raise ValueError(f"{shard_path}:{lineno}: malformed T row")
            _, idx_s, src, lang, esc = cols
            idx = common.parse_canon_uint(idx_s, max_val=common.U32_MAX, context=f"{shard_path}:{lineno}")
            if idx != len(texts):
                raise ValueError(f"{shard_path}:{lineno}: non-dense text_idx {idx}")
            texts.append((src, lang, common.unescape_tsv_text(esc)))
        else:
            raise ValueError(f"{shard_path}:{lineno}: unexpected shard line")

    out: list[DescEntry] = []
    for key, tidx, folder, cnt, shot_id in index_rows:
        if tidx is not None:
            if tidx >= len(texts):
                raise ValueError(f"{shard_path}: text_idx {tidx} out of bounds")
            src, lang, body = texts[tidx]
        else:
            src, lang, body = "", "", ""
        out.append(DescEntry(key=key, source=src, lang=lang, text=body, shot_folder=folder, shot_count=cnt, shot_id=shot_id))
    return out


def load_entries_from_shards(platform_dir: Path) -> list[DescEntry]:
    """Load and cryptographically verify all 256 `.z` shards under `platform_dir`."""
    platform = platform_dir.name
    common.validate_slug_ascii(platform, common.MAX_PLATFORM_LEN, context="desc platform")
    manifest_path = platform_dir / "manifest.tsv"
    if not manifest_path.is_file():
        raise ValueError(f"missing shard manifest: {manifest_path}")
    if manifest_path.stat().st_size > common.MAX_MANIFEST_BYTES:
        raise ValueError(f"{manifest_path}: size exceeds limit {common.MAX_MANIFEST_BYTES}")
    rows = common.validate_manifest_bytes(manifest_path.read_bytes(), context=str(manifest_path))

    entries: list[DescEntry] = []
    seen_keys: set[str] = set()
    for idx, row in enumerate(rows):
        shard_path = platform_dir / f"{idx:02x}.z"
        if not shard_path.is_file():
            raise ValueError(f"missing shard file: {shard_path}")
        want_z = int(row["z_bytes"])
        if shard_path.stat().st_size != want_z:
            raise ValueError(f"{shard_path}: z_bytes mismatch")
        blob = shard_path.read_bytes()
        if len(blob) != want_z:
            raise ValueError(f"{shard_path}: z_bytes mismatch")
        if common.sha256_bytes(blob) != row["sha256"]:
            raise ValueError(f"{shard_path}: sha256 mismatch")
        raw = common.verify_zlib_stream(
            blob,
            max_packed=common.MAX_SHARD_COMPRESSED_BYTES,
            max_raw=common.MAX_SHARD_RAW_BYTES,
            context=str(shard_path),
        )
        if len(raw) != int(row["raw_bytes"]):
            raise ValueError(f"{shard_path}: raw_bytes mismatch")
        shard_entries = _parse_shard_entries(platform, raw, shard_path)
        if len(shard_entries) != int(row["keys"]):
            raise ValueError(f"{shard_path}: key count mismatch")
        for entry in shard_entries:
            upper_key = entry.key.upper()
            if upper_key in seen_keys:
                raise ValueError(f"{platform_dir}: duplicate key across shards: {entry.key!r}")
            seen_keys.add(upper_key)
            entries.append(entry)
    return entries


def _encode_record(entry: DescEntry) -> bytes | None:
    """Encode a description/shot-id record payload, or None if shots-only without shot_id."""
    if not entry.text and not entry.shot_id:
        return None
    src_u8 = v2.DESC_SOURCE_TO_U8.get(entry.source, 0) if entry.text else 0
    if not entry.lang:
        lang_b = b"\x00\x00"
    elif len(entry.lang) == 2 and entry.lang.isascii() and entry.lang.islower():
        lang_b = entry.lang.encode("ascii")
    else:
        raise ValueError(f"unsupported non-2-letter ISO-639-1 lang {entry.lang!r} for {entry.key!r}")

    rec_flags = 0
    tid_bytes = b""
    if entry.shot_id:
        if not common.TITLE_ID_RE.match(entry.shot_id):
            raise ValueError(f"invalid 16-hex shot_id {entry.shot_id!r} for {entry.key!r}")
        rec_flags |= v2.KGBD_REC_FLAG_SHOT_TID
        tid_bytes = struct.pack("<Q", int(entry.shot_id, 16))

    text_bytes = entry.text.encode("utf-8") if entry.text else b""
    if text_bytes:
        common.validate_plain_text(entry.text, context=f"desc {entry.key}", allow_lf_tab=True)
    if len(text_bytes) > common.MAX_TEXT_BYTES:
        raise ValueError(f"{entry.key}: description exceeds {common.MAX_TEXT_BYTES} UTF-8 bytes")

    rec = bytes([src_u8, lang_b[0], lang_b[1], rec_flags]) + tid_bytes + text_bytes
    if len(rec) > v2.MAX_DESC_PACK_REC_LEN:
        raise ValueError(f"{entry.key}: encoded record {len(rec)} exceeds {v2.MAX_DESC_PACK_REC_LEN}")
    return rec


def pack_desc_entries(entries: list[DescEntry]) -> tuple[bytes, dict]:
    """Pack `entries` into deterministic `KGBD1-Z32` bytes and return `(blob, stats)`."""
    if len(entries) > v2.MAX_DESC_PACK_ENTRIES:
        raise ValueError(f"entry count {len(entries)} exceeds limit {v2.MAX_DESC_PACK_ENTRIES}")

    # Validate entries, compute 96-bit index keys, and deduplicate unique record payloads.
    indexed_rows: list[tuple[int, int, str, bytes | None, int, int]] = []
    unique_meta: dict[bytes, tuple[str, int, str, str]] = {}

    for entry in entries:
        common.validate_ascii_graphic_key(entry.key, max_len=common.MAX_KEY_LEN, context="desc_pack key")
        key_hash, key_crc32 = v2.desc_pack_key_hashes(entry.key)

        if entry.shot_count:
            if not (1 <= entry.shot_count <= common.MAX_SHOTS):
                raise ValueError(f"{entry.key}: invalid shot_count {entry.shot_count}")
            if entry.shot_folder not in v2.SHOT_FOLDER_TO_U8 or not entry.shot_folder:
                raise ValueError(f"{entry.key}: invalid shot_folder {entry.shot_folder!r}")
            shot_target = entry.shot_id or entry.key.upper()
            if not common.TITLE_ID_RE.match(shot_target):
                raise ValueError(f"{entry.key}: invalid 16-hex shot target {shot_target!r}")
            shot_folder_u8 = v2.SHOT_FOLDER_TO_U8[entry.shot_folder]
            shot_count_u8 = entry.shot_count
        else:
            if entry.shot_folder or entry.shot_id:
                raise ValueError(f"{entry.key}: shot_folder/shot_id set with shot_count=0")
            shot_folder_u8 = 0
            shot_count_u8 = 0

        rec = _encode_record(entry)
        if rec is None and shot_count_u8 == 0:
            raise ValueError(f"{entry.key}: entry has neither description nor screenshots")
        if rec is not None and rec not in unique_meta:
            src_u8 = rec[0]
            unique_meta[rec] = (entry.lang, src_u8, entry.text, entry.shot_id)
        indexed_rows.append((key_hash, key_crc32, entry.key.upper(), rec, shot_folder_u8, shot_count_u8))

    # Sort index rows strictly ascending by (key_hash, key_crc32); reject collisions.
    indexed_rows.sort(key=lambda item: (item[0], item[1]))
    for idx in range(1, len(indexed_rows)):
        prev = indexed_rows[idx - 1]
        cur = indexed_rows[idx]
        if (prev[0], prev[1]) == (cur[0], cur[1]):
            raise ValueError(f"hash collision between keys {prev[2]!r} and {cur[2]!r}")

    # Deterministically sort unique records by (lang, source, text, shot_id) for optimal deflate ratio.
    ordered_recs = sorted(unique_meta.keys(), key=lambda rec: unique_meta[rec])

    # Pack unique records into <= 32 KiB raw and compressed blocks.
    raw_blocks: list[bytes] = []
    z_blocks: list[bytes] = []
    rec_loc: dict[bytes, tuple[int, int, int]] = {}

    pos = 0
    total_recs = len(ordered_recs)
    while pos < total_recs:
        block_recs: list[bytes] = []
        raw_len = 0
        while pos < total_recs:
            rec = ordered_recs[pos]
            if block_recs and raw_len + len(rec) > v2.MAX_DESC_PACK_BLOCK_RAW:
                break
            block_recs.append(rec)
            raw_len += len(rec)
            pos += 1

        raw_block = b"".join(block_recs)
        z_block = common.compress_zlib(raw_block)
        while len(z_block) > v2.MAX_DESC_PACK_BLOCK_Z:
            if len(block_recs) <= 1:
                raise ValueError(
                    f"single record compressed size {len(z_block)} exceeds limit {v2.MAX_DESC_PACK_BLOCK_Z}"
                )
            block_recs.pop()
            pos -= 1
            raw_block = b"".join(block_recs)
            z_block = common.compress_zlib(raw_block)

        bidx = len(raw_blocks)
        boff = 0
        for rec in block_recs:
            rec_loc[rec] = (bidx, boff, len(rec))
            boff += len(rec)
        raw_blocks.append(raw_block)
        z_blocks.append(z_block)

    block_count = len(raw_blocks)
    if block_count > v2.MAX_DESC_PACK_BLOCKS:
        raise ValueError(f"block count {block_count} exceeds limit {v2.MAX_DESC_PACK_BLOCKS}")

    entry_count = len(indexed_rows)
    block_table_off = v2.KGBD_HEADER_SIZE + entry_count * v2.KGBD_ENTRY_SIZE
    data_off = block_table_off + block_count * v2.KGBD_BLOCK_DIR_SIZE

    hdr28 = struct.pack(
        "<8sHHIIII",
        v2.KGBD_MAGIC,
        0,
        v2.KGBD_ENTRY_SIZE,
        entry_count,
        block_count,
        block_table_off,
        data_off,
    )
    header = hdr28 + struct.pack("<I", zlib.crc32(hdr28) & 0xFFFF_FFFF)

    index_buf = bytearray(entry_count * v2.KGBD_ENTRY_SIZE)
    for idx, (key_hash, key_crc32, _, rec, shot_folder_u8, shot_count_u8) in enumerate(indexed_rows):
        if rec is None:
            bidx, boff, rlen = v2.KGBD_NO_BLOCK, 0, 0
        else:
            bidx, boff, rlen = rec_loc[rec]
        struct.pack_into(
            "<QHHHBBI",
            index_buf,
            idx * v2.KGBD_ENTRY_SIZE,
            key_hash,
            bidx,
            boff,
            rlen,
            shot_folder_u8,
            shot_count_u8,
            key_crc32,
        )

    block_dir_buf = bytearray(block_count * v2.KGBD_BLOCK_DIR_SIZE)
    file_off = data_off
    for bidx, (raw_block, z_block) in enumerate(zip(raw_blocks, z_blocks)):
        raw_crc = zlib.crc32(raw_block) & 0xFFFF_FFFF
        struct.pack_into(
            "<IIII",
            block_dir_buf,
            bidx * v2.KGBD_BLOCK_DIR_SIZE,
            file_off,
            len(z_block),
            len(raw_block),
            raw_crc,
        )
        file_off += len(z_block)

    blob = header + bytes(index_buf) + bytes(block_dir_buf) + b"".join(z_blocks)
    stats = v2.verify_desc_pack_bytes(blob, context="packed desc.kgbd")
    return blob, stats


def lookup_desc_pack(blob: bytes, key: str) -> DescEntry | None:
    """Binary-search `blob` (`KGBD1-Z32`) for `key` and decode its record."""
    if len(blob) < v2.KGBD_HEADER_SIZE or blob[:8] != v2.KGBD_MAGIC:
        raise ValueError("invalid KGBD1Z32 header")
    _, _, entry_size, entry_count, block_count, block_table_off, _, hdr_crc = struct.unpack_from(
        "<8sHHIIIII", blob, 0
    )
    if (zlib.crc32(blob[:28]) & 0xFFFF_FFFF) != hdr_crc or entry_size != v2.KGBD_ENTRY_SIZE:
        raise ValueError("corrupt KGBD1Z32 header")

    want_hash, want_crc = v2.desc_pack_key_hashes(key)
    want_pair = (want_hash, want_crc)

    lo = 0
    hi = entry_count
    found_off = -1
    while lo < hi:
        mid = (lo + hi) // 2
        off = v2.KGBD_HEADER_SIZE + mid * v2.KGBD_ENTRY_SIZE
        cur_hash = struct.unpack_from("<Q", blob, off)[0]
        cur_crc = struct.unpack_from("<I", blob, off + 16)[0]
        cur_pair = (cur_hash, cur_crc)
        if cur_pair == want_pair:
            found_off = off
            break
        if cur_pair < want_pair:
            lo = mid + 1
        else:
            hi = mid

    if found_off == -1:
        return None

    _, block_idx, block_off, rec_len, shot_folder_u8, shot_count_u8, _ = struct.unpack_from("<QHHHBBI", blob, found_off)
    shot_folder = v2.U8_TO_SHOT_FOLDER[shot_folder_u8]
    if block_idx == v2.KGBD_NO_BLOCK:
        return DescEntry(
            key=key.upper(),
            source="",
            lang="",
            text="",
            shot_folder=shot_folder,
            shot_count=shot_count_u8,
            shot_id="",
        )

    if block_idx >= block_count:
        raise ValueError(f"block_idx {block_idx} out of range")
    dir_off = block_table_off + block_idx * v2.KGBD_BLOCK_DIR_SIZE
    file_off, z_len, raw_len, raw_crc = struct.unpack_from("<IIII", blob, dir_off)
    raw_block = common.verify_zlib_stream(
        blob[file_off : file_off + z_len],
        max_packed=v2.MAX_DESC_PACK_BLOCK_Z,
        max_raw=v2.MAX_DESC_PACK_BLOCK_RAW,
        context=f"block #{block_idx}",
    )
    if len(raw_block) != raw_len or (zlib.crc32(raw_block) & 0xFFFF_FFFF) != raw_crc:
        raise ValueError(f"block #{block_idx} CRC32 or length mismatch")

    rec = raw_block[block_off : block_off + rec_len]
    src_u8 = rec[0]
    lang_b = rec[1:3]
    rec_flags = rec[3]
    lang = "" if lang_b == b"\x00\x00" else lang_b.decode("ascii")
    shot_id = ""
    text_start = 4
    if rec_flags & v2.KGBD_REC_FLAG_SHOT_TID:
        shot_tid = struct.unpack_from("<Q", rec, 4)[0]
        shot_id = f"{shot_tid:016X}"
        text_start = 12
    text = rec[text_start:].decode("utf-8")
    source = v2.U8_TO_DESC_SOURCE[src_u8] if text else ""
    return DescEntry(
        key=key.upper(),
        source=source,
        lang=lang,
        text=text,
        shot_folder=shot_folder,
        shot_count=shot_count_u8,
        shot_id=shot_id,
    )


def verify_round_trip(blob: bytes, entries: list[DescEntry]) -> None:
    """Verify every single entry in `entries` round-trips identically through `blob`."""
    for entry in entries:
        got = lookup_desc_pack(blob, entry.key)
        expected = DescEntry(
            key=entry.key.upper(),
            source=entry.source if entry.source in v2.DESC_SOURCE_TO_U8 else ("other" if entry.text else ""),
            lang=entry.lang,
            text=entry.text,
            shot_folder=entry.shot_folder,
            shot_count=entry.shot_count,
            shot_id=entry.shot_id,
        )
        if got != expected:
            raise ValueError(f"round-trip mismatch for {entry.key!r}: got={got!r}, expected={expected!r}")


def build_platform_pack(shards_dir: Path, out_path: Path) -> dict:
    """Build and round-trip verify one `desc/<sys>.kgbd` pack from 256 shards."""
    entries = load_entries_from_shards(shards_dir)
    blob, stats = pack_desc_entries(entries)
    verify_round_trip(blob, entries)
    common.write_bytes_atomic(out_path, blob)
    stats["platform"] = shards_dir.name
    stats["path"] = str(out_path)
    return stats


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build deterministic KGBD1-Z32 solid description packs.")
    parser.add_argument("--desc-dir", type=Path, help="Directory containing desc/<sys>/ shard folders")
    parser.add_argument("--shards-dir", type=Path, help="Single platform shard directory (e.g. desc/3ds)")
    parser.add_argument("--out", type=Path, help="Output .kgbd path when using --shards-dir")
    parser.add_argument("--report-json", type=Path, help="Optional JSON summary report output path")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.desc_dir and args.shards_dir:
        raise ValueError("pass either --desc-dir or --shards-dir, not both")

    results: dict[str, dict] = {}
    if args.desc_dir:
        if not args.desc_dir.is_dir():
            raise ValueError(f"--desc-dir is not a directory: {args.desc_dir}")
        pdirs = sorted((p for p in args.desc_dir.iterdir() if p.is_dir()), key=lambda p: p.name)
        if not pdirs:
            raise ValueError(f"no platform shard directories found under {args.desc_dir}")
        for pdir in pdirs:
            out_path = args.desc_dir / f"{pdir.name}.kgbd"
            stats = build_platform_pack(pdir, out_path)
            results[pdir.name] = stats
            print(
                f"{pdir.name}.kgbd: {stats['entry_count']} entries, {stats['unique_records']} unique, "
                f"{stats['block_count']} blocks, {stats['packed_bytes']}B "
                f"(raw={stats['raw_bytes']}B, sha256={stats['sha256'][:12]})"
            )
    elif args.shards_dir:
        if args.out is None:
            raise ValueError("--shards-dir requires --out")
        stats = build_platform_pack(args.shards_dir, args.out)
        results[args.shards_dir.name] = stats
        print(
            f"{args.out.name}: {stats['entry_count']} entries, {stats['unique_records']} unique, "
            f"{stats['block_count']} blocks, {stats['packed_bytes']}B"
        )
    else:
        raise ValueError("specify --desc-dir or --shards-dir + --out")

    if args.report_json:
        common.write_bytes_atomic(args.report_json, (json.dumps(results, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ValueError as err:
        print(f"error: {err}", file=sys.stderr)
        raise SystemExit(1) from None
