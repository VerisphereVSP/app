"""patch_list_limits (report of 2026-12-29): a list route's `limit` went from the query string into SQL as sent.
GET /api/claims/fast/all?limit=100000 read every post and then ran several queries for each one, for anybody.
A limit is now brought into a range before anything uses it. Values out of range are clamped, not refused, so a
caller that asks for more than it may have still gets an answer."""
import os

MAX_LIST_LIMIT = max(1, int(os.getenv("API_MAX_LIST_LIMIT", "500")))


def bounded(value, hi: int = MAX_LIST_LIMIT, lo: int = 1) -> int:
    """`value` as an int within [lo, hi]; anything unreadable counts as lo."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return lo
    return max(lo, min(n, int(hi)))
