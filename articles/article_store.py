# app/article_store.py
"""
Article storage: topic_article → article_section → article_sentence.

Every sentence is a stakeable claim. Sentences start off-chain (post_id=NULL)
and get registered on-chain on first interaction.
"""
from text_match import ascii_lower, sql_ascii_lower  # patch_ascii_claim_match
import json
import logging
import re
import unicodedata
from typing import Optional, List, Dict, Any

from sqlalchemy.orm import Session
from sqlalchemy import text as sql_text

logger = logging.getLogger(__name__)


def _norm(topic: str) -> str:
    t = unicodedata.normalize("NFC", topic.strip().lower())
    return re.sub(r"\s+", " ", t)


# ── Schema ──────────────────────────────────────────────

def ensure_tables(db: Session):
    """No-op. Schema is managed by ops/compose/migrations/*.sql, applied
    at container startup via `python migrate.py`. This stub remains for
    backward compatibility with callers that expect the function to exist."""
    return

def get_article(db: Session, topic: str) -> Optional[Dict[str, Any]]:
    """Load a full article with sections and sentences."""
    key = _norm(topic)
    art = db.execute(
        sql_text("SELECT article_id, title FROM topic_article WHERE topic_key = :k"),
        {"k": key},
    ).fetchone()
    if not art:
        return None

    article_id, title = art
    secs = db.execute(sql_text(
        "SELECT section_id, heading, sort_order "
        "FROM article_section WHERE article_id = :a ORDER BY sort_order"
    ), {"a": article_id}).fetchall()

    sections = []
    for sec_id, heading, _ in secs:
        sents = db.execute(sql_text(
            "SELECT sentence_id, sort_order, text, post_id, replaced_by "
            "FROM article_sentence WHERE section_id = :s AND is_hidden = FALSE ORDER BY sort_order"
        ), {"s": sec_id}).fetchall()

        sentences = []
        for sid, so, txt, pid, repl in sents:
            sentences.append({
                "sentence_id": sid,
                "sort_order": so,
                "text": txt,
                "post_id": pid,
                "replaced_by": repl,
            })
        sections.append({
            "section_id": sec_id,
            "heading": heading,
            "sentences": sentences,
        })

    sections = [s for s in sections if s.get("sentences")]
    return {"article_id": article_id, "title": title, "topic_key": key, "sections": sections}


def disambiguate(db: Session, prefix: str, limit: int = 8) -> List[Dict[str, str]]:
    key = _norm(prefix)
    if not key:
        return []
    rows = db.execute(sql_text(
        "SELECT topic_key, title FROM topic_article "
        "WHERE topic_key LIKE :p ORDER BY updated_at DESC LIMIT :l"
    ), {"p": key + "%", "l": limit}).fetchall()
    results = [{"key": r[0], "title": r[1], "source": "cached"} for r in rows]

    if len(results) < limit:
        remaining = limit - len(results)
        seen = {r["key"] for r in results}
        claims = db.execute(sql_text(
            "SELECT DISTINCT claim_text FROM claim "
            "WHERE post_id IS NOT NULL AND LOWER(claim_text) LIKE :p "
            "ORDER BY claim_text LIMIT :l"
        ), {"p": "%" + key + "%", "l": remaining}).fetchall()
        import claim_hide
        for r in claims:
            if claim_hide.is_hidden_text(db, r[0]):  # patch_hide_any_case: not offered as a suggestion at all
                continue
            k = _norm(r[0])
            if k not in seen:
                results.append({"key": k, "title": r[0], "source": "claim"})
                seen.add(k)
    return results


# ── Writes ──────────────────────────────────────────────

def store_article(db: Session, topic: str, title: str,
                  sections: List[Dict[str, Any]]) -> int:
    """Store a full article from AI generation. Returns article_id."""
    key = _norm(topic)

    # Upsert article
    existing = db.execute(
        sql_text("SELECT article_id FROM topic_article WHERE topic_key = :k"),
        {"k": key},
    ).fetchone()

    if existing:
        article_id = existing[0]
        db.execute(sql_text(
            "UPDATE topic_article SET title = :t, updated_at = NOW() WHERE article_id = :a"
        ), {"t": title, "a": article_id})
        # Delete old sections + sentences
        old_secs = db.execute(sql_text(
            "SELECT section_id FROM article_section WHERE article_id = :a"
        ), {"a": article_id}).fetchall()
        for (sid,) in old_secs:
            db.execute(sql_text("DELETE FROM article_sentence WHERE section_id = :s"), {"s": sid})
        db.execute(sql_text("DELETE FROM article_section WHERE article_id = :a"), {"a": article_id})
    else:
        row = db.execute(sql_text(
            "INSERT INTO topic_article (topic_key, title) VALUES (:k, :t) RETURNING article_id"
        ), {"k": key, "t": title}).fetchone()
        article_id = row[0]

    # Insert sections and sentences
    for si, sec in enumerate(sections):
        row = db.execute(sql_text(
            "INSERT INTO article_section (article_id, heading, sort_order) "
            "VALUES (:a, :h, :so) RETURNING section_id"
        ), {"a": article_id, "h": sec.get("heading", ""), "so": si * 100}).fetchone()
        section_id = row[0]

        for sj, sent_text in enumerate(sec.get("sentences", [])):
            db.execute(sql_text(
                "INSERT INTO article_sentence (section_id, sort_order, text) "
                "VALUES (:s, :so, :t)"
            ), {"s": section_id, "so": sj * 100, "t": sent_text})

    db.commit()
    logger.info("Stored article '%s' (%d sections)", key, len(sections))
    return article_id


