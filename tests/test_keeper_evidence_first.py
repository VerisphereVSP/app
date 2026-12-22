# app/tests/test_keeper_evidence_first.py — patch_keeper_evidence_first, patch_audit_settled_only
"""
The keeper settles within a daily budget. On prod (2026-12-22) that covered 18 of 55 due posts, chosen by
"stake changed, then largest stake" — so most claims were settled every second or third day. Under the
December 2026 contracts evidence recorded when a window opens is paid for ONE epoch of it, so a claim that
receives evidence has to be settled every epoch or it is paid on a fraction of that evidence.

  allocate(): claims that receive evidence are settled first (after the overstated records), by themselves;
              the rest follows in the old order as far as the budget reaches.
  The keeper may carry its own tip floor (KEEPER_PRIORITY_FLOOR_GWEI); unset, nothing changes.
  The indexer audit no longer reports a post that is only waiting for its settlement.
"""
import importlib
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import settle_keeper as stk  # noqa: E402
import indexer_audit  # noqa: E402
import tx_signer  # noqa: E402

V = 10**18
THR = 5 * V
E = 20800
C = 10  # cost of one settlement, in budget units


def plan_and_allocate(order, links, info, budget, last=None, spent=0, forced_age=7):
    last = last or {p: E - 1 for p in order}
    daily, units, forced, idle = stk.plan_pass(order, links, last, info, THR, E, forced_age)
    chosen, deferred, planned = stk.allocate(daily, units, forced, links, info, THR, lambda p: C, budget, spent)
    return daily, chosen, deferred, planned


def live(n):
    return (n * V, n * V, 0)


# posts 1..6 are standalone claims, largest first; 20 (parent) -(link 21)-> 22 (target) are small
ORDER = [1, 2, 3, 4, 5, 6, 20, 21, 22]
LINKS = [(20, 22, 21)]
INFO = {1: live(900), 2: live(800), 3: live(700), 4: live(600), 5: live(500), 6: live(400),
        20: live(9), 21: live(7), 22: live(6)}


class TestReceiving:
    def test_the_target_of_a_staked_link_from_a_staked_parent(self):
        assert stk.receiving(LINKS, INFO) == {22}

    def test_an_unstaked_link_or_parent_passes_nothing(self):
        assert stk.receiving(LINKS, {**INFO, 21: (0, 0, 0)}) == set()
        assert stk.receiving(LINKS, {**INFO, 20: (0, 0, 0)}) == set()

    def test_a_weight_on_record_or_an_unreadable_post_counts(self):
        assert stk.receiving(LINKS, {**INFO, 21: (0, 0, 7 * V)}) == {22}
        assert stk.receiving(LINKS, {**INFO, 20: None}) == {22}


class TestAllocate:
    def test_before_the_change_the_claim_with_evidence_waited(self):
        daily, _c, _d, _p = plan_and_allocate(ORDER, LINKS, INFO, budget=0)
        assert daily.index(22) > daily.index(6)          # by stake it is last in line: this is what deferred it

    def test_with_a_short_budget_the_claim_with_evidence_is_settled_first(self):
        _daily, chosen, deferred, planned = plan_and_allocate(ORDER, LINKS, INFO, budget=3 * C)
        assert 22 in chosen and chosen == {22, 1, 2}     # itself, then the old order as far as the budget reaches
        assert planned == 3 * C
        assert 22 not in deferred and set(deferred) == {3, 4, 5, 6, 20, 21}

    def test_it_is_settled_by_itself_when_its_evidence_cannot_be_afforded_too(self):
        _daily, chosen, _deferred, _planned = plan_and_allocate(ORDER, LINKS, INFO, budget=1 * C)
        assert chosen == {22}                            # one settlement: the claim, not its parent or link

    def test_with_room_for_everything_nothing_changes(self):
        for budget in (0, 9 * C, 1000 * C):
            daily, chosen, deferred, _p = plan_and_allocate(ORDER, LINKS, INFO, budget=budget)
            assert chosen == set(daily) == set(ORDER) and deferred == []

    def test_an_overstated_record_still_goes_before_everything(self):
        info = {**INFO, 30: (0, 0, 50 * V)}              # emptied, but 50 still on record
        _daily, chosen, _d, _p = plan_and_allocate(ORDER + [30], LINKS, info, budget=2 * C)
        assert chosen == {30, 22}

    def test_many_claims_with_evidence_are_all_settled_before_any_other(self):
        order = [1, 2, 3] + [100 + i for i in range(12)]
        links = [(1, 100 + i, 1) for i in range(0)]      # (built below: parent 1, link 2, twelve targets)
        links = [(1, 100 + i, 2) for i in range(12)]
        info = {1: live(900), 2: live(800), 3: live(700), **{100 + i: live(6) for i in range(12)}}
        _daily, chosen, deferred, _p = plan_and_allocate(order, links, info, budget=12 * C)
        assert chosen == {100 + i for i in range(12)} and set(deferred) == {1, 2, 3}

    def test_what_was_already_spent_today_counts(self):
        _daily, chosen, _d, planned = plan_and_allocate(ORDER, LINKS, INFO, budget=3 * C, spent=2 * C)
        assert chosen == {22} and planned == 3 * C

    def test_forced_posts_are_settled_beyond_the_budget_as_before(self):
        last = {p: E - 1 for p in ORDER}
        last[6] = E - 7
        _daily, chosen, _d, planned = plan_and_allocate(ORDER, LINKS, INFO, budget=1 * C, last=last)
        assert 6 in chosen and planned == 1 * C and 22 not in chosen     # the forced post took the only room

    def test_a_claim_already_settled_this_epoch_is_not_planned_again(self):
        last = {p: E - 1 for p in ORDER}
        last[22] = E
        daily, chosen, _d, _p = plan_and_allocate(ORDER, LINKS, INFO, budget=2 * C, last=last)
        assert 22 not in daily and chosen == {1, 2}


