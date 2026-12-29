"""Read-only catalog loading, title normalization, and seed-table matching helpers."""

import datetime
import importlib.util
import re
import sys
import unicodedata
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

NOISE_TAG_RE = re.compile(
    r"\b(?:proto|prototype|beta|demo|sample|kiosk|debug|pirate|unl|aftermarket|bios|"
    r"program|promo|pre-install|competition|test cart|virtual console|e3 video|"
    r"short movies|album|update|dlc)\b",
    re.IGNORECASE,
)
PAREN_RE = re.compile(r"\s*[\(\[][^\)\]]*[\)\]]")
YEAR_RE = re.compile(r"^(19[7-9][0-9]|20[0-9][0-9])$")

MAX_CATALOG_PACKED_BYTES = 4 * 1024 * 1024
MAX_CATALOG_RAW_BYTES = 16 * 1024 * 1024
MAX_RELEASE_DAYS = (datetime.date(v2.MAX_YEAR, 12, 31) - datetime.date(v2.MIN_YEAR, 1, 1)).days

GENRE_ALIASES: dict[str, str] = {
    "role_playing": "rpg",
    "role-playing": "rpg",
    "driving": "racing",
    "shmup": "shooter",
    "rhythm": "music",
    "tactical": "strategy",
    "life": "lifestyle",
    "card": "board",
}

SALES_IR_HEADER = [
    "platform",
    "match_kind",
    "match_value",
    "canonical_title",
    "sales_k",
    "ir_source",
    "as_of_year",
]
MOOD_TAGS_HEADER = ["platform", "match_kind", "match_value", "moods", "blurb"]
ALLOWED_MATCH_KINDS = frozenset({"key", "stem3", "name_exact", "name_prefix"})


@dataclass(frozen=True)
class CatalogItem:
    """Normalized read-only catalog row across 3DS and retro platforms."""

    platform: str
    key: str
    name: str
    clean_name: str
    norm_name: str
    stem3: str
    region: str
    year: int | None
    publisher: str
    genres: str
    players: int | None
    is_multiplayer: bool
    is_new_3ds: bool
    is_retail: bool
    kind: str


@dataclass(frozen=True)
class SalesIrRule:
    """Verified public Investor Relations million-seller disclosure rule."""

    platform: str
    match_kind: str
    match_value: str
    canonical_title: str
    sales_k: int
    ir_source: str
    as_of_year: int


@dataclass(frozen=True)
class MoodTagRule:
    """Curated mood mask and concise factual blurb rule."""

    platform: str
    match_kind: str
    match_value: str
    mood_mask: int
    blurb: str


def strip_display_title(raw_name: str) -> str:
    """Strip No-Intro/Redump parenthetical region/rev tags and normalize `, The`."""
    cleaned = "".join(ch for ch in (raw_name or "") if not common.is_disallowed_text_char(ch))
    base = PAREN_RE.sub("", cleaned).strip()
    if not base:
        base = cleaned.strip()
    # Normalize trailing ', The' or ', A' article inversions.
    base = re.sub(r"^([^,]+),\s*The(?=\s*[-:]|\s*$)", r"The \1", base)
    base = re.sub(r"^([^,]+),\s*A(?=\s*[-:]|\s*$)", r"A \1", base)
    base = re.sub(r"[™®©℠<>]", "", base)
    base = re.sub(r"\s+", " ", base).strip()
    if len(base) > v2.MAX_HUB_TITLE_LEN:
        base = common.truncate_utf8(base, v2.MAX_HUB_TITLE_LEN).rstrip(" -:,")
    return base if common.has_visible_ink(base) else ""


def normalize_title(name: str) -> str:
    """Fold Unicode width, accents, punctuation, and trademarks for deterministic matching."""
    text = unicodedata.normalize("NFKC", strip_display_title(name)).lower()
    text = text.replace("pokémon", "pokemon")
    text = "".join(
        ch for ch in unicodedata.normalize("NFKD", text) if not unicodedata.combining(ch)
    )
    text = re.sub(r"[&＆]", " and ", text)
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def _is_retail_entry(name: str, tags: str, kind: str) -> bool:
    if kind in ("demo", "addon"):
        return False
    return not (NOISE_TAG_RE.search(name) or (tags and NOISE_TAG_RE.search(tags)))


def _extract_stem3(product_or_code: str) -> str:
    val = (product_or_code or "").strip().upper()
    if not val:
        return ""
    if "-" in val:
        parts = val.split("-")
        if len(parts) == 3 and parts[1] != "H" and len(parts[2]) == 4:
            stem = parts[2][:3]
            return stem if common.STEM3_RE.match(stem) else ""
        return ""
    if len(val) == 4 and common.STEM3_RE.match(val[:3]):
        return val[:3]
    return ""


