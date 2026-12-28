# Five-Layer Fake-Out Audit Logs

Every verified collection `collections/<id>.tsv` requires a matching audit table `audit/<id>.audit.tsv` proving that comedic fake-outs were verified and excluded before packing `collections.tsv.gz`. Audit files stay in the repository for review and CI enforcement and are never downloaded by consoles.

## `<collection_id>.audit.tsv`

Exact required header (9 tab-separated columns):

```tsv
collection_id	platform	slot_rank	title_id_or_key	reveal_ts	recap_confirmed	fakeouts_excluded	reviewer_1	reviewer_2
```

| Column | Constraint |
| --- | --- |
| `collection_id` | Must match the collection `id` in `collections/catalog.tsv` |
| `platform` | Must match the collection `platform` in `collections/catalog.tsv` |
| `slot_rank` | Must match the exact `slot_rank` (`1..N` or `HM`) in `collections/<id>.tsv` |
| `title_id_or_key` | Must match the exact canonical game key in `collections/<id>.tsv` |
| `reveal_ts` | Non-empty `MM:SS` or `HH:MM:SS` timestamp where the final settled entry is revealed and discussed |
| `recap_confirmed` | Must be `yes` (confirmed against final recap or full slot conclusion) |
| `fakeouts_excluded` | Empty if no decoy appeared in that slot, or semicolon-separated `<key>@<MM:SS>[<reason>]` records for every excluded decoy |
| `reviewer_1` | Non-empty pass-1 reviewer identifier |
| `reviewer_2` | Non-empty pass-2 reviewer identifier distinct from `reviewer_1` |

## `excluded_fakeouts.tsv`

Master fake-out denylist across all audited sources, with exact header:

```tsv
collection_id	source_url	platform	fakeout_key	fakeout_name	slot_rank	fakeout_ts	reason
```

Validation rejects any collection containing a `title_id_or_key` that appears in either its own `fakeouts_excluded` audit column or in `excluded_fakeouts.tsv` for the same `collection_id` or `(source_url, platform)`.
