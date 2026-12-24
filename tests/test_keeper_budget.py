"""patch_keeper_budget — the settlement pass settles what is due, most urgent first, within a
daily AVAX budget; posts with no stake are left alone; nothing with stake waits more than
SETTLE_MAX_AGE_EPOCHS.

  * plan_pass: which posts are due (active by the protocol's threshold, now or at the last
    settlement; what they feed through staked links; the staked evidence one hop behind), in
    what order, which are forced by age, which are left alone;
  * poll_once: the budget stops the pass, the pass still counts as done, the spend is recorded
    and survives a restart, forced posts go beyond the budget, a zero budget means no ceiling.
"""
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import settle_keeper as stk  # noqa: E402

V = 10**18
THR = 5 * V
E = 20800


def _plan(order, links, last, info, thr=THR, epoch=E, max_age=7):
    return stk.plan_pass(order, links, last, info, thr, epoch, max_age)


def test_active_posts_are_due_small_stakes_wait_and_empty_posts_are_left_alone():
    order = [1, 2, 3]
    info = {1: (10 * V, 10 * V), 2: (1 * V, 1 * V), 3: (0, 0)}
    daily, units, forced, idle = _plan(order, [], {p: E - 1 for p in order}, info)
    assert daily == [1] and units == {1: [1]}
    assert forced == set() and idle == [3]          # 2 holds stake below the threshold: waits, not idle


def test_a_post_active_at_its_last_settlement_is_still_due_once_emptied():
    daily, _u, _f, idle = _plan([1], [], {1: E - 1}, {1: (0, 10 * V)})
    assert daily == [1] and idle == []


def test_what_an_active_post_feeds_through_a_staked_link_is_due_with_its_evidence():
    # 1 (active) -> 3 via link 10 (staked, below threshold); 2 (empty) -> 3 via link 11 (empty); 3 has no stake
    order = [1, 2, 10, 11, 3]
    links = [(1, 3, 10), (2, 3, 11)]
    info = {1: (10 * V, 10 * V), 2: (0, 0), 10: (1 * V, 1 * V), 11: (0, 0), 3: (0, 0)}
    daily, units, _forced, idle = _plan(order, links, {p: E - 1 for p in order}, info)
    assert set(daily) == {1, 10, 3}
    assert units[3] == [1, 10, 3]                    # staked parent, staked link, then the claim
    assert sorted(idle) == [2, 11]                   # the empty parent and its empty link feed nothing


def test_an_unstaked_link_carries_nothing_downstream():
    order = [1, 10, 3]
    info = {1: (10 * V, 10 * V), 10: (0, 0), 3: (0, 0)}
    daily, _u, _f, idle = _plan(order, [(1, 3, 10)], {p: E - 1 for p in order}, info)
    assert daily == [1] and sorted(idle) == [3, 10]


def test_changed_stake_goes_first_then_the_largest():
    order = [1, 2, 3]
    info = {1: (50 * V, 50 * V), 2: (20 * V, 20 * V), 3: (8 * V, 6 * V)}  # 3 moved since its settlement
    daily, _u, _f, _i = _plan(order, [], {p: E - 1 for p in order}, info)
    assert daily == [3, 1, 2]


def test_anything_with_stake_is_forced_after_max_age_but_an_empty_post_never_is():
    order = [1, 2, 3]
    info = {1: (1 * V, 1 * V), 2: (0, 0), 3: (1 * V, 1 * V)}
    last = {1: E - 7, 2: E - 400, 3: E - 6}
    daily, _u, forced, idle = _plan(order, [], last, info)
    assert daily == [] and forced == {1} and idle == [2]


def test_a_post_whose_stake_cannot_be_read_is_due():
    daily, _u, _f, idle = _plan([1, 2], [], {1: E - 1, 2: E - 1}, {1: None, 2: (0, 0)})
    assert daily == [1] and idle == [2]


