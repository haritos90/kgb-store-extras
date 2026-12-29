"""Shared v2 format constants, binary pack helpers, and validators."""

import hashlib
import importlib.util
import re
import struct
import sys
import zlib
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

SCHEMA_VERSION_V2 = 2

KGBD_MAGIC = b"KGBD1Z32"
KGBD_HEADER_SIZE = 32
KGBD_ENTRY_SIZE = 20
KGBD_BLOCK_DIR_SIZE = 16
KGBD_NO_BLOCK = 0xFFFF
KGBD_REC_FLAG_SHOT_TID = 0x01

MAX_DESC_PACK_BYTES = 8_388_608
MAX_DESC_PACK_ENTRIES = 65_536
MAX_DESC_PACK_BLOCKS = 4_096
MAX_DESC_PACK_BLOCK_RAW = 32_768
MAX_DESC_PACK_BLOCK_Z = 32_768
MAX_DESC_PACK_REC_LEN = 4_112

SHOT_FOLDER_TO_U8: dict[str, int] = {
    "": 0,
    "base": 1,
    "digital-demos": 2,
    "dsiware": 3,
    "kiosk-demos": 4,
    "region-free": 5,
    "unknown-other": 6,
    "virtual-console": 7,
}
U8_TO_SHOT_FOLDER: dict[int, str] = {val: key for key, val in SHOT_FOLDER_TO_U8.items()}

DESC_SOURCE_TO_U8: dict[str, int] = {
    "other": 0,
    "3dsdb": 1,
    "gametdb": 2,
    "wikipedia": 3,
}
U8_TO_DESC_SOURCE: dict[int, str] = {val: key for key, val in DESC_SOURCE_TO_U8.items()}

RANKS_V2_HEADER = (
    "game_key\tpop_rank\tpop_score\tsales_k\twiki_views_30d\t"
    "ra_players\tra_achievements\tra_points\tra_ratio_x100\tsignal_src\tbadges_mask"
)
MAX_POP_SCORE = 10_000
MAX_SIGNAL_SRC = 0xFF

SIGNAL_IR_SALES = 1 << 0
SIGNAL_WIKIMEDIA = 1 << 1
SIGNAL_RA = 1 << 2
SIGNAL_CURATED = 1 << 3
SIGNAL_CATALOG = 1 << 4

BADGE_MILLION_SELLER = 1 << 0
BADGE_MULTI_MILLION = 1 << 1
BADGE_TOP_POPULAR = 1 << 2
BADGE_HAS_ACHIEVEMENTS = 1 << 3
BADGE_HARDCORE_CHALLENGE = 1 << 4
BADGE_HIDDEN_GEM = 1 << 5
BADGE_MULTIPLAYER = 1 << 6
BADGE_NEW_3DS = 1 << 7

MOOD_BITS: dict[str, int] = {
    "cozy": 1 << 0,
    "epic_story": 1 << 1,
    "quick_burst": 1 << 2,
    "high_skill": 1 << 3,
    "co_op_party": 1 << 4,
    "explore": 1 << 5,
    "tactics": 1 << 6,
    "speed": 1 << 7,
    "spooky": 1 << 8,
    "retro_icon": 1 << 9,
    "portable_gem": 1 << 10,
    "creative": 1 << 11,
}

HUB_HEADER = "kgb-hub\t1"
MAX_HUB_PACKED_BYTES = 98_304
MAX_HUB_RAW_BYTES = 393_216
MAX_HUB_SHELVES = 32
MAX_HUB_SHELF_ITEMS = 500
MAX_HUB_GAMES = 1_500
MAX_HUB_ROWS = 4_096
MAX_HUB_SHELF_ID_LEN = 32
MAX_HUB_SHELF_TITLE_LEN = 48
MAX_HUB_SHELF_SUBTITLE_LEN = 64
MAX_HUB_TITLE_LEN = 80
MAX_HUB_GENRES_LEN = 64
MAX_HUB_PUBLISHER_LEN = 64
MAX_BLURB_BYTES = 64
MIN_YEAR = 1970
MAX_YEAR = 2100

ALLOWED_HUB_SHELF_KINDS = frozenset(
    {
        "spotlight",
        "bestsellers",
        "top_ra",
        "mood",
        "era",
        "collection",
        "hidden_gems",
    }
)

