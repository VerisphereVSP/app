# app/tests/test_relay_fee_quote.py — patch_relay_fee_quote_floor
"""
The quote a client displays (fee_quote_vsp) caps what the user pays; it can never push the charge to zero.
Report VS-C2 (2026-12-13): a negative displayed total skipped the stale-quote check, min() took the negative, and the
floor at zero made every relayed action free while the relay paid the gas. Pure unit: no chain, no database.
"""
import ast
import math
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fee_calculator import FeeQuoteRejected, QuoteBook, relay_charge  # noqa: E402

F = 1.5  # RELAY_FEE_QUOTE_STALE_FACTOR


class TestCharge:
    def test_honest_quote_is_charged_in_full(self):
        assert relay_charge(2.0, 0.0, 2.0, False, F) == (2.0, 2.0)

    def test_no_displayed_quote_charges_the_recomputed_fee(self):
        assert relay_charge(2.0, 0.0, None, False, F) == (2.0, 2.0)

    def test_fee_fell_since_display_user_pays_the_lower_figure(self):
        assert relay_charge(1.2, 0.0, 2.0, False, F) == (1.2, 1.2)

    def test_fee_rose_within_tolerance_user_pays_what_was_displayed(self):
        # patch_relay_quote_book: the tolerance is for a quote the relay issued itself
        total, charge = relay_charge(2.0, 0.0, 1.5, False, F, quote_is_ours=True)
        assert (total, charge) == (1.5, 1.5)

    def test_fee_rose_and_the_quote_is_not_ours_is_refused(self):
        with pytest.raises(FeeQuoteRejected, match="fee quote expired"):
            relay_charge(2.0, 0.0, 1.5, False, F)

    def test_fee_rose_beyond_tolerance_is_refused(self):
        for ours in (False, True):
            with pytest.raises(FeeQuoteRejected, match="fee quote expired"):
                relay_charge(2.0, 0.0, 1.3, False, F, quote_is_ours=ours)

    def test_zero_quote_against_a_real_fee_is_refused(self):
        with pytest.raises(FeeQuoteRejected, match="fee quote expired"):
            relay_charge(2.0, 0.0, 0.0, False, F)

    def test_zero_quote_is_fine_when_the_fee_is_zero(self):
        assert relay_charge(0.0, 0.0, 0.0, False, F) == (0.0, 0.0)

    @pytest.mark.parametrize("shown", [-1.0, -0.000001, -1e308, float("-inf")])
    @pytest.mark.parametrize("recomputed,onchain", [(2.0, 0.0), (0.37, 0.0), (2.0, 0.5), (5.0, 0.0)])
    def test_negative_quote_is_refused_never_free(self, shown, recomputed, onchain):
        with pytest.raises(FeeQuoteRejected, match="zero or more"):
            relay_charge(recomputed, onchain, shown, False, F)

    @pytest.mark.parametrize("shown", [float("nan"), float("inf"), "abc", object()])
    def test_non_finite_or_non_numeric_quote_is_refused(self, shown):
        with pytest.raises(FeeQuoteRejected):
            relay_charge(2.0, 0.0, shown, False, F)

    def test_onchain_fee_is_subtracted_from_what_the_relay_collects(self):
        total, charge = relay_charge(2.0, 0.5, 2.0, False, F)
        assert total == 2.0 and charge == 1.5
        total, charge = relay_charge(0.3, 0.5, 2.0, False, F)       # on-chain part exceeds the total: collect nothing more
        assert total == 0.3 and charge == 0.0

    def test_exempt_address_pays_nothing_whatever_it_displays(self):
        for shown in (None, 0.0, 2.0, 99.0):
            assert relay_charge(2.0, 0.0, shown, True, F) == (0.0, 0.0)

    def test_results_are_never_negative_and_always_finite(self):
        for rec in (0.0, 0.000001, 2.0, 5.0):
            for shown in (None, 0.0, rec / 1.5, rec, rec * 3):
                try:
                    total, charge = relay_charge(rec, 0.0, shown, False, F)
                except FeeQuoteRejected:
                    continue
                assert total >= 0 and charge >= 0 and math.isfinite(total) and math.isfinite(charge)
                assert total <= rec + 1e-12                              # never more than the recomputed fee
                if shown is not None:
                    assert total <= shown + 1e-12                        # never more than displayed


