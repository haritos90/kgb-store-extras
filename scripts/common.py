"""Shared deterministic compression, hashing, escaping, and TSV helpers."""

import gzip
import hashlib
import importlib.util
import re
import sys
import zlib
from pathlib import Path

SCHEMA_VERSION = 1
SHARD_COUNT = 256
MAX_SHARD_RAW_BYTES = 32_768
MAX_SHARD_COMPRESSED_BYTES = 16_384
MAX_TEXT_BYTES = 4_096
MAX_SHOTS = 7

COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
TITLE_ID_RE = re.compile(r"^[0-9A-F]{16}$")
CODE4_RE = re.compile(r"^[A-Z0-9]{4}$")
STEM3_RE = re.compile(r"^[A-Z0-9]{3}$")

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


def escape_tsv_text(text: str) -> str:
    """Escape backslashes, tabs, and newlines for single-line TSV fields."""
    return text.replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n")


def unescape_tsv_text(text: str) -> str:
    """Inverse of `escape_tsv_text`."""
    out = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "n":
                out.append("\n")
                i += 2
                continue
            if nxt == "t":
                out.append("\t")
                i += 2
                continue
            if nxt == "\\":
                out.append("\\")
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
    """Read a UTF-8 TSV file strictly preserving column counts."""
    raw = path.read_text(encoding="utf-8")
    if not raw:
        raise ValueError(f"empty TSV file: {path}")
    lines = raw.splitlines()
    header = lines[0].split("\t")
    rows = []
    for lineno, line in enumerate(lines[1:], start=2):
        cols = line.split("\t")
        if len(cols) != len(header):
            raise ValueError(f"{path}:{lineno}: expected {len(header)} columns, got {len(cols)}")
        rows.append(dict(zip(header, cols)))
    return header, rows
