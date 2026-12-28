"""Shared deterministic compression, hashing, escaping, validation, and TSV helpers."""

import gzip
import hashlib
import importlib.util
import ipaddress
import re
import struct
import sys
import urllib.parse
import zlib
from pathlib import Path

SCHEMA_VERSION = 1
SHARD_COUNT = 256
MAX_SHARD_RAW_BYTES = 32_768
MAX_SHARD_COMPRESSED_BYTES = 16_384
MAX_MANIFEST_BYTES = 65_536
MAX_INDEX_BYTES = 65_536
MAX_TEXT_BYTES = 4_096
MAX_SHOTS = 7
MAX_SHOTS_PACKED_BYTES = 131_072
MAX_SHOTS_RAW_BYTES = 524_288
MAX_COLLECTIONS_PACKED_BYTES = 262_144
MAX_COLLECTIONS_RAW_BYTES = 1_048_576
MAX_COLLECTIONS = 256
MAX_ENTRIES_PER_COLLECTION = 250
MAX_TOTAL_ENTRIES = 8_192
MAX_TITLE_LEN = 64
MAX_CREATOR_LEN = 64
MAX_NOTE_LEN = 120
MAX_URL_LEN = 512
MAX_ID_LEN = 64
MAX_PLATFORM_LEN = 24
MAX_CATEGORY_LEN = 32
MAX_KEY_LEN = 64
MAX_SOURCE_LEN = 32
MAX_PATH_LEN = 128
MAX_RANKS_PACKED_BYTES = 262_144
MAX_RANKS_RAW_BYTES = 1_048_576
MAX_RANKS_ROWS = 32_768
MAX_GZIP_MEMBERS = 16

U16_MAX = 65_535
U32_MAX = 0xFFFF_FFFF
U64_MAX = 0xFFFF_FFFF_FFFF_FFFF

COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
TITLE_ID_RE = re.compile(r"^[0-9A-F]{16}$")
CODE4_RE = re.compile(r"^[A-Z0-9]{4}$")
STEM3_RE = re.compile(r"^[A-Z0-9]{3}$")
LANG_RE = re.compile(r"^[a-z]{2,3}$")

ALLOWED_SHOT_FOLDERS = frozenset(
    {
        "base",
        "digital-demos",
        "dsiware",
        "kiosk-demos",
        "region-free",
        "unknown-other",
        "virtual-console",
    }
)
MANIFEST_HEADER = ["shard", "raw_bytes", "z_bytes", "keys", "texts", "sha256"]

DSDB_URL_TEMPLATE = (
    "https://raw.githubusercontent.com/ghost-land/3dsdb/"
    "{commit}/db/3ds/{folder}/{id}/screenshots/screenshot_{n}.jpg"
)


