"""Matching text against on-chain claims.

The registry folds case for ASCII A-Z only (PostRegistry._normalizeBytes), so two texts that differ by a
non-ASCII look-alike are two different claims on chain. Postgres LOWER() and Python str.lower() fold Unicode
(U+212A KELVIN SIGN becomes "k"), which let a look-alike claim be bound to an honest sentence. Every place
that matches stored text to a claim folds case with these helpers instead. patch_ascii_claim_match
"""
_UPPER = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_LOWER = "abcdefghijklmnopqrstuvwxyz"
_TABLE = str.maketrans(_UPPER, _LOWER)


def ascii_lower(s: str) -> str:
    """Lowercase ASCII A-Z only; every other character is left as it is."""
    return (s or "").translate(_TABLE)


def sql_ascii_lower(expr: str, db=None) -> str:
    """SQL for `expr` with ASCII A-Z lowercased and nothing else changed. `expr` is a column or bind
    expression written by the caller, never user input."""
    name = "postgresql"
    try:
        name = db.get_bind().dialect.name
    except Exception:
        pass
    if name == "sqlite":
        return "LOWER(" + expr + ")"  # SQLite's built-in LOWER folds ASCII only
    return "translate(" + expr + ", '" + _UPPER + "', '" + _LOWER + "')"
