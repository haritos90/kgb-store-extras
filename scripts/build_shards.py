#!/usr/bin/env python3
"""Deterministic 256-shard description and screenshot pointer builder.

Builds on-demand zlib shards (`desc/<sys>/<00..ff>.z` + `manifest.tsv`) and
compact screenshot pointer tables (`shots/<sys>.shots.tsv.gz`) from local
read-only catalog inputs without network access or hardcoded paths.
"""

import argparse
import collections
import html
import importlib.util
import json
import re
import statistics
import sys
import unicodedata
import xml.etree.ElementTree as ET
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

SOURCE_3DSDB = "3dsdb"
LISTED_KINDS = ("game", "virtual_console", "demo", "dsiware")
DISAGREE_FLAG = "product_serial_sources_disagree"
OWN_FORM = "H"
ALONE_CODES = frozenset({"AT8J"})

SHOT_RE = re.compile(r"screenshots/screenshot_(\d+)\.jpg$")
STUB_RE = re.compile(r"(a\.?k\.?a\.?|also known as|same as)\b", re.IGNORECASE)
DEMO_NOISE_RE = re.compile(
    r"特別体験版|先行体験版|無料体験版|店頭体験版|体験版|たいけんばん|体験プレイ|お試し版"
    r"|\bspecial demo(?: version)?\b|\bdemo version\b|\bdemo\b|\btrial(?: version)?\b"
    r"|\btaiken-?ban\b|\btaikenhan\b|체험판|試玩版|体验版"
    r"|\bvol\.?\s*\d+\b(?=\s*[-)]*\s*$)|\bnintendo eshop\b",
    re.IGNORECASE,
)

LANG_WORDS = {
    lang: frozenset(words.split())
    for lang, words in {
        "en": "the and of you your with is are to in for this from",
        "de": "der die und das ist mit du sie ein eine den im von",
        "fr": "le les des et vous une est dans la du pour avec votre",
        "es": "el los las y una con tu del la en que para por",
        "it": "il di che gli della per un sono la e con i nel",
        "nl": "het een van en je de met is op in voor dat",
        "pt": "os uma você não com para do da o e em um seu",
    }.items()
}
LANG_SCRIPTS = (
    ("ja", re.compile(r"[\u3040-\u30ff\uff66-\uff9f]")),
    ("ko", re.compile(r"[\uac00-\ud7a3]")),
    ("zh", re.compile(r"[\u4e00-\u9fff]")),
    ("ru", re.compile(r"[\u0400-\u04ff]")),
)
ENGLISH_REGIONS = ("E", "P")
CJK_LAST = ("ja", "zh", "ko")
GAMETDB_LANG_ORDER = (
    "EN",
    "DE",
    "FR",
    "ES",
    "IT",
    "NL",
    "PT",
    "FI",
    "SE",
    "NO",
    "DK",
    "JA",
    "ZHTW",
    "ZHCN",
    "KO",
)
GAMETDB_ISO_MAP = {
    "EN": "en",
    "DE": "de",
    "FR": "fr",
    "ES": "es",
    "IT": "it",
    "NL": "nl",
    "PT": "pt",
    "FI": "fi",
    "SE": "sv",
    "NO": "no",
    "DK": "da",
    "JA": "ja",
    "ZHTW": "zh",
    "ZHCN": "zh",
    "KO": "ko",
}


def detect_language(text: str, region: str) -> str:
    """Infer ISO-639-1 language code from text script and common words."""
    letters = sum(ch.isalpha() for ch in text)
    for name, pattern in LANG_SCRIPTS:
        if len(pattern.findall(text)) * 10 > letters:
            return name
    words = re.findall(r"[^\W\d_]+", text.lower())
    counts = {name: sum(word in known for word in words) for name, known in LANG_WORDS.items()}
    best = max(counts.values())
    if region in ENGLISH_REGIONS and counts["en"] * 2 >= best:
        return "en"
    found = [name for name, count in counts.items() if count == best]
    return found[0] if best and len(found) == 1 else ""


