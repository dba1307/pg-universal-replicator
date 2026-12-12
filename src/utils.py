"""Pure helpers with no database-driver imports, so they are trivially unit-testable."""
import hashlib
import re

MAX_IDENTIFIER = 63

STANDARD_PUB = "pub_standard"
STANDARD_SUB = "sub_standard"
LARGE_PUB_PREFIX = "pub_large"
LARGE_SUB_PREFIX = "sub_large"

_UNSAFE = re.compile(r"[^a-z0-9_]+")
_LSN_RE = re.compile(r"^[0-9A-Fa-f]+/[0-9A-Fa-f]+$")
_URI_PASSWORD = re.compile(r"(\b[a-z][a-z0-9+.\-]*://[^:/?#\s@]+:)([^@\s]+)(@)", re.IGNORECASE)
_KV_PASSWORD = re.compile(r"(\bpassword\s*=\s*)('(?:[^'\\]|\\.)*'|\S+)", re.IGNORECASE)


def object_name(prefix: str, schema: str, table: str) -> str:
    """Deterministic, slot-safe (lowercase [a-z0-9_]) name <= 63 chars.

    Replication slot names only allow lowercase letters, digits and underscores, and every
    identifier is truncated at 63 bytes, so raw '<prefix>_<schema>_<table>' names break for
    mixed-case / long / punctuated table names and can collide ('a_b'.'c' vs 'a'.'b_c').
    A short hash of the real schema.table keeps names unique and stable.
    """
    digest = hashlib.sha1(f"{schema}.{table}".encode("utf-8")).hexdigest()[:8]
    readable = _UNSAFE.sub("_", f"{schema}_{table}".lower()).strip("_")
    budget = MAX_IDENTIFIER - len(prefix) - len(digest) - 2
    readable = readable[:budget].rstrip("_")
    parts = [prefix, readable, digest] if readable else [prefix, digest]
    return "_".join(parts)


def large_sub_name(schema: str, table: str) -> str:
    return object_name(LARGE_SUB_PREFIX, schema, table)


def large_pub_name(schema: str, table: str) -> str:
    return object_name(LARGE_PUB_PREFIX, schema, table)


def pub_for_sub(sub_name: str) -> str:
    if not sub_name.startswith("sub_"):
        raise ValueError(f"Not an orchestrator subscription name: {sub_name!r}")
    return "pub_" + sub_name[len("sub_"):]


def sub_for_pub(pub_name: str) -> str:
    if not pub_name.startswith("pub_"):
        raise ValueError(f"Not an orchestrator publication name: {pub_name!r}")
    return "sub_" + pub_name[len("pub_"):]


def parse_lsn(lsn: str) -> int:
    """'16/B374D848' -> integer. Needed because LSN strings do NOT sort lexicographically."""
    if not isinstance(lsn, str) or not _LSN_RE.match(lsn.strip()):
        raise ValueError(f"Invalid LSN: {lsn!r}")
    hi, lo = lsn.strip().split("/")
    return (int(hi, 16) << 32) | int(lo, 16)


def max_lsn(lsns) -> str:
    return max(lsns, key=parse_lsn)


def sequence_target(last_value: int, buffer: int, increment_by: int, min_value: int, max_value: int) -> int:
    """Value to setval() on the target, clamped to the sequence bounds."""
    if increment_by >= 0:
        return min(last_value + buffer, max_value)
    return max(last_value - buffer, min_value)


def redact(text: str) -> str:
    """Mask passwords in connection strings before they reach logs or notifications."""
    text = _URI_PASSWORD.sub(r"\1***\3", text)
    return _KV_PASSWORD.sub(r"\1***", text)