ALLOWED_HUB_GENRES = frozenset(
    {
        "action",
        "adventure",
        "arcade",
        "board",
        "communication",
        "education",
        "fighting",
        "lifestyle",
        "multiplayer",
        "music",
        "party",
        "platformer",
        "puzzle",
        "racing",
        "rpg",
        "shooter",
        "simulation",
        "sports",
        "strategy",
        "training",
        "utility",
    }
)

ICON_HASH_RE = re.compile(r"^[0-9a-f]{16}$")
GENRES_RE = re.compile(r"^[a-z0-9_-]+(?:\|[a-z0-9_-]+)*$")

STORE_PLATFORMS_26: tuple[str, ...] = (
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
    "vb",
    "fds",
    "ngp",
    "ngpc",
    "ws",
    "wsc",
    "a2600",
    "a7800",
    "lynx",
    "32x",
    "sg1000",
    "n64",
)


def desc_pack_key_hashes(key: str) -> tuple[int, int]:
    """Return `(key_hash_u64, key_crc32_u32)` for `key` uppercased as ASCII."""
    upper = key.upper().encode("ascii")
    digest = hashlib.sha256(upper).digest()
    key_hash = int.from_bytes(digest[:8], "big")
    key_crc32 = zlib.crc32(upper) & 0xFFFF_FFFF
    return key_hash, key_crc32


def icon_hash_hex(game_key: str) -> str:
    """Deterministic 16-hex icon key hash `SHA-256(key.trim().upper())[0..8]`."""
    token = game_key.strip().upper().encode("ascii")
    return hashlib.sha256(token).hexdigest()[:16]


def parse_moods_spec(spec: str, *, context: str = "moods") -> int:
    """Convert pipe-delimited mood names into a 16-bit `mood_mask`."""
    if not spec:
        return 0
    mask = 0
    for part in spec.split("|"):
        name = part.strip()
        if name not in MOOD_BITS:
            raise ValueError(f"{context}: unknown mood name {name!r}")
        mask |= MOOD_BITS[name]
    return mask


def parse_opt_uint(text: str, *, min_val: int = 0, max_val: int, context: str) -> int | None:
    """Parse optional canonical non-negative integer within bounds."""
    if not text:
        return None
    return common.parse_canon_uint(text, min_val=min_val, max_val=max_val, context=context)


def parse_u32_mask(text: str, *, max_val: int = common.U32_MAX, context: str = "mask") -> int:
    """Parse canonical decimal or `0x`-prefixed hex bitmask."""
    if not text:
        return 0
    if text.startswith(("0x", "0X")):
        hex_part = text[2:]
        if not hex_part or len(hex_part) > 8 or any(ch not in "0123456789abcdefABCDEF" for ch in hex_part):
            raise ValueError(f"{context}: invalid hex mask {text!r}")
        val = int(hex_part, 16)
        if val > max_val:
            raise ValueError(f"{context}: mask {val} exceeds {max_val}")
        return val
    return common.parse_canon_uint(text, min_val=0, max_val=max_val, context=context)