def _read_text_maybe_gz(path: Path) -> str:
    st = path.stat()
    if path.suffix == ".gz":
        if st.st_size > MAX_CATALOG_PACKED_BYTES:
            raise ValueError(f"{path}: compressed size {st.st_size} exceeds limit {MAX_CATALOG_PACKED_BYTES}")
        packed = path.read_bytes()
        raw = common.verify_gzip_stream(
            packed,
            max_packed=MAX_CATALOG_PACKED_BYTES,
            max_raw=MAX_CATALOG_RAW_BYTES,
            context=str(path),
        )
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError as err:
            raise ValueError(f"{path}: invalid UTF-8: {err}") from None
    if st.st_size > MAX_CATALOG_RAW_BYTES:
        raise ValueError(f"{path}: size {st.st_size} exceeds limit {MAX_CATALOG_RAW_BYTES}")
    try:
        return path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as err:
        raise ValueError(f"{path}: invalid UTF-8: {err}") from None


def _clean_publisher(raw: str) -> str:
    cleaned = "".join(ch for ch in (raw or "") if not common.is_disallowed_text_char(ch))
    cleaned = re.sub(r"[™®©℠<>]", "", cleaned).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if len(cleaned) > v2.MAX_HUB_PUBLISHER_LEN:
        cleaned = common.truncate_utf8(cleaned, v2.MAX_HUB_PUBLISHER_LEN).rstrip(" ,.")
    return cleaned if common.has_visible_ink(cleaned) else ""


def _clean_genres(raw: str) -> str:
    if not raw:
        return ""
    tokens: list[str] = []
    for part in re.split(r"[|,;/]+", raw.lower()):
        slug = re.sub(r"[^a-z0-9_-]+", "_", part.strip()).strip("_-")
        slug = GENRE_ALIASES.get(slug, slug)
        if slug in v2.ALLOWED_HUB_GENRES and slug not in tokens:
            tokens.append(slug)
    out = "|".join(tokens)
    while len(out) > v2.MAX_HUB_GENRES_LEN and tokens:
        tokens.pop()
        out = "|".join(tokens)
    return out


def load_3ds_catalog(games_tsv: Path) -> list[CatalogItem]:
    """Load `3ds-games-info` `games.tsv` or `games.tsv.gz` into normalized `CatalogItem`s."""
    text = _read_text_maybe_gz(games_tsv)
    lines = common.split_lf_lines(text, context=str(games_tsv))
    if not lines:
        return []
    header = lines[0].split("\t")
    items: list[CatalogItem] = []
    for line in lines[1:]:
        cols = line.split("\t")
        if len(cols) != len(header):
            continue
        row = dict(zip(header, cols))
        kind = row.get("kind", "")
        if kind not in ("game", "virtual_console", "dsiware"):
            continue
        tid = row.get("title", "").strip().upper()
        name = row.get("name", "").strip()
        clean_name = strip_display_title(name)
        if not tid or not clean_name:
            continue
        year: int | None = None
        rel = row.get("released", "").strip()
        if rel.isascii() and rel.isdigit():
            days = int(rel)
            if 0 <= days <= MAX_RELEASE_DAYS:
                dt = datetime.date(1970, 1, 1) + datetime.timedelta(days=days)
                if v2.MIN_YEAR <= dt.year <= v2.MAX_YEAR:
                    year = dt.year
        prod = row.get("product", "").strip()
        region_letter = prod[-1:].upper() if len(prod.split("-")) == 3 else ""
        region = {
            "E": "USA",
            "P": "Europe",
            "J": "Japan",
            "A": "World",
            "K": "Korea",
            "W": "Taiwan",
            "C": "China",
        }.get(region_letter, "")
        feats = set((row.get("features") or "").split("|"))
        genres = _clean_genres(row.get("genres", ""))
        is_mp = bool(feats & {"online", "local", "download_play"}) or "multiplayer" in genres.split("|")
        is_n3ds = bool(feats & {"new_3ds", "new_3ds_only"}) or prod.upper().startswith("KTR-")
        items.append(
            CatalogItem(
                platform="3ds",
                key=tid,
                name=name,
                clean_name=clean_name,
                norm_name=normalize_title(name),
                stem3=_extract_stem3(prod),
                region=region,
                year=year,
                publisher=_clean_publisher(row.get("publisher", "")),
                genres=genres,
                players=2 if is_mp else 1,
                is_multiplayer=is_mp,
                is_new_3ds=is_n3ds,
                is_retail=_is_retail_entry(name, "", kind) and kind == "game",
                kind=kind,
            )
        )
    return items