def insert_sentence(db: Session, section_id: int,
                    after_sentence_id: Optional[int], text: str) -> int:
    """Insert a new sentence into a section. Returns sentence_id."""
    if after_sentence_id:
        # patch_insert_same_section (report of 2027-01-01): the sentence to insert after was looked up by id
        # alone, and the gap was then looked for in `section_id`. With an id from ANOTHER section, rebalancing
        # this section never changed that sentence's position, so the function called itself until Python's
        # recursion limit: about a thousand rebalances of the section for one request. The sentence must now
        # be in the section, and the section is rebalanced at most once.
        def _gap():
            row = db.execute(sql_text(
                "SELECT sort_order FROM article_sentence WHERE sentence_id = :id AND section_id = :s"
            ), {"id": after_sentence_id, "s": section_id}).fetchone()
            if not row:
                raise ValueError(f"Sentence {after_sentence_id} not found in section {section_id}")
            after = row[0]
            nxt = db.execute(sql_text(
                "SELECT MIN(sort_order) FROM article_sentence "
                "WHERE section_id = :s AND sort_order > :o"
            ), {"s": section_id, "o": after}).fetchone()
            nxt_order = nxt[0] if nxt and nxt[0] is not None else after + 100
            return after, (after + nxt_order) // 2

        after_order, new_order = _gap()
        if new_order == after_order:
            _rebalance_sort_orders(db, section_id)
            after_order, new_order = _gap()
            if new_order == after_order:
                raise ValueError(f"No room after sentence {after_sentence_id}")
    else:
        # Insert at the beginning
        first = db.execute(sql_text(
            "SELECT MIN(sort_order) FROM article_sentence WHERE section_id = :s"
        ), {"s": section_id}).fetchone()
        first_order = first[0] if first and first[0] is not None else 100
        new_order = first_order - 100

    row = db.execute(sql_text(
        "INSERT INTO article_sentence (section_id, sort_order, text) "
        "VALUES (:s, :so, :t) RETURNING sentence_id"
    ), {"s": section_id, "so": new_order, "t": text}).fetchone()
    db.commit()
    return row[0]


def update_sentence_post_id(db: Session, sentence_id: int, post_id: int):
    # Prevent duplicate post_id in the same article
    existing = db.execute(sql_text(
        "SELECT 1 FROM article_sentence s "
        "JOIN article_section sec ON s.section_id = sec.section_id "
        "WHERE sec.article_id = (SELECT sec2.article_id FROM article_sentence s2 "
        "  JOIN article_section sec2 ON s2.section_id = sec2.section_id "
        "  WHERE s2.sentence_id = :sid) "
        "AND s.post_id = :pid AND s.sentence_id != :sid "
        "LIMIT 1"
    ), {"sid": sentence_id, "pid": post_id}).fetchone()
    if existing:
        logger.info("Skipping duplicate post_id=%d link for sentence %d (already in article)", post_id, sentence_id)
        return
    """Link a sentence to its on-chain post_id after registration."""
    db.execute(sql_text(
        "UPDATE article_sentence SET post_id = :p WHERE sentence_id = :s"
    ), {"p": post_id, "s": sentence_id})
    db.commit()




def invalidate_article_cache(db: Session, sentence_id: int):
    """Invalidate the cached article response for the article containing this sentence.
    Also sets last_refreshed_at = NULL so the background refresh picks it up next."""
    try:
        row = db.execute(sql_text(
            "SELECT ta.article_id, ta.topic_key FROM topic_article ta "
            "JOIN article_section sec ON sec.article_id = ta.article_id "
            "JOIN article_sentence s ON s.section_id = sec.section_id "
            "WHERE s.sentence_id = :sid LIMIT 1"
        ), {"sid": sentence_id}).fetchone()
        if row:
            article_id, topic_key = row
            db.execute(sql_text(
                "UPDATE topic_article SET "
                "last_refreshed_at = NULL WHERE article_id = :a"
            ), {"a": article_id})
            db.commit()
            logger.info("Cache invalidated for article %d (%s) — queued for priority refresh",
                        article_id, topic_key)
    except Exception as e:
        logger.warning("Cache invalidation failed for sentence %d: %s", sentence_id, e)
        try:
            db.rollback()
        except Exception:
            pass

