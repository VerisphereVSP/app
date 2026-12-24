"""Operator takedown (patch_report_path).

A claim's text is on chain and cannot be removed; what the app can do is stop showing it. An admin hides a post
(``POST /api/admin/claims/{id}/hide``), every public view then renders the placeholder instead of the text, and
``unhide`` restores it. The claim views mask by post id; in addition every response has the hidden texts removed on
its way out (``install``), so a view that forgets the mask still shows nothing. The set of hidden ids is read from the database and cached for a few seconds so the hot
``/api/claims/fast/all`` path does not pay a query per claim.

Reports arrive by e-mail (the frontend's Report link opens a mailto to abuse@ with the post id and text); the
decision is human; this module is only the switch.
"""
from __future__ import annotations

import time
from typing import Optional

from sqlalchemy import text as sql_text
from sqlalchemy.orm import Session

HIDDEN_PLACEHOLDER = "[Content hidden — removed by Verisphere]"
_TTL_S = 5.0
_cache: tuple[float, frozenset[int]] = (0.0, frozenset())
_text_cache: tuple[float, tuple[str, ...]] = (0.0, ())


def hidden_ids(db: Session, *, force: bool = False) -> frozenset[int]:
    """Post ids whose text is hidden by an admin; cached for _TTL_S seconds."""
    global _cache
    ts, ids = _cache
    now = time.monotonic()
    if not force and now - ts < _TTL_S:
        return ids
    try:
        rows = db.execute(sql_text("SELECT post_id FROM chain_claim_text WHERE admin_hidden")).fetchall()
        ids = frozenset(int(r[0]) for r in rows)
    except Exception:
        # before the migration, or a transient DB error: fail open on the cache, closed on nothing
        ids = ids if ts else frozenset()
    _cache = (now, ids)
    return ids


def invalidate() -> None:
    global _cache, _text_cache
    _cache = (0.0, _cache[1])
    _text_cache = (0.0, _text_cache[1])


def hidden_texts(db: Optional[Session] = None, *, force: bool = False) -> tuple[str, ...]:
    """The texts of the hidden claims; cached like hidden_ids. Opens its own session when given none."""
    global _text_cache
    ts, texts = _text_cache
    now = time.monotonic()
    if not force and now - ts < _TTL_S:
        return texts
    own = None
    try:
        if db is None:
            from db import get_session_factory
            own = db = get_session_factory()()
        rows = db.execute(sql_text("SELECT claim_text FROM chain_claim_text WHERE admin_hidden")).fetchall()
        texts = tuple(sorted({(r[0] or "").strip() for r in rows} - {""}, key=len, reverse=True))
    except Exception:
        texts = texts if ts else ()
    finally:
        if own is not None:
            own.close()
    _text_cache = (now, texts)
    return texts


# patch_hide_everywhere (reported by Rachman Syarifudin, 2026-12-15): the mask was applied view by view, and only three
# views did it; the article page, duplicate groups, activity, notifications, the portfolio and the similarity results
# returned a hidden claim's text as before. A takedown has to hold on every surface, including ones added later, so
# the text is now also removed from every response on its way out (HiddenTextMiddleware), wherever it came from.
_MIN_PARTIAL = 12   # shorter texts are only replaced as a whole JSON string, never inside other text
_PREFIX = 24        # a cut-off copy (a snippet) is recognised by this many leading characters
_ELLIPSES = ("\u2026".encode(), "\\u2026".encode(), b"...")


def _variants(text: str) -> list[str]:
    """patch_hide_any_case (report of 2026-12-23): the ways a view may have rewritten the text before sending it.
    The typeahead returned a hidden claim as its search key: lowercased, whitespace collapsed. The scrub looked
    for the stored spelling only, so that copy went out. Letter case is ignored altogether when matching (see
    `_find`); these variants cover what ignoring ASCII case cannot: non-ASCII letters whose case was changed,
    Unicode normalisation, and runs of whitespace made one space."""
    import re
    import unicodedata
    out = []
    for t in (text, text.lower(), text.upper(), text.casefold()):
        for form in (t, unicodedata.normalize("NFC", t), unicodedata.normalize("NFKC", t)):
            for v in (form, re.sub(r"\s+", " ", form.strip())):
                if v and v not in out:
                    out.append(v)
    return out


def _forms(text: str) -> list[tuple[bytes, bytes, bytes]]:
    """(needle, its first _PREFIX characters, placeholder), once per way the text can be written in a response:
    each variant of the text, as JSON as FastAPI writes it, JSON with non-ASCII escaped (the stored article
    cache), HTML, and as is. Needles are ASCII-lowercased: they are compared with an ASCII-lowercased body."""
    import html
    import json
    out, seen = [], set()
    for variant in _variants(text):
        for enc in (lambda t: json.dumps(t, ensure_ascii=False)[1:-1], lambda t: json.dumps(t)[1:-1], html.escape, str):
            needle = enc(variant).encode("utf-8").lower()
            if needle not in seen:
                seen.add(needle)
                out.append((needle, enc(variant[:_PREFIX]).encode("utf-8").lower(), enc(HIDDEN_PLACEHOLDER).encode("utf-8")))
    return out


