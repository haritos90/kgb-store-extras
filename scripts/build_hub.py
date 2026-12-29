#!/usr/bin/env python3
"""Deterministic Discovery Hub builder (`discovery.hub.tsv.gz`).

Produces a single compact preloaded discovery manifest (`kgb-hub\\t1`, `S`/`G`/`R`
sections, <= 96 KiB gzipped) covering ~600-1,200 notable titles across all 26
Store platforms from legal public catalog, Investor Relations sales, curated mood
tags, and v2 ranks inputs.
"""

import argparse
import importlib.util
import json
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

# Per-platform target quotas summing to ~900 titles while guaranteeing all 26 platforms appear.
PLATFORM_QUOTAS: dict[str, int] = {
    "3ds": 80,
    "nds": 70,
    "dsi": 24,
    "gba": 65,
    "gb": 45,
    "gbc": 40,
    "nes": 55,
    "snes": 65,
    "md": 50,
    "sms": 28,
    "gg": 24,
    "pce": 26,
    "psx": 70,
    "fbneo": 55,
    "vb": 14,
    "fds": 20,
    "ngp": 9,
    "ngpc": 20,
    "ws": 16,
    "wsc": 18,
    "a2600": 32,
    "a7800": 20,
    "lynx": 20,
    "32x": 18,
    "sg1000": 18,
    "n64": 50,
}

PLATFORM_LABELS: dict[str, str] = {
    "3ds": "3DS",
    "nds": "DS",
    "dsi": "DSiWare",
    "gba": "GBA",
    "gb": "Game Boy",
    "gbc": "GBC",
    "nes": "NES",
    "snes": "SNES",
    "md": "Genesis",
    "sms": "Master System",
    "gg": "Game Gear",
    "pce": "PC Engine",
    "psx": "PlayStation",
    "fbneo": "Arcade",
    "vb": "Virtual Boy",
    "fds": "FDS",
    "ngp": "NGP",
    "ngpc": "NGPC",
    "ws": "WonderSwan",
    "wsc": "WonderSwan Color",
    "a2600": "Atari 2600",
    "a7800": "Atari 7800",
    "lynx": "Atari Lynx",
    "32x": "Sega 32X",
    "sg1000": "SG-1000",
    "n64": "N64",
}

GENRE_TO_MOODS: dict[str, int] = {
    "rpg": v2.MOOD_BITS["epic_story"] | v2.MOOD_BITS["explore"],
    "adventure": v2.MOOD_BITS["explore"],
    "puzzle": v2.MOOD_BITS["cozy"] | v2.MOOD_BITS["quick_burst"],
    "simulation": v2.MOOD_BITS["cozy"] | v2.MOOD_BITS["creative"],
    "lifestyle": v2.MOOD_BITS["cozy"] | v2.MOOD_BITS["creative"],
    "strategy": v2.MOOD_BITS["tactics"],
    "board": v2.MOOD_BITS["tactics"] | v2.MOOD_BITS["cozy"],
    "racing": v2.MOOD_BITS["speed"] | v2.MOOD_BITS["quick_burst"],
    "fighting": v2.MOOD_BITS["high_skill"] | v2.MOOD_BITS["co_op_party"],
    "shooter": v2.MOOD_BITS["high_skill"] | v2.MOOD_BITS["quick_burst"],
    "arcade": v2.MOOD_BITS["quick_burst"],
    "music": v2.MOOD_BITS["quick_burst"] | v2.MOOD_BITS["creative"],
    "platformer": v2.MOOD_BITS["quick_burst"],
    "action": v2.MOOD_BITS["high_skill"],
    "sports": v2.MOOD_BITS["quick_burst"] | v2.MOOD_BITS["co_op_party"],
    "party": v2.MOOD_BITS["co_op_party"] | v2.MOOD_BITS["cozy"],
    "multiplayer": v2.MOOD_BITS["co_op_party"],
    "education": v2.MOOD_BITS["cozy"],
    "training": v2.MOOD_BITS["quick_burst"],
    "communication": v2.MOOD_BITS["cozy"],
    "utility": v2.MOOD_BITS["creative"],
}


