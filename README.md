# kgb-store-extras

On-demand game descriptions, screenshot pointer manifests, curated discovery collections, and signed store index tooling for KGB. Everything here is metadata and build tooling only; no ROMs, CIAs, BIOS files, keys, or mirrored copyrighted artwork are included.

## Repository layout

| Path | Holds |
| --- | --- |
| [`scripts/common.py`](scripts/common.py) | Shared deterministic zlib/gzip, CRC32 sharding, SHA-256, and TSV escaping helpers |
| [`scripts/v2_common.py`](scripts/v2_common.py) | Shared v2 constants, `KGBD1-Z32` pack verification, ranks v2, and Discovery Hub validators |
| [`scripts/catalog_match.py`](scripts/catalog_match.py) | Read-only catalog loader and seed-table title/stem matching helpers |
| [`scripts/prepare_3dsdb.py`](scripts/prepare_3dsdb.py) | Deterministic converter turning a sparse `ghost-land/3dsdb` checkout and `games.tsv` into `games.json` and `media-manifest.json` |
| [`scripts/build_shards.py`](scripts/build_shards.py) | Deterministic 256-shard description and screenshot pointer builder for `3ds`, `nds`, and `dsi` |
| [`scripts/build_desc_pack.py`](scripts/build_desc_pack.py) | Deterministic `KGBD1-Z32` solid description pack builder emitting `desc/<sys>.kgbd` with round-trip verification |
| [`scripts/build_ranks_v2.py`](scripts/build_ranks_v2.py) | Multi-signal v2 ranks builder emitting `ranks/v2/<sys>.ranks.tsv.gz` from legal public signals |
| [`scripts/build_hub.py`](scripts/build_hub.py) | Deterministic Discovery Hub builder emitting `discovery.hub.tsv.gz` (`kgb-hub\t1`, `<= 96 KiB`) |
| [`scripts/validate_collections.py`](scripts/validate_collections.py) | Five-layer fake-out audit validator for curated collections |
| [`scripts/build_collections.py`](scripts/build_collections.py) | Validated curated collections packer emitting deterministic `collections.tsv.gz` |
| [`scripts/build_index.py`](scripts/build_index.py) | Deterministic dual manifest builder emitting frozen v1 `store.index.tsv` and additive v2 `store.index.v2.tsv` |
| [`data/`](data/) | Curated legal public Investor Relations sales (`sales_ir.tsv`) and mood/blurb seed tables (`mood_tags.tsv`) |
| [`schemas/formats.md`](schemas/formats.md) | Byte-level and TSV specifications for shards, screenshot pointers, collections, ranks, and `store.index.tsv` |
| [`collections/`](collections/) | Verified curated collection definitions (`catalog.tsv` and `<id>.tsv`) |
| [`audit/`](audit/) | Mandatory fake-out verification logs (`<id>.audit.tsv` and `excluded_fakeouts.tsv`) |
| [`tests/`](tests/) | Automated unit, integration, determinism, malformed-input, fake-out rejection, and hygiene checks |
| [`.github/workflows/update.yml`](.github/workflows/update.yml) | Hardened weekly and manual workflow that builds, signs, verifies, and publishes store artifacts |

## Generated artifacts and schemas

Full byte-level specifications live in [`schemas/formats.md`](schemas/formats.md). Each published output is deterministic across runs when given the same inputs and `SOURCE_DATE_EPOCH`.

| Artifact | Purpose | Preload policy |
| --- | --- | --- |
| `store.index.tsv` + `store.index.tsv.sig` | Frozen Ed25519-signed v1 master manifest (`schema_version=1`) kept 100% compatible with older clients | Preloaded (~1 KB) |
| `store.index.v2.tsv` + `store.index.v2.tsv.sig` | Additive Ed25519-signed v2 master manifest (`schema_version=2`) pinning solid `.kgbd` packs, `discovery.hub.tsv.gz`, and `ranks/v2/` | Preloaded (~8 KB) |
| `desc/<sys>/<00..ff>.z` | 256 zlib-compressed on-demand shards per platform (`3ds`, `nds`, `dsi`) with deduplicated descriptions and per-title screenshot pointers | On-demand (~5–6 KB per Details open; 0 bytes preloaded) |
| `desc/<sys>.kgbd` | Single deterministic `KGBD1-Z32` solid description pack per platform with globally deduplicated <= 32 KiB zlib blocks | Optional single-file cache (~0.2–1.2 MiB) |
| `desc/<sys>/manifest.tsv` | 256-row per-shard integrity manifest (`raw_bytes`, `z_bytes`, `keys`, `texts`, `sha256`) pinned by `store.index.tsv` | Verification manifest |
| `shots/<sys>.shots.tsv.gz` | Compact gzipped table of verified `3dsdb` screenshot folders and counts (`3ds` and `dsi`) | Optional lightweight preload (~18 KB gzipped for 3DS) |
| `collections.tsv.gz` | Compact gzipped curated shelves across platforms (`C` headers and `M` ranked memberships) | Preloaded (~10 KB gzipped) |
| `discovery.hub.tsv.gz` | Preloaded cross-platform Discovery Hub (`kgb-hub\t1`, `S`/`G`/`R` sections, <= 96 KiB) spanning all 26 Store platforms | Preloaded (~44 KB gzipped) |
| `ranks/v2/<sys>.ranks.tsv.gz` | Lazy 11-column per-platform ranks table fusing legal IR sales, RetroAchievements metrics, curated tags, and optional Wikimedia pageviews | Lazy per platform (~1–26 KB gzipped) |

