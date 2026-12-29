#!/usr/bin/env python3
"""Deterministic v2 per-platform ranks builder (`ranks/v2/<sys>.ranks.tsv.gz`).

Fuses legal public signals only: official Investor Relations million-seller
disclosures (`data/sales_ir.tsv`), curated mood/classic tags (`data/mood_tags.tsv`),
signed `retro-games-info` RetroAchievements tables (`*.ranks.tsv.gz`), verified
curated collections, and optional Wikimedia REST API 30-day pageviews.
"""

import argparse
import collections
import importlib.util
import json
import math
import sys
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
cm = _load_sibling("catalog_match")


@dataclass(frozen=True)
class RetroRaMetric:
    """Parsed RetroAchievements metrics from `retro-games-info/<sys>.ranks.tsv`."""

    players: int | None
    achievements: int
    points: int
    ratio_x100: int | None


def _parse_decimal_x100(text: str, *, context: str = "true_ratio") -> int | None:
    """Parse optional canonical non-negative decimal scaled by 100."""
    if not text:
        return None
    if "." in text:
        whole_s, frac_s = text.split(".", 1)
        if not frac_s or not frac_s.isascii() or not frac_s.isdigit():
            raise ValueError(f"{context}: invalid decimal {text!r}")
        if len(frac_s) == 1:
            frac = int(frac_s) * 10
        elif len(frac_s) == 2:
            frac = int(frac_s)
        else:
            raise ValueError(f"{context}: decimal precision > 2 digits in {text!r}")
    else:
        whole_s = text
        frac = 0
    whole = common.parse_canon_uint(whole_s, min_val=0, max_val=common.U32_MAX, context=context)
    scaled = whole * 100 + frac
    if scaled > common.U32_MAX:
        raise ValueError(f"{context}: scaled decimal overflows u32 in {text!r}")
    return scaled


def load_retro_ra_ranks(retro_dir: Path, platform: str) -> dict[str, RetroRaMetric]:
    """Load `<retro_dir>/<platform>.ranks.tsv.gz` (or `.ranks.tsv`) if present."""
    gz_path = retro_dir / f"{platform}.ranks.tsv.gz"
    tsv_path = retro_dir / f"{platform}.ranks.tsv"
    if gz_path.is_file():
        st = gz_path.stat()
        if st.st_size > common.MAX_RANKS_PACKED_BYTES:
            raise ValueError(f"{gz_path}: size {st.st_size} exceeds limit {common.MAX_RANKS_PACKED_BYTES}")
        raw = common.verify_gzip_stream(
            gz_path.read_bytes(),
            max_packed=common.MAX_RANKS_PACKED_BYTES,
            max_raw=common.MAX_RANKS_RAW_BYTES,
            context=str(gz_path),
        )
        src_ctx = str(gz_path)
    elif tsv_path.is_file():
        st = tsv_path.stat()
        if st.st_size > common.MAX_RANKS_RAW_BYTES:
            raise ValueError(f"{tsv_path}: size {st.st_size} exceeds limit {common.MAX_RANKS_RAW_BYTES}")
        raw = tsv_path.read_bytes()
        if len(raw) > common.MAX_RANKS_RAW_BYTES:
            raise ValueError(f"{tsv_path}: size {len(raw)} exceeds limit {common.MAX_RANKS_RAW_BYTES}")
        src_ctx = str(tsv_path)
    else:
        return {}

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as err:
        raise ValueError(f"{src_ctx}: invalid UTF-8: {err}") from None

    lines = common.split_lf_lines(text, context=src_ctx)
    if not lines:
        return {}
    header = lines[0].split("\t")
    if header != ["key", "ra_game_id", "players", "achievements", "points", "true_ratio", "hardcore_players"]:
        raise ValueError(f"{src_ctx}: unexpected header {header}")
    if len(lines) - 1 > common.MAX_RANKS_ROWS:
        raise ValueError(f"{src_ctx}: {len(lines) - 1} rows exceed limit {common.MAX_RANKS_ROWS}")

    out: dict[str, RetroRaMetric] = {}
    for lineno, line in enumerate(lines[1:], start=2):
        cols = line.split("\t")
        if len(cols) != 7:
            raise ValueError(f"{src_ctx}:{lineno}: expected 7 columns, got {len(cols)}")
        key, game_id_s, players_s, ach_s, pts_s, ratio_s, hc_s = cols
        common.validate_ascii_graphic_key(key, max_len=common.MAX_KEY_LEN, context=f"{src_ctx}:{lineno}")
        if key in out:
            raise ValueError(f"{src_ctx}:{lineno}: duplicate rank key {key!r}")
        common.parse_canon_uint(game_id_s, min_val=1, max_val=common.U32_MAX, context=f"{src_ctx}:{lineno} ra_game_id")
        players = v2.parse_opt_uint(players_s, min_val=0, max_val=common.U32_MAX, context=f"{src_ctx}:{lineno} players")
        ach = common.parse_canon_uint(ach_s, min_val=0, max_val=common.U16_MAX, context=f"{src_ctx}:{lineno} achievements")
        pts = common.parse_canon_uint(pts_s, min_val=0, max_val=common.U32_MAX, context=f"{src_ctx}:{lineno} points")
        ratio = _parse_decimal_x100(ratio_s, context=f"{src_ctx}:{lineno} true_ratio")
        v2.parse_opt_uint(hc_s, min_val=0, max_val=common.U32_MAX, context=f"{src_ctx}:{lineno} hardcore_players")
        out[key] = RetroRaMetric(players=players, achievements=ach, points=pts, ratio_x100=ratio)
    return out