@dataclass(frozen=True)
class RankV2Row:
    """Loaded row from `ranks/v2/<sys>.ranks.tsv.gz`."""

    pop_rank: int
    pop_score: int
    sales_k: int | None
    wiki_views: int | None
    ra_players: int | None
    ra_ach: int | None
    ra_points: int | None
    ra_ratio: int | None
    signal_src: int
    badges_mask: int


@dataclass
class HubGame:
    """Deduplicated notable game card for `discovery.hub.tsv.gz`."""

    platform: str
    key: str
    name: str
    norm_name: str
    year: int | None
    publisher: str
    genres: str
    sales_k: int | None
    ra_players: int | None
    ra_ach: int | None
    ra_points: int
    pop_score: int
    pop_rank: int
    badges_mask: int
    mood_mask: int
    curated_mood_mask: int
    icon_hash_hex: str
    blurb: str
    has_curated_blurb: bool
    region: str = ""


def load_ranks_v2_table(path: Path) -> dict[str, RankV2Row]:
    """Load one verified `ranks/v2/<sys>.ranks.tsv.gz` file."""
    st = path.stat()
    if st.st_size > common.MAX_RANKS_PACKED_BYTES:
        raise ValueError(f"{path}: size {st.st_size} exceeds limit {common.MAX_RANKS_PACKED_BYTES}")
    packed = path.read_bytes()
    _, lines = v2.verify_ranks_v2_packed(packed, context=str(path))
    out: dict[str, RankV2Row] = {}
    for lineno, line in enumerate(lines[1:], start=2):
        cols = line.split("\t")
        out[cols[0]] = RankV2Row(
            pop_rank=int(cols[1]) if cols[1] else 999_999,
            pop_score=int(cols[2]) if cols[2] else 0,
            sales_k=int(cols[3]) if cols[3] else None,
            wiki_views=int(cols[4]) if cols[4] else None,
            ra_players=int(cols[5]) if cols[5] else None,
            ra_ach=int(cols[6]) if cols[6] else None,
            ra_points=int(cols[7]) if cols[7] else None,
            ra_ratio=int(cols[8]) if cols[8] else None,
            signal_src=v2.parse_u32_mask(cols[9], max_val=v2.MAX_SIGNAL_SRC, context=f"{path}:{lineno} signal_src"),
            badges_mask=v2.parse_u32_mask(cols[10], max_val=common.U32_MAX, context=f"{path}:{lineno} badges_mask"),
        )
    return out


def _region_priority(region: str) -> int:
    reg = region.lower()
    if "usa" in reg:
        return 0
    if "world" in reg:
        return 1
    if "europe" in reg:
        return 2
    if "japan" in reg:
        return 3
    return 4


def _infer_mood_mask(item: cm.CatalogItem, rank: RankV2Row, curated_mask: int) -> int:
    mask = curated_mask
    for genre in item.genres.split("|"):
        mask |= GENRE_TO_MOODS.get(genre, 0)
    if item.is_multiplayer:
        mask |= v2.MOOD_BITS["co_op_party"]
    if rank.badges_mask & v2.BADGE_HARDCORE_CHALLENGE:
        mask |= v2.MOOD_BITS["high_skill"]
    if rank.badges_mask & v2.BADGE_HIDDEN_GEM:
        mask |= v2.MOOD_BITS["portable_gem"]
    if rank.sales_k is not None and rank.sales_k >= 5_000:
        mask |= v2.MOOD_BITS["retro_icon"]
    if mask == 0:
        mask = v2.MOOD_BITS["quick_burst"]
    return mask


def _format_sales_m(sales_k: int) -> str:
    return f"{sales_k / 1000:.2f}".rstrip("0").rstrip(".") + "M"


GENRE_LABELS: dict[str, str] = {
    "rpg": "RPG",
    "action": "action game",
    "adventure": "adventure",
    "platformer": "platformer",
    "puzzle": "puzzle game",
    "racing": "racer",
    "fighting": "fighter",
    "shooter": "shooter",
    "strategy": "strategy game",
    "simulation": "sim",
    "sports": "sports game",
    "party": "party game",
    "board": "board game",
    "arcade": "arcade game",
    "music": "music game",
    "lifestyle": "lifestyle title",
    "education": "educational title",
    "training": "training title",
    "communication": "social title",
    "utility": "utility title",
    "multiplayer": "multiplayer game",
}