def load_sibling(caller_file: str, name: str):
    """Load a sibling module cleanly even under `python3 -I` isolated mode."""
    mod_name = f"scripts.{name}"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    path = Path(caller_file).resolve().with_name(f"{name}.py")
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load sibling module {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def shard_bucket(shard_key: str) -> int:
    """IEEE CRC32 low byte matching Rust `crc32fast::hash(key.as_bytes()) & 0xFF`."""
    return zlib.crc32(shard_key.encode("ascii")) & 0xFF


def shard_key_3ds(title_id: str, product: str) -> str:
    """Deterministic 3DS shard key derivable solely from games.tsv."""
    parts = (product or "").split("-")
    if len(parts) == 3 and parts[1] != "H" and len(parts[2]) == 4:
        prefix = parts[2][:3].upper()
        if STEM3_RE.match(prefix):
            return prefix
    return title_id.upper()


def shard_key_code(code: str) -> str:
    """Deterministic DS/DSi shard key from 4-character game serial."""
    clean = (code or "").strip().upper()
    if len(clean) == 4 and STEM3_RE.match(clean[:3]):
        return clean[:3]
    return clean


def compress_zlib(raw: bytes) -> bytes:
    """Deterministic RFC 1950 zlib stream at level 9."""
    return zlib.compress(raw, 9)


def compress_gzip(raw: bytes) -> bytes:
    """Deterministic gzip stream (`mtime=0`, level 9, OS byte 0xFF)."""
    return gzip.compress(raw, compresslevel=9, mtime=0)


def is_disallowed_text_char(ch: str) -> bool:
    """Whether `ch` is a control, bidi, zero-width/invisible, or Unicode line-sep char."""
    code = ord(ch)
    return (
        code <= 0x001F
        or 0x007F <= code <= 0x009F
        or code in (0x00AD, 0x061C, 0x2028, 0x2029, 0xFEFF)
        or 0x200B <= code <= 0x200F
        or 0x202A <= code <= 0x202E
        or 0x2060 <= code <= 0x206F
        or 0xFFF9 <= code <= 0xFFFB
        or 0xE0000 <= code <= 0xE007F
    )


def is_blank_char(ch: str) -> bool:
    """Whether `ch` renders no visible ink (parity with Rust `words::is_blank`)."""
    code = ord(ch)
    return (
        ch.isspace()
        or is_disallowed_text_char(ch)
        or code in (0x034F, 0x2800, 0x3164, 0xFFA0)
        or 0x115F <= code <= 0x1160
        or 0x17B4 <= code <= 0x17B5
        or 0x180B <= code <= 0x180F
        or 0xFE00 <= code <= 0xFE0F
        or 0xE0100 <= code <= 0xE01EF
    )


def has_visible_ink(text: str) -> bool:
    """Return True iff `text` contains at least one visible non-blank glyph."""
    return any(not is_blank_char(ch) for ch in text)


def find_disallowed_text_char(text: str, *, allow_lf_tab: bool = False) -> str | None:
    """Return the first disallowed character in `text`, or None if clean."""
    for ch in text:
        if allow_lf_tab and ch in ("\n", "\t"):
            continue
        if is_disallowed_text_char(ch):
            return ch
    return None


def validate_plain_text(text: str, *, context: str, allow_lf_tab: bool = False) -> None:
    """Reject control, C1, bidi, zero-width/invisible, and Unicode line-sep characters."""
    bad = find_disallowed_text_char(text, allow_lf_tab=allow_lf_tab)
    if bad is not None:
        raise ValueError(f"{context}: contains disallowed character U+{ord(bad):04X}")


def validate_collection_text(
    text: str,
    *,
    required: bool,
    max_chars: int,
    context: str,
) -> None:
    """Validate collection title/creator/note matching Rust `collections::validate_text_field`."""
    validate_plain_text(text, context=context, allow_lf_tab=False)
    if "<" in text or ">" in text:
        raise ValueError(f"{context}: angle brackets '<' and '>' are forbidden")
    if (required or text) and not has_visible_ink(text):
        raise ValueError(f"{context}: must contain visible non-whitespace text")
    if len(text) > max_chars:
        raise ValueError(f"{context}: length {len(text)} exceeds {max_chars} chars")


def validate_slug_ascii(text: str, max_len: int, *, context: str) -> None:
    """Validate lowercase ASCII slug matching Rust `extras::is_slug_ascii`."""
    if not text or len(text) > max_len:
        raise ValueError(f"{context}: invalid slug {text!r}")
    first = text[0]
    if not (first.isascii() and (first.islower() or first.isdigit())):
        raise ValueError(f"{context}: invalid slug {text!r}")
    for ch in text:
        if not (ch.isascii() and (ch.islower() or ch.isdigit() or ch in "-_")):
            raise ValueError(f"{context}: invalid slug {text!r}")


def validate_ascii_graphic_key(
    key: str,
    *,
    max_len: int = MAX_KEY_LEN,
    forbid_angle: bool = False,
    context: str = "key",
) -> None:
    """Validate non-empty ASCII graphic key (`0x21..=0x7E`) within `max_len`."""
    if not key or len(key) > max_len:
        raise ValueError(f"{context}: invalid key length {len(key)} ({key!r})")
    for ch in key:
        code = ord(ch)
        if not (0x21 <= code <= 0x7E):
            raise ValueError(f"{context}: key {key!r} contains disallowed character U+{code:04X}")
        if forbid_angle and ch in "<>":
            raise ValueError(f"{context}: key {key!r} contains forbidden angle bracket")


def parse_canon_uint(
    text: str,
    *,
    min_val: int = 0,
    max_val: int | None = None,
    context: str = "integer",
) -> int:
    """Parse canonical base-10 non-negative integer without leading zeros or signs."""
    if not text or not text.isascii() or not text.isdigit():
        raise ValueError(f"{context}: invalid canonical integer {text!r}")
    if len(text) > 1 and text.startswith("0"):
        raise ValueError(f"{context}: leading zero forbidden in {text!r}")
    val = int(text)
    if val < min_val or (max_val is not None and val > max_val):
        raise ValueError(f"{context}: value {val} out of allowed bounds")
    return val


def validate_https_url(url: str, *, context: str = "source_url") -> None:
    """Enforce Rust `collections::validate_https_url` + dot-segment safety rules."""
    if not url or len(url) > MAX_URL_LEN:
        raise ValueError(f"{context}: URL length must be 1..={MAX_URL_LEN}")
    for ch in url:
        code = ord(ch)
        if not (0x21 <= code <= 0x7E) or ch in '<>"\'\\':
            raise ValueError(f"{context}: URL contains disallowed character U+{code:04X}")
    if not url.startswith("https://"):
        raise ValueError(f"{context}: URL must start with https://")

    rest = url[len("https://") :]
    no_frag = rest.split("#", 1)[0]
    sep_idx = len(no_frag)
    for sep in ("/", "?"):
        pos = no_frag.find(sep)
        if pos != -1 and pos < sep_idx:
            sep_idx = pos
    authority = no_frag[:sep_idx]
    tail = no_frag[sep_idx:]

    if "@" in authority:
        raise ValueError(f"{context}: URL credentials '@' are forbidden")
    if not authority or "[" in authority or "]" in authority:
        raise ValueError(f"{context}: invalid or IPv6-bracketed authority {authority!r}")

    if ":" in authority:
        host, port_str = authority.rsplit(":", 1)
        parse_canon_uint(port_str, min_val=1, max_val=65_535, context=f"{context} port")
    else:
        host = authority

    host = host.removesuffix(".")
    if not host or host.startswith(".") or host.endswith(".") or ".." in host:
        raise ValueError(f"{context}: invalid host {host!r}")
    for ch in host:
        if not (ch.isascii() and (ch.isalnum() or ch in "-._")):
            raise ValueError(f"{context}: invalid host character {ch!r} in {host!r}")

    host_lower = host.lower()
    if host_lower in ("localhost", "local") or host_lower.endswith((".localhost", ".local")):
        raise ValueError(f"{context}: local hostnames are forbidden: {host!r}")

    last_label = host_lower.rsplit(".", 1)[-1]
    if last_label.isdigit() or last_label.startswith("0x"):
        parts = host_lower.split(".")
        if len(parts) != 4:
            raise ValueError(f"{context}: non-canonical numeric IPv4 host {host!r}")
        octets: list[int] = []
        for part in parts:
            octet = parse_canon_uint(part, min_val=0, max_val=255, context=f"{context} IPv4 octet")
            octets.append(octet)
        ip = ipaddress.IPv4Address(host_lower)
        is_cgnat = octets[0] == 100 and 64 <= octets[1] <= 127
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_unspecified
            or ip.is_reserved
            or octets[0] == 0
            or host_lower == "255.255.255.255"
            or is_cgnat
        ):
            raise ValueError(f"{context}: non-public IPv4 address forbidden: {host!r}")

    path_part = tail.split("?", 1)[0]
    if path_part:
        for seg in path_part.split("/"):
            decoded = urllib.parse.unquote(seg)
            if seg in (".", "..") or decoded in (".", ".."):
                raise ValueError(f"{context}: dot path segment forbidden in URL path")