def clean_plain_text(text: str) -> str:
    """Strip HTML markup, normalize whitespace, preserve paragraphs, cap length."""
    collapsed = re.sub(r"\s+", " ", text)
    broken = re.sub(r"<\s*/?\s*(?:br|p|div|li)\b[^>]*>", "\n", collapsed, flags=re.IGNORECASE)
    unescaped = html.unescape(re.sub(r"<[^>]*>", " ", broken))
    lines = (
        " ".join(
            "".join(
                ch if (ch.isprintable() and not common.is_disallowed_text_char(ch)) else " "
                for ch in line
            ).split()
        )
        for line in unescaped.split("\n")
    )
    joined = "\n".join(line for line in lines if line)
    return common.truncate_utf8(joined, common.MAX_TEXT_BYTES)


def lending_stem(product: str | None) -> str | None:
    """Three-letter regional product stem safe for text lending."""
    if not product or product.count("-") != 2:
        return None
    _, form, code = product.split("-")
    if len(code) != 4 or form == OWN_FORM or code in ALONE_CODES:
        return None
    return code[:3]


def normalize_name(name: str) -> str:
    """Fold Unicode width, accents, punctuation, and trademarks for title matching."""
    text = unicodedata.normalize("NFKC", name).lower()
    text = re.sub(r"[™®©℠]|\(tm\)|\btm\b", "", text)
    text = "".join(
        ch
        for ch in unicodedata.normalize("NFKD", text)
        if not unicodedata.combining(ch) or ch in "\u3099\u309a"
    )
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"[&＆]", " and ", text)
    return re.sub(r"[\W_]+", "", text)


def normalize_demo_name(name: str) -> str:
    """Normalize a demo title after stripping regional demo suffixes."""
    text = unicodedata.normalize("NFKC", name)
    text = re.sub(r"\(demo [ab]\)|\(taiken-ban\)", "", text, flags=re.IGNORECASE)
    return normalize_name(DEMO_NOISE_RE.sub(" ", text))


def candidate_names(title: dict, normalizer=normalize_name) -> list[str]:
    """Collect distinct normalized primary and alternative names of length >= 3."""
    raw_names = [title.get("name") or ""]
    for alt in title.get("alternative_names") or []:
        raw_names.append(alt["name"] if isinstance(alt, dict) else str(alt))
    out = []
    for raw in raw_names:
        key = normalizer(raw)
        if len(key) >= 3 and key not in out:
            out.append(key)
    return out


def own_3dsdb_text(title: dict) -> str:
    """Return cleaned 3dsdb text only when the catalog trusts 3dsdb for this title."""
    if (title.get("description") or {}).get("source") != SOURCE_3DSDB:
        return ""
    return clean_plain_text((title.get("metadata_3dsdb") or {}).get("description") or "")


def _lang_rank(entry: tuple[str, tuple[str, str]]) -> tuple[int, str]:
    title_id, (_, lang) = entry
    if lang == "en":
        tier = 0
    elif lang in CJK_LAST:
        tier = 2 + CJK_LAST.index(lang)
    else:
        tier = 1
    return tier, title_id