def _factual_blurb(item: cm.CatalogItem, rank: RankV2Row, curated_blurb: str) -> str:
    """Return a clean factual blurb strictly <= 64 UTF-8 bytes."""
    if curated_blurb:
        return curated_blurb
    plat_lbl = PLATFORM_LABELS.get(item.platform, item.platform.upper())
    raw_genre = item.genres.split("|")[0] if item.genres else ""
    primary_genre = GENRE_LABELS.get(raw_genre, raw_genre.replace("_", " ") if raw_genre else "classic")
    year_str = f"{item.year} " if item.year else ""
    pub_str = f" by {item.publisher}" if item.publisher else ""

    if rank.sales_k is not None:
        cand = f"{year_str}{plat_lbl} {primary_genre} ({_format_sales_m(rank.sales_k)} shipped)."
    elif rank.ra_ach and rank.ra_ach > 0:
        cand = f"{year_str}{plat_lbl} {primary_genre}{pub_str}; {rank.ra_ach} RA trophies."
        if len(cand.encode("utf-8")) > v2.MAX_BLURB_BYTES:
            cand = f"{year_str}{plat_lbl} {primary_genre}; {rank.ra_ach} RA trophies."
    else:
        cand = f"{year_str}{plat_lbl} {primary_genre}{pub_str}."
        if len(cand.encode("utf-8")) > v2.MAX_BLURB_BYTES:
            cand = f"{year_str}{plat_lbl} {primary_genre}."

    cand = cand[0].upper() + cand[1:] if cand else ""
    if len(cand.encode("utf-8")) > v2.MAX_BLURB_BYTES:
        cand = common.truncate_utf8(cand, v2.MAX_BLURB_BYTES - 1).rstrip(" ,;:-") + "."
    return cand


def _is_latin_title(name: str) -> bool:
    ascii_letters = sum(ch.isascii() and ch.isalpha() for ch in name)
    all_letters = sum(ch.isalpha() for ch in name)
    return all_letters == 0 or ascii_letters * 2 >= all_letters


