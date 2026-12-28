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


def build_collections_bytes(validated: list[tuple[dict[str, str], list[dict[str, str]]]]) -> tuple[bytes, bytes]:
    """Serialize validated collections to `(raw_tsv_bytes, deterministic_gz_bytes)`."""
    lines = [f"kgb-collections\t{common.SCHEMA_VERSION}"]
    member_lines: list[str] = []

    for meta, entries in validated:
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
    packed = common.compress_gzip(raw)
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
