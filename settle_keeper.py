"""settle_keeper.py — epoch settlement pass (whitepaper v18 §3.2, §4.2.6, §5.4).

patch_settlement_snapshots: settlement reads STORED SNAPSHOTS. Each post's own settlement
writes its snapshot (T, vs, epoch); a claim's pool is assembled from the snapshots of its
incoming links and their parents, one hop per epoch. The keeper therefore settles posts
once per epoch in KEEPER ORDER — claims, then the links that hang off them, then the claims
those links point to — so that a child's settlement reads snapshots written moments earlier in
the same pass (topo_order over parent -> link -> child; cycles fall back to id order, which the
contract tolerates: a stale hop lags one epoch, it never recurses). So:
  * money never waits on a user transaction (G7: daily settlement = daily compounding),
  * evidence counts the epoch after it is placed, as the whitepaper says it does,
  * SettleFirst on the user path is rare: it fires only when a counted parent or link snapshot
    is older than the previous epoch (a missed pass) or a claim is unseeded right after the
    upgrade — repair_async() settles that post's one hop on demand (claims, links, post) so the
    user's retry succeeds.

Signing: the same KMS keeper account as smax_keeper (reuses its built state). Sync; the
worker runs it in a thread. Idempotent: a post already at the current epoch is skipped
(read via getLastSnapshotEpoch), so re-runs and overlapping cycles are harmless.

patch_keeper_budget: the pass no longer settles EVERY post. Its cost has a daily ceiling that
does not grow with the number of posts:
  * due each epoch — ACTIVE posts (direct stake at or above the protocol's activity threshold,
    now or at their last settlement), everything they feed through staked links, and the staked
    evidence one hop behind each of those. Posts whose stake changed since their last settlement
    go first, then the largest stake;
  * the due posts are settled until SETTLE_BUDGET_AVAX_PER_DAY is spent; the rest wait for the
    next epoch (the contract compounds the whole gap when a post is finally settled, and a
    user's own stake or withdrawal settles that post inline);
  * a post that holds stake below the threshold still gains or loses at settlement, so it is
    not left forever: any post with stake (or in the due set) that is SETTLE_MAX_AGE_EPOCHS
    behind is settled regardless of the budget;
  * a post with no stake, feeding nothing, is left alone — its settlement moves no VSP.
keeper_standing: "feeding nothing" is read from the chain, not assumed from the stake. A post
whose last settlement recorded weight (its ScoreEngine snapshot) keeps passing that record to
the claims it links to until it is settled again. So a post whose stake has fallen below the
activity threshold while its snapshot still shows an active weight is DUE, ahead of everything
else in the pass: one settlement rewrites the snapshot to what is staked now. Once the record
matches the stake the post is ordinary again (idle if empty).
The on-demand repair (a user hit SettleFirst) is outside the budget. Every send's cost is
recorded as the ops metric settle_spend_avax (label epoch), which is also how a restarted
worker knows what the epoch has already spent. A post whose stake cannot be read is treated as
due (the pre-budget behaviour).

Env: KEEPER_EPOCH_SEC (default 86400), SETTLE_KEEPER_MARGIN_SEC (default 600) — the pass
starts this long after the boundary so the last-second stakes are in the window,
SETTLE_KEEPER_MAX_PER_CYCLE (default 200), SETTLE_BUDGET_AVAX_PER_DAY (default 0.05; 0 = no
ceiling), SETTLE_MAX_AGE_EPOCHS (default 7).
"""
from __future__ import annotations

import logging
import os
import time
from collections import defaultdict, deque

logger = logging.getLogger(__name__)

EPOCH_SEC = int(os.getenv("KEEPER_EPOCH_SEC", "86400"))
MARGIN_SEC = int(os.getenv("SETTLE_KEEPER_MARGIN_SEC", "600"))
MAX_PER_CYCLE = int(os.getenv("SETTLE_KEEPER_MAX_PER_CYCLE", "200"))
# patch_keeper_budget
BUDGET_WEI = int(float(os.getenv("SETTLE_BUDGET_AVAX_PER_DAY", "0.05")) * 10**18)
MAX_AGE_EPOCHS = int(os.getenv("SETTLE_MAX_AGE_EPOCHS", "7"))
# patch_keeper_repair_limits: the on-demand repair has its own ceilings. It is started by a relay request that
# is refused before any fee is taken, so what it may spend is bounded here and not by who asks.
REPAIR_MAX_EDGES = int(os.getenv("SETTLE_REPAIR_MAX_EDGES", "16"))
REPAIR_BUDGET_WEI = int(float(os.getenv("SETTLE_REPAIR_BUDGET_AVAX_PER_DAY", "0.05")) * 10**18)
REPAIR_MAX_SENDS_PER_DAY = int(os.getenv("SETTLE_REPAIR_MAX_SENDS_PER_DAY", "60"))
RANKED_LOTS = int(os.getenv("SETTLE_RANKED_LOTS", "100"))  # StakeEngine.MAX_RANKED_LOTS
DEFAULT_SETTLE_GAS = 300_000  # used only when the node cannot estimate
_POLICY_ABI = [{"type": "function", "name": "minTotalStakeVSP", "stateMutability": "view",
                "inputs": [], "outputs": [{"name": "", "type": "uint256"}]}]
