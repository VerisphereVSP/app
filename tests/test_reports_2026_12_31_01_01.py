# app/tests/test_reports_2026_12_31_01_01.py
"""
The fixes for the reports of 31 December 2026 and 1 January 2027:

  patch_fee_send_confirmed         a relay fee is recorded as collected only once its transaction is seen to succeed
  patch_article_cold_read          reading an article calls no embedding provider; one cache build per topic at a time;
                                   a post has its own reindex limit, whoever asks
  patch_quote_named_for_permits    a quote issued to nobody in particular does not count for a request with permits
  patch_fee_and_action_together    the wallet must cover the action and the least fee together before a permit is paid
  patch_insert_same_section        the sentence to insert after must be in the section; at most one rebalance
"""
import sys
import types
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import relay_permits as rp  # noqa: E402
from test_relay_gas_fee import _row, _status, db  # noqa: E402,F401  (db is a fixture)


# ── patch_fee_send_confirmed ──────────────────────────────────────────
class TestFeeRecordedOnlyWhenSeen:
    def test_a_timeout_and_an_unknown_outcome_are_both_sent_unconfirmed(self):
        import fee_collector as fc
        from tx_signer import TxOutcomeUnknownError, TxRevertedError, TxTimeoutError
        assert fc.sent_unconfirmed(TxTimeoutError("0xabc", 60))
        assert fc.sent_unconfirmed(TxOutcomeUnknownError("0xabc", "receipt: ConnectionError"))
        assert not fc.sent_unconfirmed(TxRevertedError("0xabc"))
        assert not fc.sent_unconfirmed(RuntimeError("nonce too low"))

    @pytest.mark.parametrize("kind", ["timeout", "unknown"])
    def test_a_send_without_a_receipt_is_left_claimed_not_collected_and_not_sent_again(self, db, kind):  # noqa: F811
        import fee_collector as fc
        from tx_signer import TxOutcomeUnknownError, TxTimeoutError
        rid = _row(db, "0xa1", "confirmed", 0.3)
        sends = []

        def send(user, wei):
            sends.append(user)
            raise (TxTimeoutError("0xfee", 60) if kind == "timeout" else TxOutcomeUnknownError("0xfee", "receipt: boom"))
        out = fc.collect_due_fees(db, send=send)
        assert out["collected"] == 0 and out["retried"] == 1
        st = _status(db, rid)
        assert st[0] == "collecting" and st[1] is None and st[2] == 0       # claimed; no fee tx recorded; not an attempt
        out2 = fc.collect_due_fees(db, send=send)
        assert len(sends) == 1 and out2["collected"] == 0                   # a claimed row is not sent again

    def test_the_collector_uses_the_signer_that_raises(self):
        wallet = (ROOT / "relay_wallet.py").read_text(encoding="utf-8")
        second = wallet[wallet.index("sign_and_send_confirmed = make_sign_and_send("):]
        assert 'on_timeout="raise"' in second[:second.index(")\n")]
        first = wallet[wallet.index("sign_and_send = make_sign_and_send("):wallet.index("sign_and_send_confirmed = make_sign_and_send(")]
        assert "on_timeout" not in first                                     # the relay's own sends are unchanged
        fc = (ROOT / "fee_collector.py").read_text(encoding="utf-8")
        w = fc[fc.index("def _wallet("):fc.index("def _send_collect(")]
        assert "return w3, account, sign_and_send_confirmed, TxRevertedError" in w
        body = fc[fc.index("def collect_due_fees("):]
        assert "if sent_unconfirmed(e):" in body and "isinstance(e, TxOutcomeUnknownError)" not in body