def load_wiki_views(path: Path) -> dict[tuple[str, str], int]:
    """Load optional Wikimedia 30-day pageviews TSV (`platform\\tgame_key\\twiki_views_30d`)."""
    header, rows = common.read_tsv_dicts(path)
    if header != ["platform", "game_key", "wiki_views_30d"]:
        raise ValueError(f"{path}: unexpected wiki views header {header}")
    out: dict[tuple[str, str], int] = {}
    for idx, row in enumerate(rows, start=2):
        plat = row["platform"]
        common.validate_slug_ascii(plat, common.MAX_PLATFORM_LEN, context=f"{path}:{idx}")
        key = row["game_key"].strip()
        common.validate_ascii_graphic_key(key, context=f"{path}:{idx}")
        views = common.parse_canon_uint(row["wiki_views_30d"], min_val=1, max_val=common.U32_MAX, context=f"{path}:{idx}")
        out[(plat, key.upper())] = max(out.get((plat, key.upper()), 0), views)
    return out


def load_curated_keys(collections_dir: Path | None) -> dict[str, set[str]]:
    """Collect game keys listed in verified curated collections."""
    out: dict[str, set[str]] = collections.defaultdict(set)
    if collections_dir is None or not (collections_dir / "catalog.tsv").is_file():
        return out
    _, cat_rows = common.read_tsv_dicts(collections_dir / "catalog.tsv")
    for row in cat_rows:
        if row.get("status") != "verified":
            continue
        cid = row["id"]
        plat = row["platform"]
        cpath = collections_dir / f"{cid}.tsv"
        if not cpath.is_file():
            continue
        _, entries = common.read_tsv_dicts(cpath)
        for entry in entries:
            key = (entry.get("title_id_or_key") or "").strip().upper()
            if key:
                out[plat].add(key)
    return out


def compute_pop_score(
    *,
    sales_k: int | None,
    wiki_views: int | None,
    ra_players: int | None,
    ra_ach: int,
    ra_points: int,
    in_curated: bool,
    has_mood: bool,
    is_catalog_fallback: bool,
) -> int:
    """Deterministic `1..=10000` composite popularity score from open legal signals."""
    score = 0
    if sales_k and sales_k > 0:
        score += min(6_800, round(1_450.0 * math.log10(1.0 + sales_k)))
    if wiki_views and wiki_views > 0:
        score += min(1_800, round(350.0 * math.log10(1.0 + wiki_views)))

    players_part = min(2_000, round(460.0 * math.log10(1.0 + ra_players))) if ra_players and ra_players > 0 else 0
    set_part = (
        min(1_800, round(400.0 * math.log10(1.0 + ra_points) + 200.0 * math.log10(1.0 + ra_ach)))
        if (ra_points > 0 or ra_ach > 0)
        else 0
    )
    score += max(players_part, set_part)

    if in_curated:
        score += 300
    if has_mood:
        score += 250
    if score == 0 and is_catalog_fallback:
        score = 100
    return max(1, min(v2.MAX_POP_SCORE, score))


