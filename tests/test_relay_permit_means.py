# app/tests/test_relay_permit_means.py — patch_relay_permit_means
"""
What the relay pays for before it knows a request can succeed.

Report of 2026-12-22: the guard had no branch for setStake (the call the app sends), both permits were sent
before the simulation, a permit for zero was accepted, and the failure never reached the revert throttle — a
wallet holding nothing made the relay pay for two transactions per request, at will.
Report of 2026-12-16: the fee check ignored what the action itself takes; the quote left out permit gas, the
real collection gas limit and the signer's priority floor.

Pure unit: the rules live in relay_permits; the guard is loaded with its chain reads stubbed.
"""
import importlib
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import relay_permits as rp  # noqa: E402

E18 = 10**18
POST = 7


def word(n: int) -> str:
    return (n % (1 << 256)).to_bytes(32, "big").hex()


def set_stake(target_wei: int, post: int = POST) -> str:
    return rp.SEL_SET_STAKE + word(post) + word(target_wei)


def legacy_stake(amount_wei: int, side: int = 0, post: int = POST) -> str:
    return rp.SEL_STAKE + word(post) + word(side) + word(amount_wei)


CREATE_CLAIM = rp.SEL_CREATE_CLAIM + word(32) + word(1) + b"x".hex().ljust(64, "0")


class TestCalldata:
    def test_set_stake_target_is_signed(self):
        assert rp.parse_set_stake(set_stake(5 * E18)) == (POST, 5 * E18)
        assert rp.parse_set_stake(set_stake(-5 * E18)) == (POST, -5 * E18)
        assert rp.parse_set_stake(set_stake(0)) == (POST, 0)

    def test_short_calldata_is_not_parsed(self):
        assert rp.parse_set_stake(rp.SEL_SET_STAKE + word(POST)) is None
        assert rp.parse_set_stake(rp.SEL_SET_STAKE + word(POST) + "zz" * 32) is None

    def test_post_id_only_for_staking_calls(self):
        assert rp.post_id_of(set_stake(E18)) == POST
        assert rp.post_id_of(legacy_stake(E18)) == POST
        assert rp.post_id_of(CREATE_CLAIM) is None
        assert rp.post_id_of("") is None


class TestWhatTheActionTakes:
    def test_a_new_stake_takes_its_target(self):
        assert rp.action_pull_wei(set_stake(9 * E18), 0, E18) == 9 * E18
        assert rp.action_pull_wei(set_stake(-9 * E18), 0, E18) == 9 * E18

    def test_raising_a_stake_takes_the_difference(self):
        assert rp.action_pull_wei(set_stake(9 * E18), 4 * E18, E18) == 5 * E18

    def test_lowering_or_leaving_takes_nothing(self):
        assert rp.action_pull_wei(set_stake(3 * E18), 4 * E18, E18) == 0
        assert rp.action_pull_wei(set_stake(0), 4 * E18, E18) == 0

    def test_posting_takes_the_posting_fee(self):
        assert rp.action_pull_wei(CREATE_CLAIM, 0, E18) == E18
        assert rp.action_pull_wei(rp.SEL_CREATE_LINK + word(1) + word(2) + word(0), 0, E18) == E18

    def test_legacy_stake_takes_its_amount_and_other_calls_nothing(self):
        assert rp.action_pull_wei(legacy_stake(2 * E18), 0, E18) == 2 * E18
        assert rp.action_pull_wei(rp.SEL_WITHDRAW + word(POST) + word(0) + word(E18) + word(0), 5 * E18, E18) == 0
        assert rp.action_pull_wei("deadbeef" + word(1), 0, E18) == 0


