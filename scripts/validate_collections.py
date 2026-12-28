#!/usr/bin/env python3
"""Five-layer fake-out audit validator for curated collections."""

import argparse
import gzip
import importlib.util
import re
import sys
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

CATALOG_HEADER = [
    "id",
    "platform",
    "category",
    "title",
    "creator",
    "source_url",
    "expected_count",
    "status",
]
COLLECTION_HEADER = ["slot_rank", "title_id_or_key", "note"]
AUDIT_HEADER = [
    "collection_id",
    "platform",
    "slot_rank",
    "title_id_or_key",
    "reveal_ts",
    "recap_confirmed",
    "fakeouts_excluded",
    "reviewer_1",
    "reviewer_2",
]
EXCLUDED_HEADER = [
    "collection_id",
    "source_url",
    "platform",
    "fakeout_key",
    "fakeout_name",
    "slot_rank",
    "fakeout_ts",
    "reason",
]

ALLOWED_CATEGORIES = frozenset(
    {
        "top_rated",
        "popular",
        "graphics",
        "hardest",
        "hidden_gems",
        "achievements",
        "creator_picks",
    }
)
ALLOWED_PLATFORMS = frozenset(
    {
        "3ds",
        "nds",
        "dsi",
        "gba",
        "gb",
        "gbc",
        "nes",
        "snes",
        "md",
        "sms",
        "gg",
        "pce",
        "psx",
        "fbneo",
        "mame2003",
        "mame2000",
        "fds",
        "vb",
        "ngp",
        "ngpc",
        "ws",
        "wsc",
        "lynx",
        "a2600",
        "a7800",
        "pokemini",
        "sg1000",
        "coleco",
        "msx",
        "msx2",
        "intv",
        "32x",
    }
)
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")
TIMESTAMP_RE = re.compile(r"^(?:\d{1,2}:[0-5]\d:[0-5]\d|\d{1,3}:[0-5]\d)$")
FAKEOUT_TOKEN_RE = re.compile(
    r"^([^@;\[\]\s]+)@((?:\d{1,2}:[0-5]\d:[0-5]\d|\d{1,3}:[0-5]\d))\[([a-z0-9_]+)\]$"
)
REVIEWER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

MAX_TITLE_LEN = 64
MAX_CREATOR_LEN = 64
MAX_NOTE_LEN = 120


class ValidationError(ValueError):
    """Raised when one or more five-layer collection audit checks fail."""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("\n".join(errors))


def _read_tsv_text(text: str, label: str) -> tuple[list[str], list[dict[str, str]]]:
    if not text:
        raise ValueError(f"empty TSV file: {label}")
    lines = common.split_lf_lines(text, context=label)
    header = lines[0].split("\t")
    rows = []
    for lineno, line in enumerate(lines[1:], start=2):
        cols = line.split("\t")
        if len(cols) != len(header):
            raise ValueError(f"{label}:{lineno}: expected {len(header)} columns, got {len(cols)}")
        rows.append(dict(zip(header, cols)))
    return header, rows


def _load_platform_catalog(
    platform: str,
    games_tsv: Path | None,
    retro_dir: Path | None,
) -> set[str] | None:
    if platform == "3ds":
        if games_tsv is None or not games_tsv.is_file():
            return None
        _, rows = common.read_tsv_dicts(games_tsv)
        return {row["title"] for row in rows if row.get("kind") != "addon" and row.get("title")}

    if retro_dir is None:
        return None
    plain = retro_dir / f"{platform}.tsv"
    packed = retro_dir / f"{platform}.tsv.gz"
    if plain.is_file():
        header, rows = common.read_tsv_dicts(plain)
    elif packed.is_file():
        text = gzip.decompress(packed.read_bytes()).decode("utf-8")
        header, rows = _read_tsv_text(text, str(packed))
    else:
        return None

    keys: set[str] = set()
    if "romset" in header:
        for row in rows:
            val = row.get("romset", "")
            if val:
                keys.add(val)
    elif "serial" in header:
        for row in rows:
            val = row.get("serial", "")
            if val:
                keys.add(val)
    else:
        for row in rows:
            crc = row.get("crc", "")
            size = row.get("size", "")
            if crc:
                keys.add(crc)
                if size:
                    keys.add(f"{crc}:{size}")
            for col in ("code", "md5", "key", "id", "title_id"):
                val = row.get(col, "")
                if val:
                    keys.add(val)
    return keys