def mark_replaced(db: Session, old_sentence_id: int, new_sentence_id: int):
    """Mark a sentence as replaced by another."""
    db.execute(sql_text(
        "UPDATE article_sentence SET replaced_by = :new WHERE sentence_id = :old"
    ), {"new": new_sentence_id, "old": old_sentence_id})
    db.commit()


def _rebalance_sort_orders(db: Session, section_id: int):
    rows = db.execute(sql_text(
        "SELECT sentence_id FROM article_sentence "
        "WHERE section_id = :s ORDER BY sort_order"
    ), {"s": section_id}).fetchall()
    for i, (sid,) in enumerate(rows):
        db.execute(sql_text(
            "UPDATE article_sentence SET sort_order = :so WHERE sentence_id = :id"
        ), {"so": (i + 1) * 100, "id": sid})
    db.commit()

def refresh_article(db: Session, topic: str) -> bool:
    """Refresh an article: regenerate prose and REPLACE, preserving claim links.

    Single-source-of-truth refactor. Previously this APPENDED new sentences on
    every call (accumulating unbounded near-dup prose). Now it replaces the
    pure-prose sentences with a fresh generation while preserving sentences that
    carry an on-chain claim link (post_id IS NOT NULL). Dedup is delegated to the
    unified grouping module (the sole dedup authority), not done inline here.

    Returns True if the article was regenerated.
    """
    from articles.article_gen import generate_article
    from articles.claim_indexer import index_existing_claims_into_article

    key = _norm(topic)
    article = get_article(db, topic)
    if not article:
        return False
    article_id = article["article_id"]

    # Generate fresh content
    try:
        fresh = generate_article(topic)
    except Exception as e:
        logger.warning("Article refresh generation failed for '%s': %s", topic, e)
        return False

    # Validate: reject if the generated title doesn't match the topic
    gen_title = (fresh.get("title") or "").lower().strip()
    topic_lower = topic.lower().strip()
    if gen_title and topic_lower not in gen_title and gen_title not in topic_lower:
        logger.warning("Refresh rejected: generated '%s' but expected '%s'", fresh.get("title"), topic)
        return False

    # ── REPLACE, preserving claim-linked sentences ──
    # Delete only pure-prose sentences (post_id IS NULL). Claim-linked sentences
    # carry on-chain identity and are preserved; the fresh prose replaces the
    # rest, so the article cannot accumulate.
    db.execute(sql_text(
        "DELETE FROM article_sentence WHERE section_id IN "
        "(SELECT section_id FROM article_section WHERE article_id = :a) "
        "AND post_id IS NULL"
    ), {"a": article_id})

    # patch_refresh_sections: match existing sections to fresh ones by FUZZY heading so
    # LLM heading drift ("Observable" vs "Observed") REUSES the section instead of
    # orphaning it. Threshold via VSP_HEADING_MATCH_THRESHOLD (default 0.8).
    import difflib
    import os as _os
    _HEADING_MATCH = float(_os.getenv("VSP_HEADING_MATCH_THRESHOLD", "0.8"))
    _existing = [
        (sec_id, (heading or "").lower().strip())
        for (sec_id, heading) in db.execute(sql_text(
            "SELECT section_id, heading FROM article_section WHERE article_id = :a"
        ), {"a": article_id}).fetchall()
    ]
    _used_secs = set()

    def _match_section(hk):
        for sid, ek in _existing:            # exact first
            if sid not in _used_secs and ek and ek == hk:
                return sid
        best, best_r = None, 0.0             # fuzzy fallback
        for sid, ek in _existing:
            if sid in _used_secs or not ek:
                continue
            r = difflib.SequenceMatcher(None, ek, hk).ratio()
            if r > best_r:
                best, best_r = sid, r
        return best if best_r >= _HEADING_MATCH else None

    added = 0
    for fresh_sec in fresh.get("sections", []):
        heading = fresh_sec.get("heading", "")
        hk = heading.lower().strip()
        sec_id = _match_section(hk)
        if sec_id is None:
            max_order = db.execute(sql_text(
                "SELECT COALESCE(MAX(sort_order), 0) FROM article_section WHERE article_id = :a"
            ), {"a": article_id}).fetchone()[0]
            row = db.execute(sql_text(
                "INSERT INTO article_section (article_id, heading, sort_order) "
                "VALUES (:a, :h, :so) RETURNING section_id"
            ), {"a": article_id, "h": heading, "so": max_order + 100}).fetchone()
            sec_id = row[0]
            _existing.append((sec_id, hk))
            _used_secs.add(sec_id)
        else:
            _used_secs.add(sec_id)
            # refresh the reused section's heading to the fresh wording
            db.execute(sql_text(
                "UPDATE article_section SET heading = :h WHERE section_id = :s"
            ), {"h": heading, "s": sec_id})

        # append fresh prose after any preserved (claim-linked) sentences
        last = db.execute(sql_text(
            "SELECT MAX(sort_order) FROM article_sentence WHERE section_id = :s"
        ), {"s": sec_id}).fetchone()
        sort_order = (last[0] or 0) + 100
        for sent_text in fresh_sec.get("sentences", []):
            t = str(sent_text).strip()
            if not t:
                continue
            db.execute(sql_text(
                "INSERT INTO article_sentence (section_id, sort_order, text) "
                "VALUES (:s, :so, :t)"
            ), {"s": sec_id, "so": sort_order, "t": t})
            sort_order += 100
            added += 1

    # patch_refresh_sections: prune orphan sections left empty by heading drift
    # (no prose, no claim-linked sentence). Claim-bearing sections are never empty.
    db.execute(sql_text(
        "DELETE FROM article_section sec WHERE sec.article_id = :a "
        "AND NOT EXISTS (SELECT 1 FROM article_sentence s WHERE s.section_id = sec.section_id)"
    ), {"a": article_id})

    db.execute(sql_text(
        "UPDATE topic_article SET last_refreshed_at = NOW(), updated_at = NOW() "
        "WHERE article_id = :a"
    ), {"a": article_id})
    db.commit()

    # Re-index on-chain claims into the refreshed article (unchanged).
    try:
        index_existing_claims_into_article(db, article_id)
    except Exception as e:
        logger.warning("Post-refresh claim indexing failed: %s", e)

    logger.info("Refreshed article '%s': replaced prose with %d fresh sentences", topic, added)
    return added > 0