# ── patch_article_cold_read ───────────────────────────────────────────
class TestArticleColdRead:
    def test_one_build_per_topic_at_a_time_and_not_too_often(self):
        pytest.importorskip("fastapi")
        from articles.article_routes import BuildGate
        g = BuildGate(min_interval_s=20)
        assert g.try_start("water", now=100.0) is True
        assert g.try_start("water", now=100.1) is False                      # one is running
        assert g.try_start("fire", now=100.1) is True                        # another topic is its own
        g.done("water")
        assert g.try_start("water", now=110.0) is False                      # finished, but started 10 s ago
        assert g.try_start("water", now=120.0) is True
        g.done("water"); g.done("water")                                     # done twice is harmless
        many = BuildGate(min_interval_s=0, max_topics=3)
        for i in range(10):
            assert many.try_start(f"t{i}", now=float(i)) is True
            many.done(f"t{i}")
        assert len(many._started) <= 3                                       # bounded memory

    def test_a_hundred_cold_reads_start_one_build_and_call_no_provider(self, monkeypatch):
        pytest.importorskip("fastapi")
        from articles import article_routes as ar, article_store
        started, enrich = [], []

        class Thread:
            def __init__(self, target=None, args=(), daemon=None):
                started.append(args)

            def start(self):
                pass                                                         # the build "runs" for the whole test
        import threading
        monkeypatch.setattr(threading, "Thread", Thread)
        monkeypatch.setattr(ar, "_cache_builds", ar.BuildGate(20))
        monkeypatch.setattr(article_store, "ensure_tables", lambda db: None)
        monkeypatch.setattr(article_store, "get_article", lambda db, topic: {"article_id": 7, "title": "Water", "sections": []})
        monkeypatch.setattr(ar, "_increment_view_count", lambda db, aid: None)
        monkeypatch.setattr(ar, "_enrich_sentences", lambda article, db=None, dedup=True: enrich.append(dedup) or article)
        monkeypatch.setattr(ar, "_semantic_dedup", lambda article: pytest.fail("a read must not embed"))
        seen = []

        class DB:
            def execute(self, sql, params=None):
                seen.append(dict(params or {}))
                return types.SimpleNamespace(fetchone=lambda: (7, None))     # the article exists, its cache is cold
        for spelling in ["Water", "water", "  WATER ", "wa\u0074er", "Water  "] * 20:
            out = ar.get_article(spelling, request=None, db=DB())
            assert out["article_id"] == 7
        assert started == [("water",)]                                       # one build, under the stored key
        assert enrich == [False] * 100                                       # no near-duplicate pass on a read
        assert {p.get("t") for p in seen} == {"water"}                       # every lookup by the stored key

    def test_the_routes_look_up_the_stored_key(self):
        src = (ROOT / "articles" / "article_routes.py").read_text(encoding="utf-8")
        assert "LOWER(topic_key) = LOWER(:t)" not in src
        get = src[src.index("def get_article(topic: str"):src.index('@router.post("/article/{topic}/generate")')]
        assert get.index("key = _norm(topic)") < get.index("SELECT article_id, cached_response FROM topic_article WHERE topic_key = :t")
        assert get.index("if _cache_builds.try_start(key):") < get.index("return _enrich_sentences(article, db, dedup=False)")
        assert "_cache_builds.done(topic_key)" in get
        assert get.index("return _enrich_sentences(article, db, dedup=False)") < get.index("spend_ai_budget(request)")
        ver = src[src.index("def get_article_version("):src.index("def get_article(topic: str")]
        assert '{"t": _norm(topic)}' in ver

    def test_a_post_has_its_own_reindex_limit(self):
        src = (ROOT / "main.py").read_text(encoding="utf-8")
        route = src[src.index("def reindex_post("):src.index('@app.post("/api/claims/stake")')]
        assert '_pub_rl._limiter.check(f"reindex-post:{post_id}", REINDEX_PER_POST_PER_MIN, 60)' in route
        assert route.index("reindex-post:") < route.index("if not (ok_ip and ok_pu and ok_post):") < route.index("post_exists(post_id)")
        assert 'REINDEX_PER_POST_PER_MIN = int(os.getenv("REINDEX_PER_POST_PER_MIN", "6"))' in src

    def test_fresh_addresses_no_longer_pass_without_limit(self):
        """The limiter as the route uses it: 40 requests for one post, each with a new address."""
        from rate_limit import SlidingWindow
        lim = SlidingWindow()
        passed = 0
        for i in range(40):
            ok_pu, _ = lim.check(f"reindex:7:0x{i:040x}", 1, 10)
            ok_post, _ = lim.check("reindex-post:7", 6, 60) if ok_pu else (True, 0)
            passed += 1 if (ok_pu and ok_post) else 0
        assert passed == 6


# ── patch_quote_named_for_permits ─────────────────────────────────────
class TestQuoteNamedForPermits:
    def book(self):
        from fee_calculator import QuoteBook
        return QuoteBook()

    def test_a_quote_to_nobody_does_not_count_with_permits(self):
        b = self.book()
        b.remember("", "0xT", "aa", 0.40, now=1000.0)                        # asked without a sender: no permits priced
        assert b.issued("0xUser", "0xT", "aa", 0.40, now=1001.0) is True     # still fine for a request without permits
        assert b.issued("0xUser", "0xT", "aa", 0.40, now=1001.0, named_only=True) is False

    def test_a_quote_to_the_sender_counts_either_way(self):
        b = self.book()
        b.remember("0xUser", "0xT", "aa", 0.55, now=1000.0)
        assert b.issued("0xUser", "0xT", "aa", 0.55, now=1001.0, named_only=True) is True
        assert b.issued("0xUser", "0xT", "aa", 0.55, now=1001.0) is True
        assert b.issued("0xOther", "0xT", "aa", 0.55, now=1001.0, named_only=True) is False

    def test_the_relay_asks_for_a_named_quote_when_it_pays_for_permits(self):
        src = (ROOT / "relay.py").read_text(encoding="utf-8")
        early = src[src.index("def _refuse_before_permits("):src.index("def _collect_gas_billed(")]
        assert "_quote_book.issued(req.from_, req.to, calldata_hex, body.fee_quote_vsp, named_only=True)" in early
        flow = src[src.index("def _relay_verified_flow("):]
        assert "named_only=permits_paid > 0))" in flow


