# Curated Collections Source Schema

Verified curated collections live in this directory. Automated draft scripts must write only to ignored `staging/` directories and never modify files here directly.

## `catalog.tsv`

One row per verified collection, sorted ascending by `id`, with exact header:

```tsv
id	platform	category	title	creator	source_url	expected_count	status
```

| Column | Constraint |
| --- | --- |
| `id` | Unique lowercase slug matching `^[a-z0-9][a-z0-9-]{1,62}$` |
| `platform` | Catalog platform key (`3ds`, `nds`, `dsi`, `gba`, `gb`, `gbc`, `nes`, `snes`, `md`, `sms`, `gg`, `pce`, `psx`, `fbneo`, `mame2003`, `mame2000`, `fds`, `vb`, `ngp`, `ngpc`, `ws`, `wsc`, `lynx`, `a2600`, `a7800`, `pokemini`, `sg1000`, `coleco`, `msx`, `msx2`, `intv`, `32x`) |
| `category` | One of `top_rated`, `popular`, `graphics`, `hardest`, `hidden_gems`, `achievements`, `creator_picks` |
| `title` | Concise display title (1 to 64 characters, no tabs or newlines) |
| `creator` | Creator or source attribution name (1 to 64 characters) |
| `source_url` | Attribution URL starting with `https://` |
| `expected_count` | Positive integer `N` equal to the exact number of ranked slots `1..N` |
| `status` | Must be `verified` in committed `collections/catalog.tsv` |

## `<id>.tsv`

One file per row in `catalog.tsv`, with exact header:

```tsv
slot_rank	title_id_or_key	note
```

- Ranked entries use exact integer ranks `1..expected_count` in ascending order with zero gaps and zero duplicates.
- Optional honorable mentions use `slot_rank=HM` after ranked entries and do not count toward `expected_count`.
- Every `title_id_or_key` must be unique within the collection and must exist in the platform catalog table.
- `note` is an optional original factual note of at most 120 characters; never copy verbatim creator commentary.