def _load_master_denylist(audit_dir: Path, errors: list[str]) -> tuple[dict[str, set[str]], dict[tuple[str, str], set[str]]]:
    by_collection: dict[str, set[str]] = {}
    by_source_platform: dict[tuple[str, str], set[str]] = {}
    denylist_path = audit_dir / "excluded_fakeouts.tsv"
    if not denylist_path.is_file():
        errors.append(f"Layer 4: missing master denylist {denylist_path.name}")
        return by_collection, by_source_platform
    header, rows = common.read_tsv_dicts(denylist_path)
    if header != EXCLUDED_HEADER:
        errors.append(f"Layer 4: {denylist_path.name} header mismatch: expected {EXCLUDED_HEADER}")
        return by_collection, by_source_platform
    for idx, row in enumerate(rows, start=2):
        cid = row["collection_id"]
        src = row["source_url"]
        plat = row["platform"]
        fkey = row["fakeout_key"]
        fts = row["fakeout_ts"]
        if not fkey or not cid or not src or not plat:
            errors.append(f"Layer 4: {denylist_path.name}:{idx}: empty required field")
            continue
        try:
            common.validate_https_url(src, context=f"{denylist_path.name}:{idx} source_url")
        except ValueError as err:
            errors.append(f"Layer 4: {err}")
        if not TIMESTAMP_RE.match(fts):
            errors.append(f"Layer 4: {denylist_path.name}:{idx}: invalid fakeout_ts {fts!r}")
        by_collection.setdefault(cid, set()).add(fkey)
        by_source_platform.setdefault((src, plat), set()).add(fkey)
    return by_collection, by_source_platform


def _parse_fakeouts_field(value: str, context: str, errors: list[str]) -> set[str]:
    if not value:
        return set()
    keys: set[str] = set()
    for token in value.split(";"):
        match = FAKEOUT_TOKEN_RE.match(token)
        if not match:
            errors.append(f"Layer 4: {context}: malformed fakeouts_excluded token {token!r}")
            continue
        keys.add(match.group(1))
    return keys


def _sort_entries(entries: list[dict[str, str]]) -> list[dict[str, str]]:
    def key_fn(row: dict[str, str]) -> tuple[int, int, str]:
        rank = row["slot_rank"]
        if rank == "HM":
            return (1, 0, row["title_id_or_key"])
        return (0, int(rank), row["title_id_or_key"])

    return sorted(entries, key=key_fn)