## Five-layer fake-out audit protocol

Creator-derived rankings frequently open countdown slots with comedic fake-outs before revealing the real game. Every curated collection must pass all five layers enforced by [`scripts/validate_collections.py`](scripts/validate_collections.py) before [`scripts/build_collections.py`](scripts/build_collections.py) will pack `collections.tsv.gz`.

1. **Layer 1 — Staging isolation and registry hygiene**: Automated drafts belong only in ignored `staging/` directories; `collections/catalog.tsv` accepts only `status=verified` entries with valid categories, `https://` source URLs, creator attribution, and concise original notes (<= 120 chars).
2. **Layer 2 — Strict slot cardinality and key uniqueness**: Every ranked collection must contain exact slots `1..N` matching `expected_count` with zero gaps, zero duplicate ranks, zero duplicate game keys, and an exact 1-to-1 audit table match in `audit/<collection_id>.audit.tsv`.
3. **Layer 3 — Catalog resolution**: Every `title_id_or_key` must resolve against the platform's catalog table (`3ds-games-info` `games.tsv` or `retro-games-info` `<platform>.tsv`).
4. **Layer 4 — Fake-out denylist disjointness**: No collection entry may match any decoy listed in `audit/<collection_id>.audit.tsv`'s `fakeouts_excluded` column or in `audit/excluded_fakeouts.tsv` for the same collection or `(source_url, platform)`.
5. **Layer 5 — Reveal proof, two-pass sign-off, and deterministic gzip**: Every audit row requires a valid non-empty `reveal_ts`, `recap_confirmed=yes`, and two distinct reviewers (`reviewer_1 != reviewer_2`); packing writes deterministic gzip (`mtime=0`, level 9).

## Building and verifying locally

All tools accept explicit CLI paths and never rely on hardcoded directories or network access.

```sh
python3 -I -B scripts/build_shards.py \
  --out-dir out \
  --games-json path/to/games.json \
  --media-manifest path/to/media-manifest.json \
  --games-tsv path/to/3ds-games-info/games.tsv \
  --gametdb-3ds path/to/3dstdb.xml \
  --gametdb-ds path/to/dstdb.xml \
  --nds-tsv path/to/retro-games-info/tables/nds.tsv \
  --dsi-tsv path/to/retro-games-info/tables/dsi.tsv

python3 -I -B scripts/build_desc_pack.py \
  --desc-dir out/desc

python3 -I -B scripts/build_collections.py \
  --collections-dir collections \
  --audit-dir audit \
  --games-tsv path/to/3ds-games-info/games.tsv \
  --retro-dir path/to/retro-games-info/tables \
  --out out/collections.tsv.gz

python3 -I -B scripts/build_ranks_v2.py \
  --games-tsv path/to/3ds-games-info/games.tsv \
  --retro-dir path/to/retro-games-info/tables \
  --sales-ir data/sales_ir.tsv \
  --mood-tags data/mood_tags.tsv \
  --collections-dir collections \
  --out-dir out/ranks/v2

python3 -I -B scripts/build_hub.py \
  --games-tsv path/to/3ds-games-info/games.tsv \
  --retro-dir path/to/retro-games-info/tables \
  --ranks-v2-dir out/ranks/v2 \
  --mood-tags data/mood_tags.tsv \
  --out out/discovery.hub.tsv.gz

SOURCE_DATE_EPOCH=1700000000 python3 -I -B scripts/build_index.py \
  --data-dir out \
  --3dsdb-commit 657f94d9c57ffab3fd653d11ac0364120f9ddb35 \
  --out out/store.index.tsv \
  --out-v2 out/store.index.v2.tsv
```

