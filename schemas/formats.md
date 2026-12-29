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

## 5. Master signed manifest v1 (`store.index.tsv`, frozen)

A small sorted 7-column UTF-8 TSV document intended for Ed25519 signing (`store.index.tsv.sig`), kept strictly frozen at `schema_version=1` for backward compatibility with older clients:

```tsv
kind	key	sha256	raw_bytes	packed_bytes	count	extra
```

Row order:

1. `meta` rows in fixed key order: `schema_version` (`1`), `signed_at` (`SOURCE_DATE_EPOCH` integer UTC seconds), and `3dsdb_commit` (40-hex commit SHA with URL template in `extra`).
2. `desc` rows sorted by platform key (`3ds`, `dsi`, `nds`, ...): `sha256` is the SHA-256 of `desc/<sys>/manifest.tsv`, `raw_bytes` and `packed_bytes` are the 256-shard sums, `count` is total indexed keys, and `extra` records `shards=256;max_raw=<n>;max_z=<n>;with_desc=<n>;with_shots=<n>`.
3. `shots` rows sorted by platform key: `sha256` is the SHA-256 of the unpacked `.tsv`, `extra` records `packed_sha256=<hex>;path=shots/<sys>.shots.tsv.gz`.
4. `collections` row (`key=all`) when `collections.tsv.gz` exists: `sha256` is the SHA-256 of unpacked `collections.tsv`, `count` is the collection count, and `extra` records `entries=<n>;packed_sha256=<hex>;path=collections.tsv.gz`.
5. `ranks` rows sorted by platform key when legacy `ranks/<sys>.ranks.tsv.gz` files exist: `sha256` is the SHA-256 of the unpacked `.tsv`, `extra` records `packed_sha256=<hex>;path=ranks/<sys>.ranks.tsv.gz`.

## 6. Solid description pack (`desc/<sys>.kgbd`, `KGBD1-Z32`, v2)

Each supported platform emits a single deterministic little-endian binary pack `desc/<sys>.kgbd` (`<= 8 MiB`) that globally deduplicates descriptions across all 256 shards and compresses them into `<= 32 KiB` RFC 1950 zlib level-9 blocks for fast single-file caching and O(log N) lookup on Nintendo 3DS.

### 6.1 Binary layout

1. **Header (`32 B`, little-endian)**: `magic` (`b"KGBD1Z32"`, `0..8`), `flags: u16 = 0` (`8..10`), `entry_size: u16 = 20` (`10..12`), `entry_count: u32` (`12..16`, `<= 65536`), `block_count: u32` (`16..20`, `<= 4096`), `block_table_off: u32 = 32 + entry_count * 20` (`20..24`), `data_off: u32 = block_table_off + block_count * 16` (`24..28`), `header_crc32: u32` IEEE CRC32 of bytes `0..28` (`28..32`).
2. **Sorted Key Index (`entry_count * 20 B`, little-endian)** sorted strictly ascending by `(key_hash, key_crc32)`: `key_hash: u64` (`0..8`, big-endian `u64` of `SHA-256(uppercase_key)[0..8]` stored LE), `block_idx: u16` (`8..10`, `0xFFFF` if shots-only without a record), `block_off: u16` (`10..12`, byte offset inside inflated `<= 32 KiB` block), `rec_len: u16` (`12..14`, `<= 4112`, `0` if `block_idx == 0xFFFF`), `shot_folder: u8` (`14..15`, `0`=none, `1..=7` matching `ShotFolder as u8 + 1`: `1=base`, `2=digital-demos`, `3=dsiware`, `4=kiosk-demos`, `5=region-free`, `6=unknown-other`, `7=virtual-console`), `shot_count: u8` (`15..16`, `0..=7`), `key_crc32: u32` (`16..20`, IEEE CRC32 of `uppercase_key`).
3. **Block Directory (`block_count * 16 B`, little-endian)**: `file_off: u32` (absolute byte offset `>= data_off`), `z_len: u32` (`6..=32768`), `raw_len: u32` (`1..=32768`), `raw_crc32: u32` (IEEE CRC32 of inflated block).
4. **Compressed Blocks**: contiguous RFC 1950 zlib level-9 blocks (`<= 32768 B` compressed and `<= 32768 B` inflated) starting at `data_off` and ending at EOF with zero trailing bytes. Each record slice at `[block_off..block_off + rec_len]` begins with `source: u8` (`0=other`, `1=3dsdb`, `2=gametdb`, `3=wikipedia`), `lang: [u8; 2]` (lowercase ISO-639-1 ASCII or `\0\0`), `rec_flags: u8` (bit `0` = followed by 8-byte LE `shot_title_id: u64`), optional 8-byte LE `shot_title_id`, and plain UTF-8 LF-paragraph text (`<= 4096 B`).

## 7. Multi-signal ranks v2 (`ranks/v2/<sys>.ranks.tsv.gz`)

Deterministic gzip (`mtime=0`, level 9, `<= 256 KiB` packed, `<= 1 MiB` inflated, `<= 32768` rows) of a sorted 11-column UTF-8 TSV table built exclusively from legal public signals (official Investor Relations disclosures, RetroAchievements tables, curated collections/moods, and optional Wikimedia REST API pageviews):

```tsv
game_key	pop_rank	pop_score	sales_k	wiki_views_30d	ra_players	ra_achievements	ra_points	ra_ratio_x100	signal_src	badges_mask
```

Column semantics:

| Column | Type and bounds | Meaning |
| --- | --- | --- |
| `game_key` | ASCII graphic (`1..=64`) | Primary catalog key sorted strictly ascending |
| `pop_rank` | Optional `u32` (`>= 1`) | Dense 1-based platform popularity rank |
| `pop_score` | Optional `u16` (`0..=10000`) | Composite popularity score from open legal signals |
| `sales_k` | Optional `u32` (`>= 1`) | Official public IR shipments/sales in thousands |
| `wiki_views_30d` | Optional `u32` (`>= 1`) | Optional 30-day Wikimedia pageviews (CC0) |
| `ra_players` | Optional `u32` | RetroAchievements player count |
| `ra_achievements` | Optional `u16` | RetroAchievements achievement count |
| `ra_points` | Optional `u32` | RetroAchievements total points |
| `ra_ratio_x100` | Optional `u32` | RetroAchievements difficulty ratio scaled by 100 |
| `signal_src` | `u8` bitmask (`0..=255`) | Bit `0`=IR sales, `1`=Wikimedia, `2`=RetroAchievements, `3`=curated collection, `4`=catalog/mood |
| `badges_mask` | `u32` bitmask | Bit `0`=1M+ seller, `1`=5M+ blockbuster, `2`=top-25 popular, `3`=has RA achievements, `4`=hardcore challenge, `5`=hidden gem, `6`=multiplayer, `7`=New 3DS |

## 8. Discovery Hub manifest (`discovery.hub.tsv.gz`, `kgb-hub\t1`)

Deterministic gzip (`mtime=0`, level 9, `<= 96 KiB` packed, `<= 384 KiB` / `393216 B` inflated) providing preloaded cross-platform shelves and notable title cards across all 26 Store platforms with hard parser bounds (`MAX_HUB_SHELVES=32`, `MAX_HUB_SHELF_ITEMS=500`, `MAX_HUB_GAMES=1500`, `MAX_HUB_ROWS=4096`, `MAX_BLURB_BYTES=64`):

1. Header line (line 1): `kgb-hub\t1`
2. Shelf rows (`S`, 8 columns, `<= 32` rows): `S\t<shelf_id>\t<kind>\t<title>\t<subtitle>\t<platform_filter>\t<mood_mask>\t<item_count>` where `kind` is one of `spotlight`, `bestsellers`, `top_ra`, `mood`, `era`, `collection`, or `hidden_gems`, `platform_filter` is empty or a platform slug matched by every member `G` row, `mood_mask` is a canonical decimal `u32`, and `item_count` is a canonical `u16` (`1..=500`) matching the exact `R` count for `shelf_id`.
3. Game rows (`G`, 14 columns, `<= 1500` rows, dense `idx` `0..M-1`): `G\t<idx>\t<platform>\t<key>\t<name>\t<year>\t<publisher>\t<genres>\t<sales_k>\t<ra_players>\t<ra_ach>\t<badges_mask>\t<mood_mask>\t<icon_hash_hex>` where `genres` is pipe-delimited canonical slugs strictly drawn from the 21 supported genres (`action`, `adventure`, `arcade`, `board`, `communication`, `education`, `fighting`, `lifestyle`, `multiplayer`, `music`, `party`, `platformer`, `puzzle`, `racing`, `rpg`, `shooter`, `simulation`, `sports`, `strategy`, `training`, `utility`) and `icon_hash_hex` is empty or 16 lowercase hex chars of `SHA-256(key.trim().upper())[0..8]`.
4. Ranked membership rows (`R`, 5 columns, `<= 4096` rows): `R\t<shelf_id>\t<slot_rank>\t<game_idx>\t<blurb>` with contiguous `slot_rank` `1..=item_count` (`<= 500`), zero duplicate `game_idx` per shelf, and concise factual `blurb` (`<= 64` UTF-8 bytes).

Mood bitmask (`mood_mask`) definitions: bit `0`=`cozy`, `1`=`epic_story`, `2`=`quick_burst`, `3`=`high_skill`, `4`=`co_op_party`, `5`=`explore`, `6`=`tactics`, `7`=`speed`, `8`=`spooky`, `9`=`retro_icon`, `10`=`portable_gem`, `11`=`creative`.

## 9. Master signed manifest v2 (`store.index.v2.tsv`)

An additive 7-column UTF-8 TSV document (`schema_version=2`, signed as `store.index.v2.tsv.sig`) emitted alongside frozen v1 `store.index.tsv` so newer clients can verify v2 artifacts without affecting v1 readers:

1. `meta` rows in fixed key order: `schema_version` (`2`), `signed_at`, `3dsdb_commit`.
2. `desc` rows sorted by platform key (identical to v1 `desc/<sys>/manifest.tsv`).
3. `desc_pack` rows sorted by platform key: `sha256` is the SHA-256 of `desc/<sys>.kgbd`, `raw_bytes` is total inflated block bytes, `packed_bytes` is `.kgbd` file size (`<= 8 MiB`), `count` is `entry_count` (`<= 65536`), and `extra` records `format=kgbd1z32;blocks=<n>;max_block_z=<n>;with_desc=<n>;with_shots=<n>;path=desc/<sys>.kgbd` (`blocks <= 4096`, `max_block_z <= 32768`).
4. `shots` rows sorted by platform key (identical to v1).
5. `collections` row (`key=all`, identical to v1).
6. `hub` row (`key=all`) when `discovery.hub.tsv.gz` exists: `sha256` is the SHA-256 of unpacked `discovery.hub.tsv`, `count` is the `G` game count, and `extra` records `shelves=<n>;rows=<n>;packed_sha256=<hex>;path=discovery.hub.tsv.gz`.
7. `ranks` rows sorted by platform key for `ranks/v2/<sys>.ranks.tsv.gz`: `sha256` is the SHA-256 of the unpacked `.tsv`, and `extra` records `schema=2;packed_sha256=<hex>;path=ranks/v2/<sys>.ranks.tsv.gz`.