class TestDiscountClosed:
    """patch_relay_quote_book (VS-C2, second part): displaying recomputed / stale_factor used to be accepted, so any
    client could pay about two thirds. A number the relay did not issue now earns no tolerance."""

    @pytest.mark.parametrize("recomputed", [0.37, 2.0, 5.0])
    def test_understated_quote_the_relay_never_issued_is_refused(self, recomputed):
        for shown in (recomputed / 1.5, recomputed * 0.7, recomputed * 0.99, recomputed - 0.0001):
            with pytest.raises(FeeQuoteRejected, match="fee quote expired"):
                relay_charge(recomputed, 0.0, shown, False, F)

    def test_without_an_issued_quote_the_user_pays_the_recomputed_fee_up_to_displayed(self):
        assert relay_charge(2.0, 0.0, 2.0, False, F) == (2.0, 2.0)
        assert relay_charge(2.0, 0.0, 3.0, False, F) == (2.0, 2.0)          # overstating gains nothing
        assert relay_charge(2.0, 0.0, None, False, F) == (2.0, 2.0)         # no displayed total: recomputed

    def test_end_to_end_with_the_book(self):
        book = QuoteBook(ttl_sec=300)
        A, B, TO, CD = "0xAAaa", "0xbbBB", "0xStakeEngine", "0xABCDEF01"
        book.remember(A, TO, CD, 2.0, now=1000)
        ours = lambda sender, shown, now=1010: book.issued(sender, TO, CD, shown, now=now)
        # honest: displays what it was quoted; the fee rose 30% meanwhile -> pays the quote
        assert relay_charge(2.6, 0.0, 2.0, False, F, quote_is_ours=ours(A, 2.0)) == (2.0, 2.0)
        # liar: was quoted 2.0, displays 1.3334 -> not a number the relay issued -> refused, not discounted
        assert ours(A, 2.0 / 1.5) is False
        with pytest.raises(FeeQuoteRejected):
            relay_charge(2.0, 0.0, 2.0 / 1.5, False, F, quote_is_ours=ours(A, 2.0 / 1.5))
        # someone else's quote does not vouch for this sender
        assert ours(B, 2.0) is False
        # past the time limit the quote no longer earns the tolerance
        assert ours(A, 2.0, now=1000 + 301) is False
        with pytest.raises(FeeQuoteRejected):
            relay_charge(2.6, 0.0, 2.0, False, F, quote_is_ours=ours(A, 2.0, now=1000 + 301))


class TestQuoteBook:
    def test_matches_exact_total_sender_target_and_call(self):
        b = QuoteBook(ttl_sec=300)
        b.remember("0xAbC", "0xT", "0xDEADbeef", 1.234567, now=0)
        assert b.issued("0xabc", "0xt", "deadBEEF", 1.234567, now=10)       # case and 0x prefix do not matter
        assert b.issued("0xabc", "0xt", "0xdeadbeef", json_round_trip(1.234567), now=10)
        assert not b.issued("0xabc", "0xt", "0xdeadbeef", 1.234566, now=10)
        assert not b.issued("0xabc", "0xOTHER", "0xdeadbeef", 1.234567, now=10)
        assert not b.issued("0xabc", "0xt", "0xdeadbeee", 1.234567, now=10)
        assert not b.issued("0xother", "0xt", "0xdeadbeef", 1.234567, now=10)

    def test_a_quote_issued_to_no_named_sender_counts_for_anyone_but_only_at_that_total(self):
        b = QuoteBook(ttl_sec=300)
        b.remember(None, "0xT", "0x01", 3.0, now=0)
        assert b.issued("0xabc", "0xT", "0x01", 3.0, now=5)
        assert not b.issued("0xabc", "0xT", "0x01", 2.0, now=5)

    def test_keeps_recent_requotes_and_forgets_after_the_time_limit(self):
        b = QuoteBook(ttl_sec=100)
        b.remember("a", "t", "01", 1.0, now=0)
        b.remember("a", "t", "01", 1.1, now=50)
        assert b.issued("a", "t", "01", 1.0, now=60) and b.issued("a", "t", "01", 1.1, now=60)
        assert not b.issued("a", "t", "01", 1.0, now=101) and b.issued("a", "t", "01", 1.1, now=101)
        assert not b.issued("a", "t", "01", 1.1, now=151)

    def test_is_bounded(self):
        b = QuoteBook(ttl_sec=300, max_entries=10)
        for i in range(50):
            b.remember("a", "t", "%02x" % i, 1.0, now=i)
        assert len(b._d) == 10 and b.issued("a", "t", "31", 1.0, now=60) and not b.issued("a", "t", "00", 1.0, now=60)
        for i in range(30):
            b.remember("a", "t", "ff", 1.0 + i, now=100 + i)
        assert len(b._d["a", "t", QuoteBook._key("a", "t", "ff")[2]]) == QuoteBook.PER_KEY

    def test_ignores_garbage(self):
        b = QuoteBook()
        for bad in (None, "x", float("nan"), float("inf"), -1.0):
            b.remember("a", "t", "01", bad, now=0)
        assert len(b._d) == 0
        b.remember("a", "t", "01", 2.0, now=0)
        for bad in (None, "x", float("nan"), -2.0):
            assert b.issued("a", "t", "01", bad, now=1) is False