def _reassign_sentences_to_best_sections(db, article_id: int):
    """Move sentences to the section whose heading best matches their content.
    Only moves if the match is significantly better than the current section."""
    import logging
    from sqlalchemy import text as sql_text
    _logger = logging.getLogger(__name__)

    sections = db.execute(sql_text(
        "SELECT section_id, heading FROM article_section WHERE article_id = :a ORDER BY sort_order"
    ), {"a": article_id}).fetchall()
    if len(sections) < 2:
        return

    # Get all non-hidden sentences with their current section
    sents = db.execute(sql_text(
        "SELECT s.sentence_id, s.section_id, s.text "
        "FROM article_sentence s "
        "JOIN article_section sec ON s.section_id = sec.section_id "
        "WHERE sec.article_id = :a AND s.is_hidden = FALSE"
    ), {"a": article_id}).fetchall()

    if not sents:
        return

    try:
        from embedding import embed_batch, embed
        from similarity import cosine_similarity

        # ── Batch-embed all section headings in one call ──
        heading_map = {sec[0]: sec[1] for sec in sections}
        heading_ids = [sec[0] for sec in sections]
        heading_texts = [sec[1] for sec in sections]
        try:
            heading_vec_list = embed_batch(heading_texts)
            heading_vecs = {sid: v for sid, v in zip(heading_ids, heading_vec_list)}
        except Exception as he:
            _logger.warning(
                "_reassign_sentences_to_best_sections: heading embed_batch failed (%s); "
                "falling back to per-heading embed()", he,
            )
            heading_vecs = {sid: embed(h) for sid, h in zip(heading_ids, heading_texts)}

        # ── Batch-embed all candidate sentences using the
        #    article_sentence.embedding pgvector cache ──
        # Helpers (duplicated for module-local scope; same as in
        # build_and_cache_response and persist_dedup).
        def _parse_pgvec(s):
            if s is None:
                return None
            s = s.strip()
            if not s.startswith("[") or not s.endswith("]"):
                return None
            try:
                return [float(x) for x in s[1:-1].split(",")]
            except (ValueError, TypeError):
                return None

        def _fmt_pgvec(v):
            return "[" + ",".join(repr(float(x)) for x in v) + "]"

        # Re-fetch including cached embeddings.
        sent_rows = db.execute(sql_text(
            "SELECT s.sentence_id, s.section_id, s.text, s.embedding::text "
            "FROM article_sentence s "
            "JOIN article_section sec ON s.section_id = sec.section_id "
            "WHERE sec.article_id = :a AND s.is_hidden = FALSE"
        ), {"a": article_id}).fetchall()

        sent_vec_by_id = {}
        missing = []
        for sid, _csec, txt, emb_text in sent_rows:
            if not txt or not str(txt).strip():
                continue
            parsed = _parse_pgvec(emb_text)
            if parsed is not None:
                sent_vec_by_id[int(sid)] = parsed
            else:
                missing.append((int(sid), str(txt)))

        if missing:
            try:
                new_vecs = embed_batch([t for _, t in missing])
                for (sid, _t), vec in zip(missing, new_vecs):
                    sent_vec_by_id[sid] = vec
                    try:
                        db.execute(sql_text(
                            "UPDATE article_sentence "
                            "SET embedding = (:v)::vector "
                            "WHERE sentence_id = :sid"
                        ), {"v": _fmt_pgvec(vec), "sid": sid})
                    except Exception as ue:
                        _logger.warning(
                            "_reassign_sentences_to_best_sections: failed to persist sentence embedding sid=%d: %s",
                            sid, ue,
                        )
                        db.rollback()
                try:
                    db.commit()
                except Exception:
                    db.rollback()
            except Exception as be:
                _logger.warning(
                    "_reassign_sentences_to_best_sections: sentence embed_batch failed (%s); "
                    "falling back to per-sentence embed()", be,
                )
                for sid, t in missing:
                    try:
                        sent_vec_by_id[sid] = embed(t)
                    except Exception:
                        pass

        # ── Compute reassignments ──
        moved = 0
        moves = []  # list of (sentence_id, new_section_id)
        for sent_id, current_sec, text in sents:
            if not text or not text.strip():
                continue
            sent_vec = sent_vec_by_id.get(int(sent_id))
            if sent_vec is None:
                continue
            best_sec = current_sec
            best_sim = 0.0
            current_sim = 0.0
            for sec_id, hvec in heading_vecs.items():
                sim = cosine_similarity(sent_vec, hvec)
                if sec_id == current_sec:
                    current_sim = sim
                if sim > best_sim:
                    best_sim = sim
                    best_sec = sec_id
            if best_sec != current_sec and best_sim - current_sim > 0.05:
                moves.append((sent_id, best_sec))
                moved += 1

        # ── Apply moves in batches grouped by destination section ──
        if moves:
            from collections import defaultdict
            by_dest = defaultdict(list)
            for sid, new_sec in moves:
                by_dest[new_sec].append(sid)
            for new_sec, sids in by_dest.items():
                try:
                    db.execute(sql_text(
                        "UPDATE article_sentence "
                        "SET section_id = :new_sec "
                        "WHERE sentence_id = ANY(:ids)"
                    ), {"new_sec": new_sec, "ids": sids})
                except Exception as ue:
                    _logger.warning(
                        "_reassign_sentences_to_best_sections: batched move to section %d failed: %s",
                        new_sec, ue,
                    )
                    db.rollback()
            try:
                db.commit()
                _logger.info("Reassigned %d sentences to better sections in article %d", moved, article_id)
            except Exception:
                db.rollback()
    except Exception as e:
        _logger.debug("Section reassignment embedding failed: %s", e)