# keeper_standing
_SCORE_ABI = [{"type": "function", "name": "getSnapshot", "stateMutability": "view",
               "inputs": [{"name": "postId", "type": "uint256"}],
               "outputs": [{"name": "seeded", "type": "bool"}, {"name": "epoch", "type": "uint32"},
                           {"name": "T", "type": "uint96"}, {"name": "vs", "type": "int128"}]}]

_last_pass_epoch = -1
_stats = {"passes": 0, "settled": 0, "failed": 0, "last_lag_posts": 0,
          "deferred": 0, "idle": 0, "spent_wei_epoch": 0}  # patch_keeper_budget: last pass
_spent_mem: dict[int, int] = {}  # epoch -> wei this process has spent (fallback when the DB cannot say)


def stats() -> dict:
    return dict(_stats)


def _record_pass(db_session_factory, epoch: int, settled: int, failed: int, pending: int) -> None:
    """patch_ops_watch_wallets: persist the pass outcome as ops_metrics rows so the
    dashboard can show the last settlement pass (when, which epoch, settled/failed)
    instead of only the container log. Never raises."""
    try:
        from balance_sampler import record_metric
        db = db_session_factory()
        try:
            labels = {"epoch": int(epoch)}
            record_metric(db, "settle_pass_settled", settled, labels)
            record_metric(db, "settle_pass_failed", failed, labels)
            record_metric(db, "settle_pass_pending", pending, labels)
            db.commit()
        finally:
            db.close()
    except Exception as e:  # instrumentation must never break settlement
        logger.warning("settle_keeper: pass metrics not recorded: %s", e)


def topo_order(post_ids: list[int], edges: list[tuple[int, int]]) -> list[int]:
    """Kahn's algorithm over the dependency edges (parent -> link, link -> child). Cycles:
    remaining nodes appended in id order (v18: a hop settled out of order reads last epoch's
    snapshot — one epoch of lag, never a revert on the keeper path)."""
    ids = set(post_ids)
    indeg = {p: 0 for p in ids}
    out = defaultdict(list)
    for a, b in edges:
        if a in ids and b in ids:
            out[a].append(b)
            indeg[b] += 1
    q = deque(sorted(p for p in ids if indeg[p] == 0))
    order = []
    while q:
        p = q.popleft()
        order.append(p)
        for c in sorted(out[p]):
            indeg[c] -= 1
            if indeg[c] == 0:
                q.append(c)
    if len(order) < len(ids):
        order.extend(sorted(ids - set(order)))
    return order


def dependency_edges(links: list[tuple[int, int, int]]) -> list[tuple[int, int]]:
    """(from_post_id, to_post_id, link_post_id) rows -> keeper-order edges parent -> link -> child.
    patch_settlement_snapshots: the child depends on the LINK's snapshot as much as the parent's
    (link share T_l / outSum, link VS), so the link must settle before the child, not merely
    after its parent."""
    edges = []
    for parent, child, link in links:
        edges.append((parent, link))
        edges.append((link, child))
    return edges


def _load_graph(db):
    from sqlalchemy import text as T
    posts = [r[0] for r in db.execute(T("SELECT post_id FROM chain_post ORDER BY post_id")).fetchall()]
    links = [(r[0], r[1], r[2]) for r in db.execute(
        T("SELECT from_post_id, to_post_id, link_post_id FROM chain_link")).fetchall()]
    return posts, dependency_edges(links)


def _load_links(db) -> list[tuple[int, int, int]]:
    from sqlalchemy import text as T
    return [(int(r[0]), int(r[1]), int(r[2])) for r in db.execute(
        T("SELECT from_post_id, to_post_id, link_post_id FROM chain_link")).fetchall()]


def _recorded(i) -> int:
    return i[2] if (i is not None and len(i) > 2) else 0


def _has(i) -> bool:
    """Stake now, stake at the last settlement, or a weight on record. Unreadable counts as yes."""
    return True if i is None else (i[0] > 0 or i[1] > 0 or _recorded(i) > 0)


