# Data Format Specifications

This document specifies every binary and TSV artifact emitted by `kgb-store-extras` so clients (including constrained embedded Rust readers on Nintendo 3DS) can parse every file with bounded memory, deterministic hashing, and zero panics.

## 1. On-demand 256-shard descriptions (`desc/<sys>/<00..ff>.z`)

Each supported platform (`3ds`, `nds`, `dsi`) emits a complete set of 256 RFC 1950 zlib-compressed files named `00.z` through `ff.z` (lowercase hexadecimal). Every file is always emitted so lookups always receive HTTP `200 OK` rather than relying on `404` or HTTP `206` byte ranges.

### 1.1 Deterministic shard bucket key

Clients compute the shard filename directly from the platform's core catalog row without any hardcoded exception list:

| Platform | Catalog input fields | `shard_key` rule | Shard filename |
| --- | --- | --- | --- |
| `3ds` | `title` (16-hex Title ID) and `product` (`XXX-Y-ZZZZ`) | Split `product` on `-`; if 3 parts, `parts[1] != "H"`, `len(parts[2]) == 4`, and `parts[2][:3]` is ASCII alphanumeric, use `parts[2][:3].upper()`; otherwise use `title.upper()` | `format!("{:02x}.z", crc32(shard_key.as_bytes()) & 0xFF)` |
| `nds` | `code` (4-char uppercase serial) | If `len(code) == 4` and `code[:3]` is ASCII alphanumeric, use `code[:3].upper()`; otherwise use `code.upper()` | `format!("{:02x}.z", crc32(shard_key.as_bytes()) & 0xFF)` |
| `dsi` | `code` (4-char uppercase serial) | If `len(code) == 4` and `code[:3]` is ASCII alphanumeric, use `code[:3].upper()`; otherwise use `code.upper()` | `format!("{:02x}.z", crc32(shard_key.as_bytes()) & 0xFF)` |

Because regional copies sharing a 3-letter stem hash to the same shard, they co-locate inside one shard and share a single deduplicated text entry while retaining exact per-title screenshot pointers.

### 1.2 Inflated shard payload (`v1`)

Decompressing a `.z` file with zlib produces a UTF-8 TSV document with LF (`\n`) line endings and hard size bounds:

| Limit constant | Value | Enforcement |
| --- | --- | --- |
| `MAX_SHARD_RAW_BYTES` | `32768` bytes (32 KiB) | Builder fails if exceeded; client passes this as `miniz_oxide` inflate cap |
| `MAX_SHARD_COMPRESSED_BYTES` | `16384` bytes (16 KiB) | Builder fails if exceeded; client enforces as HTTP body cap |
| `MAX_TEXT_BYTES` | `4096` bytes (4 KiB) | Builder truncates or rejects oversized descriptions before packing |
| `MAX_SHOTS` | `7` screenshots | Matches upstream `3dsdb` numbered `screenshot_1.jpg`..`screenshot_7.jpg` |

Line order inside each inflated shard:

1. Header line (required, line 1): `kgb-desc\t1\t<platform>`
2. Index lines (`I`, zero or more, sorted strictly ascending by `key`, placed before `T` lines so clients can stop early on lookup miss): `I\t<key>\t<text_idx>\t<shot_folder>\t<shot_count>\t<shot_id>`
3. Text pool lines (`T`, zero or more, sorted strictly ascending by `text_idx` `0..M-1`): `T\t<text_idx>\t<source>\t<lang>\t<escaped_text>`

Column semantics:

| Record | Column | Format and meaning |
| --- | --- | --- |
| `I` | `key` | Exact platform key: 16-hex uppercase Title ID for `3ds`, or 4-char uppercase serial code for `nds` and `dsi` |
| `I` | `text_idx` | Base-10 integer referencing `T\t<text_idx>`, or empty string when the entry carries screenshots without a description |
| `I` | `shot_folder` | Short `3dsdb` folder leaf (`base`, `digital-demos`, `dsiware`, `kiosk-demos`, `region-free`, `unknown-other`, `virtual-console`), or empty string when no `3dsdb` screenshots exist |
| `I` | `shot_count` | Base-10 integer `1`..`7` when `shot_folder` is non-empty, or empty string when no screenshots exist |
| `I` | `shot_id` | Empty string when the upstream screenshot directory matches `key` (always empty for `3ds`), or the 16-hex Title ID when `key` is a 4-char serial (used by `dsi` to point directly at `3dsdb` DSiWare screenshots) |
| `T` | `text_idx` | Zero-based dense integer index `0`, `1`, ... |
| `T` | `source` | Upstream source identifier: `3dsdb`, `gametdb`, or `wikipedia` |
| `T` | `lang` | Lowercase ISO-639-1 language code (`en`, `ja`, `fr`, `de`, `es`, `it`, `nl`, `pt`, `ko`, `zh`, `ru`, `fi`, `sv`, `no`, `da`) or empty string if undetermined |
| `T` | `escaped_text` | Plain UTF-8 text with `\` escaped as `\\`, newline escaped as `\n`, and tab escaped as `\t` |

Screenshot URL reconstruction from an `I` record (using `3dsdb_commit` from `store.index.tsv`): set `target_id = shot_id if shot_id != "" else key`, then for `n` in `1..=shot_count` fetch `https://raw.githubusercontent.com/ghost-land/3dsdb/{commit}/db/3ds/{shot_folder}/{target_id}/screenshots/screenshot_{n}.jpg`.

