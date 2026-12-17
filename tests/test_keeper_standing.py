"""keeper_standing — a post whose last settlement recorded weight keeps passing that record to
the claims it links to until it is settled again. The pass therefore settles a post whose
snapshot records an active weight that its stake no longer backs, first, even when it holds no
stake at all; once the record matches the stake the post is ordinary again.

  * plan_pass: the overstated post is due, ahead of everything, and before the claim it feeds;
    an emptied link is due too (its share of the parent is still on record); a post whose record
    matches its stake is not; two-element info (no record read) behaves as before;
  * poll_once: the record is read from the ScoreEngine the StakeEngine points at, only for posts
    that are not active by their stake; the emptied post is settled once and then left alone; an
    unreadable ScoreEngine changes nothing; the budget still binds.
"""
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import settle_keeper as stk  # noqa: E402
from tests.test_keeper_budget import _World, _wire, _post, E, V, THR, GAS  # noqa: E402


def _plan(order, links, last, info, thr=THR, epoch=E, max_age=7):
    return stk.plan_pass(order, links, last, info, thr, epoch, max_age)


def _yesterday(order):
    return {p: E - 1 for p in order}


def test_an_emptied_post_with_weight_on_record_is_due_and_goes_first():
    order = [1, 2, 3]
    info = {1: (50 * V, 50 * V, 0), 2: (0, 0, 5000 * V), 3: (0, 0, 0)}
    daily, units, forced, idle = _plan(order, [], _yesterday(order), info)
    assert daily == [2, 1]                       # the overstated record before the largest stake
    assert units[2] == [2] and forced == set() and idle == [3]


def test_it_is_settled_before_the_claim_it_feeds():
    # 1 was drained; link 10 (still staked) carries its record to claim 3
    order = [1, 10, 3]
    info = {1: (0, 0, 5000 * V), 10: (2 * V, 2 * V, 0), 3: (1000 * V, 1000 * V, 0)}
    daily, units, _f, idle = _plan(order, [(1, 3, 10)], _yesterday(order), info)
    assert daily[0] == 1 and set(daily) == {1, 10, 3} and idle == []
    assert units[3] == [1, 10, 3]


def test_an_emptied_link_is_due_because_its_share_of_the_parent_is_still_on_record():
    order = [1, 10, 3]
    info = {1: (50 * V, 50 * V, 0), 10: (0, 0, 8 * V), 3: (0, 0, 0)}
    daily, _u, _f, idle = _plan(order, [(1, 3, 10)], _yesterday(order), info)
    assert daily[0] == 10 and 3 in daily and idle == []     # the link, then what it feeds


def test_dust_left_behind_does_not_hide_the_record():
    info = {1: (1, 1, 5000 * V)}                 # one wei still staked
    daily, _u, _f, idle = _plan([1], [], {1: E - 1}, info)
    assert daily == [1] and idle == []


def test_a_record_that_matches_the_stake_is_not_overstated():
    order = [1, 2, 3]
    info = {1: (0, 0, 0), 2: (2 * V, 2 * V, 2 * V), 3: (2 * V, 2 * V, 3 * V)}   # 3: record below the threshold
    daily, _u, forced, idle = _plan(order, [], _yesterday(order), info)
    assert daily == [] and forced == set() and idle == [1]


def test_once_settled_it_is_left_alone():
    daily, _u, _f, idle = _plan([1], [], {1: E}, {1: (0, 0, 0)})
    assert daily == [] and idle == []
    daily, _u, _f, idle = _plan([1], [], {1: E - 1}, {1: (0, 0, 0)})
    assert daily == [] and idle == [1]


def test_without_a_threshold_an_empty_post_with_any_record_is_due():
    daily, _u, _f, idle = _plan([1, 2], [], _yesterday([1, 2]), {1: (0, 0, 1), 2: (0, 0, 0)}, thr=None)
    assert daily == [1] and idle == [2]


def test_info_without_a_record_behaves_as_before():
    order = [1, 2, 3]
    info = {1: (10 * V, 10 * V), 2: (1 * V, 1 * V), 3: (0, 0)}
    daily, units, forced, idle = _plan(order, [], _yesterday(order), info)
    assert daily == [1] and units == {1: [1]} and forced == set() and idle == [3]