class TextChooser3DS:
    """Selects each listed 3DS title's best 3dsdb description via stem and demo linking."""

    def __init__(self, titles: dict[str, dict], rows: list[dict[str, str]]):
        self.titles = titles
        self.kinds = {row["title"]: row["kind"] for row in rows}
        self.stems = {row["title"]: lending_stem(row["product"]) for row in rows}
        self.codes = {row["title"]: (row["product"] or "").split("-")[-1] for row in rows}

        self.own: dict[str, tuple[str, str]] = {}
        for tid in self.kinds:
            text = own_3dsdb_text(titles[tid])
            if text:
                self.own[tid] = (text, detect_language(text, self.codes[tid][-1:]))

        self.copies: dict[tuple[str, str], list[str]] = collections.defaultdict(list)
        self.by_full_name: dict[str, list[str]] = collections.defaultdict(list)
        for tid, kind in sorted(self.kinds.items()):
            st = self.stems[tid]
            if st:
                self.copies[(kind, st)].append(tid)
            if kind in ("game", "virtual_console", "dsiware"):
                for norm_name in candidate_names(titles[tid]):
                    self.by_full_name[norm_name].append(tid)

    def _lent(self, tid: str, kind: str) -> tuple[str, tuple[str, str]] | None:
        st = self.stems[tid]
        if not st:
            return None
        copies = self.copies.get((kind, st), [])
        return min(
            ((copy, self.own[copy]) for copy in copies if copy != tid and copy in self.own),
            key=_lang_rank,
            default=None,
        )

    def _of_copies(self, tid: str, kind: str) -> tuple[str, str, tuple[str, str]] | None:
        own = self.own.get(tid)
        lent = self._lent(tid, kind)
        if own and own[1] == "en":
            return "own_en", tid, own
        if lent and lent[1][1] == "en":
            return "sibling_en", lent[0], lent[1]
        if own:
            return "own_other", tid, own
        if lent:
            return "sibling_other", lent[0], lent[1]
        return None

    def _demo_targets(self, demo_id: str) -> list[tuple[str, str]]:
        title = self.titles[demo_id]
        targets: list[tuple[str, str]] = []
        linked = (title.get("relationships") or {}).get("base_titles") or []
        for base in linked:
            if self.kinds.get(base) == "game":
                targets.append(("demo_linked", base))
        st = self.stems[demo_id]
        if st:
            for base in self.copies.get(("game", st), []):
                if self.codes[base] == self.codes[demo_id]:
                    targets.append(("demo_code", base))
        demo_names = candidate_names(title, normalize_demo_name)
        for name in demo_names:
            for base in self.by_full_name.get(name, []):
                targets.append(("demo_name_equal", base))
        if not targets and demo_names:
            best: tuple[float, list[str]] | None = None
            for dname in demo_names:
                for fname, ids in self.by_full_name.items():
                    min_f = 5 if not fname.isascii() else 8
                    min_d = 5 if not dname.isascii() else 8
                    if len(fname) >= min_f and (fname in dname or (len(dname) >= min_d and fname.startswith(dname))):
                        ratio = min(len(fname), len(dname)) / max(len(fname), len(dname))
                        if ratio >= 0.5 and (best is None or ratio > best[0]):
                            best = (ratio, ids)
            if best is not None:
                for base in best[1]:
                    targets.append(("demo_name_contained", base))
        return targets

    def choose(self, tid: str) -> tuple[str, str, tuple[str, str]] | None:
        kind = self.kinds[tid]
        found = self._of_copies(tid, kind)
        if found or kind != "demo":
            return found
        for step, target in self._demo_targets(tid):
            chosen = self._of_copies(target, self.kinds[target])
            if chosen:
                return step, chosen[1], chosen[2]
        lent = self._lent(tid, "game")
        if lent:
            return "demo_sibling_region", lent[0], lent[1]
        return None


def extract_shots(title_id: str, title: dict, manifest_media: list[dict] | None) -> tuple[str, int]:
    """Return `(folder_leaf, count)` for verified 3dsdb screenshots, else `("", 0)`."""
    media = title.get("media")
    if not media and manifest_media:
        media = manifest_media
    numbers = []
    for item in media or []:
        if item.get("role") == "screenshot" and item.get("source") == SOURCE_3DSDB and item.get("status") == "available":
            match = SHOT_RE.search(item.get("path") or "")
            numbers.append(int(match.group(1)) if match else 0)
    said = (title.get("metadata_3dsdb") or {}).get("product_code")
    quality_flags = title.get("quality_flags") or []
    is_mismatched = DISAGREE_FLAG in quality_flags and lending_stem(said) != lending_stem(title.get("product_code"))
    if not numbers or is_mismatched:
        return "", 0
    if sorted(numbers) != list(range(1, len(numbers) + 1)):
        raise ValueError(f"screenshots of {title_id} are numbered {sorted(numbers)}")
    source = (title.get("sources") or {}).get(SOURCE_3DSDB) or {}
    meta_url = source.get("metadata_url") or ""
    parts = meta_url.rsplit("/", 2)
    if len(parts) != 3:
        raise ValueError(f"missing 3dsdb metadata_url for {title_id}")
    folder_path, url_tid, _ = parts
    if url_tid != title_id:
        raise ValueError(f"screenshots of {title_id} are filed under {url_tid}")
    folder_leaf = folder_path.rsplit("/", 1)[-1]
    if folder_leaf not in common.ALLOWED_SHOT_FOLDERS:
        raise ValueError(f"unsupported 3dsdb screenshot folder {folder_leaf!r} for {title_id}")
    return folder_leaf, min(len(numbers), common.MAX_SHOTS)