def build_and_cache_response(db_or_factory, topic_key: str):
    """Build the article response: overlay on-chain masters, dedup, enrich, cache.

    Clean pipeline:
      1. Load article skeleton (sections + all non-hidden sentences)
      2. Find all on-chain claims for this topic, rolled up into dupe-group masters
      3. For each master: hide similar off-chain sentences, ensure master is placed
      4. Prune empty sections, enrich with VS/stake from DB
      5. Cache as JSONB
    """
    import hashlib, json, logging
    from sqlalchemy import text as sql_text
    logger = logging.getLogger(__name__)

    if hasattr(db_or_factory, 'execute'):
        db = db_or_factory
        owns = False
    else:
        db = db_or_factory()
        owns = True

    try:
        key = _norm(topic_key)
        art_row = db.execute(sql_text(
            "SELECT article_id, title FROM topic_article WHERE topic_key = :k"
        ), {"k": key}).fetchone()
        if not art_row:
            return
        article_id, title = art_row

        # ── Step 1: Load article skeleton ──
        secs = db.execute(sql_text(
            "SELECT section_id, heading, sort_order "
            "FROM article_section WHERE article_id = :a ORDER BY sort_order"
        ), {"a": article_id}).fetchall()

        sections = {}  # section_id -> {heading, sentences: [...]}
        for sec_id, heading, _ in secs:
            sents = db.execute(sql_text(
                "SELECT sentence_id, sort_order, text, post_id "
                "FROM article_sentence "
                "WHERE section_id = :s AND is_hidden = FALSE "
                "ORDER BY sort_order"
            ), {"s": sec_id}).fetchall()
            sections[sec_id] = {
                "section_id": sec_id,
                "heading": heading,
                "sentences": [{
                    "sentence_id": r[0], "sort_order": r[1],
                    "text": r[2], "post_id": r[3],
                } for r in sents],
            }

        # ── Steps 2-3 SKIPPED (unified-sole-authority: skip legacy overlay) ──
        # index_existing_claims_into_article (unified grouping) is now the sole
        # authority for claim injection + hiding. Step 1 loaded is_hidden=FALSE
        # sentences (which it curated); Step 4 renders them directly.
        pass

        # ── Step 4: Rebuild article dict with cleaned data ──
        # Remove hidden sentences and empty sections
        result_sections = []
        for sec_id in [s[0] for s in secs]:  # preserve original order
            if sec_id not in sections:
                continue
            sec = sections[sec_id]
            clean_sents = [s for s in sec["sentences"] if not s.get("_hidden")]
            if not clean_sents:
                continue

            # Enrich with VS/stake from DB
            from chain.chain_db import get_stake_totals, get_verity_score
            for s in clean_sents:
                pid = s.get("post_id")
                if pid is not None:
                    try:
                        sup, chal = get_stake_totals(db, pid)
                        s["stake_support"] = sup
                        s["stake_challenge"] = chal
                        s["verity_score"] = get_verity_score(db, pid)
                    except Exception:
                        s["stake_support"] = 0
                        s["stake_challenge"] = 0
                        s["verity_score"] = 0
                else:
                    s["stake_support"] = 0
                    s["stake_challenge"] = 0
                    s["verity_score"] = 0

                # Add dupe group info for frontend rollup. Emit the canonical
                # post id + group aggregates so the frontend can (a) keep the
                # CANONICAL as the group's representative (not first-seen) and
                # (b) place the whole group by its AGGREGATE stake/VS.
                if pid and s.get("post_id"):
                    dg_row = db.execute(sql_text(
                        "SELECT ct.dupe_group_id, g.member_count, g.canonical_post_id, "
                        "       g.total_support, g.total_challenge, g.aggregate_vs "
                        "FROM chain_claim_text ct "
                        "LEFT JOIN claim_dupe_group g ON ct.dupe_group_id = g.group_id "
                        "WHERE ct.post_id = :pid"
                    ), {"pid": pid}).fetchone()
                    if dg_row and dg_row[0]:
                        s["dupe_group_id"] = dg_row[0]
                        s["dupe_canonical_post_id"] = dg_row[2]
                        if dg_row[1] and dg_row[1] > 1:
                            s["dupe_count"] = dg_row[1]
                            s["dupe_agg_support"] = dg_row[3] or 0
                            s["dupe_agg_challenge"] = dg_row[4] or 0
                            s["dupe_agg_vs"] = dg_row[5] or 0

            # Content moderation
            try:
                from moderation import check_content_fast
                for s in clean_sents:
                    mod = check_content_fast(s.get("text", ""))
                    if not mod.allowed:
                        s["text"] = "[Content hidden — policy violation]"
                        s["moderated"] = True
            except Exception:
                pass

            result_sections.append({
                "section_id": sec["section_id"],
                "heading": sec["heading"],
                "sentences": clean_sents,
            })

        article = {
            "article_id": article_id,
            "title": title,
            "topic_key": key,
            "sections": result_sections,
        }

        # ── Step 5: Cache ──
        response_json = json.dumps(article, default=str)
        response_hash = hashlib.md5(response_json.encode()).hexdigest()[:16]
        db.execute(sql_text(
            "UPDATE topic_article SET "
            "cached_response = CAST(:resp AS jsonb), "
            "response_hash = :h, "
            "last_refreshed_at = NOW() "
            "WHERE article_id = :a"
        ), {"resp": response_json, "h": response_hash, "a": article_id})
        db.commit()
        logger.info("Cached article '%s': %d sections, hash=%s",
                     topic_key, len(result_sections), response_hash)

    except Exception as e:
        logger.warning("build_and_cache_response failed for '%s': %s", topic_key, e)
        import traceback
        traceback.print_exc()
        try:
            db.rollback()
        except Exception:
            pass
    finally:
        if owns:
            try:
                db.close()
            except Exception:
                pass