def json_round_trip(x):
    import json
    return json.loads(json.dumps(x))


class TestWiring:
    SRC = (ROOT / "relay.py").read_text(encoding="utf-8")

    def _field_source(self):
        tree = ast.parse(self.SRC)
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == "RelayRequest":
                for stmt in node.body:
                    if isinstance(stmt, ast.AnnAssign) and getattr(stmt.target, "id", "") == "fee_quote_vsp":
                        return ast.get_source_segment(self.SRC, stmt)
        raise AssertionError("RelayRequest.fee_quote_vsp not found")

    def _model(self):
        ns = {}
        exec("from pydantic import BaseModel, Field\nclass M(BaseModel):\n    " + self._field_source(), ns)
        return ns["M"]

    def test_request_model_refuses_negative_and_non_finite_quotes(self):
        from pydantic import ValidationError
        M = self._model()
        for ok in (None, 0, 0.0, 0.37, 2.5):
            assert M(fee_quote_vsp=ok).fee_quote_vsp == ok
        assert M().fee_quote_vsp is None
        for bad in (-1, -0.000001, float("-inf"), float("inf"), float("nan")):
            with pytest.raises(ValidationError):
                M(fee_quote_vsp=bad)
        for raw in ('{"fee_quote_vsp": -1}', '{"fee_quote_vsp": -1e-6}', '{"fee_quote_vsp": NaN}', '{"fee_quote_vsp": -Infinity}'):
            with pytest.raises(ValidationError):
                M.model_validate_json(raw)
        assert M.model_validate_json('{"fee_quote_vsp": 1.25}').fee_quote_vsp == 1.25

    def test_handler_takes_the_charge_from_relay_charge_only(self):
        assert "float(displayed) >= 0" not in self.SRC                   # the clause that let a negative quote through
        assert "min(fee_total_vsp, float(displayed))" not in self.SRC
        assert self.SRC.count("relay_charge(quote[\"fee_total_vsp\"], onchain_fee_vsp, body.fee_quote_vsp,") == 1
        # patch_relay_quote_book: the estimate records what it quoted; the submission asks whether the quote is ours
        assert self.SRC.count('_quote_book.remember(from_, to, calldata_hex, q["fee_total_vsp"])') == 1
        # since 2027-01-01 a request the relay pays permits for accepts only a quote issued to its sender
        assert self.SRC.count("quote_is_ours=_quote_book.issued(") == 1 and self.SRC.count("named_only=permits_paid > 0))") == 1
        assert "except FeeQuoteRejected as fq_err:" in self.SRC and "raise HTTPException(400, str(fq_err))" in self.SRC
        # nothing else in the module assigns the charge
        tree = ast.parse(self.SRC)
        assigns = [n for n in ast.walk(tree) if isinstance(n, (ast.Assign, ast.AnnAssign))
                   for t in (n.targets if isinstance(n, ast.Assign) else [n.target])
                   for name in ast.walk(t) if isinstance(name, ast.Name) and name.id == "fee_charge_vsp"]
        # patch_relay_permit_means: one more, and only one — the permits' share, added by relay_permits.with_permit_cost
        # to the charge relay_charge settled (it can only fill room the displayed total leaves)
        assert len(assigns) == 2
        assert self.SRC.count("fee_total_vsp, fee_charge_vsp = relay_permits.with_permit_cost(") == 1