def load_gametdb(xml_path: Path) -> dict[str, tuple[str, dict[str, str]]]:
    """Load GameTDB XML synopses filtered against short or alias stubs."""
    root = ET.parse(xml_path).getroot()
    out: dict[str, tuple[str, dict[str, str]]] = {}
    for game in root.iter("game"):
        gid = (game.findtext("id") or "").strip().upper()
        if not gid:
            continue
        gtype = (game.findtext("type") or "").strip()
        locs: dict[str, str] = {}
        for locale in game.findall("locale"):
            lang = (locale.get("lang") or "").strip().upper()
            raw_syn = (locale.findtext("synopsis") or "").strip()
            if len(raw_syn) >= 40 and not STUB_RE.match(raw_syn):
                cleaned = clean_plain_text(raw_syn)
                if len(cleaned) >= 40:
                    locs[lang] = cleaned
        if locs:
            out[gid] = (gtype, locs)
    return out


def pick_gametdb_lang(locs: dict[str, str]) -> tuple[str, str]:
    """Choose best language from a GameTDB synopsis dict (English first)."""
    for code in GAMETDB_LANG_ORDER:
        if code in locs:
            return GAMETDB_ISO_MAP.get(code, code.lower()[:2]), locs[code]
    first = min(locs)
    return GAMETDB_ISO_MAP.get(first, first.lower()[:2]), locs[first]


def build_stem_index(
    entries: dict[str, tuple[str, dict[str, str]]],
    allowed_types: set[str] | None = None,
) -> dict[str, list[tuple[str, dict[str, str]]]]:
    """Index 4-character GameTDB IDs by their 3-character regional stem."""
    stems: dict[str, list[tuple[str, dict[str, str]]]] = collections.defaultdict(list)
    for gid, (gtype, locs) in sorted(entries.items()):
        if len(gid) == 4 and (allowed_types is None or gtype in allowed_types):
            stems[gid[:3]].append((gid, locs))
    return stems


def lookup_gametdb(
    code: str,
    entries: dict[str, tuple[str, dict[str, str]]],
    stems: dict[str, list[tuple[str, dict[str, str]]]],
    *,
    allowed_types: set[str] | None = None,
) -> tuple[str, str] | None:
    """Resolve a 4-character product code against GameTDB by exact ID then 3-letter stem."""
    if len(code) != 4 or code in ALONE_CODES:
        return None
    direct = entries.get(code)
    if direct is not None and (allowed_types is None or direct[0] in allowed_types):
        return pick_gametdb_lang(direct[1])
    siblings = stems.get(code[:3])
    if not siblings:
        return None
    for _, locs in siblings:
        if "EN" in locs:
            return pick_gametdb_lang(locs)
    return pick_gametdb_lang(siblings[0][1])