def verify_desc_pack_bytes(blob: bytes, *, context: str = "desc.kgbd") -> dict:
    """Strictly verify a `KGBD1-Z32` solid description pack and return metrics."""
    size = len(blob)
    if size < KGBD_HEADER_SIZE:
        raise ValueError(f"{context}: truncated header ({size} bytes)")
    if size > MAX_DESC_PACK_BYTES:
        raise ValueError(f"{context}: size {size} exceeds limit {MAX_DESC_PACK_BYTES}")

    magic, flags, entry_size, entry_count, block_count, block_table_off, data_off, hdr_crc = struct.unpack_from(
        "<8sHHIIIII", blob, 0
    )
    if magic != KGBD_MAGIC:
        raise ValueError(f"{context}: bad magic {magic!r}")
    if flags != 0:
        raise ValueError(f"{context}: unsupported header flags {flags}")
    if entry_size != KGBD_ENTRY_SIZE:
        raise ValueError(f"{context}: unexpected entry_size {entry_size}")
    if entry_count > MAX_DESC_PACK_ENTRIES:
        raise ValueError(f"{context}: entry_count {entry_count} exceeds {MAX_DESC_PACK_ENTRIES}")
    if block_count > MAX_DESC_PACK_BLOCKS:
        raise ValueError(f"{context}: block_count {block_count} exceeds {MAX_DESC_PACK_BLOCKS}")

    expected_bt_off = KGBD_HEADER_SIZE + entry_count * KGBD_ENTRY_SIZE
    expected_data_off = expected_bt_off + block_count * KGBD_BLOCK_DIR_SIZE
    if block_table_off != expected_bt_off:
        raise ValueError(f"{context}: block_table_off {block_table_off} != {expected_bt_off}")
    if data_off != expected_data_off or data_off > size:
        raise ValueError(f"{context}: data_off {data_off} invalid (expected {expected_data_off}, file {size})")

    actual_hdr_crc = zlib.crc32(blob[:28]) & 0xFFFF_FFFF
    if hdr_crc != actual_hdr_crc:
        raise ValueError(f"{context}: header CRC32 mismatch (0x{hdr_crc:08x} != 0x{actual_hdr_crc:08x})")

    # Verify block directory and inflate every block once.
    blocks_raw: list[bytes] = []
    cursor = data_off
    total_raw = 0
    max_raw = 0
    max_block_z = 0
    for bidx in range(block_count):
        off = block_table_off + bidx * KGBD_BLOCK_DIR_SIZE
        file_off, z_len, raw_len, raw_crc = struct.unpack_from("<IIII", blob, off)
        if file_off != cursor:
            raise ValueError(f"{context}: block {bidx} file_off {file_off} != {cursor}")
        if raw_len == 0 or raw_len > MAX_DESC_PACK_BLOCK_RAW:
            raise ValueError(f"{context}: block {bidx} raw_len {raw_len} out of bounds")
        if z_len < 6 or z_len > MAX_DESC_PACK_BLOCK_Z or file_off + z_len > size:
            raise ValueError(f"{context}: block {bidx} z_len {z_len} out of bounds")
        z_slice = blob[file_off : file_off + z_len]
        raw_block = common.verify_zlib_stream(
            z_slice,
            max_packed=MAX_DESC_PACK_BLOCK_Z,
            max_raw=MAX_DESC_PACK_BLOCK_RAW,
            context=f"{context} block #{bidx}",
        )
        if len(raw_block) != raw_len:
            raise ValueError(f"{context}: block {bidx} inflated len {len(raw_block)} != {raw_len}")
        actual_crc = zlib.crc32(raw_block) & 0xFFFF_FFFF
        if actual_crc != raw_crc:
            raise ValueError(f"{context}: block {bidx} raw CRC32 mismatch")
        blocks_raw.append(raw_block)
        cursor += z_len
        total_raw += raw_len
        max_raw = max(max_raw, raw_len)
        max_block_z = max(max_block_z, z_len)

    if cursor != size:
        raise ValueError(f"{context}: trailing bytes after blocks ({size - cursor} B)")

    # Verify sorted 20-byte key index and every referenced record payload.
    prev_pair: tuple[int, int] | None = None
    with_desc = 0
    with_shots = 0
    checked_slices: dict[tuple[int, int, int], bool] = {}

    for eidx in range(entry_count):
        off = KGBD_HEADER_SIZE + eidx * KGBD_ENTRY_SIZE
        key_hash, block_idx, block_off, rec_len, shot_folder, shot_count, key_crc = struct.unpack_from(
            "<QHHHBBI", blob, off
        )
        pair = (key_hash, key_crc)
        if prev_pair is not None and pair <= prev_pair:
            raise ValueError(f"{context}: entry #{eidx} index not strictly ascending at {pair}")
        prev_pair = pair

        if shot_folder > 7 or shot_count > common.MAX_SHOTS:
            raise ValueError(f"{context}: entry #{eidx} invalid shot fields ({shot_folder}, {shot_count})")
        if (shot_folder == 0) != (shot_count == 0):
            raise ValueError(f"{context}: entry #{eidx} inconsistent shot folder/count ({shot_folder}, {shot_count})")
        if shot_count > 0:
            with_shots += 1

        if block_idx == KGBD_NO_BLOCK:
            if block_off != 0 or rec_len != 0 or shot_count == 0:
                raise ValueError(f"{context}: entry #{eidx} invalid shots-only index entry")
            continue

        if block_idx >= block_count:
            raise ValueError(f"{context}: entry #{eidx} block_idx {block_idx} >= {block_count}")
        if rec_len < 4 or rec_len > MAX_DESC_PACK_REC_LEN:
            raise ValueError(f"{context}: entry #{eidx} rec_len {rec_len} out of bounds")
        raw_block = blocks_raw[block_idx]
        if block_off + rec_len > len(raw_block):
            raise ValueError(f"{context}: entry #{eidx} record slice exceeds block length")

        slice_key = (block_idx, block_off, rec_len)
        has_text = checked_slices.get(slice_key)
        if has_text is None:
            rec = raw_block[block_off : block_off + rec_len]
            source_u8 = rec[0]
            lang_b = rec[1:3]
            rec_flags = rec[3]
            if source_u8 not in U8_TO_DESC_SOURCE:
                raise ValueError(f"{context}: entry #{eidx} invalid source code {source_u8}")
            if lang_b != b"\x00\x00" and not (
                97 <= lang_b[0] <= 122 and 97 <= lang_b[1] <= 122
            ):
                raise ValueError(f"{context}: entry #{eidx} invalid lang bytes {lang_b!r}")
            if rec_flags & ~KGBD_REC_FLAG_SHOT_TID:
                raise ValueError(f"{context}: entry #{eidx} reserved rec_flags set: 0x{rec_flags:02x}")
            text_start = 4
            if rec_flags & KGBD_REC_FLAG_SHOT_TID:
                if rec_len < 12:
                    raise ValueError(f"{context}: entry #{eidx} truncated shot_title_id record")
                text_start = 12
            text_bytes = rec[text_start:]
            if len(text_bytes) > common.MAX_TEXT_BYTES:
                raise ValueError(f"{context}: entry #{eidx} text exceeds {common.MAX_TEXT_BYTES} bytes")
            if not text_bytes and not (rec_flags & KGBD_REC_FLAG_SHOT_TID):
                raise ValueError(f"{context}: entry #{eidx} empty text without shot_title_id")
            if text_bytes:
                try:
                    text = text_bytes.decode("utf-8")
                except UnicodeDecodeError as err:
                    raise ValueError(f"{context}: entry #{eidx} invalid UTF-8: {err}") from None
                common.validate_plain_text(text, context=f"{context} entry #{eidx}", allow_lf_tab=True)
            has_text = bool(text_bytes)
            checked_slices[slice_key] = has_text

        if (raw_block[block_off + 3] & KGBD_REC_FLAG_SHOT_TID) and shot_count == 0:
            raise ValueError(f"{context}: entry #{eidx} shot_title_id flag set with shot_count=0")
        if has_text:
            with_desc += 1

    return {
        "sha256": common.sha256_bytes(blob),
        "raw_bytes": total_raw,
        "packed_bytes": size,
        "entry_count": entry_count,
        "block_count": block_count,
        "max_raw": max_raw,
        "max_block_z": max_block_z,
        "with_desc": with_desc,
        "with_shots": with_shots,
        "unique_records": len(checked_slices),
    }


