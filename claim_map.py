# app/claim_map.py — patch_evidence_map
"""
The evidence map of a claim: the claim, the claims linked to it as evidence, their evidence, and
so on up to a depth — the subgraph that produces the claim's score. Read-only, from the indexed
tables; each link's contribution to the claim it points to is read from the chain
(ScoreEngine.getEdgeContribution, as the Effect column does) and kept for a minute.

GET /api/claims/{post_id}/map?depth=3
  nodes: [{post_id, text, vs, support, challenge, total, is_active, level, more}]
         level 0 is the claim asked for; `more` = it has evidence beyond what is shown
  edges: [{link_post_id, from, to, is_challenge, contribution, link_support, link_challenge, link_vs}]
         contribution: VSP this link adds to the support (+) or challenge (-) side of `to`;
         null when the chain could not be read
  truncated: the node limit was reached
"""
from __future__ import annotations

import logging
import time
from collections import deque
from typing import Callable

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from db import get_db

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/claims", tags=["claims"])

DEFAULT_DEPTH = 3
MAX_DEPTH = 6
MAX_NODES = 60
CONTRIB_TTL_SEC = 60
_contrib_cache: dict[tuple[int, int], tuple[float, float | None]] = {}


def build_map(root: int, depth: int, post_info: Callable, incoming: Callable, max_nodes: int = MAX_NODES) -> dict:
    """Breadth-first over incoming links. `post_info(pid)` -> the chain_post row as a dict or
    None; `incoming(pid)` -> [{link_post_id, claim_post_id, is_challenge}]. A claim reached twice
    keeps its nearest level and is not expanded again, so a cycle ends; the second link to it is
    still an edge. Returns {levels: {pid: level}, edges: [(link, from, to, is_challenge)],
    more: {pid}, truncated}."""
    levels = {root: 0}
    edges: list[tuple[int, int, int, bool]] = []
    seen_links: set[int] = set()
    more: set[int] = set()
    truncated = False
    q = deque([root])
    while q:
        pid = q.popleft()
        inc = incoming(pid)
        if levels[pid] >= depth:
            if inc:
                more.add(pid)
            continue
        for e in sorted(inc, key=lambda x: int(x["link_post_id"])):
            src, link = int(e["claim_post_id"]), int(e["link_post_id"])
            if link in seen_links:
                continue
            if src not in levels:
                if len(levels) >= max_nodes:
                    truncated = True
                    more.add(pid)
                    continue
                if post_info(src) is None:
                    continue
                levels[src] = levels[pid] + 1
                q.append(src)
            seen_links.add(link)
            edges.append((link, src, pid, bool(e["is_challenge"])))
    return {"levels": levels, "edges": edges, "more": more, "truncated": truncated}


def _contribution(db, target: int, link: int) -> float | None:
    key = (int(target), int(link))
    now = time.time()
    hit = _contrib_cache.get(key)
    if hit and now - hit[0] < CONTRIB_TTL_SEC:
        return hit[1]
    try:
        from chain.chain_db import compute_edge_contribution
        val: float | None = round(float(compute_edge_contribution(db, target, link)), 4)
    except Exception as e:
        logger.warning("claim_map: contribution of link %d to %d not readable: %s", link, target, e)
        val = None
    if len(_contrib_cache) > 5000:
        _contrib_cache.clear()
    _contrib_cache[key] = (now, val)
    return val


@router.get("/{post_id}/map")
def claim_map(post_id: int, depth: int = Query(DEFAULT_DEPTH, ge=1, le=MAX_DEPTH), db: Session = Depends(get_db)):
    from chain.chain_db import get_post_info, get_claim_text, get_edges
    from claim_views import _moderate_text

    root = get_post_info(db, post_id)
    if not root or root.get("content_type", 0) != 0:
        raise HTTPException(404, f"Claim {post_id} not found")
    info_cache: dict[int, dict | None] = {post_id: root}

    def post_info(pid):
        if pid not in info_cache:
            info_cache[pid] = get_post_info(db, pid)
        return info_cache[pid]

    g = build_map(post_id, depth, post_info, lambda pid: get_edges(db, pid, "incoming"))

    nodes = []
    for pid, level in sorted(g["levels"].items(), key=lambda kv: (kv[1], kv[0])):
        i = post_info(pid) or {}
        s, c = float(i.get("support_total") or 0), float(i.get("challenge_total") or 0)
        nodes.append({
            "post_id": pid,
            "text": _moderate_text(get_claim_text(db, pid) or "", pid, db),
            "vs": round(float(i.get("effective_vs") or 0), 2),
            "support": round(s, 4), "challenge": round(c, 4), "total": round(s + c, 4),
            "is_active": bool(i.get("is_active")),
            "level": level,
            "more": pid in g["more"],
        })
    edges = []
    for link, src, dst, is_challenge in g["edges"]:
        li = post_info(link) or {}
        edges.append({
            "link_post_id": link, "from": src, "to": dst, "is_challenge": is_challenge,
            "contribution": _contribution(db, dst, link),
            "link_support": round(float(li.get("support_total") or 0), 4),
            "link_challenge": round(float(li.get("challenge_total") or 0), 4),
            "link_vs": round(float(li.get("effective_vs") or 0), 2),
        })
    return {"root": post_id, "depth": depth, "truncated": g["truncated"], "nodes": nodes, "edges": edges}