def pack_shard_payload(
    platform: str,
    items: list[tuple[str, str, str, str, str, int, str]],
    *,
    max_raw_bytes: int = common.MAX_SHARD_RAW_BYTES,
    max_z_bytes: int = common.MAX_SHARD_COMPRESSED_BYTES,
) -> tuple[bytes, bytes, int, int]:
    """Pack sorted items into `(raw_bytes, zlib_bytes, key_count, text_count)`.

    Each item is `(key, source, lang, text, shot_folder, shot_count, shot_id)`.
    """
    common.validate_slug_ascii(platform, common.MAX_PLATFORM_LEN, context="shard platform")
    texts: list[tuple[str, str, str]] = []
    text_ids: dict[tuple[str, str, str], int] = {}
    index_lines: list[str] = []
    prev_key = ""

    for key, source, lang, text, shot_folder, shot_count, shot_id in sorted(items, key=lambda row: row[0]):
        common.validate_ascii_graphic_key(key, max_len=common.MAX_KEY_LEN, context=f"{platform} shard key")
        if prev_key and key == prev_key:
            raise ValueError(f"{platform} shard contains duplicate key {key!r}")
        prev_key = key

        text_idx = ""
        if text:
            common.validate_plain_text(text, context=f"{platform} shard {key} description", allow_lf_tab=True)
            if len(text.encode("utf-8")) > common.MAX_TEXT_BYTES:
                raise ValueError(
                    f"{platform} shard {key} description exceeds {common.MAX_TEXT_BYTES} UTF-8 bytes"
                )
            common.validate_slug_ascii(source, common.MAX_SOURCE_LEN, context=f"{platform} shard {key} source")
            if lang and not common.LANG_RE.match(lang):
                raise ValueError(f"{platform} shard {key} invalid lang {lang!r}")
            token = (source, lang, text)
            if token not in text_ids:
                text_ids[token] = len(texts)
                texts.append(token)
            text_idx = str(text_ids[token])

        if shot_count:
            if isinstance(shot_count, bool) or not isinstance(shot_count, int) or not (1 <= shot_count <= common.MAX_SHOTS):
                raise ValueError(f"{platform} shard {key} invalid shot_count {shot_count!r}")
            if shot_folder not in common.ALLOWED_SHOT_FOLDERS:
                raise ValueError(f"{platform} shard {key} invalid shot_folder {shot_folder!r}")
            target_id = shot_id or key
            if not common.TITLE_ID_RE.match(target_id):
                raise ValueError(f"{platform} shard {key} invalid shot target_id {target_id!r}")

        folder_col = shot_folder if shot_count else ""
        count_col = str(shot_count) if shot_count else ""
        shot_id_col = shot_id if shot_count else ""
        if text_idx or shot_count:
            index_lines.append(f"I\t{key}\t{text_idx}\t{folder_col}\t{count_col}\t{shot_id_col}")

    lines = [f"kgb-desc\t{common.SCHEMA_VERSION}\t{platform}", *index_lines]
    for tidx, (source, lang, text) in enumerate(texts):
        escaped = common.escape_tsv_text(text)
        common.validate_plain_text(escaped, context=f"{platform} shard text #{tidx}", allow_lf_tab=False)
        lines.append(f"T\t{tidx}\t{source}\t{lang}\t{escaped}")

    raw = ("\n".join(lines) + "\n").encode("utf-8")
    if len(raw) > max_raw_bytes:
        raise ValueError(
            f"{platform} shard raw size {len(raw)} exceeds limit {max_raw_bytes} bytes"
        )
    packed = common.compress_zlib(raw)
    if len(packed) > max_z_bytes:
        raise ValueError(
            f"{platform} shard compressed size {len(packed)} exceeds limit {max_z_bytes} bytes"
        )
    inflated = common.verify_zlib_stream(
        packed,
        max_packed=max_z_bytes,
        max_raw=max_raw_bytes,
        context=f"{platform} shard",
    )
    if inflated != raw:
        raise ValueError(f"{platform} shard zlib round-trip mismatch")
    return raw, packed, len(index_lines), len(texts)


def write_platform_shards(
    out_dir: Path,
    platform: str,
    buckets: dict[int, list[tuple[str, str, str, str, str, int, str]]],
) -> dict:
    """Write all 256 `.z` shards plus `manifest.tsv` for one platform and return stats."""
    common.validate_slug_ascii(platform, common.MAX_PLATFORM_LEN, context="shard platform")
    pdir = out_dir / "desc" / platform
    pdir.mkdir(parents=True, exist_ok=True)
    manifest_lines = ["shard\traw_bytes\tz_bytes\tkeys\ttexts\tsha256"]

    raw_sizes: list[int] = []
    z_sizes: list[int] = []
    total_keys = 0
    total_texts = 0
    with_desc = 0
    with_shots = 0

    for bucket in range(common.SHARD_COUNT):
        items = buckets.get(bucket, [])
        for _, _, _, text, _, shot_count, _ in items:
            if text:
                with_desc += 1
            if shot_count:
                with_shots += 1
        raw, packed, key_count, text_count = pack_shard_payload(platform, items)
        shard_hex = f"{bucket:02x}"
        shard_path = pdir / f"{shard_hex}.z"
        shard_path.write_bytes(packed)
        digest = common.sha256_bytes(packed)
        manifest_lines.append(
            f"{shard_hex}\t{len(raw)}\t{len(packed)}\t{key_count}\t{text_count}\t{digest}"
        )
        raw_sizes.append(len(raw))
        z_sizes.append(len(packed))
        total_keys += key_count
        total_texts += text_count

    manifest_bytes = ("\n".join(manifest_lines) + "\n").encode("utf-8")
    common.validate_manifest_bytes(manifest_bytes, context=f"{platform} manifest.tsv")
    manifest_path = pdir / "manifest.tsv"
    manifest_path.write_bytes(manifest_bytes)

    sorted_raw = sorted(raw_sizes)
    sorted_z = sorted(z_sizes)
    return {
        "platform": platform,
        "indexed_keys": total_keys,
        "with_desc": with_desc,
        "with_shots": with_shots,
        "unique_shard_texts": total_texts,
        "total_raw_bytes": sum(raw_sizes),
        "total_z_bytes": sum(z_sizes),
        "raw_min": sorted_raw[0],
        "raw_median": int(statistics.median(sorted_raw)),
        "raw_p95": sorted_raw[int(common.SHARD_COUNT * 0.95)],
        "raw_max": sorted_raw[-1],
        "z_min": sorted_z[0],
        "z_median": int(statistics.median(sorted_z)),
        "z_p95": sorted_z[int(common.SHARD_COUNT * 0.95)],
        "z_max": sorted_z[-1],
        "manifest_sha256": common.sha256_bytes(manifest_bytes),
    }