def _core(i, threshold) -> bool:
    if i is None:
        return True
    if not threshold or threshold <= 0:
        return i[0] > 0 or i[1] > 0
    return i[0] >= threshold or i[1] >= threshold


def _overstated(i, threshold) -> bool:
    """The snapshot records an active weight; the stake is below it and no longer active."""
    if i is None or _core(i, threshold):
        return False
    r = _recorded(i)
    return r > max(i[0], i[1]) and (r >= threshold if threshold and threshold > 0 else True)


def receiving(links, info) -> set:
    """patch_keeper_evidence_first: the claims that receive evidence — the target of a link that has
    stake (or a weight on record) from a parent that has. These are the posts whose payment depends
    on being settled every epoch: evidence recorded when a window opens is paid for one epoch of it,
    so a claim settled every third day is paid on a third of its evidence."""
    return {child for parent, child, link in links if _has(info.get(parent)) and _has(info.get(link))}


def allocate(daily, units, forced, links, info, threshold, cost, budget_wei, spent_wei):
    """patch_keeper_evidence_first: which posts this pass settles, within the day's budget. Pure.

    `cost(post)` is the estimated cost of settling one post; `budget_wei` <= 0 means no ceiling.
    Order of claim on the budget:
      0. posts `forced` by age — always, even beyond the budget (unchanged);
      1. posts whose record overstates their stake, each with the evidence one hop behind it
         (unchanged: they head `daily`);
      2. every claim that receives evidence, BY ITSELF — so each of them is settled every epoch
         even when the budget cannot also refresh the parents and links behind it. A parent settled
         less often can only under-state what it passes (its recorded sides are capped by what
         stands on them now), never over-state it;
      3. everything due, in `daily` order, each with the evidence one hop behind it (as before).
    With room for everything the result is what it was before: every due post.

    Returns (chosen, deferred, planned_wei): `deferred` are the due posts left for a later epoch."""
    chosen = set(forced)
    planned = spent_wei + sum(cost(p) for p in forced)

    def take(posts) -> bool:
        nonlocal planned
        new = [u for u in posts if u not in chosen]
        c = sum(cost(u) for u in new)
        if budget_wei <= 0 or planned + c <= budget_wei:
            chosen.update(new)
            planned += c
            return True
        return False

    for t in daily:
        if _overstated(info.get(t), threshold):
            take(units[t])
    fed = receiving(links, info)
    for t in daily:
        if t in fed:
            take([t])
    deferred = []
    for t in daily:
        if not take(units[t]) and t not in chosen:
            deferred.append(t)
    return chosen, deferred, planned


# ── patch_keeper_budget: which posts a pass settles ─────────────────────────────────────────
def plan_pass(order, links, last, info, threshold, epoch, max_age):
    """Pure planning. `order` = every post in keeper order; `links` = (parent, child, link);
    `last` = {post: lastSnapshotEpoch}; `info` = {post: (live_total, settled_total[, recorded])
    or None when it could not be read}, where `recorded` is the weight in the post's ScoreEngine
    snapshot (0 when absent or not read); `threshold` = the activity threshold in wei, or None
    when unknown (then any stake counts as active).

    Returns (daily, units, forced, idle):
      daily  — the due posts not yet at `epoch`, most urgent first (stake changed since the last
               settlement, then the largest stake);
      units  — {due post: [the staked parents and links one hop behind it that are not at
               `epoch` either, then the post]} — what settling it costs;
      forced — posts with stake (or due) that are `max_age` or more epochs behind;
      idle   — posts not at `epoch` that are left alone (no stake, no recorded weight).

    keeper_standing: a post whose snapshot still records an active weight that its stake no
    longer backs is due and goes first — until it is settled the claims it links to keep
    reading that record."""
    def has(p):
        return _has(info.get(p))

    def core(p):
        return _core(info.get(p), threshold)

    def overstated(p):
        return _overstated(info.get(p), threshold)

    due = {p for p in order if core(p) or overstated(p)}
    changed = True
    while changed:  # everything an active post feeds through a staked link, to a fixpoint
        changed = False
        for parent, child, link in links:
            if parent in due and has(link) and not (link in due and child in due):
                due.add(link)
                due.add(child)
                changed = True
    incoming = defaultdict(list)
    for parent, child, link in links:
        incoming[child].append((parent, link))

    def pending(p):
        return last.get(p, 0) < epoch

    def unit(t):
        parents = sorted({a for a, _l in incoming.get(t, ()) if has(a) and pending(a)})
        lks = sorted({l for _a, l in incoming.get(t, ()) if has(l) and pending(l)})
        return parents + [l for l in lks if l not in parents] + [t]

    def urgency(p):
        i = info.get(p)
        moved = 0 if (i is None or i[0] != i[1]) else 1
        return (0 if overstated(p) else 1, moved, -(i[0] if i else 0), p)

    daily = sorted((p for p in order if p in due and pending(p)), key=urgency)
    units = {t: unit(t) for t in daily}
    forced = {p for p in order if pending(p) and (p in due or has(p)) and epoch - last.get(p, 0) >= max_age}
    idle = [p for p in order if pending(p) and p not in due and p not in forced and not has(p)]
    return daily, units, forced, idle