class TestThePass:
    """poll_once with the chain stubbed, as tests/test_keeper_budget.py does."""

    def test_the_claim_with_evidence_is_sent_even_though_its_stake_is_the_smallest(self, monkeypatch):
        kb = importlib.import_module("tests.test_keeper_budget") if "tests" in sys.modules else importlib.import_module("test_keeper_budget")
        w = kb._World({1: kb._post(50 * V), 2: kb._post(40 * V), 20: kb._post(9 * V), 21: kb._post(7 * V), 22: kb._post(6 * V)},
                      links=[(20, 22, 21)])
        kb._wire(monkeypatch, w, 0.05)                   # 0.02 AVAX a settlement: two fit
        stk.poll_once(lambda: w)
        assert 22 in w.sent and len(w.sent) == 2 and w.sent == [1, 22]   # keeper order within what was chosen
        assert [k for k, _f in w.alerts] == ["settle_keeper_budget"] and w.alerts[0][1]["deferred"] == 3


class TestKeeperTip:
    def _send(self, floor, suggested):
        seen = {}
        eth = types.SimpleNamespace(
            get_block=lambda _t: types.SimpleNamespace(baseFeePerGas=7_500_000_000), max_priority_fee=suggested,
            gas_price=7_500_000_000, chain_id=43114, estimate_gas=lambda _tx: 100_000,
            get_transaction_count=lambda a, t: 0,
            send_raw_transaction=lambda raw: b"\x11" * 32,
            wait_for_transaction_receipt=lambda h, timeout: types.SimpleNamespace(status=1))
        account = types.SimpleNamespace(address="0x00000000000000000000000000000000000000C1",
                                        sign_transaction=lambda tx: seen.update(tx) or types.SimpleNamespace(raw_transaction=b"x"))
        kw = {} if floor is None else {"priority_floor_wei": floor}
        fn = tx_signer.make_sign_and_send(account=account, w3=types.SimpleNamespace(eth=eth), receipt_timeout=5,
                                          gas_estimate_fallback=None, **kw)
        fn({"to": "0x" + "00" * 20, "data": "0x"})
        return seen

    def test_without_a_setting_the_shared_floor_applies(self):
        assert self._send(None, 0)["maxPriorityFeePerGas"] == tx_signer.TX_PRIORITY_FLOOR_WEI

    def test_a_signer_with_its_own_floor_pays_that(self):
        assert self._send(10_000_000, 0)["maxPriorityFeePerGas"] == 10_000_000
        assert self._send(0, 0)["maxPriorityFeePerGas"] == 0

    def test_a_higher_suggested_tip_still_wins(self):
        assert self._send(10_000_000, 2_000_000_000)["maxPriorityFeePerGas"] == 3_000_000_000

    def test_the_setting_is_read_from_the_environment(self, monkeypatch):
        src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "smax_keeper.py")).read()
        assert 'os.getenv("KEEPER_PRIORITY_FLOOR_GWEI", "")' in src
        assert "priority_floor_wei=KEEPER_PRIORITY_FLOOR_WEI" in src
        ns = {"os": os}
        body = src[src.index("def _keeper_priority_floor_wei"):src.index("KEEPER_PRIORITY_FLOOR_WEI = _keeper_priority_floor_wei()")]
        exec(body, ns)
        monkeypatch.delenv("KEEPER_PRIORITY_FLOOR_GWEI", raising=False)
        assert ns["_keeper_priority_floor_wei"]() == tx_signer.TX_PRIORITY_FLOOR_WEI
        monkeypatch.setenv("KEEPER_PRIORITY_FLOOR_GWEI", "0.01")
        assert ns["_keeper_priority_floor_wei"]() == 10_000_000
        monkeypatch.setenv("KEEPER_PRIORITY_FLOOR_GWEI", "nonsense")
        assert ns["_keeper_priority_floor_wei"]() == tx_signer.TX_PRIORITY_FLOOR_WEI
        monkeypatch.setenv("KEEPER_PRIORITY_FLOOR_GWEI", "-3")
        assert ns["_keeper_priority_floor_wei"]() == 0


class TestAudit:
    DAY = 86400

    def test_a_post_not_settled_this_epoch_is_awaiting(self):
        now = E * self.DAY + 3600
        assert indexer_audit.awaiting_settlement(E - 1, now, self.DAY)
        assert indexer_audit.awaiting_settlement(E - 3, now, self.DAY)
        assert not indexer_audit.awaiting_settlement(E, now, self.DAY)

    def test_the_audit_checks_it_before_comparing_anything(self):
        src = open(indexer_audit.__file__).read()
        body = src[src.index("def _audit_one_post"):]
        assert body.index("awaiting_settlement(_last, _now") < body.index("getPostTotals(post_id)") < body.index("findings = []")
        assert "getLastSnapshotEpoch(post_id)" in body


class TestNewContractErrors:
    def test_the_new_selectors_have_messages(self):
        import relay_errors
        from web3 import Web3
        for sig in ("InvalidCharacter(uint256)", "NotStronger(uint256,uint256)", "AlreadyCounted(uint256)", "NotALink(uint256)"):
            assert Web3.keccak(text=sig)[:4].hex().removeprefix("0x") in relay_errors._KNOWN_ERRORS, sig
        msg = relay_errors._decode_revert_reason("execution reverted: 0xf2e575c1" + "00" * 31 + "07")
        assert "cannot be seen" in msg