def _run(low: bytes, pos: int, needle: bytes) -> int:
    """How many leading bytes of needle stand at low[pos:] (both ASCII-lowercased)."""
    k = 0
    while k < len(needle) and pos + k < len(low) and low[pos + k] == needle[k]:
        k += 1
    return k


def _replace_all(body: bytes, needle: bytes, placeholder: bytes) -> bytes:
    """Every copy of needle in body, in any letter case, replaced. bytes.lower() changes ASCII letters only and
    keeps every length, so a position in the lowered copy is the same position in the body."""
    low = body.lower()
    pos = low.find(needle)
    if pos == -1:
        return body
    out, last = [], 0
    while pos != -1:
        out.append(body[last:pos])
        out.append(placeholder)
        last = pos + len(needle)
        pos = low.find(needle, last)
    out.append(body[last:])
    return b"".join(out)


def scrub(body: bytes, texts: tuple[str, ...]) -> bytes:
    """body with every copy of a hidden text replaced by the placeholder: whole, inside longer text, or cut off,
    in any letter case."""
    for text in texts:
        forms = _forms(text)
        low = body.lower()                                 # lowered once per text; again only after a change
        if len(text) < _MIN_PARTIAL:
            for needle, _prefix, placeholder in forms:
                if b'"' + needle + b'"' in low:
                    body = _replace_all(body, b'"' + needle + b'"', b'"' + placeholder + b'"')
                    low = body.lower()
            continue
        for needle, _prefix, placeholder in forms:         # whole copies, in every way of writing the text
            if needle in low:
                body = _replace_all(body, needle, placeholder)
                low = body.lower()
        for prefix in {f[1] for f in forms}:               # what is left can only be a copy that was cut off
            pos = low.find(prefix)
            while pos != -1:
                # the way of writing that matches furthest from here is the one this copy was written in
                length, placeholder = max(((_run(low, pos, f[0]), f[2]) for f in forms), key=lambda m: m[0])
                end = pos + length
                for dots in _ELLIPSES:
                    if body.startswith(dots, end):
                        end += len(dots)
                        break
                body = body[:pos] + placeholder + body[end:]
                low = body.lower()
                pos = low.find(prefix, pos + len(placeholder))
    return body


def visible(db: Session, rows, key=lambda r: r[0]) -> list:
    """patch_hide_any_case: rows without the hidden posts (`key` gives a row's post id). For the places that
    SEARCH claim text and answer with what matched: a hidden claim must not be findable by guessing at its
    words, which removing the text from the answer does not prevent."""
    ids = hidden_ids(db)
    if not ids:
        return list(rows)
    out = []
    for r in rows:
        try:
            pid = key(r)
            if pid is not None and int(pid) in ids:
                continue
        except (TypeError, ValueError):
            pass
        out.append(r)
    return out


def is_hidden_text(db: Optional[Session], text: str) -> bool:
    """patch_hide_any_case: is this (in any letter case or spacing) the text of a hidden claim?"""
    import re
    want = re.sub(r"\s+", " ", (text or "").strip()).casefold()
    return any(re.sub(r"\s+", " ", t.strip()).casefold() == want for t in hidden_texts(db))


_SCRUBBED_TYPES = ("application/json", "text/html", "text/plain")


def install(app) -> None:
    """Register the response scrub on a FastAPI app. Costs nothing while no claim is hidden."""
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.responses import Response

    class HiddenTextMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            response = await call_next(request)
            if request.url.path.startswith("/api/admin/"):
                return response      # the operator's own views
            texts = hidden_texts()
            if not texts or not response.headers.get("content-type", "").startswith(_SCRUBBED_TYPES):
                return response
            body = b"".join([chunk async for chunk in response.body_iterator])
            headers = {k: v for k, v in response.headers.items() if k.lower() != "content-length"}
            return Response(content=scrub(body, texts), status_code=response.status_code, headers=headers,
                            background=response.background)

    app.add_middleware(HiddenTextMiddleware)


def mask(text: str, post_id: Optional[int], db: Session) -> str:
    """The placeholder if post_id is hidden, else text unchanged."""
    if post_id is not None and int(post_id) in hidden_ids(db):
        return HIDDEN_PLACEHOLDER
    return text


def set_hidden(db: Session, post_id: int, hidden: bool, reason: str | None) -> bool:
    """Flip the flag; returns False if the post has no indexed text row."""
    # CURRENT_TIMESTAMP rather than now(): the same statement runs on Postgres and on the SQLite test harness
    r = db.execute(sql_text(
        "UPDATE chain_claim_text SET admin_hidden = :h, "
        "admin_hidden_reason = CASE WHEN :h THEN :r ELSE NULL END, "
        "admin_hidden_at = CASE WHEN :h THEN CURRENT_TIMESTAMP ELSE NULL END "
        "WHERE post_id = :p"
    ), {"h": hidden, "r": (reason or "")[:500] or None, "p": int(post_id)})
    db.commit()
    invalidate()
    return (r.rowcount or 0) > 0