### 1.3 Per-platform shard manifest (`desc/<sys>/manifest.tsv`)

Each platform directory includes a 256-row manifest pinning every shard (`00`..`ff` in ascending hex order):

```tsv
shard	raw_bytes	z_bytes	keys	texts	sha256
00	12480	5412	28	16	<64-hex-sha256-of-00.z>
```

`store.index.tsv` pins the SHA-256 of `desc/<sys>/manifest.tsv`, forming a compact two-level integrity tree over all 256 shards without bloating the preloaded master manifest.

## 2. Compact screenshot pointer tables (`shots/<sys>.shots.tsv.gz`)

Optional gzip-compressed (`mtime=0`, level 9) sorted tables enabling instant screenshot availability checks on game lists without fetching a shard first.

- `shots/3ds.shots.tsv.gz`: header `title\tfolder\tcount`, sorted ascending by `title` (16-hex Title ID).
- `shots/dsi.shots.tsv.gz`: header `code\tfolder\tcount\ttitle`, sorted ascending by `code` (4-char DSi serial), linking to `3dsdb` DSiWare screenshots.

## 3. Curated collections (`collections.tsv.gz`)

Deterministic gzip (`mtime=0`, level 9) of a UTF-8 TSV document emitted only after all five audit layers pass:

1. Header line (line 1): `kgb-collections\t1`
2. Collection rows (`C`, sorted ascending by `id`): `C\t<id>\t<platform>\t<category>\t<title>\t<creator>\t<source_url>\t<expected_count>`
3. Membership rows (`M`, sorted by `collection_id`, then numeric `slot_rank` `1..N`, then `HM` rows sorted by `title_id_or_key`): `M\t<collection_id>\t<slot_rank>\t<title_id_or_key>\t<note>`

## 4. Optional per-platform ranks sidecar (`ranks/<sys>.ranks.tsv.gz`)

When present, each platform ranks sidecar is deterministic gzip (`mtime=0`, level 9) of a sorted UTF-8 TSV table with header:

```tsv
game_key	pop_rank	critic_score	ra_players	ra_achievements	ra_points	ra_ratio_x100	badges_mask
```

## 5. Master signed manifest (`store.index.tsv`)

A small sorted 7-column UTF-8 TSV document intended for Ed25519 signing (`store.index.tsv.sig`):

```tsv
kind	key	sha256	raw_bytes	packed_bytes	count	extra
```

Row order:

1. `meta` rows in fixed key order: `schema_version` (`1`), `signed_at` (`SOURCE_DATE_EPOCH` integer UTC seconds), and `3dsdb_commit` (40-hex commit SHA with URL template in `extra`).
2. `desc` rows sorted by platform key (`3ds`, `dsi`, `nds`, ...): `sha256` is the SHA-256 of `desc/<sys>/manifest.tsv`, `raw_bytes` and `packed_bytes` are the 256-shard sums, `count` is total indexed keys, and `extra` records `shards=256;max_raw=<n>;max_z=<n>;with_desc=<n>;with_shots=<n>`.
3. `shots` rows sorted by platform key: `sha256` is the SHA-256 of the unpacked `.tsv`, `extra` records `packed_sha256=<hex>;path=shots/<sys>.shots.tsv.gz`.
4. `collections` row (`key=all`) when `collections.tsv.gz` exists: `sha256` is the SHA-256 of unpacked `collections.tsv`, `count` is the collection count, and `extra` records `entries=<n>;packed_sha256=<hex>;path=collections.tsv.gz`.
5. `ranks` rows sorted by platform key when `ranks/<sys>.ranks.tsv.gz` files exist: `sha256` is the SHA-256 of the unpacked `.tsv`, `extra` records `packed_sha256=<hex>;path=ranks/<sys>.ranks.tsv.gz`.