def select_platform_hub_games(
    platform: str,
    catalog: list[cm.CatalogItem],
    ranks: dict[str, RankV2Row],
    mood_rules: list[cm.MoodTagRule],
    quota: int,
) -> list[HubGame]:
    """Select up to `quota` deduplicated notable games for one platform."""
    plat_moods = [rule for rule in mood_rules if rule.platform == platform]
    best_by_group: dict[tuple[str, str], tuple[tuple, HubGame]] = {}

    for item in catalog:
        if not item.is_retail:
            continue
        rank = ranks.get(item.key)
        if rank is None:
            continue

        curated_mask = 0
        curated_blurb = ""
        for mrule in plat_moods:
            if cm.item_matches(item, mrule.match_kind, mrule.match_value):
                curated_mask |= mrule.mood_mask
                if mrule.blurb and not curated_blurb:
                    curated_blurb = mrule.blurb

        mood_mask = _infer_mood_mask(item, rank, curated_mask)
        blurb = _factual_blurb(item, rank, curated_blurb)

        # Deduplicate regional copies by product stem3 when available, else normalized title.
        group_key = ("stem3", item.stem3) if item.stem3 else ("name", item.norm_name)
        quality = (
            1 if _is_latin_title(item.clean_name) else 0,
            -_region_priority(item.region),
            1 if curated_blurb else 0,
            rank.pop_score,
            rank.sales_k or 0,
            1 if (rank.ra_ach or 0) > 0 else 0,
            rank.ra_players or 0,
            rank.ra_points or 0,
            1 if item.year is not None else 0,
            1 if item.publisher else 0,
            1 if item.genres else 0,
            item.key,
        )
        card = HubGame(
            platform=platform,
            key=item.key,
            name=item.clean_name,
            norm_name=item.norm_name,
            year=item.year,
            publisher=item.publisher,
            genres=item.genres,
            sales_k=rank.sales_k,
            ra_players=rank.ra_players,
            ra_ach=rank.ra_ach,
            ra_points=rank.ra_points or 0,
            pop_score=rank.pop_score,
            pop_rank=rank.pop_rank,
            badges_mask=rank.badges_mask,
            mood_mask=mood_mask,
            curated_mood_mask=curated_mask,
            icon_hash_hex=v2.icon_hash_hex(item.key),
            blurb=blurb,
            has_curated_blurb=bool(curated_blurb),
            region=item.region,
        )
        prev = best_by_group.get(group_key)
        if prev is None or quality > prev[0]:
            best_by_group[group_key] = (quality, card)

    # Collapse remaining same-title entries deterministically across stems.
    best_by_name: dict[str, tuple[tuple, HubGame]] = {}
    for _, card in best_by_group.values():
        tie_key = (
            card.pop_score,
            card.sales_k or 0,
            card.ra_points,
            1 if _is_latin_title(card.name) else 0,
            -_region_priority(card.region),
            1 if card.has_curated_blurb else 0,
            card.key,
        )
        prev_named = best_by_name.get(card.norm_name)
        if prev_named is None or tie_key > prev_named[0]:
            best_by_name[card.norm_name] = (tie_key, card)

    ordered = sorted(
        (card for _, card in best_by_name.values()),
        key=lambda g: (
            -g.pop_score,
            -(1 if g.has_curated_blurb else 0),
            -(g.sales_k or 0),
            -(g.ra_players or 0),
            -g.ra_points,
            g.pop_rank,
            g.key,
        ),
    )
    return ordered[:quota]


def _pick_diverse(
    games: list[HubGame],
    limit: int,
    *,
    max_per_platform: int = 8,
) -> list[HubGame]:
    """Pick up to `limit` games while preserving cross-platform variety."""
    out: list[HubGame] = []
    per_plat: dict[str, int] = {}
    for g in games:
        if len(out) >= limit:
            break
        if per_plat.get(g.platform, 0) >= max_per_platform:
            continue
        per_plat[g.platform] = per_plat.get(g.platform, 0) + 1
        out.append(g)
    if len(out) < limit:
        chosen = {(g.platform, g.key) for g in out}
        for g in games:
            if len(out) >= limit:
                break
            if (g.platform, g.key) not in chosen:
                chosen.add((g.platform, g.key))
                out.append(g)
    return out