def build_platform_ranks_v2(
    platform: str,
    catalog: list[cm.CatalogItem],
    ra_map: dict[str, RetroRaMetric],
    sales_rules: list[cm.SalesIrRule],
    mood_rules: list[cm.MoodTagRule],
    wiki_views: dict[tuple[str, str], int],
    curated_keys: set[str],
    out_path: Path,
) -> dict:
    """Build and verify one `ranks/v2/<platform>.ranks.tsv.gz` table."""
    common.validate_slug_ascii(platform, common.MAX_PLATFORM_LEN, context="ranks_v2 platform")
    plat_sales = [rule for rule in sales_rules if rule.platform == platform]
    plat_moods = [rule for rule in mood_rules if rule.platform == platform]
    by_key = {item.key: item for item in catalog}

    # Index RA keys case-insensitively as fallback when catalog casing differs.
    ra_upper = {k.upper(): m for k, m in ra_map.items()}

    records: dict[str, dict] = {}
    for item in catalog:
        sales_k: int | None = None
        for rule in plat_sales:
            if cm.item_matches(item, rule.match_kind, rule.match_value):
                sales_k = max(sales_k or 0, rule.sales_k)

        mood_mask = 0
        for mrule in plat_moods:
            if cm.item_matches(item, mrule.match_kind, mrule.match_value):
                mood_mask |= mrule.mood_mask

        ra = ra_map.get(item.key) or ra_upper.get(item.key.upper())
        views = wiki_views.get((platform, item.key.upper()))
        in_curated = item.key.upper() in curated_keys or (bool(item.stem3) and item.stem3 in curated_keys)

        sig_src = 0
        if sales_k is not None:
            sig_src |= v2.SIGNAL_IR_SALES
        if views is not None:
            sig_src |= v2.SIGNAL_WIKIMEDIA
        if ra is not None:
            sig_src |= v2.SIGNAL_RA
        if in_curated:
            sig_src |= v2.SIGNAL_CURATED
        if mood_mask:
            sig_src |= v2.SIGNAL_CATALOG

        if sig_src == 0:
            continue

        ra_players = ra.players if ra is not None else None
        ra_ach = ra.achievements if ra is not None else 0
        ra_pts = ra.points if ra is not None else 0
        ra_ratio = ra.ratio_x100 if ra is not None else None

        score = compute_pop_score(
            sales_k=sales_k,
            wiki_views=views,
            ra_players=ra_players,
            ra_ach=ra_ach,
            ra_points=ra_pts,
            in_curated=in_curated,
            has_mood=bool(mood_mask),
            is_catalog_fallback=False,
        )
        badges = 0
        if sales_k is not None and sales_k >= 1_000:
            badges |= v2.BADGE_MILLION_SELLER
        if sales_k is not None and sales_k >= 5_000:
            badges |= v2.BADGE_MULTI_MILLION
        if ra_ach > 0:
            badges |= v2.BADGE_HAS_ACHIEVEMENTS
        if (ra_ratio is not None and ra_ratio >= 250) or ra_pts >= 800:
            badges |= v2.BADGE_HARDCORE_CHALLENGE
        if sales_k is None and ((mood_mask & v2.MOOD_BITS["portable_gem"]) or ra_ach >= 20):
            badges |= v2.BADGE_HIDDEN_GEM
        if item.is_multiplayer:
            badges |= v2.BADGE_MULTIPLAYER
        if item.is_new_3ds:
            badges |= v2.BADGE_NEW_3DS

        records[item.key] = {
            "key": item.key,
            "pop_score": score,
            "sales_k": sales_k,
            "wiki_views": views,
            "ra_players": ra_players,
            "ra_ach": ra_ach if ra is not None else None,
            "ra_pts": ra_pts if ra is not None else None,
            "ra_ratio": ra_ratio,
            "signal_src": sig_src,
            "badges_mask": badges,
        }

    # Include RA keys absent from catalog with case-insensitive deduplication.
    seen_upper = {k.upper() for k in records} | {k.upper() for k in by_key}
    for key, ra in sorted(ra_map.items()):
        upper_key = key.upper()
        if upper_key in seen_upper:
            continue
        seen_upper.add(upper_key)
        views = wiki_views.get((platform, upper_key))
        in_curated = upper_key in curated_keys
        score = compute_pop_score(
            sales_k=None,
            wiki_views=views,
            ra_players=ra.players,
            ra_ach=ra.achievements,
            ra_points=ra.points,
            in_curated=in_curated,
            has_mood=False,
            is_catalog_fallback=False,
        )
        sig_src = v2.SIGNAL_RA
        if views is not None:
            sig_src |= v2.SIGNAL_WIKIMEDIA
        if in_curated:
            sig_src |= v2.SIGNAL_CURATED
        badges = 0
        if ra.achievements > 0:
            badges |= v2.BADGE_HAS_ACHIEVEMENTS
        if (ra.ratio_x100 is not None and ra.ratio_x100 >= 250) or ra.points >= 800:
            badges |= v2.BADGE_HARDCORE_CHALLENGE
        records[key] = {
            "key": key,
            "pop_score": score,
            "sales_k": None,
            "wiki_views": views,
            "ra_players": ra.players,
            "ra_ach": ra.achievements,
            "ra_pts": ra.points,
            "ra_ratio": ra.ratio_x100,
            "signal_src": sig_src,
            "badges_mask": badges,
        }

    # Ensure smaller platforms without RA ranks still carry clean official retail catalog rows.
    if len(records) < 12:
        retail_cands = [it for it in catalog if it.is_retail and it.key not in records]
        retail_cands.sort(
            key=lambda it: (
                0 if "USA" in it.region else (1 if "World" in it.region else (2 if "Europe" in it.region else 3)),
                0 if it.publisher else 1,
                0 if it.genres else 1,
                it.year or 9999,
                it.key,
            )
        )
        seen_names = {by_key[k].norm_name for k in records if k in by_key}
        for item in retail_cands:
            if item.norm_name in seen_names:
                continue
            seen_names.add(item.norm_name)
            badges = v2.BADGE_MULTIPLAYER if item.is_multiplayer else 0
            records[item.key] = {
                "key": item.key,
                "pop_score": 150 if item.publisher and item.genres else 100,
                "sales_k": None,
                "wiki_views": None,
                "ra_players": None,
                "ra_ach": None,
                "ra_pts": None,
                "ra_ratio": None,
                "signal_src": v2.SIGNAL_CATALOG,
                "badges_mask": badges,
            }
            if len(records) >= 24:
                break

    # Assign dense 1-based pop_rank deterministically by popularity descending.
    ranked = sorted(
        records.values(),
        key=lambda rec: (
            -rec["pop_score"],
            -(rec["sales_k"] or 0),
            -(rec["ra_players"] or 0),
            -(rec["wiki_views"] or 0),
            -(rec["ra_pts"] or 0),
            -(rec["ra_ach"] or 0),
            rec["key"],
        ),
    )
    for rank_idx, rec in enumerate(ranked, start=1):
        rec["pop_rank"] = rank_idx
        if rank_idx <= 25:
            rec["badges_mask"] |= v2.BADGE_TOP_POPULAR

    # Render strictly ascending by game_key for O(log N) binary search on 3DS.
    lines = [v2.RANKS_V2_HEADER]
    for key in sorted(records):
        rec = records[key]
        lines.append(
            "\t".join(
                (
                    key,
                    str(rec["pop_rank"]),
                    str(rec["pop_score"]),
                    "" if rec["sales_k"] is None else str(rec["sales_k"]),
                    "" if rec["wiki_views"] is None else str(rec["wiki_views"]),
                    "" if rec["ra_players"] is None else str(rec["ra_players"]),
                    "" if rec["ra_ach"] is None else str(rec["ra_ach"]),
                    "" if rec["ra_pts"] is None else str(rec["ra_pts"]),
                    "" if rec["ra_ratio"] is None else str(rec["ra_ratio"]),
                    str(rec["signal_src"]),
                    str(rec["badges_mask"]),
                )
            )
        )

    raw = ("\n".join(lines) + "\n").encode("utf-8")
    packed = common.compress_gzip(raw)
    common.write_bytes_atomic(out_path, packed)
    plat, raw_sha, raw_b, packed_b, row_count, extra = v2.verify_ranks_v2_file(out_path)
    return {
        "platform": plat,
        "rows": row_count,
        "raw_bytes": raw_b,
        "packed_bytes": packed_b,
        "raw_sha256": raw_sha,
        "extra": extra,
    }