def apply_stake_delta(
    db_or_factory,
    post_id: int,
    support_total: float,
    challenge_total: float,
    verity_score: float,
):
    """Patch any cached article JSON containing a sentence with this post_id.
    
    Much faster than nulling the cache. Finds sentences in O(articles) and
    updates three fields per match in the JSONB column. Called from the chain
    indexer's StakeAdded / StakeWithdrawn / PostUpdated handler."""
    import json, logging
    from sqlalchemy import text as sql_text
    logger = logging.getLogger(__name__)
    
    if hasattr(db_or_factory, "execute"):
        db = db_or_factory
        owns = False
    else:
        db = db_or_factory()
        owns = True
    try:
        # Find all articles whose cached JSON contains this post_id.
        # The JSON path is sections[*].sentences[*].post_id. We rely on the
        # fact that a matching article_sentence row also exists (indexed link).
        rows = db.execute(sql_text(
            "SELECT DISTINCT ta.article_id, ta.topic_key "
            "FROM topic_article ta "
            "JOIN article_section sec ON sec.article_id = ta.article_id "
            "JOIN article_sentence s ON s.section_id = sec.section_id "
            "WHERE s.post_id = :pid AND ta.cached_response IS NOT NULL"
        ), {"pid": post_id}).fetchall()
        
        for article_id, topic_key in rows:
            try:
                row = db.execute(sql_text(
                    "SELECT cached_response FROM topic_article WHERE article_id = :a"
                ), {"a": article_id}).fetchone()
                if not row or not row[0]:
                    continue
                
                doc = row[0] if isinstance(row[0], dict) else json.loads(row[0])
                patched = False
                for section in doc.get("sections", []):
                    for sent in section.get("sentences", []):
                        if sent.get("post_id") == post_id:
                            sent["stake_support"] = support_total
                            sent["stake_challenge"] = challenge_total
                            sent["verity_score"] = verity_score
                            patched = True
                
                if patched:
                    db.execute(sql_text(
                        "UPDATE topic_article SET cached_response = CAST(:resp AS jsonb), "
                        "last_refreshed_at = NOW() WHERE article_id = :a"
                    ), {"resp": json.dumps(doc, default=str), "a": article_id})
                    logger.info("apply_stake_delta: patched post %d in article '%s'",
                                post_id, topic_key)
            except Exception as e:
                logger.warning("apply_stake_delta failed for article_id=%d: %s",
                               article_id, e)
        db.commit()
    except Exception as e:
        logger.warning("apply_stake_delta failed: %s", e)
        try: db.rollback()
        except Exception: pass
    finally:
        if owns:
            db.close()