def verify_zlib_stream(
    packed: bytes,
    *,
    max_packed: int = MAX_SHARD_COMPRESSED_BYTES,
    max_raw: int = MAX_SHARD_RAW_BYTES,
    context: str = "zlib stream",
) -> bytes:
    """Strictly verify RFC 1950 zlib framing (no FDICT, valid Adler-32, no trailing bytes)."""
    if len(packed) > max_packed:
        raise ValueError(f"{context}: compressed size {len(packed)} exceeds limit {max_packed}")
    if len(packed) < 6:
        raise ValueError(f"{context}: truncated zlib stream ({len(packed)} bytes)")

    cmf, flg = packed[0], packed[1]
    if (cmf & 0x0F) != 8 or (cmf >> 4) > 7:
        raise ValueError(f"{context}: invalid zlib CMF byte 0x{cmf:02x}")
    if ((cmf << 8) + flg) % 31 != 0:
        raise ValueError(f"{context}: invalid zlib header check bits")
    if flg & 0x20:
        raise ValueError(f"{context}: preset dictionary FDICT bit is forbidden")

    dec = zlib.decompressobj(wbits=zlib.MAX_WBITS)
    try:
        raw = dec.decompress(packed, max_raw + 1)
        raw += dec.flush()
    except zlib.error as err:
        raise ValueError(f"{context}: corrupt zlib stream: {err}") from None

    if len(raw) > max_raw or dec.unconsumed_tail:
        raise ValueError(f"{context}: raw size exceeds limit {max_raw}")
    if not dec.eof:
        raise ValueError(f"{context}: truncated zlib stream before EOF")
    if dec.unused_data:
        raise ValueError(f"{context}: trailing bytes ({len(dec.unused_data)}B) after zlib trailer")

    expected_adler = struct.pack(">I", zlib.adler32(raw) & 0xFFFFFFFF)
    if packed[-4:] != expected_adler:
        raise ValueError(f"{context}: Adler-32 trailer mismatch")
    return raw