def _find_retro_table(retro_dir: Path, platform: str) -> Path | None:
    for suffix in (".tsv", ".tsv.gz"):
        cand = retro_dir / f"{platform}{suffix}"
        if cand.is_file():
            return cand
    return None


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build deterministic v2 per-platform ranks tables.")
    parser.add_argument("--games-tsv", type=Path, help="Path to 3ds-games-info games.tsv or games.tsv.gz")
    parser.add_argument("--retro-dir", type=Path, help="Path to retro-games-info tables directory")
    parser.add_argument("--sales-ir", type=Path, help="Path to curated data/sales_ir.tsv")
    parser.add_argument("--mood-tags", type=Path, help="Path to curated data/mood_tags.tsv")
    parser.add_argument("--collections-dir", type=Path, help="Optional verified collections directory")
    parser.add_argument("--wiki-views", type=Path, help="Optional Wikimedia 30-day pageviews TSV")
    parser.add_argument("--platforms", help="Optional comma-separated platform list (default: all 26 store platforms)")
    parser.add_argument("--out-dir", type=Path, required=True, help="Output directory (e.g. ranks/v2)")
    parser.add_argument("--report-json", type=Path, help="Optional JSON summary report output path")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    sales_rules = cm.load_sales_ir(args.sales_ir) if args.sales_ir and args.sales_ir.is_file() else []
    mood_rules = cm.load_mood_tags(args.mood_tags) if args.mood_tags and args.mood_tags.is_file() else []
    wiki_views = load_wiki_views(args.wiki_views) if args.wiki_views and args.wiki_views.is_file() else {}
    curated = load_curated_keys(args.collections_dir)

    if args.platforms:
        target_platforms = [p.strip() for p in args.platforms.split(",") if p.strip()]
    else:
        target_platforms = list(v2.STORE_PLATFORMS_26)

    report: dict[str, dict] = {}
    for plat in sorted(set(target_platforms)):
        if plat == "3ds":
            if not args.games_tsv:
                continue
            catalog = cm.load_3ds_catalog(args.games_tsv)
            ra_map: dict[str, RetroRaMetric] = {}
        else:
            if not args.retro_dir:
                continue
            table_path = _find_retro_table(args.retro_dir, plat)
            if table_path is None:
                continue
            catalog = cm.load_retro_catalog(plat, table_path)
            ra_map = load_retro_ra_ranks(args.retro_dir, plat)

        out_path = args.out_dir / f"{plat}.ranks.tsv.gz"
        stats = build_platform_ranks_v2(
            plat,
            catalog,
            ra_map,
            sales_rules,
            mood_rules,
            wiki_views,
            curated.get(plat, set()),
            out_path,
        )
        report[plat] = stats
        print(f"ranks/v2/{plat}.ranks.tsv.gz: {stats['rows']} rows, {stats['packed_bytes']}B (raw={stats['raw_bytes']}B)")

    if not report:
        raise ValueError("no platforms generated: pass --games-tsv and/or --retro-dir")

    if args.report_json:
        common.write_bytes_atomic(args.report_json, (json.dumps(report, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ValueError as err:
        print(f"error: {err}", file=sys.stderr)
        raise SystemExit(1) from None