def _threshold_wei(w3, engine):
    """The protocol's activity threshold (ProtocolPolicy.minTotalStakeVSP), or None."""
    try:
        addr = engine.functions.protocolPolicy().call()
        return int(w3.eth.contract(address=addr, abi=_POLICY_ABI).functions.minTotalStakeVSP().call())
    except Exception as e:
        logger.warning("settle_keeper: activity threshold not readable (%s) — any stake counts as active", e)
        return None


def _score_engine(w3, engine):
    """The ScoreEngine the StakeEngine settles through, or None (not wired, or not readable)."""
    try:
        addr = engine.functions.scoreEngine().call()
        if not addr or int(str(addr), 16) == 0:
            return None
        return w3.eth.contract(address=addr, abi=_SCORE_ABI)
    except Exception as e:
        logger.warning("settle_keeper: ScoreEngine not readable (%s) — recorded weights are not checked", e)
        return None


def _stake_info(engine, pid, score=None, threshold=None):
    """(live total, total at the last settlement, weight recorded in the snapshot) in wei, or None
    when it cannot be read. The snapshot is read only for a post that is not active by its stake
    (keeper_standing): an active post is settled every epoch anyway."""
    try:
        a, d = engine.functions.getPostTotals(pid).call()
        live, settled = int(a) + int(d), int(engine.functions.settledTotal(pid).call())
        recorded = 0
        floor = threshold if threshold and threshold > 0 else 1
        if score is not None and live < floor and settled < floor:
            recorded = int(score.functions.getSnapshot(pid).call()[2])
        return live, settled, recorded
    except Exception:
        return None