def load_retro_catalog(platform: str, table_path: Path) -> list[CatalogItem]:
    """Load one `retro-games-info/tables/<platform>.tsv` (or `.tsv.gz`) table."""
    text = _read_text_maybe_gz(table_path)
    lines = common.split_lf_lines(text, context=str(table_path))
    if not lines:
        return []
    header = lines[0].split("\t")
    key_col = next((c for c in ("key", "crc", "serial", "romset", "id") if c in header), "")
    if not key_col or "name" not in header:
        raise ValueError(f"{table_path}: unsupported retro header {header}")

    items: list[CatalogItem] = []
    seen: set[str] = set()
    for line in lines[1:]:
        cols = line.split("\t")
        if len(cols) != len(header):
            continue
        row = dict(zip(header, cols))
        key = row.get(key_col, "").strip()
        name = row.get("name", "").strip()
        clean_name = strip_display_title(name)
        if not key or not clean_name or key in seen:
            continue
        seen.add(key)
        year_s = (row.get("year") or "").strip()
        year = int(year_s) if YEAR_RE.match(year_s) else None
        players_s = (row.get("players") or "").strip()
        players = (
            int(players_s)
            if players_s.isascii() and players_s.isdigit() and 0 < int(players_s) <= common.U16_MAX
            else None
        )
        genres = _clean_genres(row.get("genres", ""))
        tags = row.get("tags", "")
        is_mp = (players is not None and players >= 2) or "multiplayer" in genres.split("|")
        items.append(
            CatalogItem(
                platform=platform,
                key=key,
                name=name,
                clean_name=clean_name,
                norm_name=normalize_title(name),
                stem3=_extract_stem3(row.get("code", "")),
                region=(row.get("region") or "").strip(),
                year=year,
                publisher=_clean_publisher(row.get("publisher", "") or row.get("developer", "")),
                genres=genres,
                players=players,
                is_multiplayer=is_mp,
                is_new_3ds=False,
                is_retail=_is_retail_entry(name, tags, "game"),
                kind="game",
            )
        )
    return items


def load_sales_ir(path: Path) -> list[SalesIrRule]:
    """Load and validate `data/sales_ir.tsv`."""
    header, rows = common.read_tsv_dicts(path)
    if header != SALES_IR_HEADER:
        raise ValueError(f"{path}: unexpected header {header}")
    rules: list[SalesIrRule] = []
    for idx, row in enumerate(rows, start=2):
        plat = row["platform"]
        common.validate_slug_ascii(plat, common.MAX_PLATFORM_LEN, context=f"{path}:{idx} platform")
        mkind = row["match_kind"]
        if mkind not in ALLOWED_MATCH_KINDS:
            raise ValueError(f"{path}:{idx}: invalid match_kind {mkind!r}")
        mval = row["match_value"].strip()
        if not mval:
            raise ValueError(f"{path}:{idx}: empty match_value")
        title = row["canonical_title"]
        common.validate_collection_text(title, required=True, max_chars=v2.MAX_HUB_TITLE_LEN, context=f"{path}:{idx}")
        sales_k = common.parse_canon_uint(row["sales_k"], min_val=1_000, max_val=common.U32_MAX, context=f"{path}:{idx}")
        ir_src = row["ir_source"]
        common.validate_slug_ascii(ir_src, 32, context=f"{path}:{idx} ir_source")
        as_of = common.parse_canon_uint(row["as_of_year"], min_val=1980, max_val=2100, context=f"{path}:{idx}")
        rules.append(
            SalesIrRule(
                platform=plat,
                match_kind=mkind,
                match_value=mval.upper() if mkind in ("key", "stem3") else normalize_title(mval),
                canonical_title=title,
                sales_k=sales_k,
                ir_source=ir_src,
                as_of_year=as_of,
            )
        )
    return rules


def load_mood_tags(path: Path) -> list[MoodTagRule]:
    """Load and validate `data/mood_tags.tsv`."""
    header, rows = common.read_tsv_dicts(path)
    if header != MOOD_TAGS_HEADER:
        raise ValueError(f"{path}: unexpected header {header}")
    rules: list[MoodTagRule] = []
    for idx, row in enumerate(rows, start=2):
        plat = row["platform"]
        common.validate_slug_ascii(plat, common.MAX_PLATFORM_LEN, context=f"{path}:{idx} platform")
        mkind = row["match_kind"]
        if mkind not in ALLOWED_MATCH_KINDS:
            raise ValueError(f"{path}:{idx}: invalid match_kind {mkind!r}")
        mval = row["match_value"].strip()
        if not mval:
            raise ValueError(f"{path}:{idx}: empty match_value")
        mood_mask = v2.parse_moods_spec(row["moods"], context=f"{path}:{idx} moods")
        if mood_mask == 0:
            raise ValueError(f"{path}:{idx}: moods must not be empty")
        blurb = row["blurb"]
        common.validate_collection_text(blurb, required=False, max_chars=v2.MAX_BLURB_BYTES, context=f"{path}:{idx}")
        if len(blurb.encode("utf-8")) > v2.MAX_BLURB_BYTES:
            raise ValueError(f"{path}:{idx}: blurb exceeds {v2.MAX_BLURB_BYTES} UTF-8 bytes")
        rules.append(
            MoodTagRule(
                platform=plat,
                match_kind=mkind,
                match_value=mval.upper() if mkind in ("key", "stem3") else normalize_title(mval),
                mood_mask=mood_mask,
                blurb=blurb,
            )
        )
    return rules


def item_matches(item: CatalogItem, match_kind: str, match_value: str) -> bool:
    """Return True if `item` satisfies `(match_kind, match_value)`."""
    if match_kind == "key":
        return item.key.upper() == match_value
    if not item.is_retail:
        return False
    if match_kind == "stem3":
        return bool(item.stem3) and item.stem3 == match_value
    if match_kind == "name_exact":
        return item.norm_name == match_value
    if match_kind == "name_prefix":
        return item.norm_name == match_value or item.norm_name.startswith(match_value + " ")
    return False