def build_shelves(games: list[HubGame]) -> list[tuple[str, str, str, str, str, int, list[HubGame]]]:
    """Build curated Discovery Hub shelves (`<= 32` shelves, `<= 4096` total rows)."""
    by_score = sorted(
        games,
        key=lambda g: (
            -g.pop_score,
            -(1 if g.has_curated_blurb else 0),
            -(g.sales_k or 0),
            -(g.ra_players or 0),
            -g.ra_points,
            g.platform,
            g.key,
        ),
    )
    by_sales = sorted(
        (g for g in games if g.sales_k is not None),
        key=lambda g: (-(g.sales_k or 0), -g.pop_score, g.platform, g.key),
    )
    by_ra = sorted(
        (g for g in games if (g.ra_ach or 0) > 0),
        key=lambda g: (-(g.ra_players or 0), -g.ra_points, -(g.ra_ach or 0), g.platform, g.key),
    )

    def _mood_ranked(bit: int) -> list[HubGame]:
        return sorted(
            (g for g in by_score if g.mood_mask & bit),
            key=lambda g: (
                -(1 if (g.curated_mood_mask & bit) else 0),
                -g.pop_score,
                -(g.sales_k or 0),
                -g.ra_points,
                g.platform,
                g.key,
            ),
        )

    specs: list[tuple[str, str, str, str, str, int, list[HubGame]]] = [
        (
            "all-time-bestsellers",
            "bestsellers",
            "All-Time Bestsellers",
            "Verified million-sellers from official IR reports",
            "",
            0,
            _pick_diverse(by_sales, 40, max_per_platform=7),
        ),
        (
            "3ds-spotlight",
            "spotlight",
            "Nintendo 3DS Essentials",
            "Top 3DS & New 3DS adventures, RPGs, and hits",
            "3ds",
            0,
            [g for g in by_score if g.platform == "3ds"][:35],
        ),
        (
            "ds-essentials",
            "spotlight",
            "Nintendo DS & DSi Highlights",
            "Dual-screen classics and DSiWare standouts",
            "",
            0,
            [g for g in by_score if g.platform in ("nds", "dsi")][:35],
        ),
        (
            "retroachievements-top",
            "top_ra",
            "Achievement Hunter Picks",
            "Richest RetroAchievements sets across classic systems",
            "",
            0,
            _pick_diverse(by_ra, 40, max_per_platform=5),
        ),
        (
            "portable-hidden-gems",
            "hidden_gems",
            "Portable Gems & Cult Classics",
            "Beloved handheld highlights built for pocket play",
            "",
            v2.MOOD_BITS["portable_gem"],
            _pick_diverse(
                [g for g in _mood_ranked(v2.MOOD_BITS["portable_gem"]) if (g.sales_k or 0) < 5_000],
                35,
                max_per_platform=5,
            ),
        ),
        (
            "mood-cozy",
            "mood",
            "Cozy Escapes",
            "Relaxed sims, clever puzzles, and gentle worlds",
            "",
            v2.MOOD_BITS["cozy"],
            _pick_diverse(_mood_ranked(v2.MOOD_BITS["cozy"]), 30, max_per_platform=4),
        ),
        (
            "mood-epic-story",
            "mood",
            "Epic RPGs & Adventures",
            "Deep worlds and unforgettable story-driven journeys",
            "",
            v2.MOOD_BITS["epic_story"],
            _pick_diverse(_mood_ranked(v2.MOOD_BITS["epic_story"]), 30, max_per_platform=4),
        ),
        (
            "mood-quick-burst",
            "mood",
            "Quick-Burst Arcade",
            "Pick-up-and-play classics for five-minute sessions",
            "",
            v2.MOOD_BITS["quick_burst"],
            _pick_diverse(_mood_ranked(v2.MOOD_BITS["quick_burst"]), 30, max_per_platform=4),
        ),
        (
            "mood-high-skill",
            "mood",
            "High-Skill Challenges",
            "Precision action, shmups, and technical fighters",
            "",
            v2.MOOD_BITS["high_skill"],
            _pick_diverse(_mood_ranked(v2.MOOD_BITS["high_skill"]), 30, max_per_platform=4),
        ),
        (
            "mood-co-op-party",
            "mood",
            "Multiplayer & Party Night",
            "Kart racers, brawlers, and local co-op favorites",
            "",
            v2.MOOD_BITS["co_op_party"],
            _pick_diverse(_mood_ranked(v2.MOOD_BITS["co_op_party"]), 30, max_per_platform=4),
        ),
        (
            "mood-explore",
            "mood",
            "Explore & Discover",
            "Metroidvanias, dungeons, and open-ended quests",
            "",
            v2.MOOD_BITS["explore"],
            _pick_diverse(_mood_ranked(v2.MOOD_BITS["explore"]), 30, max_per_platform=4),
        ),
        (
            "mood-tactics",
            "mood",
            "Tactics & Strategy",
            "Grid combat, turn-based wars, and clever planning",
            "",
            v2.MOOD_BITS["tactics"],
            _pick_diverse(_mood_ranked(v2.MOOD_BITS["tactics"]), 25, max_per_platform=4),
        ),
        (
            "mood-speed",
            "mood",
            "Speed & Racing",
            "High-velocity racers, flight action, and fast runs",
            "",
            v2.MOOD_BITS["speed"],
            _pick_diverse(_mood_ranked(v2.MOOD_BITS["speed"]), 25, max_per_platform=4),
        ),
        (
            "mood-spooky",
            "mood",
            "Spooky & Gothic",
            "Haunted mansions, survival horror, and eerie mysteries",
            "",
            v2.MOOD_BITS["spooky"],
            _pick_diverse(_mood_ranked(v2.MOOD_BITS["spooky"]), 25, max_per_platform=4),
        ),
        (
            "era-8bit-legends",
            "era",
            "8-Bit & Arcade Pioneers",
            "Defining console, handheld, and arcade hits up to 1991",
            "",
            0,
            _pick_diverse(
                [g for g in by_score if g.platform in ("nes", "fds", "gb", "sms", "a2600", "a7800", "sg1000", "fbneo") and (g.year or 1989) <= 1992],
                30,
                max_per_platform=5,
            ),
        ),
        (
            "era-16bit-golden-age",
            "era",
            "16-Bit Golden Age",
            "Iconic SNES, Genesis, PC Engine, and 32X standouts",
            "",
            0,
            _pick_diverse(
                [g for g in by_score if g.platform in ("snes", "md", "pce", "32x", "gg", "lynx")],
                30,
                max_per_platform=6,
            ),
        ),
        (
            "era-32bit-and-modern",
            "era",
            "32-Bit, 64-Bit & Handheld Era",
            "PlayStation, N64, GBA, NGPC, WonderSwan, and 3DS classics",
            "",
            0,
            _pick_diverse(
                [g for g in by_score if g.platform in ("psx", "n64", "gba", "gbc", "ngp", "ngpc", "ws", "wsc", "vb", "3ds")],
                30,
                max_per_platform=4,
            ),
        ),
    ]
    return [spec for spec in specs if spec[6]]