def test_without_a_threshold_any_stake_is_active():
    daily, _u, _f, _i = _plan([1, 2], [], {1: E - 1, 2: E - 1}, {1: (1, 1), 2: (0, 0)}, thr=None)
    assert daily == [1]


def test_posts_already_at_the_epoch_are_not_planned_but_still_carry_downstream():
    order = [1, 10, 3]
    info = {1: (10 * V, 10 * V), 10: (1 * V, 1 * V), 3: (0, 0)}
    daily, units, _f, _i = _plan(order, [(1, 3, 10)], {1: E, 10: E - 1, 3: E - 1}, info)
    assert set(daily) == {10, 3} and units[3] == [10, 3]   # parent 1 settled already: not in the unit


# ── poll_once ───────────────────────────────────────────────────────────────────────────────
GAS = 250_000
BASE = 79 * 10**9            # + 1 gwei priority floor = 80 gwei -> 0.02 AVAX a settlement
COST = GAS * 80 * 10**9


class _World:
    def __init__(self, posts, links=()):
        self.posts = posts            # pid -> dict(last, live, settled)
        self.links = list(links)
        self.sent = []
        self.metrics = []
        self.alerts = []

    # engine.functions
    def getLastSnapshotEpoch(self, pid):
        return types.SimpleNamespace(call=lambda: self.posts[pid]["last"])

    def getPostTotals(self, pid):
        return types.SimpleNamespace(call=lambda: (self.posts[pid]["live"], 0))

    def settledTotal(self, pid):
        return types.SimpleNamespace(call=lambda: self.posts[pid]["settled"])

    def protocolPolicy(self):
        return types.SimpleNamespace(call=lambda: "0xpolicy")

    def updatePost(self, pid):
        return types.SimpleNamespace(build_transaction=lambda _t: {"pid": pid}, estimate_gas=lambda _t: GAS)

    # signer
    def send(self, tx):
        self.sent.append(tx["pid"])
        self.posts[tx["pid"]]["last"] = E
        return "0x%064x" % tx["pid"]

    # db
    def execute(self, sql, params=None):
        q = str(sql)
        if "FROM chain_post" in q:
            rows = [(p,) for p in sorted(self.posts)]
        elif "FROM chain_link" in q:
            rows = self.links
        elif "settle_spend_avax" in q:
            rows = [(sum(v for m, v, l in self.metrics if m == "settle_spend_avax" and str(l["epoch"]) == params["e"]),)]
        else:
            rows = []
        return types.SimpleNamespace(fetchall=lambda: rows)

    def close(self):
        pass

    def commit(self):
        pass


def _wire(monkeypatch, world, budget_avax):
    eth = types.SimpleNamespace(
        get_block=lambda _b: types.SimpleNamespace(timestamp=E * stk.EPOCH_SEC + stk.MARGIN_SEC + 5, baseFeePerGas=BASE),
        max_priority_fee=1,
        get_transaction_receipt=lambda _h: types.SimpleNamespace(gasUsed=GAS, effectiveGasPrice=80 * 10**9),
        contract=lambda address, abi: types.SimpleNamespace(functions=types.SimpleNamespace(
            minTotalStakeVSP=lambda: types.SimpleNamespace(call=lambda: THR))))
    fake_sk = types.SimpleNamespace(
        is_configured=lambda: True, _build=lambda: None,
        _state={"engine": types.SimpleNamespace(functions=world), "sign_and_send": world.send,
                "account": types.SimpleNamespace(address="0xkeeper"), "w3": types.SimpleNamespace(eth=eth)})
    monkeypatch.setitem(sys.modules, "smax_keeper", fake_sk)
    monkeypatch.setitem(sys.modules, "notify", types.SimpleNamespace(
        send_alert=lambda kind, msg, **f: world.alerts.append((kind, f))))
    import balance_sampler
    monkeypatch.setattr(balance_sampler, "record_metric", lambda db, m, v, labels=None: world.metrics.append((m, v, labels)))
    monkeypatch.setattr(stk, "BUDGET_WEI", int(budget_avax * V))
    monkeypatch.setattr(stk, "MAX_AGE_EPOCHS", 7)
    stk._last_pass_epoch = -1
    stk._spent_mem.clear()