def write_shots_table(out_path: Path, header: str, rows: list[str]) -> dict:
    """Write a deterministic gzipped screenshot pointer table and return summary metrics."""
    raw = ("\n".join([header, *rows]) + "\n").encode("utf-8")
    if len(raw) > common.MAX_SHOTS_RAW_BYTES:
        raise ValueError(f"{out_path}: shots table raw size {len(raw)} exceeds limit {common.MAX_SHOTS_RAW_BYTES}")
    packed = common.compress_gzip(raw)
    if len(packed) > common.MAX_SHOTS_PACKED_BYTES:
        raise ValueError(
            f"{out_path}: shots table packed size {len(packed)} exceeds limit {common.MAX_SHOTS_PACKED_BYTES}"
        )
    inflated = common.verify_gzip_stream(
        packed,
        max_packed=common.MAX_SHOTS_PACKED_BYTES,
        max_raw=common.MAX_SHOTS_RAW_BYTES,
        context=str(out_path),
    )
    if inflated != raw:
        raise ValueError(f"{out_path}: gzip round-trip mismatch")
    common.write_bytes_atomic(out_path, packed)
    return {
        "rows": len(rows),
        "raw_bytes": len(raw),
        "packed_bytes": len(packed),
        "raw_sha256": common.sha256_bytes(raw),
        "packed_sha256": common.sha256_bytes(packed),
    }