def render_hub_tsv(games: list[HubGame], shelves: list[tuple[str, str, str, str, str, int, list[HubGame]]]) -> str:
    """Render deterministic `kgb-hub\\t1` TSV matching the locked Rust wire contract."""
    sorted_games = sorted(games, key=lambda g: (g.platform, g.key))
    index_of: dict[tuple[str, str], int] = {(g.platform, g.key): idx for idx, g in enumerate(sorted_games)}

    lines = [v2.HUB_HEADER]
    for sid, kind, title, subtitle, plat_filter, mood_mask, members in shelves:
        lines.append(
            "\t".join(
                ("S", sid, kind, title, subtitle, plat_filter, str(mood_mask), str(len(members)))
            )
        )

    for idx, g in enumerate(sorted_games):
        lines.append(
            "\t".join(
                (
                    "G",
                    str(idx),
                    g.platform,
                    g.key,
                    g.name,
                    "" if g.year is None else str(g.year),
                    g.publisher,
                    g.genres,
                    "" if g.sales_k is None else str(g.sales_k),
                    "" if g.ra_players is None else str(g.ra_players),
                    "" if g.ra_ach is None else str(g.ra_ach),
                    str(g.badges_mask),
                    str(g.mood_mask),
                    g.icon_hash_hex,
                )
            )
        )

    for sid, _, _, _, _, _, members in shelves:
        for slot, g in enumerate(members, start=1):
            gidx = index_of[(g.platform, g.key)]
            lines.append("\t".join(("R", sid, str(slot), str(gidx), g.blurb)))

    return "\n".join(lines) + "\n"


def _find_retro_table(retro_dir: Path, platform: str) -> Path | None:
    for suffix in (".tsv", ".tsv.gz"):
        cand = retro_dir / f"{platform}{suffix}"
        if cand.is_file():
            return cand
    return None