def _post(live, settled=None, last=E - 1):
    return {"last": last, "live": live, "settled": live if settled is None else settled}


def _metric(world, name):
    return [v for m, v, _l in world.metrics if m == name]


def test_the_budget_stops_the_pass_and_the_most_urgent_go_first(monkeypatch):
    # three active posts at 0.02 AVAX each, budget 0.05: two fit. 3 moved since its settlement, 1 is the largest.
    w = _World({1: _post(50 * V), 2: _post(20 * V), 3: _post(8 * V, settled=6 * V), 4: _post(0)})
    _wire(monkeypatch, w, 0.05)
    stk.poll_once(lambda: w)
    assert sorted(w.sent) == [1, 3] and w.sent == [1, 3]      # sent in keeper order; 2 waits; 4 has no stake
    assert stk._last_pass_epoch == E                           # the pass is done for the epoch
    assert _metric(w, "settle_pass_settled") == [2] and _metric(w, "settle_pass_pending") == [1]
    assert abs(sum(_metric(w, "settle_spend_avax")) - 0.04) < 1e-9
    assert [k for k, _f in w.alerts] == ["settle_keeper_budget"] and w.alerts[0][1]["deferred"] == 1


def test_a_restarted_worker_does_not_spend_the_budget_twice(monkeypatch):
    w = _World({1: _post(50 * V), 2: _post(20 * V), 3: _post(8 * V, settled=6 * V)})
    _wire(monkeypatch, w, 0.05)
    stk.poll_once(lambda: w)
    assert len(w.sent) == 2
    stk._last_pass_epoch = -1       # a restart forgets the pass ...
    stk._spent_mem.clear()          # ... and its own count; the recorded metric remembers
    stk.poll_once(lambda: w)
    assert len(w.sent) == 2         # 0.04 spent + 0.02 would pass 0.05: nothing more is sent


def test_a_staked_post_seven_epochs_behind_is_settled_beyond_the_budget(monkeypatch):
    w = _World({1: _post(50 * V), 2: _post(20 * V), 3: _post(1 * V, last=E - 7), 4: _post(1 * V, last=E - 3)})
    _wire(monkeypatch, w, 0.03)     # room for one settlement
    stk.poll_once(lambda: w)
    assert w.sent == [3]            # the forced post takes the budget; the due posts wait; 4 is not due yet
    assert _metric(w, "settle_pass_pending") == [2]


def test_evidence_is_settled_before_the_claim_it_feeds(monkeypatch):
    # claim 3 (no stake) is fed by active claim 5 through staked link 10; ids deliberately out of order
    w = _World({3: _post(0), 5: _post(10 * V), 10: _post(1 * V), 7: _post(0)}, links=[(5, 3, 10)])
    _wire(monkeypatch, w, 1.0)
    stk.poll_once(lambda: w)
    assert w.sent == [5, 10, 3]     # 7 has no stake and feeds nothing: never sent
    assert _metric(w, "settle_pass_pending") == [0] and w.alerts == []


def test_a_zero_budget_means_no_ceiling(monkeypatch):
    w = _World({p: _post(10 * V) for p in range(1, 9)})
    _wire(monkeypatch, w, 0)
    stk.poll_once(lambda: w)
    assert w.sent == list(range(1, 9))


def test_a_site_with_no_stake_sends_nothing_and_the_pass_is_done(monkeypatch):
    w = _World({1: _post(0), 2: _post(0)})
    _wire(monkeypatch, w, 0.05)
    stk.poll_once(lambda: w)
    assert w.sent == [] and stk._last_pass_epoch == E
    assert _metric(w, "settle_pass_settled") == [0] and w.alerts == []