def _skip_cstr(data: bytes, pos: int, context: str) -> int:
    nul = data.find(b"\x00", pos)
    if nul == -1:
        raise ValueError(f"{context}: truncated gzip header string")
    return nul + 1


def verify_gzip_stream(
    packed: bytes,
    *,
    max_packed: int,
    max_raw: int,
    max_members: int = MAX_GZIP_MEMBERS,
    context: str = "gzip stream",
) -> bytes:
    """Strictly verify RFC 1952 gzip framing with member, CRC32, ISIZE, and size bounds."""
    if len(packed) > max_packed:
        raise ValueError(f"{context}: compressed size {len(packed)} exceeds limit {max_packed}")
    if len(packed) < 18:
        raise ValueError(f"{context}: truncated gzip stream ({len(packed)} bytes)")

    out = bytearray()
    pos = 0
    members = 0
    total = len(packed)

    while pos < total:
        if members >= max_members:
            raise ValueError(f"{context}: gzip member count exceeds limit {max_members}")
        if pos + 10 > total:
            raise ValueError(f"{context}: truncated gzip header at offset {pos}")
        if packed[pos] != 0x1F or packed[pos + 1] != 0x8B or packed[pos + 2] != 8:
            raise ValueError(f"{context}: invalid gzip magic or method at offset {pos}")
        flags = packed[pos + 3]
        if flags & 0xE0:
            raise ValueError(f"{context}: reserved gzip header flag bits set")

        body_start = pos + 10
        if flags & 0x04:  # FEXTRA
            if body_start + 2 > total:
                raise ValueError(f"{context}: truncated gzip FEXTRA length")
            xlen = struct.unpack_from("<H", packed, body_start)[0]
            body_start += 2 + xlen
            if body_start > total:
                raise ValueError(f"{context}: truncated gzip FEXTRA payload")
        if flags & 0x08:  # FNAME
            body_start = _skip_cstr(packed, body_start, context)
        if flags & 0x10:  # FCOMMENT
            body_start = _skip_cstr(packed, body_start, context)
        if flags & 0x02:  # FHCRC
            if body_start + 2 > total:
                raise ValueError(f"{context}: truncated gzip FHCRC")
            stored_hcrc = struct.unpack_from("<H", packed, body_start)[0]
            actual_hcrc = zlib.crc32(packed[pos:body_start]) & 0xFFFF
            if stored_hcrc != actual_hcrc:
                raise ValueError(f"{context}: gzip header CRC16 mismatch")
            body_start += 2

        remaining_raw = max_raw - len(out)
        dec = zlib.decompressobj(wbits=-zlib.MAX_WBITS)
        try:
            member = dec.decompress(packed[body_start:], remaining_raw + 1)
            member += dec.flush()
        except zlib.error as err:
            raise ValueError(f"{context}: corrupt gzip deflate body: {err}") from None

        if len(member) > remaining_raw or dec.unconsumed_tail:
            raise ValueError(f"{context}: raw size exceeds limit {max_raw}")
        if not dec.eof:
            raise ValueError(f"{context}: truncated gzip deflate stream")

        consumed = (total - body_start) - len(dec.unused_data)
        trailer_at = body_start + consumed
        trailer_end = trailer_at + 8
        if trailer_end > total:
            raise ValueError(f"{context}: truncated gzip trailer")

        expected_crc, expected_size = struct.unpack_from("<II", packed, trailer_at)
        if (zlib.crc32(member) & 0xFFFFFFFF) != expected_crc or (len(member) & 0xFFFFFFFF) != expected_size:
            raise ValueError(f"{context}: gzip CRC32 or ISIZE mismatch")

        out.extend(member)
        pos = trailer_end
        members += 1

    return bytes(out)