def build_hub(
    *,
    games_tsv: Path | None,
    retro_dir: Path | None,
    ranks_v2_dir: Path,
    mood_tags_path: Path | None,
    out_path: Path,
    max_games: int = 900,
) -> dict:
    """Build, compress, and strictly verify `discovery.hub.tsv.gz`."""
    if not (1 <= max_games <= v2.MAX_HUB_GAMES):
        raise ValueError(f"max_games {max_games} out of bounds 1..={v2.MAX_HUB_GAMES}")

    mood_rules = cm.load_mood_tags(mood_tags_path) if mood_tags_path and mood_tags_path.is_file() else []
    selected: list[HubGame] = []
    platform_counts: dict[str, int] = {}

    for plat in v2.STORE_PLATFORMS_26:
        ranks_path = ranks_v2_dir / f"{plat}.ranks.tsv.gz"
        if not ranks_path.is_file():
            continue
        if plat == "3ds":
            if not games_tsv:
                continue
            catalog = cm.load_3ds_catalog(games_tsv)
        else:
            if not retro_dir:
                continue
            tpath = _find_retro_table(retro_dir, plat)
            if tpath is None:
                continue
            catalog = cm.load_retro_catalog(plat, tpath)

        ranks = load_ranks_v2_table(ranks_path)
        quota = PLATFORM_QUOTAS.get(plat, 20)
        picked = select_platform_hub_games(plat, catalog, ranks, mood_rules, quota)
        if picked:
            selected.extend(picked)
            platform_counts[plat] = len(picked)

    if not selected:
        raise ValueError("no hub games selected from inputs")

    if len(selected) > max_games:
        # Trim proportionally from largest platforms while preserving at least 6 per platform.
        selected.sort(key=lambda g: (-g.pop_score, g.platform, g.key))
        keep: list[HubGame] = []
        counts: dict[str, int] = {}
        # Pass 1: guarantee base representation per platform.
        for g in selected:
            if len(keep) >= max_games:
                break
            if counts.get(g.platform, 0) < 6:
                keep.append(g)
                counts[g.platform] = counts.get(g.platform, 0) + 1
        seen = {(g.platform, g.key) for g in keep}
        for g in selected:
            if len(keep) >= max_games:
                break
            if (g.platform, g.key) not in seen:
                seen.add((g.platform, g.key))
                keep.append(g)
                counts[g.platform] = counts.get(g.platform, 0) + 1
        selected = keep
        platform_counts = counts

    shelves = build_shelves(selected)
    tsv_text = render_hub_tsv(selected, shelves)
    raw = tsv_text.encode("utf-8")
    packed = common.compress_gzip(raw)
    common.write_bytes_atomic(out_path, packed)
    raw_sha, raw_b, packed_b, game_count, extra = v2.verify_hub_file(out_path)
    return {
        "platforms": len(platform_counts),
        "platform_counts": dict(sorted(platform_counts.items())),
        "shelves": len(shelves),
        "games": game_count,
        "rows": sum(len(s[6]) for s in shelves),
        "raw_bytes": raw_b,
        "packed_bytes": packed_b,
        "raw_sha256": raw_sha,
        "packed_sha256": common.sha256_bytes(packed),
        "extra": extra,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build deterministic discovery.hub.tsv.gz manifest.")
    parser.add_argument("--games-tsv", type=Path, help="Path to 3ds-games-info games.tsv or games.tsv.gz")
    parser.add_argument("--retro-dir", type=Path, help="Path to retro-games-info tables directory")
    parser.add_argument("--ranks-v2-dir", type=Path, required=True, help="Directory holding ranks/v2/<sys>.ranks.tsv.gz")
    parser.add_argument("--mood-tags", type=Path, help="Optional curated data/mood_tags.tsv")
    parser.add_argument("--max-games", type=int, default=900, help="Target max game cards (1..=1500, default 900)")
    parser.add_argument("--out", type=Path, required=True, help="Output path for discovery.hub.tsv.gz")
    parser.add_argument("--report-json", type=Path, help="Optional JSON summary report output path")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    stats = build_hub(
        games_tsv=args.games_tsv,
        retro_dir=args.retro_dir,
        ranks_v2_dir=args.ranks_v2_dir,
        mood_tags_path=args.mood_tags,
        out_path=args.out,
        max_games=args.max_games,
    )
    print(
        f"{args.out.name}: {stats['games']} games across {stats['platforms']} platforms, "
        f"{stats['shelves']} shelves, {stats['rows']} rows, "
        f"{stats['packed_bytes']}B packed (raw={stats['raw_bytes']}B)"
    )
    if args.report_json:
        common.write_bytes_atomic(args.report_json, (json.dumps(stats, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ValueError as err:
        print(f"error: {err}", file=sys.stderr)
        raise SystemExit(1) from None