class _Thread:
    def __init__(self, target, **kw):
        self.target = target

    def start(self):
        self.target()


def _fresh_repair(monkeypatch, budget_avax, max_sends=60):
    monkeypatch.setattr("threading.Thread", _Thread)
    monkeypatch.setattr(stk, "REPAIR_BUDGET_WEI", int(budget_avax * 10**18))
    monkeypatch.setattr(stk, "REPAIR_MAX_SENDS_PER_DAY", max_sends)
    for d in (stk._repair_last, stk._repair_sends, stk._repair_mem):
        d.clear()
    stk._repair_alerted.clear()


def test_the_repair_path_is_held_by_its_own_allowance_not_by_the_pass_budget(monkeypatch):
    w = _World({3: _post(10 * V), 5: _post(10 * V), 10: _post(1 * V)}, links=[(5, 3, 10)])
    _wire(monkeypatch, w, 0.0000001)                  # a pass budget nothing fits in
    _fresh_repair(monkeypatch, 1.0)                   # a repair allowance that covers the hop
    assert stk.repair_async(lambda: _RepairDB(w), 3) is True
    assert w.sent == [5, 10, 3]
    assert len(_metric(w, "settle_spend_avax")) == 3


def test_the_repair_stops_at_its_allowance_and_says_so_once(monkeypatch):
    w = _World({3: _post(10 * V), 5: _post(10 * V), 10: _post(1 * V)}, links=[(5, 3, 10)])
    _wire(monkeypatch, w, 1.0)
    _fresh_repair(monkeypatch, 0.05)                  # 0.02 AVAX a settlement: two fit, the third does not
    alerts = []
    monkeypatch.setattr(stk, "_alert_repair_budget", lambda e, sp: alerts.append(e))
    assert stk.repair_async(lambda: _RepairDB(w), 3) is True
    assert w.sent == [5, 10]
    assert alerts == [E]


def test_the_repair_is_also_held_by_a_number_of_sends(monkeypatch):
    w = _World({3: _post(10 * V), 5: _post(10 * V), 10: _post(1 * V)}, links=[(5, 3, 10)])
    _wire(monkeypatch, w, 1.0)
    _fresh_repair(monkeypatch, 0, max_sends=1)        # no AVAX ceiling: the count alone stops it
    assert stk.repair_async(lambda: _RepairDB(w), 3) is True
    assert w.sent == [5]


def test_unstaked_links_and_their_parents_are_not_settled_by_a_repair(monkeypatch):
    # the reported flood: many links with no stake pointed at one post
    posts = {3: _post(10 * V), 5: _post(10 * V), 10: _post(1 * V)}
    links = [(5, 3, 10)]
    for i in range(200):
        posts[1000 + i] = _post(0)                    # an unstaked link
        posts[2000 + i] = _post(1 * V)                # its parent (staked or not: the link carries nothing)
        links.append((2000 + i, 3, 1000 + i))
    w = _World(posts, links=links)
    _wire(monkeypatch, w, 1.0)
    _fresh_repair(monkeypatch, 100.0, max_sends=10_000)
    assert stk.repair_async(lambda: _RepairDB(w), 3) is True
    assert w.sent == [5, 10, 3]


class _RepairDB:
    """repair_hop's query: (parent, link, link stake, parent stake) for a post's staked incoming links."""
    def __init__(self, world):
        self.w = world

    def execute(self, _sql, params=None):
        if "chain_link" not in str(_sql):
            raise RuntimeError("not the repair query")   # the spend lookup falls back to this process's count
        stake = lambda pid: self.w.posts[pid]["live"] / V
        rows = [(a, l, stake(l), stake(a)) for a, b, l in self.w.links if b == params["p"] and stake(l) > 0]
        rows.sort(key=lambda r: (-r[2], r[1]))
        return types.SimpleNamespace(fetchall=lambda: rows[:params["n"]])

    def close(self):
        pass

    def commit(self):
        pass