def split_lf_lines(text: str, *, context: str = "TSV") -> list[str]:
    """Split LF-delimited text without treating CR or Unicode separators as line breaks."""
    if "\r" in text:
        raise ValueError(f"{context}: CR byte forbidden (LF-only required)")
    if not text:
        return []
    return text.removesuffix("\n").split("\n")


def validate_manifest_bytes(
    manifest_bytes: bytes,
    *,
    context: str = "manifest.tsv",
) -> list[dict[str, str]]:
    """Validate `desc/<sys>/manifest.tsv` size, ordering, canonical ints, and clean fields."""
    if len(manifest_bytes) > MAX_MANIFEST_BYTES:
        raise ValueError(f"{context}: size {len(manifest_bytes)} exceeds limit {MAX_MANIFEST_BYTES}")
    try:
        text = manifest_bytes.decode("utf-8")
    except UnicodeDecodeError as err:
        raise ValueError(f"{context}: invalid UTF-8: {err}") from None

    lines = split_lf_lines(text, context=context)
    if not lines or lines[0].split("\t") != MANIFEST_HEADER:
        raise ValueError(f"{context}: unexpected header {lines[:1]}")
    if len(lines) - 1 != SHARD_COUNT:
        raise ValueError(f"{context}: expected {SHARD_COUNT} shard rows, got {len(lines) - 1}")

    rows: list[dict[str, str]] = []
    for idx, line in enumerate(lines[1:]):
        cols = line.split("\t")
        if len(cols) != len(MANIFEST_HEADER):
            raise ValueError(f"{context}: row {idx + 2} expected 6 columns, got {len(cols)}")
        for col in cols:
            validate_plain_text(col, context=f"{context}:{idx + 2}", allow_lf_tab=False)
        shard_col, raw_col, z_col, keys_col, texts_col, sha_col = cols
        expected_hex = f"{idx:02x}"
        if shard_col != expected_hex:
            raise ValueError(f"{context}: expected shard {expected_hex}, got {shard_col!r}")
        parse_canon_uint(raw_col, max_val=MAX_SHARD_RAW_BYTES, context=f"{context}:{idx + 2} raw_bytes")
        parse_canon_uint(z_col, max_val=MAX_SHARD_COMPRESSED_BYTES, context=f"{context}:{idx + 2} z_bytes")
        parse_canon_uint(keys_col, max_val=U32_MAX, context=f"{context}:{idx + 2} keys")
        parse_canon_uint(texts_col, max_val=U32_MAX, context=f"{context}:{idx + 2} texts")
        if not SHA256_HEX_RE.match(sha_col):
            raise ValueError(f"{context}:{idx + 2}: invalid sha256 {sha_col!r}")
        rows.append(dict(zip(MANIFEST_HEADER, cols)))
    return rows


def escape_tsv_text(text: str) -> str:
    """Escape backslashes, tabs, and newlines for single-line TSV fields."""
    return text.replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n")


def unescape_tsv_text(text: str) -> str:
    """Strict inverse of `escape_tsv_text` matching Rust `shard::unescape_tsv_text`."""
    validate_plain_text(text, context="escaped TSV text", allow_lf_tab=False)
    out = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            if i + 1 >= n:
                raise ValueError("escaped TSV text: trailing backslash")
            nxt = text[i + 1]
            if nxt == "n":
                out.append("\n")
            elif nxt == "t":
                out.append("\t")
            elif nxt == "\\":
                out.append("\\")
            else:
                raise ValueError(f"escaped TSV text: unsupported escape \\{nxt}")
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def truncate_utf8(text: str, max_bytes: int) -> str:
    """Truncate text cleanly at a UTF-8 character boundary within `max_bytes`."""
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    cut = encoded[:max_bytes]
    while True:
        try:
            return cut.decode("utf-8").rstrip()
        except UnicodeDecodeError:
            cut = cut[:-1]


def write_bytes_atomic(path: Path, data: bytes) -> None:
    """Create parent folders and write bytes cleanly."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def read_tsv_dicts(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    """Read a UTF-8 LF-only TSV file strictly preserving column counts."""
    raw = path.read_text(encoding="utf-8")
    if not raw:
        raise ValueError(f"empty TSV file: {path}")
    lines = split_lf_lines(raw, context=str(path))
    header = lines[0].split("\t")
    rows = []
    for lineno, line in enumerate(lines[1:], start=2):
        cols = line.split("\t")
        if len(cols) != len(header):
            raise ValueError(f"{path}:{lineno}: expected {len(header)} columns, got {len(cols)}")
        rows.append(dict(zip(header, cols)))
    return header, rows