def validate_all(
    collections_dir: Path,
    audit_dir: Path,
    games_tsv: Path | None = None,
    retro_dir: Path | None = None,
) -> list[tuple[dict[str, str], list[dict[str, str]]]]:
    """Enforce all five audit layers and return validated `(meta, entries)` pairs."""
    errors: list[str] = []

    catalog_path = collections_dir / "catalog.tsv"
    if not catalog_path.is_file():
        raise ValidationError([f"Layer 1: missing {catalog_path}"])

    try:
        cat_header, cat_rows = common.read_tsv_dicts(catalog_path)
    except ValueError as err:
        raise ValidationError([f"Layer 1: {err}"]) from None

    if cat_header != CATALOG_HEADER:
        raise ValidationError([f"Layer 1: catalog.tsv header mismatch: expected {CATALOG_HEADER}"])

    by_collection_deny, by_source_deny = _load_master_denylist(audit_dir, errors)

    # Layer 1: validate registry rows and reject stray unregistered TSVs in collections/.
    if len(cat_rows) > common.MAX_COLLECTIONS:
        errors.append(
            f"Layer 1: catalog.tsv has {len(cat_rows)} collections, exceeding limit {common.MAX_COLLECTIONS}"
        )
    registered_ids: set[str] = set()
    valid_meta: list[dict[str, str]] = []
    for idx, meta in enumerate(cat_rows, start=2):
        cid = meta["id"]
        platform = meta["platform"]
        category = meta["category"]
        title = meta["title"]
        creator = meta["creator"]
        source_url = meta["source_url"]
        expected_raw = meta["expected_count"]
        status = meta["status"]

        if not SLUG_RE.match(cid):
            errors.append(f"Layer 1: catalog.tsv:{idx}: invalid collection id {cid!r}")
        elif cid in registered_ids:
            errors.append(f"Layer 1: catalog.tsv:{idx}: duplicate collection id {cid!r}")
        registered_ids.add(cid)

        if platform not in ALLOWED_PLATFORMS:
            errors.append(f"Layer 1: catalog.tsv:{idx}: unsupported platform {platform!r}")
        if category not in ALLOWED_CATEGORIES:
            errors.append(f"Layer 1: catalog.tsv:{idx}: unsupported category {category!r}")
        try:
            common.validate_collection_text(
                title,
                required=True,
                max_chars=MAX_TITLE_LEN,
                context=f"catalog.tsv:{idx} title",
            )
        except ValueError as err:
            errors.append(f"Layer 1: {err}")
        try:
            common.validate_collection_text(
                creator,
                required=True,
                max_chars=MAX_CREATOR_LEN,
                context=f"catalog.tsv:{idx} creator",
            )
        except ValueError as err:
            errors.append(f"Layer 1: {err}")
        try:
            common.validate_https_url(source_url, context=f"catalog.tsv:{idx} source_url")
        except ValueError as err:
            errors.append(f"Layer 1: {err}")
        if status != "verified":
            errors.append(f"Layer 1: catalog.tsv:{idx}: collection {cid!r} has status {status!r}, expected 'verified'")
        try:
            common.parse_canon_uint(
                expected_raw,
                min_val=1,
                max_val=common.MAX_ENTRIES_PER_COLLECTION,
                context=f"catalog.tsv:{idx} expected_count",
            )
        except ValueError as err:
            errors.append(f"Layer 1: {err}")
        valid_meta.append(meta)

    for path in sorted(collections_dir.glob("*.tsv")):
        if path.name == "catalog.tsv":
            continue
        if path.stem not in registered_ids:
            errors.append(f"Layer 1: unregistered collection file {path.name} in collections/ (move drafts to staging/)")

    catalog_cache: dict[str, set[str] | None] = {}
    validated: list[tuple[dict[str, str], list[dict[str, str]]]] = []
    total_entries = 0

    for meta in sorted(valid_meta, key=lambda item: item["id"]):
        cid = meta["id"]
        platform = meta["platform"]
        source_url = meta["source_url"]
        try:
            expected_count = common.parse_canon_uint(
                meta["expected_count"],
                min_val=1,
                max_val=common.MAX_ENTRIES_PER_COLLECTION,
                context=f"catalog.tsv {cid} expected_count",
            )
        except ValueError:
            continue

        col_path = collections_dir / f"{cid}.tsv"
        aud_path = audit_dir / f"{cid}.audit.tsv"
        if not col_path.is_file():
            errors.append(f"Layer 1: missing collection file {col_path.name}")
            continue
        if not aud_path.is_file():
            errors.append(f"Layer 2: missing audit log {aud_path.name} for collection {cid!r}")
            continue

        try:
            col_header, col_rows = common.read_tsv_dicts(col_path)
            aud_header, aud_rows = common.read_tsv_dicts(aud_path)
        except ValueError as err:
            errors.append(f"Layer 2: {err}")
            continue

        if col_header != COLLECTION_HEADER:
            errors.append(f"Layer 1: {col_path.name}: header mismatch: expected {COLLECTION_HEADER}")
            continue
        if aud_header != AUDIT_HEADER:
            errors.append(f"Layer 2: {aud_path.name}: header mismatch: expected {AUDIT_HEADER}")
            continue

        # Layer 1 note check & Layer 2 strict slot cardinality, HM ordering, and uniqueness.
        if len(col_rows) > common.MAX_ENTRIES_PER_COLLECTION:
            errors.append(
                f"Layer 2: {col_path.name}: {len(col_rows)} entries exceed limit {common.MAX_ENTRIES_PER_COLLECTION}"
            )
        total_entries += len(col_rows)
        if total_entries > common.MAX_TOTAL_ENTRIES:
            errors.append(
                f"Layer 2: total collection entries {total_entries} exceed limit {common.MAX_TOTAL_ENTRIES}"
            )

        ranked_slots: list[int] = []
        seen_keys: set[str] = set()
        col_pairs: list[tuple[str, str]] = []
        seen_hm = False
        for idx, row in enumerate(col_rows, start=2):
            rank = row["slot_rank"]
            key = row["title_id_or_key"]
            note = row["note"]
            try:
                common.validate_collection_text(
                    note,
                    required=False,
                    max_chars=MAX_NOTE_LEN,
                    context=f"{col_path.name}:{idx} note",
                )
            except ValueError as err:
                errors.append(f"Layer 1: {err}")
            try:
                common.validate_ascii_graphic_key(
                    key,
                    max_len=common.MAX_KEY_LEN,
                    forbid_angle=True,
                    context=f"{col_path.name}:{idx}",
                )
            except ValueError as err:
                errors.append(f"Layer 2: {err}")
            if key in seen_keys:
                errors.append(f"Layer 2: {col_path.name}:{idx}: duplicate title_id_or_key {key!r}")
            seen_keys.add(key)

            if rank == "HM":
                seen_hm = True
            else:
                if seen_hm:
                    errors.append(
                        f"Layer 2: {col_path.name}:{idx}: HM entries must appear after ranked entries (saw {rank!r})"
                    )
                try:
                    num = common.parse_canon_uint(
                        rank,
                        min_val=1,
                        max_val=common.MAX_ENTRIES_PER_COLLECTION,
                        context=f"{col_path.name}:{idx} slot_rank",
                    )
                    ranked_slots.append(num)
                except ValueError:
                    errors.append(f"Layer 2: {col_path.name}:{idx}: invalid slot_rank {rank!r}")
            col_pairs.append((rank, key))

        expected_slots = list(range(1, expected_count + 1))
        if sorted(ranked_slots) != expected_slots:
            errors.append(
                f"Layer 2: {col_path.name}: ranked slots {sorted(ranked_slots)} "
                f"do not match exact 1..{expected_count}"
            )

        # Layer 3: catalog resolution for every entry.
        if platform not in catalog_cache:
            catalog_cache[platform] = _load_platform_catalog(platform, games_tsv, retro_dir)
        known_keys = catalog_cache[platform]
        if known_keys is None:
            errors.append(f"Layer 3: no catalog table loaded for platform {platform!r}")
        else:
            for idx, row in enumerate(col_rows, start=2):
                key = row["title_id_or_key"]
                if key not in known_keys:
                    errors.append(
                        f"Layer 3: {col_path.name}:{idx}: key {key!r} does not exist in {platform} catalog"
                    )

        # Layer 2 (1-to-1 audit match), Layer 4 (fake-out denylist), Layer 5 (proof + two-pass sign-off).
        aud_pairs: list[tuple[str, str]] = []
        inline_fakeouts: set[str] = set()
        for idx, arow in enumerate(aud_rows, start=2):
            ctx = f"{aud_path.name}:{idx}"
            if arow["collection_id"] != cid:
                errors.append(f"Layer 2: {ctx}: collection_id {arow['collection_id']!r} != {cid!r}")
            if arow["platform"] != platform:
                errors.append(f"Layer 2: {ctx}: platform {arow['platform']!r} != {platform!r}")
            aud_pairs.append((arow["slot_rank"], arow["title_id_or_key"]))

            inline_fakeouts |= _parse_fakeouts_field(arow["fakeouts_excluded"], ctx, errors)

            reveal_ts = arow["reveal_ts"]
            recap = arow["recap_confirmed"]
            rev1 = arow["reviewer_1"]
            rev2 = arow["reviewer_2"]
            if not TIMESTAMP_RE.match(reveal_ts):
                errors.append(f"Layer 5: {ctx}: invalid or empty reveal_ts {reveal_ts!r}")
            if recap != "yes":
                errors.append(f"Layer 5: {ctx}: recap_confirmed must be 'yes', got {recap!r}")
            if not REVIEWER_RE.match(rev1):
                errors.append(f"Layer 5: {ctx}: invalid or empty reviewer_1 {rev1!r}")
            if not REVIEWER_RE.match(rev2):
                errors.append(f"Layer 5: {ctx}: invalid or empty reviewer_2 {rev2!r}")
            if rev1 and rev2 and rev1 == rev2:
                errors.append(f"Layer 5: {ctx}: reviewer_1 and reviewer_2 must be distinct ({rev1!r})")

        if sorted(col_pairs) != sorted(aud_pairs):
            errors.append(f"Layer 2: {aud_path.name}: audit entries do not match {col_path.name} 1-to-1")

        # Layer 4: strict disjointness against inline AND master fake-out denylists.
        forbidden = (
            inline_fakeouts
            | by_collection_deny.get(cid, set())
            | by_source_deny.get((source_url, platform), set())
        )
        leaked = sorted(seen_keys & forbidden)
        if leaked:
            errors.append(
                f"Layer 4: {col_path.name}: excluded fake-out key(s) leaked into collection: {', '.join(leaked)}"
            )

        validated.append((meta, _sort_entries(col_rows)))

    if errors:
        raise ValidationError(errors)
    return validated


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Validate curated collections against the five-layer fake-out audit.")
    parser.add_argument("--collections-dir", type=Path, required=True, help="Directory with catalog.tsv and <id>.tsv")
    parser.add_argument("--audit-dir", type=Path, required=True, help="Directory with <id>.audit.tsv and excluded_fakeouts.tsv")
    parser.add_argument("--games-tsv", type=Path, help="Path to 3ds-games-info games.tsv")
    parser.add_argument("--retro-dir", type=Path, help="Directory containing retro-games-info <platform>.tsv[.gz] tables")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    validated = validate_all(
        args.collections_dir,
        args.audit_dir,
        games_tsv=args.games_tsv,
        retro_dir=args.retro_dir,
    )
    total_entries = sum(len(entries) for _, entries in validated)
    print(f"ok: {len(validated)} collections, {total_entries} verified entries")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ValidationError as err:
        for line in err.errors:
            print(f"error: {line}", file=sys.stderr)
        raise SystemExit(1) from None