# ── poll_once ───────────────────────────────────────────────────────────────────────────────
class _ScoreWorld(_World):
    """_World plus the ScoreEngine: scoreEngine() on the StakeEngine and getSnapshot(pid)."""

    def __init__(self, posts, links=(), score_addr="0x00000000000000000000000000000000000000aa"):
        super().__init__(posts, links)
        self.score_addr = score_addr
        self.snapshot_reads = []

    def scoreEngine(self):
        return types.SimpleNamespace(call=lambda: self.score_addr)

    def getSnapshot(self, pid):
        def call():
            self.snapshot_reads.append(pid)
            return (True, E - 1, self.posts[pid].get("recorded", 0), 0)
        return types.SimpleNamespace(call=call)

    def send(self, tx):
        h = super().send(tx)
        p = self.posts[tx["pid"]]
        p["recorded"] = p["live"]            # a settlement rewrites the snapshot to what is staked
        p["settled"] = p["live"]
        return h


def _wire_score(monkeypatch, world, budget_avax):
    _wire(monkeypatch, world, budget_avax)
    eth = sys.modules["smax_keeper"]._state["w3"].eth
    policy = eth.contract

    def contract(address, abi):
        if any(e.get("name") == "getSnapshot" for e in abi):
            return types.SimpleNamespace(functions=world)
        return policy(address=address, abi=abi)
    eth.contract = contract


def _drained(recorded, last=E - 1):
    p = _post(0, 0, last)
    p["recorded"] = recorded
    return p


def test_the_pass_settles_the_emptied_post_before_the_claim_it_feeds(monkeypatch):
    w = _ScoreWorld({1: _drained(5000 * V), 10: _post(2 * V), 3: _post(1000 * V), 4: _post(0)}, links=[(1, 3, 10)])
    _wire_score(monkeypatch, w, 1.0)
    stk.poll_once(lambda: w)
    assert w.sent == [1, 10, 3]
    assert stk.stats()["idle"] == 1              # post 4: no stake, nothing on record


def test_the_record_is_read_only_for_posts_that_are_not_active_by_their_stake(monkeypatch):
    w = _ScoreWorld({1: _post(50 * V), 2: _post(1 * V), 3: _post(0)})
    _wire_score(monkeypatch, w, 1.0)
    stk.poll_once(lambda: w)
    assert sorted(w.snapshot_reads) == [2, 3]


def test_the_next_epoch_leaves_the_settled_post_alone(monkeypatch):
    w = _ScoreWorld({1: _drained(5000 * V)})
    _wire_score(monkeypatch, w, 1.0)
    stk.poll_once(lambda: w)
    assert w.sent == [1]
    w.posts[1]["last"] = E - 1                   # a new epoch: pending again, but the record is now 0
    stk._last_pass_epoch = -1
    stk.poll_once(lambda: w)
    assert w.sent == [1] and stk.stats()["idle"] == 1


def test_an_unwired_or_unreadable_score_engine_changes_nothing(monkeypatch):
    for addr in ("0x0000000000000000000000000000000000000000", None):
        w = _ScoreWorld({1: _drained(5000 * V), 2: _post(50 * V)}, score_addr=addr)
        if addr is None:
            w.scoreEngine = lambda: types.SimpleNamespace(call=lambda: (_ for _ in ()).throw(RuntimeError("no such function")))
        _wire_score(monkeypatch, w, 1.0)
        stk.poll_once(lambda: w)
        assert w.sent == [2] and w.snapshot_reads == []


def test_the_budget_still_binds_but_the_overstated_post_is_first_in_line(monkeypatch):
    one = GAS * 80 * 10**9 / V
    w = _ScoreWorld({1: _post(50 * V), 2: _drained(5000 * V), 3: _post(20 * V)})
    _wire_score(monkeypatch, w, one * 1.5)       # room for one settlement
    stk.poll_once(lambda: w)
    assert w.sent == [2]