def _gas_price_wei(w3) -> int:
    """What a send is expected to pay per gas: base fee + the signer's priority (tx_signer)."""
    try:
        import smax_keeper as _sk
        from tx_signer import TX_PRIORITY_FLOOR_WEI
        # patch_keeper_evidence_first: the keeper's own tip floor when it has one (what its signer will pay)
        floor = int(getattr(_sk, "KEEPER_PRIORITY_FLOOR_WEI", TX_PRIORITY_FLOOR_WEI))
        base = int(w3.eth.get_block("latest").baseFeePerGas)
        return base + max(int(w3.eth.max_priority_fee) * 150 // 100, floor)
    except Exception:
        try:
            return int(w3.eth.gas_price)
        except Exception:
            return 0  # unknown: the budget cannot bind this pass


def _estimate_cost_wei(engine, keeper: str, pid: int, price: int) -> int:
    if price <= 0:
        return 0
    try:
        gas = int(engine.functions.updatePost(pid).estimate_gas({"from": keeper}))
    except Exception:
        gas = DEFAULT_SETTLE_GAS
    return gas * price


def _spent_wei(db_session_factory, epoch: int) -> int:
    """What this epoch's settlements have cost so far: the recorded metric, or this process's
    own count when the table cannot be read."""
    mem = _spent_mem.get(epoch, 0)
    try:
        from sqlalchemy import text as T
        db = db_session_factory()
        try:
            # patch_keeper_pass_budget_own (report of 2026-12-30): repairs have their own daily allowance
            # (_repair_spent_wei); counted here as well, a repair took room from the pass and due posts were skipped
            rows = db.execute(T("SELECT COALESCE(SUM(value_num), 0) FROM ops_metrics "
                                "WHERE metric = 'settle_spend_avax' AND labels->>'epoch' = :e "
                                "AND COALESCE(labels->>'kind', '') <> 'repair'"),
                              {"e": str(int(epoch))}).fetchall()
        finally:
            db.close()
        return max(mem, int(float(rows[0][0]) * 10**18)) if rows else mem
    except Exception:
        return mem


def _note_spend(db_session_factory, w3, epoch: int, tx_hash, estimate_wei: int, kind: str) -> int:
    """Record what a settlement send cost (receipt, else the estimate). Never raises."""
    cost = int(estimate_wei)
    try:
        r = w3.eth.get_transaction_receipt(tx_hash)
        cost = int(r.gasUsed) * int(r.effectiveGasPrice)
    except Exception:
        pass
    if kind != "repair":  # patch_keeper_pass_budget_own
        _spent_mem[epoch] = _spent_mem.get(epoch, 0) + cost
    try:
        from balance_sampler import record_metric
        db = db_session_factory()
        try:
            record_metric(db, "settle_spend_avax", cost / 10**18, {"epoch": int(epoch), "kind": kind})
            db.commit()
        finally:
            db.close()
    except Exception as e:
        logger.warning("settle_keeper: spend metric not recorded: %s", e)
    return cost


def one_hop(db, post_id: int) -> list[int]:
    """The posts whose snapshots `post_id`'s settlement reads, in keeper order: the parents of its
    incoming links, then those links, then the post itself. (The on-demand repair settles the staked
    part of this, within its own limits: see repair_hop.)"""
    from sqlalchemy import text as T
    rows = db.execute(T("SELECT from_post_id, link_post_id FROM chain_link WHERE to_post_id = :p ORDER BY link_post_id"),
                      {"p": int(post_id)}).fetchall()
    parents = sorted({int(r[0]) for r in rows})
    links = [int(r[1]) for r in rows]
    return parents + links + [int(post_id)]


def repair_selection(rows, limit: int) -> tuple[list[int], int]:
    """patch_keeper_repair_limits: which of a post's incoming links a repair settles. `rows` are
    (parent, link, link stake, parent stake) as the index has them. A link counts toward the post's
    settlement only when it and its parent hold stake, so only those can be the stale snapshot a
    user's stake was refused for; the rest are left alone. The largest `limit` links are kept.
    Returns (parents, then links, in keeper order; how many staked links were left out)."""
    staked = [(float(r[2] or 0), int(r[0]), int(r[1])) for r in rows if (r[2] or 0) > 0 and (r[3] or 0) > 0]
    staked.sort(key=lambda t: (-t[0], t[2]))
    kept = staked[:max(0, int(limit))]
    parents = sorted({p for _s, p, _l in kept})
    links = sorted(l for _s, _p, l in kept)
    return parents + links, len(staked) - len(kept)


def repair_hop(db, post_id: int, limit: int | None = None) -> tuple[list[int], int]:
    """patch_keeper_repair_limits: what repair_async settles for `post_id`: the staked parents and
    links that feed it (at most `limit` links, largest first), then the post itself. The post is
    always included: the keeper path settles it whatever the state of its parents, and once it is
    settled for this epoch the user's retry goes through."""
    from sqlalchemy import text as T
    rows = db.execute(T(
        "SELECT l.from_post_id, l.link_post_id, "
        "       COALESCE(lp.support_total, 0) + COALESCE(lp.challenge_total, 0), "
        "       COALESCE(pp.support_total, 0) + COALESCE(pp.challenge_total, 0) "
        "FROM chain_link l "
        "LEFT JOIN chain_post lp ON lp.post_id = l.link_post_id "
        "LEFT JOIN chain_post pp ON pp.post_id = l.from_post_id "
        "WHERE l.to_post_id = :p "
        "  AND COALESCE(lp.support_total, 0) + COALESCE(lp.challenge_total, 0) > 0 "
        "  AND COALESCE(pp.support_total, 0) + COALESCE(pp.challenge_total, 0) > 0 "  # patch_repair_window: links from
        "ORDER BY 3 DESC, l.link_post_id LIMIT :n"),                                   # unstaked parents cannot fill it
        {"p": int(post_id), "n": 4 * max(1, int(limit if limit is not None else REPAIR_MAX_EDGES))}).fetchall()
    hop, left_out = repair_selection(rows, REPAIR_MAX_EDGES if limit is None else limit)
    return hop + [int(post_id)], left_out


def repair_may_send(spent_wei: int, cost_wei: int, budget_wei: int, sends: int, max_sends: int) -> bool:
    """patch_keeper_repair_limits: may the repair send one more settlement today? Two ceilings, either
    of which stops it: what repairs have cost this epoch, and how many sends they have made (the
    second holds when the price of gas cannot be read and every cost reads as zero)."""
    if max_sends > 0 and sends >= max_sends:
        return False
    if budget_wei > 0 and spent_wei + cost_wei > budget_wei:
        return False
    return True


def crowded_sides(rows, ranked_lots: int) -> list[tuple[int, int, int]]:
    """patch_ranked_order_watch: (post, side, stakers) for every side that has as many stakers as the
    contract ranks one by one. Above that number the rest share a pool, and after a settlement a
    pool member can have outgrown a ranked one without being promoted until the next stake or
    withdrawal on that side. `rows` are (post, side, stakers)."""
    return sorted((int(p), int(sd), int(n)) for p, sd, n in rows if int(n) >= int(ranked_lots))


def _watch_ranked_order(db_session_factory, epoch: int) -> None:
    """patch_ranked_order_watch: once per pass, say so when a side is full. Never raises."""
    try:
        from sqlalchemy import text as T
        db = db_session_factory()
        try:
            rows = db.execute(T("SELECT post_id, side, COUNT(*) FROM chain_user_stake WHERE amount > 0 "
                                "GROUP BY post_id, side HAVING COUNT(*) >= :n"), {"n": RANKED_LOTS}).fetchall()
        finally:
            db.close()
        full = crowded_sides(rows, RANKED_LOTS)
        _stats["crowded_sides"] = len(full)
        if full:
            logger.warning("settle_keeper: %d side(s) hold %d or more stakers — ranked order can lag after "
                           "settlement there: %s", len(full), RANKED_LOTS, full[:10])
            import notify
            notify.send_alert("settle_keeper_ranked_full",
                              f"{len(full)} side(s) have {RANKED_LOTS}+ stakers: ranked order can lag after settlement",
                              epoch=epoch, sides=str(full[:10]))
    except Exception as e:
        logger.warning("settle_keeper: ranked-order watch failed: %s", e)


def poll_once(db_session_factory) -> None:
    """One cycle: if a new epoch has begun (plus margin) and we haven't passed it, settle."""
    global _last_pass_epoch
    import smax_keeper as sk
    if not sk.is_configured():
        return
    sk._build()
    w3, engine, sign_and_send = sk._state["w3"], sk._state["engine"], sk._state["sign_and_send"]
    now = w3.eth.get_block("latest").timestamp
    current_epoch = now // EPOCH_SEC
    if current_epoch <= _last_pass_epoch:
        return
    if now < current_epoch * EPOCH_SEC + MARGIN_SEC:
        return
    db = db_session_factory()
    try:
        posts, edges = _load_graph(db)
        links = _load_links(db)
    finally:
        db.close()
    order = topo_order(posts, edges)
    last = {}
    for pid in order:
        try:
            last[pid] = int(engine.functions.getLastSnapshotEpoch(pid).call())
        except Exception as e:  # pre-Game-B ABI or RPC hiccup: skip this cycle, log once
            logger.warning("settle_keeper: getLastSnapshotEpoch(%d) failed: %s", pid, e)
            return
    pending = [pid for pid in order if last[pid] < current_epoch]
    _stats["last_lag_posts"] = len(pending)
    if not pending:
        _last_pass_epoch = current_epoch
        _record_pass(db_session_factory, current_epoch, 0, 0, 0)  # a pass with nothing to do is still a pass
        return
    # patch_keeper_budget: settle what is due, most urgent first, within the daily budget.
    keeper = sk._state["account"].address
    threshold = _threshold_wei(w3, engine)
    score = _score_engine(w3, engine)
    info = {pid: _stake_info(engine, pid, score, threshold) for pid in order}
    daily, units, forced, idle = plan_pass(order, links, last, info, threshold, current_epoch, MAX_AGE_EPOCHS)
    price = _gas_price_wei(w3)
    est: dict[int, int] = {}

    def cost(pid):
        if pid not in est:
            est[pid] = _estimate_cost_wei(engine, keeper, pid, price)
        return est[pid]

    spent = _spent_wei(db_session_factory, current_epoch)
    if BUDGET_WEI > 0 and forced and spent + sum(cost(p) for p in forced) > BUDGET_WEI:
        logger.warning("settle_keeper: %d posts are %d+ epochs behind — settled beyond the %.4f AVAX budget",
                       len(forced), MAX_AGE_EPOCHS, BUDGET_WEI / 10**18)
    # patch_keeper_evidence_first: claims that receive evidence are settled every epoch, ahead of the rest
    chosen, deferred, _planned = allocate(daily, units, forced, links, info, threshold, cost, BUDGET_WEI, spent)
    todo = [pid for pid in order if pid in chosen and last[pid] < current_epoch]
    _stats["deferred"], _stats["idle"] = len(deferred), len(idle)
    logger.info("settle_keeper: epoch %d pass — %d/%d posts to settle (keeper order: claims, links, children); "
                "%d deferred for the budget, %d without stake left alone; budget %.4f AVAX, spent so far %.4f",
                current_epoch, len(todo), len(order), len(deferred), len(idle),
                BUDGET_WEI / 10**18, spent / 10**18)
    settled = failed = 0
    for pid in todo[:MAX_PER_CYCLE]:
        try:
            # patch_tx_fee_headroom: a send from the previous cycle may have landed late —
            # re-read before resending so an already-settled post is skipped, not reverted.
            if engine.functions.getLastSnapshotEpoch(pid).call() >= current_epoch:
                logger.info("settle_keeper: post=%d already at epoch %d — skipped", pid, current_epoch)
                continue
            if BUDGET_WEI > 0 and pid not in forced and spent + cost(pid) > BUDGET_WEI:  # noqa: E501
                deferred.append(pid)  # sends ran dearer than estimated: stop short of the ceiling
                logger.info("settle_keeper: post=%d deferred — the budget is spent", pid)
                continue
            tx = engine.functions.updatePost(pid).build_transaction({"from": keeper})
            tx_hash = sign_and_send(tx)  # the keeper signer raises on a receipt timeout (patch_tx_fee_headroom)
            settled += 1
            spent += _note_spend(db_session_factory, w3, current_epoch, tx_hash, cost(pid), "pass")
            logger.info("settle_keeper: settled post=%d tx=%s", pid, tx_hash)
        except Exception as e:
            failed += 1
            logger.error("settle_keeper: updatePost(%d) failed: %s", pid, e)
            _alert(pid, str(e))
    _stats["passes"] += 1
    _stats["settled"] += settled
    _stats["failed"] += failed
    _stats["deferred"], _stats["spent_wei_epoch"] = len(deferred), spent
    if failed == 0 and len(todo) <= MAX_PER_CYCLE:  # any failure => the pass is retried next cycle
        _last_pass_epoch = current_epoch
    logger.info("settle_keeper: epoch %d pass done — settled=%d failed=%d deferred=%d spent=%.4f AVAX",
                current_epoch, settled, failed, len(deferred), spent / 10**18)
    _record_pass(db_session_factory, current_epoch, settled, failed,
                 len(deferred) + max(0, len(todo) - MAX_PER_CYCLE))
    if deferred:
        _alert_deferred(current_epoch, len(deferred), spent)
    _watch_ranked_order(db_session_factory, current_epoch)  # patch_ranked_order_watch


# ── on-demand repair (user path hit SettleFirst) ────────────────────────────────────────────
_repair_last: dict[int, float] = {}
_repair_lock = __import__("threading").Lock()
_repair_sends: dict[int, int] = {}   # epoch -> settlements the repair has sent (this process)
_repair_mem: dict[int, int] = {}     # epoch -> wei the repair has committed to (this process)
_repair_alerted: set[int] = set()
REPAIR_COOLDOWN_SEC = int(os.getenv("SETTLE_REPAIR_COOLDOWN_SEC", "60"))


def repair_async(db_session_factory, post_id: int) -> bool:
    """Settle `post_id`'s one hop (parents, links, post) from the keeper account, in a thread, at
    most once per REPAIR_COOLDOWN_SEC per post. Returns True when a repair was started. The
    keeper path (updatePost) always completes: stale snapshots are used and StaleParentUsed is
    emitted, so after this the user's retry settles inline. No-op when the keeper is not
    configured (the relay message already tells the user to retry)."""
    import threading
    now = time.time()
    if now - _repair_last.get(post_id, 0.0) < REPAIR_COOLDOWN_SEC:
        return False
    _repair_last[post_id] = now
    try:
        import smax_keeper as sk
        if not sk.is_configured():
            return False
    except Exception:
        return False

    def _run():
        try:
            import smax_keeper as sk2
            sk2._build()
            engine, sign_and_send = sk2._state["engine"], sk2._state["sign_and_send"]
            current_epoch = sk2._state["w3"].eth.get_block("latest").timestamp // EPOCH_SEC
            db = db_session_factory()
            try:
                hop, left_out = repair_hop(db, post_id)  # patch_keeper_repair_limits
            finally:
                db.close()
            if left_out:
                logger.info("settle_keeper: repair for post=%d leaves %d staked links to the daily pass", post_id, left_out)
            w3r, keeper = sk2._state["w3"], sk2._state["account"].address
            price = _gas_price_wei(w3r)
            for pid in hop:
                if engine.functions.getLastSnapshotEpoch(pid).call() >= current_epoch:
                    continue
                cost = _estimate_cost_wei(engine, keeper, pid, price)
                with _repair_lock:
                    spent = _repair_spent_wei(db_session_factory, current_epoch)
                    ok = repair_may_send(spent, cost, REPAIR_BUDGET_WEI, _repair_sends.get(current_epoch, 0),
                                         REPAIR_MAX_SENDS_PER_DAY)
                    if ok:
                        _repair_sends[current_epoch] = _repair_sends.get(current_epoch, 0) + 1
                        _repair_mem[current_epoch] = _repair_mem.get(current_epoch, 0) + cost  # reserved; the receipt is recorded below
                if not ok:
                    logger.warning("settle_keeper: repair for post=%d stopped at post=%d — today's repair allowance "
                                   "is used (%.4f of %.4f AVAX, %d sends)", post_id, pid, spent / 10**18,
                                   REPAIR_BUDGET_WEI / 10**18, _repair_sends.get(current_epoch, 0))
                    _alert_repair_budget(current_epoch, spent)
                    break
                tx = engine.functions.updatePost(pid).build_transaction({"from": keeper})
                tx_hash = sign_and_send(tx)
                _stats["settled"] += 1
                _note_spend(db_session_factory, w3r, current_epoch, tx_hash, cost, "repair")  # patch_keeper_budget
                logger.info("settle_keeper: repair for post=%d settled post=%d tx=%s", post_id, pid, tx_hash)
        except Exception as e:
            logger.error("settle_keeper: repair for post=%d failed: %s", post_id, e)
            _alert(post_id, "repair: " + str(e))

    threading.Thread(target=_run, name=f"settle-repair-{post_id}", daemon=True).start()
    return True


def _alert(post_id: int, detail: str):
    try:
        import notify
        notify.send_alert("settle_keeper_failed", f"settlement pass failed for post {post_id}",
                          post_id=post_id, detail=detail[:300])
    except Exception:
        pass


def _repair_spent_wei(db_session_factory, epoch: int) -> int:
    """patch_keeper_repair_limits: what on-demand repairs have cost this epoch — the recorded sends of
    every process, or this process's own count when that is higher or the table cannot be read."""
    mem = _repair_mem.get(epoch, 0)
    try:
        from sqlalchemy import text as T
        db = db_session_factory()
        try:
            rows = db.execute(T("SELECT COALESCE(SUM(value_num), 0) FROM ops_metrics "
                                "WHERE metric = 'settle_spend_avax' AND labels->>'epoch' = :e "
                                "AND labels->>'kind' = 'repair'"), {"e": str(int(epoch))}).fetchall()
        finally:
            db.close()
        return max(mem, int(float(rows[0][0]) * 10**18)) if rows else mem
    except Exception:
        return mem


def _alert_repair_budget(epoch: int, spent_wei: int):
    """patch_keeper_repair_limits: once per epoch per process."""
    if epoch in _repair_alerted:
        return
    _repair_alerted.add(epoch)
    try:
        import notify
        notify.send_alert("settle_keeper_repair_budget",
                          f"on-demand settlement repairs reached today's allowance in epoch {epoch}",
                          epoch=epoch, spent_avax=round(spent_wei / 10**18, 6),
                          budget_avax=REPAIR_BUDGET_WEI / 10**18, max_sends=REPAIR_MAX_SENDS_PER_DAY)
    except Exception:
        pass


def _alert_deferred(epoch: int, n: int, spent_wei: int):
    """patch_keeper_budget: due posts waited because the day's budget was spent — the budget is
    too small for the stake now on the site."""
    try:
        import notify
        notify.send_alert("settle_keeper_budget", f"{n} due posts were not settled in epoch {epoch}: budget spent",
                          epoch=epoch, deferred=n, spent_avax=round(spent_wei / 10**18, 6),
                          budget_avax=BUDGET_WEI / 10**18)
    except Exception:
        pass


def seed_order(db) -> list[int]:
    """patch_settlement_snapshots: the SEED_ORDER for script/UpgradeSnapshots.s.sol — every CLAIM in
    keeper order (the script seeds links first on its own). Parents before children means a child's
    seed already reads its parents' seeds, so display is exact from the first block after the upgrade."""
    posts, edges = _load_graph(db)
    from sqlalchemy import text as T
    link_ids = {int(r[0]) for r in db.execute(T("SELECT link_post_id FROM chain_link")).fetchall()}
    return [p for p in topo_order(posts, edges) if p not in link_ids]


if __name__ == "__main__":  # python settle_keeper.py seed-order  -> comma-separated claim ids
    import sys
    if len(sys.argv) == 2 and sys.argv[1] == "seed-order":
        from db import get_session_factory
        _db = get_session_factory()()
        try:
            print(",".join(str(p) for p in seed_order(_db)))
        finally:
            _db.close()
    else:
        print("usage: python settle_keeper.py seed-order", file=sys.stderr)
        sys.exit(2)