def build_3ds_shards(
    out_dir: Path,
    games_json: Path,
    games_tsv: Path,
    media_manifest: Path | None,
    gtdb_3ds: dict[str, tuple[str, dict[str, str]]] | None,
    gtdb_ds: dict[str, tuple[str, dict[str, str]]] | None,
) -> tuple[dict, dict, dict[str, tuple[str, tuple[str, str] | None, str, int]], str]:
    """Build 3DS 256-shard descriptions + `shots/3ds.shots.tsv.gz` + DSiWare lookup map."""
    catalogue = json.loads(games_json.read_text(encoding="utf-8"))
    commit = ((catalogue.get("sources") or {}).get(SOURCE_3DSDB) or {}).get("commit") or ""
    manifest_titles: dict[str, list[dict]] = {}
    if media_manifest is not None:
        manifest_data = json.loads(media_manifest.read_text(encoding="utf-8"))
        manifest_commit = manifest_data.get("source_commit") or ""
        if commit and manifest_commit and commit != manifest_commit:
            raise ValueError(
                f"3dsdb commit mismatch: games.json has {commit}, media-manifest has {manifest_commit}"
            )
        if not commit:
            commit = manifest_commit
        manifest_titles = manifest_data.get("titles") or {}

    titles = catalogue["titles"]
    _, all_rows = common.read_tsv_dicts(games_tsv)
    rows = [row for row in all_rows if row["kind"] in LISTED_KINDS]

    chooser = TextChooser3DS(titles, rows)
    stems_3ds = build_stem_index(gtdb_3ds) if gtdb_3ds else {}
    dsi_types = {"DSiWare", "DSi"}
    stems_dsi = build_stem_index(gtdb_ds, allowed_types=dsi_types) if gtdb_ds else {}

    buckets: dict[int, list[tuple[str, str, str, str, str, int, str]]] = collections.defaultdict(list)
    shot_rows: list[str] = []
    dsiware_by_code: dict[str, tuple[str, tuple[str, str] | None, str, int]] = {}
    source_counts: collections.Counter[str] = collections.Counter()
    step_counts: collections.Counter[str] = collections.Counter()

    for row in sorted(rows, key=lambda item: item["title"]):
        tid = row["title"]
        kind = row["kind"]
        product = row["product"]
        title_obj = titles[tid]

        chosen = chooser.choose(tid)
        source = ""
        lang = ""
        text = ""
        if chosen is not None:
            step, _, (text, lang) = chosen
            source = SOURCE_3DSDB
            step_counts[step] += 1
        else:
            parts = (product or "").split("-")
            code = parts[-1].upper() if len(parts) == 3 else ""
            is_kiosk = len(parts) == 3 and parts[1] == OWN_FORM
            if not is_kiosk and len(code) == 4:
                if kind == "dsiware" and gtdb_ds:
                    gt = lookup_gametdb(code, gtdb_ds, stems_dsi, allowed_types=dsi_types)
                elif kind != "dsiware" and gtdb_3ds:
                    gt = lookup_gametdb(code, gtdb_3ds, stems_3ds)
                else:
                    gt = None
                if gt is not None:
                    lang, text = gt
                    source = "gametdb"
                    step_counts["gametdb_fill"] += 1

        if source:
            source_counts[source] += 1
        else:
            step_counts["none"] += 1

        folder, count = extract_shots(tid, title_obj, manifest_titles.get(tid))
        if count:
            shot_rows.append(f"{tid}\t{folder}\t{count}")

        if kind == "dsiware":
            parts = (product or "").split("-")
            code = parts[-1].upper() if len(parts) == 3 else ""
            if len(code) == 4:
                prev = dsiware_by_code.get(code)
                entry_text = (text, lang) if source == SOURCE_3DSDB and text else None
                if prev is None or (prev[3] == 0 and count > 0) or (prev[1] is None and entry_text is not None):
                    dsiware_by_code[code] = (tid, entry_text, folder, count)

        skey = common.shard_key_3ds(tid, product)
        bucket = common.shard_bucket(skey)
        if text or count:
            buckets[bucket].append((tid, source, lang, text, folder, count, ""))

    stats = write_platform_shards(out_dir, "3ds", buckets)
    stats["listed_titles"] = len(rows)
    stats["sources"] = dict(sorted(source_counts.items()))
    stats["steps"] = dict(sorted(step_counts.items()))
    shots_stats = write_shots_table(out_dir / "shots" / "3ds.shots.tsv.gz", "title\tfolder\tcount", shot_rows)
    return stats, shots_stats, dsiware_by_code, commit