When signed at publish time with an Ed25519 key matching `store.pub`, clients verify `store.index.tsv` and `store.index.v2.tsv` with OpenSSL 3+ or `ed25519-compact`:

```sh
openssl pkeyutl -verify -pubin -inkey store.pub -rawin -in store.index.tsv -sigfile store.index.tsv.sig
openssl pkeyutl -verify -pubin -inkey store.pub -rawin -in store.index.v2.tsv -sigfile store.index.v2.tsv.sig
```

Run the offline automated test suite and linter:

```sh
bash tests/run.sh
```

## Automated updates and signing

The [`.github/workflows/update.yml`](.github/workflows/update.yml) workflow runs weekly on schedule and can also be triggered manually via `workflow_dispatch`. Manual runs default to `publish=false` (dry-run mode), running `test` and `build` and uploading the generated bundle without requiring signing credentials; setting `publish=true` (or running on schedule) executes the full `test` -> `build` -> `sign` -> `publish` pipeline.

- **`test`**: Calls [`.github/workflows/test.yml`](.github/workflows/test.yml) to lint scripts and run the offline test suite.
- **`build`** (`contents: read`): Fetches `haritos90/3ds-games-info` and `haritos90/retro-games-info` (verifying pinned `table.pub` fingerprints, `index.tsv`, `ranks.index.tsv`, and all table/ranks hashes), a blobless sparse checkout of `ghost-land/3dsdb` (resolving its exact 40-hex commit SHA without downloading image blobs), and GameTDB `3dstdb.xml` / `dstdb.xml` over HTTPS with bounded zip extraction; builds `desc/` shards, `desc/<sys>.kgbd` solid packs, `shots/`, `collections.tsv.gz`, `ranks/v2/`, `discovery.hub.tsv.gz`, `store.index.tsv` (v1), and `store.index.v2.tsv` (v2); detects no-op builds (`changed=false`) to skip unnecessary signing; and uploads the artifact bundle.
- **`sign`** (`environment: release`, `contents: read`, `refs/heads/main` only): Sparse-checkouts only `/store.pub`, downloads both `store.index.tsv` and `store.index.v2.tsv`, validates their schemas, size/count bounds, and v1/v2 cross-manifest parity before accessing `STORE_SIGNING_KEY`, signs both atomically, verifies both 64-byte signatures against `store.pub`, and uploads `store.index.tsv.sig` and `store.index.v2.tsv.sig`.
- **`publish`** (`contents: write`, `refs/heads/main` only): Checks out with `persist-credentials: false`, verifies every v1 and v2 artifact under `out/` against the signed `store.index.tsv`, `store.index.v2.tsv`, 256-row shard manifests, and `KGBD1-Z32` pack headers before installing, stages updates and runs the offline test and validation suite without installing third-party packages, and pushes to `main` using an ephemeral per-command auth header only when artifacts changed.

To enable signing and publishing, commit the Ed25519 public key as `store.pub` at the repository root and configure the matching private PEM as the `STORE_SIGNING_KEY` secret in the repository's `release` environment.

## Credits and data attribution

- **3dsdb** (<https://github.com/ghost-land/3dsdb>, GPL-3.0) — Nintendo 3DS and DSiWare eShop descriptions and upstream screenshot paths (pinned by commit SHA; screenshots are fetched directly from upstream by clients rather than mirrored here).
- **GameTDB** (<https://www.gametdb.com>) — Nintendo DS, DSi, and supplemental 3DS synopses used with attribution; submit new entries and corrections upstream at GameTDB.
- **Wikipedia & Wikidata** (<https://www.wikipedia.org>, CC BY-SA 4.0; <https://www.wikidata.org>, CC0 1.0) — Optional retro game summaries (CC BY-SA 4.0) and open notability/pageviews signals (CC0).
- **RetroAchievements** (<https://retroachievements.org>) — Optional retro and DS/DSi player counts, achievement counts, points, and difficulty ratio metrics.
- **libretro-database & libretro-thumbnails** (<https://github.com/libretro/libretro-database>, CC BY-SA 4.0) — Retro platform keys and artwork naming conventions via `retro-games-info`.
- **Curated list creators** — Each curated collection stores only canonical game IDs, ranks, concise original factual notes, creator name, and source URL; no creator scripts or commentary text are copied verbatim.

Game titles, publisher names, and publisher blurbs belong to their respective owners and are used solely for title identification and informational display.

## License

Build, validation, and test scripts in this repository are licensed under the GNU General Public License v3.0 or later ([`LICENSE`](LICENSE)). Derived text data carries the license and attribution terms of its respective upstream sources listed above (including CC BY-SA 4.0 for Wikipedia-derived summaries and GameTDB attribution for GameTDB synopses).