def apply_new_post(db_or_factory, post_id: int, claim_text: str):
    """When a new claim is created, link it to any article sentence whose
    text exactly matches (case-insensitive, trimmed). Updates both the
    article_sentence DB row and the cached article JSON.
    
    This is the fast path. Semantic matching (non-exact) runs only during
    full article generation."""
    import json, logging
    from sqlalchemy import text as sql_text
    logger = logging.getLogger(__name__)
    
    if hasattr(db_or_factory, "execute"):
        db = db_or_factory
        owns = False
    else:
        db = db_or_factory()
        owns = True
    try:
        normalized = (claim_text or "").strip()
        if not normalized:
            return
        
        # Find article_sentence rows with matching text that don't yet have post_id
        rows = db.execute(sql_text(
            "SELECT s.sentence_id, s.section_id, sec.article_id, ta.topic_key "
            "FROM article_sentence s "
            "JOIN article_section sec ON s.section_id = sec.section_id "
            "JOIN topic_article ta ON sec.article_id = ta.article_id "
            "WHERE " + sql_ascii_lower("TRIM(s.text)", db) + " = " + sql_ascii_lower(":t", db)
            + " AND s.post_id IS NULL"  # patch_ascii_claim_match
        ), {"t": normalized}).fetchall()
        
        if not rows:
            return
        
        # Update each matching sentence
        article_ids = set()
        for sid, _sec_id, art_id, _topic in rows:
            db.execute(sql_text(
                "UPDATE article_sentence SET post_id = :pid WHERE sentence_id = :sid"
            ), {"pid": post_id, "sid": sid})
            article_ids.add(art_id)
        
        # Patch cached JSON for each affected article
        for art_id in article_ids:
            try:
                row = db.execute(sql_text(
                    "SELECT cached_response, topic_key FROM topic_article WHERE article_id = :a"
                ), {"a": art_id}).fetchone()
                if not row or not row[0]:
                    continue
                
                doc = row[0] if isinstance(row[0], dict) else json.loads(row[0])
                patched = False
                for section in doc.get("sections", []):
                    for sent in section.get("sentences", []):
                        if (sent.get("post_id") is None
                            and ascii_lower(sent.get("text", "").strip()) == ascii_lower(normalized)):
                            sent["post_id"] = post_id
                            sent["stake_support"] = 0.0
                            sent["stake_challenge"] = 0.0
                            sent["verity_score"] = 0.0
                            patched = True
                
                if patched:
                    db.execute(sql_text(
                        "UPDATE topic_article SET cached_response = CAST(:resp AS jsonb), "
                        "last_refreshed_at = NOW() WHERE article_id = :a"
                    ), {"resp": json.dumps(doc, default=str), "a": art_id})
                    logger.info("apply_new_post: linked post %d to article_id=%d",
                                post_id, art_id)
            except Exception as e:
                logger.warning("apply_new_post patch failed for article_id=%d: %s",
                               art_id, e)
        
        db.commit()
    except Exception as e:
        logger.warning("apply_new_post failed: %s", e)
        try: db.rollback()
        except Exception: pass
    finally:
        if owns:
            db.close()