def build_ds_platform_shards(
    out_dir: Path,
    platform: str,
    table_tsv: Path,
    gtdb_ds: dict[str, tuple[str, dict[str, str]]],
    dsiware_by_code: dict[str, tuple[str, tuple[str, str] | None, str, int]] | None = None,
) -> tuple[dict, dict | None]:
    """Build 256-shard descriptions for `nds` or `dsi` from retro table + GameTDB."""
    _, rows = common.read_tsv_dicts(table_tsv)
    stems_ds = build_stem_index(gtdb_ds)
    code_counts: collections.Counter[str] = collections.Counter()
    for row in rows:
        code = (row.get("code") or "").strip().upper()
        if common.CODE4_RE.match(code):
            code_counts[code] += 1

    buckets: dict[int, list[tuple[str, str, str, str, str, int, str]]] = collections.defaultdict(list)
    shot_rows: list[str] = []
    source_counts: collections.Counter[str] = collections.Counter()
    covered_rows = 0

    for code in sorted(code_counts):
        source = ""
        lang = ""
        text = ""
        folder = ""
        shot_count = 0
        shot_id = ""

        gt = lookup_gametdb(code, gtdb_ds, stems_ds)
        if gt is not None:
            lang, text = gt
            source = "gametdb"

        if platform == "dsi" and dsiware_by_code and code in dsiware_by_code:
            tid, dsdb_text, dsdb_folder, dsdb_count = dsiware_by_code[code]
            if not text and dsdb_text is not None:
                text, lang = dsdb_text
                source = SOURCE_3DSDB
            if dsdb_count:
                folder = dsdb_folder
                shot_count = dsdb_count
                shot_id = tid
                shot_rows.append(f"{code}\t{folder}\t{shot_count}\t{shot_id}")

        if source:
            source_counts[source] += 1
            covered_rows += code_counts[code]

        if text or shot_count:
            bucket = common.shard_bucket(common.shard_key_code(code))
            buckets[bucket].append((code, source, lang, text, folder, shot_count, shot_id))

    stats = write_platform_shards(out_dir, platform, buckets)
    stats["table_rows"] = len(rows)
    stats["rows_with_code"] = sum(code_counts.values())
    stats["distinct_codes"] = len(code_counts)
    stats["covered_rows"] = covered_rows
    stats["sources"] = dict(sorted(source_counts.items()))

    shots_stats = None
    if platform == "dsi" and shot_rows:
        shots_stats = write_shots_table(
            out_dir / "shots" / "dsi.shots.tsv.gz",
            "code\tfolder\tcount\ttitle",
            shot_rows,
        )
    return stats, shots_stats


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build deterministic 256-shard description and screenshot pointer archives."
    )
    parser.add_argument("--out-dir", type=Path, required=True, help="Output directory for desc/ and shots/")
    parser.add_argument("--games-json", type=Path, help="Path to 3DS catalogue games.json")
    parser.add_argument("--media-manifest", type=Path, help="Optional media-manifest.json for commit verification")
    parser.add_argument("--games-tsv", type=Path, help="Path to 3ds-games-info games.tsv")
    parser.add_argument("--gametdb-3ds", type=Path, help="Optional GameTDB 3dstdb.xml path")
    parser.add_argument("--gametdb-ds", type=Path, help="Optional GameTDB dstdb.xml path")
    parser.add_argument("--nds-tsv", type=Path, help="Optional retro-games-info nds.tsv path")
    parser.add_argument("--dsi-tsv", type=Path, help="Optional retro-games-info dsi.tsv path")
    parser.add_argument("--report-json", type=Path, help="Optional JSON summary report output path")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    gtdb_3ds = load_gametdb(args.gametdb_3ds) if args.gametdb_3ds else None
    gtdb_ds = load_gametdb(args.gametdb_ds) if args.gametdb_ds else None

    report: dict = {"platforms": {}, "shots": {}, "3dsdb_commit": ""}
    dsiware_by_code: dict[str, tuple[str, tuple[str, str] | None, str, int]] = {}

    if args.games_json or args.games_tsv:
        if not (args.games_json and args.games_tsv):
            raise ValueError("--games-json and --games-tsv must be provided together")
        stats_3ds, shots_3ds, dsiware_by_code, commit = build_3ds_shards(
            args.out_dir,
            args.games_json,
            args.games_tsv,
            args.media_manifest,
            gtdb_3ds,
            gtdb_ds,
        )
        report["platforms"]["3ds"] = stats_3ds
        report["shots"]["3ds"] = shots_3ds
        report["3dsdb_commit"] = commit

    if args.nds_tsv:
        if gtdb_ds is None:
            raise ValueError("--nds-tsv requires --gametdb-ds")
        stats_nds, _ = build_ds_platform_shards(args.out_dir, "nds", args.nds_tsv, gtdb_ds)
        report["platforms"]["nds"] = stats_nds

    if args.dsi_tsv:
        if gtdb_ds is None:
            raise ValueError("--dsi-tsv requires --gametdb-ds")
        stats_dsi, shots_dsi = build_ds_platform_shards(
            args.out_dir,
            "dsi",
            args.dsi_tsv,
            gtdb_ds,
            dsiware_by_code=dsiware_by_code,
        )
        report["platforms"]["dsi"] = stats_dsi
        if shots_dsi is not None:
            report["shots"]["dsi"] = shots_dsi

    if not report["platforms"]:
        raise ValueError("no platforms selected: pass --games-json/--games-tsv and/or --nds-tsv/--dsi-tsv")

    if args.report_json:
        args.report_json.parent.mkdir(parents=True, exist_ok=True)
        args.report_json.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    for platform, info in sorted(report["platforms"].items()):
        print(
            f"{platform}: keys={info['indexed_keys']} desc={info['with_desc']} "
            f"shots={info['with_shots']} total_z={info['total_z_bytes']}B "
            f"z_med={info['z_median']}B z_max={info['z_max']}B raw_max={info['raw_max']}B"
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ValueError as err:
        print(f"error: {err}", file=sys.stderr)
        raise SystemExit(1) from None
