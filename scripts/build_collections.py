#!/usr/bin/env python3
"""Validate curated collections across all five audit layers and pack collections.tsv.gz."""

import argparse
import importlib.util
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
validator = _load_sibling("validate_collections")


def _validate_collection_for_pack(
    meta: dict[str, str],
    entries: list[dict[str, str]],
) -> list[dict[str, str]]:
    cid = meta["id"]
    common.validate_slug_ascii(cid, common.MAX_ID_LEN, context="collection id")
    common.validate_slug_ascii(meta["platform"], common.MAX_PLATFORM_LEN, context=f"{cid} platform")
    common.validate_slug_ascii(meta["category"], common.MAX_CATEGORY_LEN, context=f"{cid} category")
    common.validate_collection_text(
        meta["title"],
        required=True,
        max_chars=common.MAX_TITLE_LEN,
        context=f"{cid} title",
    )
    common.validate_collection_text(
        meta["creator"],
        required=True,
        max_chars=common.MAX_CREATOR_LEN,
        context=f"{cid} creator",
    )
    common.validate_https_url(meta["source_url"], context=f"{cid} source_url")
    expected_count = common.parse_canon_uint(
        meta["expected_count"],
        min_val=1,
        max_val=common.MAX_ENTRIES_PER_COLLECTION,
        context=f"{cid} expected_count",
    )
    if not entries:
        raise ValueError(f"{cid}: collection must contain at least one entry")
    if len(entries) > common.MAX_ENTRIES_PER_COLLECTION:
        raise ValueError(
            f"{cid}: {len(entries)} entries exceed limit {common.MAX_ENTRIES_PER_COLLECTION}"
        )

    seen_keys: set[str] = set()
    ranked_slots: list[int] = []
    seen_hm = False
    for row in entries:
        rank = row["slot_rank"]
        key = row["title_id_or_key"]
        note = row["note"]
        common.validate_ascii_graphic_key(
            key,
            max_len=common.MAX_KEY_LEN,
            forbid_angle=True,
            context=f"{cid} entry key",
        )
        if key in seen_keys:
            raise ValueError(f"{cid}: duplicate entry key {key!r}")
        seen_keys.add(key)
        common.validate_collection_text(
            note,
            required=False,
            max_chars=common.MAX_NOTE_LEN,
            context=f"{cid} {key} note",
        )
        if rank == "HM":
            seen_hm = True
        else:
            if seen_hm:
                raise ValueError(f"{cid}: HM entries must appear after ranked entries")
            num = common.parse_canon_uint(
                rank,
                min_val=1,
                max_val=common.MAX_ENTRIES_PER_COLLECTION,
                context=f"{cid} slot_rank",
            )
            ranked_slots.append(num)

    if sorted(ranked_slots) != list(range(1, expected_count + 1)):
        raise ValueError(
            f"{cid}: ranked slots {sorted(ranked_slots)} do not match exact 1..{expected_count}"
        )

    def sort_key(row: dict[str, str]) -> tuple[int, int, str]:
        rank = row["slot_rank"]
        if rank == "HM":
            return (1, 0, row["title_id_or_key"])
        return (0, int(rank), row["title_id_or_key"])

    return sorted(entries, key=sort_key)


def build_collections_bytes(validated: list[tuple[dict[str, str], list[dict[str, str]]]]) -> tuple[bytes, bytes]:
    """Validate and serialize collections to `(raw_tsv_bytes, deterministic_gz_bytes)`."""
    if len(validated) > common.MAX_COLLECTIONS:
        raise ValueError(
            f"collections count {len(validated)} exceeds limit {common.MAX_COLLECTIONS}"
        )

    seen_ids: set[str] = set()
    normalized: list[tuple[dict[str, str], list[dict[str, str]]]] = []
    total_entries = 0
    for meta, entries in validated:
        cid = meta["id"]
        if cid in seen_ids:
            raise ValueError(f"duplicate collection id {cid!r}")
        seen_ids.add(cid)
        sorted_entries = _validate_collection_for_pack(meta, entries)
        total_entries += len(sorted_entries)
        if total_entries > common.MAX_TOTAL_ENTRIES:
            raise ValueError(
                f"total collection entries {total_entries} exceed limit {common.MAX_TOTAL_ENTRIES}"
            )
        normalized.append((meta, sorted_entries))

    lines = [f"kgb-collections\t{common.SCHEMA_VERSION}"]
    member_lines: list[str] = []

    for meta, entries in sorted(normalized, key=lambda pair: pair[0]["id"]):
        lines.append(
            "\t".join(
                [
                    "C",
                    meta["id"],
                    meta["platform"],
                    meta["category"],
                    meta["title"],
                    meta["creator"],
                    meta["source_url"],
                    meta["expected_count"],
                ]
            )
        )
        for row in entries:
            member_lines.append(
                "\t".join(
                    [
                        "M",
                        meta["id"],
                        row["slot_rank"],
                        row["title_id_or_key"],
                        row["note"],
                    ]
                )
            )

    lines.extend(member_lines)
    raw = ("\n".join(lines) + "\n").encode("utf-8")
    if len(raw) > common.MAX_COLLECTIONS_RAW_BYTES:
        raise ValueError(
            f"collections raw size {len(raw)} exceeds limit {common.MAX_COLLECTIONS_RAW_BYTES}"
        )
    packed = common.compress_gzip(raw)
    if len(packed) > common.MAX_COLLECTIONS_PACKED_BYTES:
        raise ValueError(
            f"collections packed size {len(packed)} exceeds limit {common.MAX_COLLECTIONS_PACKED_BYTES}"
        )
    inflated = common.verify_gzip_stream(
        packed,
        max_packed=common.MAX_COLLECTIONS_PACKED_BYTES,
        max_raw=common.MAX_COLLECTIONS_RAW_BYTES,
        context="collections.tsv.gz",
    )
    if inflated != raw:
        raise ValueError("collections.tsv.gz gzip round-trip mismatch")
    return raw, packed


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Validate curated collections and emit deterministic collections.tsv.gz.")
    parser.add_argument("--collections-dir", type=Path, required=True, help="Directory with catalog.tsv and <id>.tsv")
    parser.add_argument("--audit-dir", type=Path, required=True, help="Directory with <id>.audit.tsv and excluded_fakeouts.tsv")
    parser.add_argument("--games-tsv", type=Path, help="Path to 3ds-games-info games.tsv")
    parser.add_argument("--retro-dir", type=Path, help="Directory containing retro-games-info <platform>.tsv[.gz] tables")
    parser.add_argument("--out", type=Path, required=True, help="Output path for collections.tsv.gz")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    validated = validator.validate_all(
        args.collections_dir,
        args.audit_dir,
        games_tsv=args.games_tsv,
        retro_dir=args.retro_dir,
    )
    raw, packed = build_collections_bytes(validated)
    common.write_bytes_atomic(args.out, packed)
    total_entries = sum(len(entries) for _, entries in validated)
    print(
        f"collections: {len(validated)} lists, {total_entries} entries, "
        f"raw={len(raw)}B gz={len(packed)}B sha256={common.sha256_bytes(packed)}"
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except validator.ValidationError as err:
        for line in err.errors:
            print(f"error: {line}", file=sys.stderr)
        raise SystemExit(1) from None
    except ValueError as err:
        print(f"error: {err}", file=sys.stderr)
        raise SystemExit(1) from None