# ── patch_fee_and_action_together ─────────────────────────────────────
class TestFeeAndActionTogether:
    FLOOR, STALE = 0.40, 1.5

    def why(self, balance_vsp, pull_vsp=0.0, onchain=0.0, shown=2.0):
        # the quoted total includes the on-chain fee; the relay's own charge is the rest (0.40 here)
        return rp.fee_floor_refusal(self.FLOOR + onchain, onchain, shown, False, self.STALE, True,
                                    int(round(balance_vsp * 10**18)), pull_wei=int(round(pull_vsp * 10**18)))

    def test_enough_for_either_but_not_both_is_refused_before_any_permit(self):
        assert self.why(10.0, pull_vsp=10.0) is not None                     # covers the stake, not the fee on top
        assert "need at least 10.4000 VSP" in self.why(10.0, pull_vsp=10.0)
        assert self.why(10.39, pull_vsp=10.0) is not None
        assert self.why(10.40, pull_vsp=10.0) is None

    def test_the_posting_fee_is_not_counted_twice(self):
        # creating a claim: what the action takes IS the on-chain fee
        assert self.why(1.40, pull_vsp=1.0, onchain=1.0) is None
        assert self.why(1.39, pull_vsp=1.0, onchain=1.0) is not None

    def test_an_action_that_takes_nothing_needs_only_the_fee(self):
        assert self.why(0.40, pull_vsp=0.0) is None and self.why(0.39, pull_vsp=0.0) is not None

    def test_the_relay_passes_what_the_action_takes(self):
        src = (ROOT / "relay.py").read_text(encoding="utf-8")
        early = src[src.index("def _refuse_before_permits("):src.index("def _collect_gas_billed(")]
        assert "relay_permits.action_pull_wei(calldata_hex, _held_on_post(owner, calldata_hex), relay_guard.POSTING_FEE_WEI)" in early
        assert "pull_wei=pull)" in early


# ── patch_insert_same_section ─────────────────────────────────────────
def _articles():
    eng = create_engine("sqlite://", future=True, connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with eng.begin() as c:
        c.execute(text("CREATE TABLE article_sentence (sentence_id INTEGER PRIMARY KEY, section_id INTEGER NOT NULL, "
                       "sort_order INTEGER NOT NULL DEFAULT 0, text TEXT NOT NULL, post_id INTEGER)"))
        c.execute(text("INSERT INTO article_sentence (sentence_id, section_id, sort_order, text) VALUES "
                       "(1, 1, 100, 'a1'), (2, 1, 200, 'a2'), (10, 2, 100, 'b1'), (11, 2, 101, 'b2')"))
    return sessionmaker(bind=eng, future=True)()


class TestInsertSameSection:
    def test_an_id_from_another_section_is_refused_without_a_single_rebalance(self, monkeypatch):
        from articles import article_store as st
        calls = []
        real = st._rebalance_sort_orders
        monkeypatch.setattr(st, "_rebalance_sort_orders", lambda db, sec: calls.append(sec) or real(db, sec))
        db_ = _articles()
        with pytest.raises(ValueError):
            st.insert_sentence(db_, 2, 1, "x")                               # sentence 1 is in section 1; the report's case:
        assert calls == []                                                   # 100 + 101 left no gap and it recursed ~1000 times
        assert db_.execute(text("SELECT COUNT(*) FROM article_sentence")).scalar() == 4

    def test_no_gap_is_rebalanced_once_and_the_sentence_goes_in(self, monkeypatch):
        from articles import article_store as st
        calls = []
        real = st._rebalance_sort_orders
        monkeypatch.setattr(st, "_rebalance_sort_orders", lambda db, sec: calls.append(sec) or real(db, sec))
        db_ = _articles()
        sid = st.insert_sentence(db_, 2, 10, "between")                      # 100 and 101: no room until rebalanced
        assert calls == [2]
        order = [r[0] for r in db_.execute(text("SELECT sentence_id FROM article_sentence WHERE section_id = 2 ORDER BY sort_order"))]
        assert order == [10, sid, 11]

    def test_an_ordinary_insert_is_unchanged(self):
        from articles import article_store as st
        db_ = _articles()
        sid = st.insert_sentence(db_, 1, 1, "mid")
        first = st.insert_sentence(db_, 1, None, "first")
        last = st.insert_sentence(db_, 1, 2, "last")
        order = [r[0] for r in db_.execute(text("SELECT sentence_id FROM article_sentence WHERE section_id = 1 ORDER BY sort_order"))]
        assert order == [first, 1, sid, 2, last]
        with pytest.raises(ValueError):
            st.insert_sentence(db_, 1, 999, "nowhere")

    def test_the_route_answers_400(self):
        src = (ROOT / "articles" / "article_routes.py").read_text(encoding="utf-8")
        route = src[src.index("def insert_sentence_endpoint("):]
        assert route.index("sid = insert_sentence(db, req.section_id, req.after_sentence_id, text)") \
            < route.index('raise HTTPException(400, "after_sentence_id is not a sentence of this section")')
        store = (ROOT / "articles" / "article_store.py").read_text(encoding="utf-8")
        body = store[store.index("def insert_sentence("):store.index("def update_sentence_post_id(")]
        assert "return insert_sentence(" not in body                         # no recursion left