class TestWhichPermitsAreSent:
    def test_only_a_permit_that_raises_the_allowance(self):
        assert rp.raises_allowance(0, E18)
        assert rp.raises_allowance(E18, 2 * E18)
        assert not rp.raises_allowance(E18, E18)         # changes nothing the action needs
        assert not rp.raises_allowance(E18, E18 // 2)    # would lower an allowance at the relay's cost
        assert not rp.raises_allowance(0, 0)             # the zero-value permit of the report
        assert not rp.raises_allowance(5 * E18, 0)       # revoking the fee allowance through the relay

    def test_a_wallet_with_nothing_has_no_means(self):
        assert not rp.has_means(0, 0)
        assert rp.has_means(1, 0)
        assert rp.has_means(0, 1)   # no VSP, but a stake to take out: a full exit with a fee permit is served


class TestQuote:
    def test_price_includes_the_priority_floor(self):
        gwei = 10**9
        # suggested priority tiny: the signer pays the 1 gwei floor, and so does the quote
        assert rp.quoted_gas_price_wei(2 * gwei, 10**7, gwei) == 3 * gwei
        # suggested priority large: 1.5 x suggested, as before
        assert rp.quoted_gas_price_wei(25 * gwei, 2 * gwei, gwei) == 28 * gwei
        assert rp.quoted_legacy_gas_price_wei(2 * gwei, gwei) == 3 * gwei
        assert rp.quoted_legacy_gas_price_wei(25 * gwei, gwei) == 30 * gwei

    def test_signer_and_quote_agree(self):
        src = (ROOT / "tx_signer.py").read_text()
        # patch_keeper_evidence_first: `floor` is TX_PRIORITY_FLOOR_WEI unless a signer was built with its own
        assert "floor = TX_PRIORITY_FLOOR_WEI if priority_floor_wei is None else" in src
        assert "max(w3.eth.max_priority_fee * 150 // 100, floor)" in src
        assert "max(gp * 120 // 100, gp + floor)" in src
        relay_wallet = (ROOT / "relay_wallet.py").read_text()
        assert "priority_floor_wei" not in relay_wallet        # the relay keeps the shared floor the quote assumes

    def test_permit_gas_is_billed_at_half_the_limit_or_more(self):
        assert rp.permit_gas_units(0, 120_000, 75_000) == 0
        assert rp.permit_gas_units(1, 120_000, 75_000) == 75_000
        assert rp.permit_gas_units(2, 120_000, 40_000) == 120_000   # 2 x max(40k, 60k)
        assert rp.permit_gas_units(-1, 120_000, 75_000) == 0

    def test_permit_cost_fills_only_the_room_the_displayed_total_leaves(self):
        # displayed 0.40 (the estimate included the permits); base charge 0.30; with permits 0.38
        total, charge = rp.with_permit_cost(0.30, 0.30, 0.38, 0.40, False)
        assert total == pytest.approx(0.38) and charge == pytest.approx(0.38)
        # displayed 0.33: only 0.03 of room
        total, charge = rp.with_permit_cost(0.30, 0.30, 0.38, 0.33, False)
        assert total == pytest.approx(0.33) and charge == pytest.approx(0.33)
        # displayed below the base charge already: nothing added, nothing refused
        assert rp.with_permit_cost(0.30, 0.30, 0.38, 0.25, False) == (0.30, 0.30)

    def test_permit_cost_other_cases(self):
        assert rp.with_permit_cost(0.0, 0.0, 0.38, 0.40, True) == (0.0, 0.0)             # exempt
        total, charge = rp.with_permit_cost(0.30, 0.25, 0.38, None, False)                # nothing displayed
        assert total == pytest.approx(0.38) and charge == pytest.approx(0.33)             # Forwarder's part untouched
        assert rp.with_permit_cost(0.30, 0.30, 0.38, "x", False) == (0.30, 0.30)
        assert rp.with_permit_cost(0.30, 0.30, 0.20, 0.40, False) == (0.30, 0.30)         # never lowers


# ── the guard, with its chain reads stubbed ──

@pytest.fixture()
def guard(monkeypatch):
    stub = types.ModuleType("mm_wallet")
    stub.w3 = object()
    monkeypatch.setitem(sys.modules, "mm_wallet", stub)
    sys.modules.pop("relay_guard", None)
    g = importlib.import_module("relay_guard")
    state = {"balance": 0, "held": 0, "allowance": 10**30}
    monkeypatch.setattr(g, "_get_vsp_balance", lambda u: state["balance"])
    monkeypatch.setattr(g, "_get_vsp_allowance", lambda u, s: state["allowance"])
    monkeypatch.setattr(g, "_get_post_stake", lambda u, p: state["held"])
    monkeypatch.setattr(g, "_is_throttled", lambda u: False)
    g.state = state
    yield g
    sys.modules.pop("relay_guard", None)


USER = "0x" + "11" * 20
ENGINE = "0x" + "22" * 20


def check(g, calldata, **kw):
    return g.check_relay_request(user_address=USER, target_contract=ENGINE, calldata_hex=calldata,
                                 has_permit=True, has_fee_permit=True, **kw)


class TestGuard:
    def test_the_report_a_wallet_with_nothing_is_stopped_before_any_permit(self, guard):
        with pytest.raises(guard.GuardError) as e:
            check(guard, set_stake(E18))
        assert "Insufficient VSP balance" in e.value.message and e.value.code == 400
        with pytest.raises(guard.GuardError):
            check(guard, set_stake(-E18))

    def test_an_exit_with_nothing_staked_is_stopped_too(self, guard):
        with pytest.raises(guard.GuardError) as e:
            check(guard, set_stake(0))
        assert "no stake" in e.value.message

    def test_a_stake_within_the_balance_passes(self, guard):
        guard.state["balance"] = 5 * E18
        check(guard, set_stake(5 * E18))
        check(guard, set_stake(-5 * E18))
        with pytest.raises(guard.GuardError):
            check(guard, set_stake(5 * E18 + 1))

    def test_only_the_increase_needs_balance(self, guard):
        guard.state.update(balance=E18, held=4 * E18)
        check(guard, set_stake(5 * E18))                       # 4 held + 1 more
        with pytest.raises(guard.GuardError) as e:
            check(guard, set_stake(6 * E18))                   # 2 more, 1 held in the wallet
        assert "2.0000 VSP more" in e.value.message

    def test_reducing_and_leaving_need_no_balance(self, guard):
        guard.state.update(balance=0, held=4 * E18)
        check(guard, set_stake(E18))
        check(guard, set_stake(0))
        check(guard, set_stake(-4 * E18))                      # switching sides at the same size

    def test_dust_and_malformed(self, guard):
        guard.state["balance"] = E18
        with pytest.raises(guard.GuardError) as e:
            check(guard, set_stake(10**15))
        assert "too small" in e.value.message
        with pytest.raises(guard.GuardError) as e:
            check(guard, rp.SEL_SET_STAKE + word(POST))
        assert "Malformed" in e.value.message

    def test_a_failed_stake_read_refuses_rather_than_guesses(self, guard, monkeypatch):
        def boom(u, p):
            raise RuntimeError("rpc down")
        monkeypatch.setattr(guard, "_get_post_stake", boom)
        with pytest.raises(guard.GuardError) as e:
            check(guard, set_stake(E18))
        assert e.value.code == 503

    def test_the_calls_that_were_guarded_still_are(self, guard):
        with pytest.raises(guard.GuardError):
            check(guard, legacy_stake(E18))
        with pytest.raises(guard.GuardError):
            guard.check_relay_request(user_address=USER, target_contract="0x" + "33" * 20, calldata_hex=CREATE_CLAIM,
                                      has_permit=True, has_fee_permit=True)

    def test_selectors_agree_between_the_two_modules(self, guard):
        assert (guard.SEL_SET_STAKE, guard.SEL_STAKE, guard.SEL_WITHDRAW) == (rp.SEL_SET_STAKE, rp.SEL_STAKE, rp.SEL_WITHDRAW)
        assert (guard.SEL_CREATE_CLAIM, guard.SEL_CREATE_LINK) == (rp.SEL_CREATE_CLAIM, rp.SEL_CREATE_LINK)


class TestRelayWiring:
    """relay.py cannot be imported without a chain; these pin the order of the steps in its source."""
    src = (ROOT / "relay.py").read_text()
    flow = src[src.index("def _relay_verified_flow"):]

    def test_permits_go_through_the_rule_and_nothing_else_sends_one(self):
        assert self.flow.count("_execute_permit(") == 2
        assert self.flow.count("_execute_permit(_permit)") == 2
        assert "for _name, _permit in _permits_to_send(body, calldata_hex):" in self.flow
        chooser = self.src[self.src.index("def _permits_to_send"):self.src.index("def _permit_gas_units")]
        assert "relay_permits.raises_allowance(current, value)" in chooser
        assert "relay_permits.has_means(balance, held)" in chooser

    def test_guard_and_signature_come_before_any_permit(self):
        f = self.flow
        assert f.index("check_relay_request(") < f.index("fwd.functions.verify(request_data).call()") \
            < f.index("_constrain_permit(body.permit, req.from_)") < f.index("_permits_to_send(body, calldata_hex)")

    def test_a_paid_permit_followed_by_a_failed_simulation_feeds_the_throttle(self):
        # since 2026-12-31 one handler at the foot of the flow counts EVERY refusal that follows a paid permit
        # (tests/test_reports_2026_12_29_30.py); the simulation and the estimate raise into it
        f = self.flow
        sim = f.index("w3.eth.call(preflight_call(")
        foot = f.index("except HTTPException as refusal:")
        assert sim < f.index("raise HTTPException(400, reason)", sim) < foot
        assert f.index("except ExecuteWouldRevert as e:") < f.index("This request would fail on chain") < foot
        assert "relay_permits.refusal_counts(permits_paid, refusal.status_code)" in f[foot:]
        assert "record_revert(body.request.from_)" in f[foot:]

    def test_fee_check_counts_what_the_action_takes(self):
        f = self.flow
        assert "relay_permits.action_pull_wei(calldata_hex, _held_on_post(user_addr, calldata_hex)," in f
        assert "if user_balance < need_wei + _pull_wei:" in f

    def test_quote_counts_permits_and_the_real_collection_call(self):
        assert self.src.count("_collect_gas_billed()") >= 3            # definition, estimate, relay
        assert "_billed_gas(RELAY_FEE_COLLECT_GAS, RELAY_FEE_COLLECT_GAS)" not in self.src
        assert "relay_permits.with_permit_cost(" in self.flow
        est = self.src[self.src.index("async def estimate_fee"):self.src.index('@router.post("/api/relay/async")')]
        assert "_permits_expected(db, from_, to, calldata_hex" in est and 'q["permits_expected"]' in est
        assert est.index("_permits_expected(") < est.index("_quote_book.remember(")