def verify_ranks_v2_packed(packed: bytes, *, context: str = "ranks.tsv.gz") -> tuple[bytes, list[str]]:
    """Strictly verify packed 11-column v2 ranks gzip bytes and return `(raw, lines)`."""
    raw = common.verify_gzip_stream(
        packed,
        max_packed=common.MAX_RANKS_PACKED_BYTES,
        max_raw=common.MAX_RANKS_RAW_BYTES,
        context=context,
    )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as err:
        raise ValueError(f"{context}: invalid UTF-8: {err}") from None

    lines = common.split_lf_lines(text, context=context)
    if not lines or lines[0] != RANKS_V2_HEADER:
        raise ValueError(f"{context}: invalid ranks v2 header {lines[:1]}")

    row_lines = lines[1:]
    if len(row_lines) > common.MAX_RANKS_ROWS:
        raise ValueError(f"{context}: {len(row_lines)} rows exceed limit {common.MAX_RANKS_ROWS}")

    prev_key = ""
    for lineno, line in enumerate(row_lines, start=2):
        cols = line.split("\t")
        if len(cols) != 11:
            raise ValueError(f"{context}:{lineno}: expected 11 columns, got {len(cols)}")
        (
            key,
            pop_rank_col,
            pop_score_col,
            sales_col,
            wiki_col,
            players_col,
            ach_col,
            points_col,
            ratio_col,
            src_col,
            badges_col,
        ) = cols
        common.validate_ascii_graphic_key(key, max_len=common.MAX_KEY_LEN, context=f"{context}:{lineno}")
        if prev_key:
            if key == prev_key:
                raise ValueError(f"{context}:{lineno}: duplicate rank key {key!r}")
            if key < prev_key:
                raise ValueError(f"{context}:{lineno}: unsorted rank key {key!r}")
        prev_key = key

        parse_opt_uint(pop_rank_col, min_val=1, max_val=common.U32_MAX, context=f"{context}:{lineno} pop_rank")
        parse_opt_uint(pop_score_col, min_val=0, max_val=MAX_POP_SCORE, context=f"{context}:{lineno} pop_score")
        parse_opt_uint(sales_col, min_val=1, max_val=common.U32_MAX, context=f"{context}:{lineno} sales_k")
        parse_opt_uint(wiki_col, min_val=1, max_val=common.U32_MAX, context=f"{context}:{lineno} wiki_views_30d")
        parse_opt_uint(players_col, min_val=0, max_val=common.U32_MAX, context=f"{context}:{lineno} ra_players")
        parse_opt_uint(ach_col, min_val=0, max_val=common.U16_MAX, context=f"{context}:{lineno} ra_achievements")
        parse_opt_uint(points_col, min_val=0, max_val=common.U32_MAX, context=f"{context}:{lineno} ra_points")
        parse_opt_uint(ratio_col, min_val=0, max_val=common.U32_MAX, context=f"{context}:{lineno} ra_ratio_x100")
        parse_u32_mask(src_col, max_val=MAX_SIGNAL_SRC, context=f"{context}:{lineno} signal_src")
        parse_u32_mask(badges_col, max_val=common.U32_MAX, context=f"{context}:{lineno} badges_mask")

    return raw, lines