def persist_dedup(db, article_id: int):
    """persist_dedup: retired. Unified grouping (index_existing_claims_into_article)
    is the sole dedup/hide authority now. Kept as a no-op so existing callers
    (worker.py, main.py) don't break."""
    return


def _get_article_internal(db, article_id: int) -> dict:
    """Internal helper: get article by article_id (not topic_key)."""
    from sqlalchemy import text as sql_text
    row = db.execute(sql_text(
        "SELECT article_id, topic_key FROM topic_article WHERE article_id = :a"
    ), {"a": article_id}).fetchone()
    if not row:
        return None
    topic = row[1]
    return get_article(db, topic)



def background_refresh_worker():
    """Autotuned background worker. Refreshes the oldest article continuously,
    sleeping between runs so the total cycle takes 24h regardless of N articles
    or per-refresh duration.
    
    sleep_time = max(0, (24h - N * avg_elapsed) / N)
    
    Single thread per app process. Idempotent on restart (resumes from
    last_refreshed_at ordering)."""
    import logging, threading, time, statistics
    from sqlalchemy import text as sql_text
    logger = logging.getLogger(__name__)
    CYCLE_SECONDS = 86400  # 24h target full cycle
    recent_elapsed = []  # rolling avg of last 10 refreshes
    
    def _worker():
        from db import get_session_factory
        Sess = get_session_factory()
        # Initial sleep to avoid hitting LLM during app startup
        time.sleep(60)
        
        # patch_session_leak_bg_refresh: previously this loop leaked
        # sessions in two ways: (a) db.close() was after the execute
        # calls, so any DB error skipped it; (b) refresh_article/
        # persist_dedup/build_and_cache_response were called with
        # inline Sess() instances that were never closed. Now each
        # session is wrapped in try/finally.
        while True:
            try:
                # ── pick the oldest article ──
                db = Sess()
                try:
                    row = db.execute(sql_text(
                        "SELECT topic_key, article_id FROM topic_article "
                        "ORDER BY last_refreshed_at NULLS FIRST LIMIT 1"
                    )).fetchone()
                    n_row = db.execute(sql_text(
                        "SELECT COUNT(*) FROM topic_article"
                    )).fetchone()
                    N = n_row[0] if n_row else 1
                finally:
                    db.close()

                if not row:
                    time.sleep(300)
                    continue

                topic_key, article_id = row
                t0 = time.time()
                try:
                    # ── refresh_article ──
                    s1 = Sess()
                    try:
                        refresh_article(s1, topic_key)
                    finally:
                        s1.close()
                    # ── persist_dedup ──
                    s2 = Sess()
                    try:
                        persist_dedup(s2, article_id)
                    finally:
                        s2.close()
                    # build_and_cache_response takes the factory and
                    # manages its own sessions internally — no leak risk.
                    build_and_cache_response(Sess, topic_key)
                    elapsed = time.time() - t0
                    recent_elapsed.append(elapsed)
                    if len(recent_elapsed) > 10:
                        recent_elapsed.pop(0)
                    logger.info("bg-refresh: '%s' done in %.1fs (avg %.1fs over %d runs)",
                                topic_key, elapsed,
                                statistics.mean(recent_elapsed), len(recent_elapsed))
                except Exception as e:
                    logger.warning("bg-refresh failed for '%s': %s", topic_key, e)
                    elapsed = time.time() - t0

                # Autotune sleep
                avg_elapsed = statistics.mean(recent_elapsed) if recent_elapsed else 30.0
                sleep_time = max(60, (CYCLE_SECONDS - N * avg_elapsed) / max(N, 1))
                logger.info("bg-refresh: sleeping %.0fs before next refresh (N=%d, avg=%.1fs)",
                            sleep_time, N, avg_elapsed)
                time.sleep(sleep_time)
            except Exception as e:
                logger.warning("bg-refresh worker error: %s", e)
                time.sleep(60)
    
    t = threading.Thread(target=_worker, daemon=True, name="bg-article-refresh")
    t.start()
    logger.info("Background article refresh worker started")