def verify_ranks_v2_file(ranks_path: Path) -> tuple[str, str, int, int, int, str]:
    """Verify an 11-column `ranks/v2/<sys>.ranks.tsv.gz` file."""
    name = ranks_path.name
    if not name.endswith(".ranks.tsv.gz"):
        raise ValueError(f"unexpected ranks v2 filename: {name}")
    platform = name[: -len(".ranks.tsv.gz")]
    common.validate_slug_ascii(platform, common.MAX_PLATFORM_LEN, context=f"{ranks_path} platform")

    st = ranks_path.stat()
    if st.st_size > common.MAX_RANKS_PACKED_BYTES:
        raise ValueError(f"{ranks_path}: size {st.st_size} exceeds limit {common.MAX_RANKS_PACKED_BYTES}")
    packed = ranks_path.read_bytes()
    raw, lines = verify_ranks_v2_packed(packed, context=str(ranks_path))

    extra = f"schema=2;packed_sha256={common.sha256_bytes(packed)};path=ranks/v2/{name}"
    return platform, common.sha256_bytes(raw), len(raw), len(packed), len(lines) - 1, extra


def verify_hub_file(hub_path: Path) -> tuple[str, int, int, int, str]:
    """Verify `discovery.hub.tsv.gz` (`kgb-hub\\t1`, `S`/`G`/`R` sections, <= 96 KiB packed)."""
    st = hub_path.stat()
    if st.st_size > MAX_HUB_PACKED_BYTES:
        raise ValueError(f"{hub_path}: size {st.st_size} exceeds limit {MAX_HUB_PACKED_BYTES}")
    packed = hub_path.read_bytes()
    raw = common.verify_gzip_stream(
        packed,
        max_packed=MAX_HUB_PACKED_BYTES,
        max_raw=MAX_HUB_RAW_BYTES,
        context=str(hub_path),
    )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as err:
        raise ValueError(f"{hub_path}: invalid UTF-8: {err}") from None

    lines = common.split_lf_lines(text, context=str(hub_path))
    if not lines or lines[0] != HUB_HEADER:
        raise ValueError(f"{hub_path}: invalid hub header {lines[:1]}")

    section = 0
    shelf_expected: dict[str, int] = {}
    shelf_platform: dict[str, str] = {}
    shelf_slots: dict[str, list[int]] = {}
    shelf_members: dict[str, set[int]] = {}
    games_seen: set[tuple[str, str]] = set()
    game_platforms: list[str] = []
    game_count = 0
    row_count = 0

    for lineno, line in enumerate(lines[1:], start=2):
        if line.startswith("S\t"):
            if section > 0:
                raise ValueError(f"{hub_path}:{lineno}: S row appeared after G or R section")
            if len(shelf_expected) >= MAX_HUB_SHELVES:
                raise ValueError(f"{hub_path}:{lineno}: shelf count exceeds {MAX_HUB_SHELVES}")
            cols = line.split("\t")
            if len(cols) != 8:
                raise ValueError(f"{hub_path}:{lineno}: expected 8 columns in S row, got {len(cols)}")
            _, sid, kind, title, subtitle, platform_filter, mood_col, count_col = cols
            common.validate_slug_ascii(sid, MAX_HUB_SHELF_ID_LEN, context=f"{hub_path}:{lineno} shelf_id")
            if sid in shelf_expected:
                raise ValueError(f"{hub_path}:{lineno}: duplicate shelf_id {sid!r}")
            if kind not in ALLOWED_HUB_SHELF_KINDS:
                raise ValueError(f"{hub_path}:{lineno}: unsupported shelf kind {kind!r}")
            common.validate_collection_text(
                title, required=True, max_chars=MAX_HUB_SHELF_TITLE_LEN, context=f"{hub_path}:{lineno} title"
            )
            common.validate_collection_text(
                subtitle, required=False, max_chars=MAX_HUB_SHELF_SUBTITLE_LEN, context=f"{hub_path}:{lineno} subtitle"
            )
            if platform_filter:
                common.validate_slug_ascii(
                    platform_filter, common.MAX_PLATFORM_LEN, context=f"{hub_path}:{lineno} platform_filter"
                )
            common.parse_canon_uint(mood_col, min_val=0, max_val=common.U32_MAX, context=f"{hub_path}:{lineno} mood_mask")
            expected = common.parse_canon_uint(
                count_col, min_val=1, max_val=MAX_HUB_SHELF_ITEMS, context=f"{hub_path}:{lineno} item_count"
            )
            shelf_expected[sid] = expected
            shelf_platform[sid] = platform_filter
            shelf_slots[sid] = []
            shelf_members[sid] = set()
        elif line.startswith("G\t"):
            if section > 1:
                raise ValueError(f"{hub_path}:{lineno}: G row appeared after R section")
            section = 1
            if game_count >= MAX_HUB_GAMES:
                raise ValueError(f"{hub_path}:{lineno}: game count exceeds {MAX_HUB_GAMES}")
            cols = line.split("\t")
            if len(cols) != 14:
                raise ValueError(f"{hub_path}:{lineno}: expected 14 columns in G row, got {len(cols)}")
            (
                _,
                idx_col,
                platform,
                game_key,
                name,
                year_col,
                publisher,
                genres,
                sales_col,
                ra_players_col,
                ra_ach_col,
                badges_col,
                mood_col,
                icon_col,
            ) = cols
            gidx = common.parse_canon_uint(idx_col, min_val=0, max_val=MAX_HUB_GAMES - 1, context=f"{hub_path}:{lineno} idx")
            if gidx != game_count:
                raise ValueError(f"{hub_path}:{lineno}: non-dense G idx {gidx} != {game_count}")
            common.validate_slug_ascii(platform, common.MAX_PLATFORM_LEN, context=f"{hub_path}:{lineno} platform")
            common.validate_ascii_graphic_key(
                game_key, max_len=common.MAX_KEY_LEN, forbid_angle=True, context=f"{hub_path}:{lineno} key"
            )
            pair = (platform, game_key)
            if pair in games_seen:
                raise ValueError(f"{hub_path}:{lineno}: duplicate game {pair}")
            games_seen.add(pair)
            common.validate_collection_text(
                name, required=True, max_chars=MAX_HUB_TITLE_LEN, context=f"{hub_path}:{lineno} name"
            )
            parse_opt_uint(year_col, min_val=MIN_YEAR, max_val=MAX_YEAR, context=f"{hub_path}:{lineno} year")
            common.validate_collection_text(
                publisher, required=False, max_chars=MAX_HUB_PUBLISHER_LEN, context=f"{hub_path}:{lineno} publisher"
            )
            if genres:
                if len(genres) > MAX_HUB_GENRES_LEN or not GENRES_RE.match(genres):
                    raise ValueError(f"{hub_path}:{lineno}: invalid genres {genres!r}")
                seen_genres: set[str] = set()
                for genre in genres.split("|"):
                    if genre not in ALLOWED_HUB_GENRES:
                        raise ValueError(f"{hub_path}:{lineno}: unknown genre {genre!r}")
                    if genre in seen_genres:
                        raise ValueError(f"{hub_path}:{lineno}: duplicate genre {genre!r}")
                    seen_genres.add(genre)
            parse_opt_uint(sales_col, min_val=1, max_val=common.U32_MAX, context=f"{hub_path}:{lineno} sales_k")
            parse_opt_uint(ra_players_col, min_val=0, max_val=common.U32_MAX, context=f"{hub_path}:{lineno} ra_players")
            parse_opt_uint(ra_ach_col, min_val=0, max_val=common.U16_MAX, context=f"{hub_path}:{lineno} ra_ach")
            parse_u32_mask(badges_col, max_val=common.U32_MAX, context=f"{hub_path}:{lineno} badges_mask")
            parse_u32_mask(mood_col, max_val=common.U32_MAX, context=f"{hub_path}:{lineno} mood_mask")
            if icon_col and not ICON_HASH_RE.match(icon_col):
                raise ValueError(f"{hub_path}:{lineno}: invalid icon_hash_hex {icon_col!r}")
            game_platforms.append(platform)
            game_count += 1
        elif line.startswith("R\t"):
            section = 2
            if row_count >= MAX_HUB_ROWS:
                raise ValueError(f"{hub_path}:{lineno}: R row count exceeds {MAX_HUB_ROWS}")
            cols = line.split("\t")
            if len(cols) != 5:
                raise ValueError(f"{hub_path}:{lineno}: expected 5 columns in R row, got {len(cols)}")
            _, sid, rank_col, gidx_col, blurb = cols
            if sid not in shelf_expected:
                raise ValueError(f"{hub_path}:{lineno}: R row references unknown shelf {sid!r}")
            slot = common.parse_canon_uint(
                rank_col, min_val=1, max_val=MAX_HUB_SHELF_ITEMS, context=f"{hub_path}:{lineno} slot_rank"
            )
            gidx = common.parse_canon_uint(
                gidx_col, min_val=0, max_val=MAX_HUB_GAMES - 1, context=f"{hub_path}:{lineno} game_idx"
            )
            if gidx >= game_count:
                raise ValueError(f"{hub_path}:{lineno}: game_idx {gidx} out of bounds for {game_count} games")
            plat_filter = shelf_platform[sid]
            if plat_filter and game_platforms[gidx] != plat_filter:
                raise ValueError(
                    f"{hub_path}:{lineno}: game_idx {gidx} platform {game_platforms[gidx]!r} != shelf filter {plat_filter!r}"
                )
            if gidx in shelf_members[sid]:
                raise ValueError(f"{hub_path}:{lineno}: duplicate game_idx {gidx} in shelf {sid!r}")
            common.validate_collection_text(
                blurb, required=False, max_chars=MAX_BLURB_BYTES, context=f"{hub_path}:{lineno} blurb"
            )
            if len(blurb.encode("utf-8")) > MAX_BLURB_BYTES:
                raise ValueError(f"{hub_path}:{lineno}: blurb exceeds {MAX_BLURB_BYTES} UTF-8 bytes")
            shelf_members[sid].add(gidx)
            shelf_slots[sid].append(slot)
            row_count += 1
        else:
            raise ValueError(f"{hub_path}:{lineno}: unexpected hub line {line[:32]!r}")

    for sid, expected in shelf_expected.items():
        slots = shelf_slots[sid]
        if len(slots) != expected or sorted(slots) != list(range(1, expected + 1)):
            raise ValueError(f"{hub_path}: shelf {sid!r} slots {slots} != 1..{expected}")

    extra = (
        f"shelves={len(shelf_expected)};rows={row_count};"
        f"packed_sha256={common.sha256_bytes(packed)};path=discovery.hub.tsv.gz"
    )
    return common.sha256_bytes(raw), len(raw), len(packed), game_count, extra
