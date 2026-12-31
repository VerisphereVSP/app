# app/tests/test_reports_2026_12_29_30.py
"""
The fixes for the reports of 29 and 30 December 2026:

  patch_reindex_issued_only        nothing is indexed for a post id the registry has not issued; a false row is corrected
  patch_relay_fee_floor_first      a request whose fee cannot be accepted is refused before any permit is paid for,
                                   and every refusal after a paid permit feeds the throttle
  patch_article_insert_canonical   the article stores the claim's own text, never a hidden claim, a claim once
  patch_keeper_pass_budget_own     repairs do not take room from the daily settlement pass
  patch_article_output_checked     a generated article is bounded and passes the content check before it is stored
  patch_list_limits                a list route's limit is brought into range before it reaches SQL
"""
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import relay_permits as rp  # noqa: E402

ZERO = "0x" + "0" * 40
ALICE = "0x" + "a1" * 20


def _db(ddl):
    eng = create_engine("sqlite://", future=True, connect_args={"check_same_thread": False}, poolclass=StaticPool)

    @event.listens_for(eng, "connect")
    def _fn(conn, _rec):
        conn.create_function("now", 0, lambda: "2026-12-31 00:00:00")
    with eng.begin() as c:
        for stmt in ddl:
            c.execute(text(stmt))
    return sessionmaker(bind=eng, future=True)()


# ── patch_reindex_issued_only ─────────────────────────────────────────
CHAIN_DDL = [
    "CREATE TABLE chain_post (post_id INTEGER PRIMARY KEY, content_type INTEGER NOT NULL DEFAULT 0, creator TEXT, "
    "support_total REAL DEFAULT 0, challenge_total REAL DEFAULT 0, base_vs REAL DEFAULT 0, effective_vs REAL DEFAULT 0, "
    "is_active BOOLEAN DEFAULT 0, created_epoch INTEGER, indexed_at TEXT)",
    "CREATE TABLE chain_claim_text (post_id INTEGER PRIMARY KEY, claim_text TEXT NOT NULL, is_moderated BOOLEAN, "
    "embedding TEXT, indexed_at TEXT)",
    "CREATE TABLE chain_user_stake (user_address TEXT, post_id INTEGER, side INTEGER, amount REAL)",
    "CREATE TABLE derived_state_queue (id INTEGER PRIMARY KEY, post_id INTEGER, queue_kind TEXT, status TEXT)",
]


def _chain(monkeypatch, posts):
    """chain_indexer wired to a registry that answers like the real one: zeros for an id it has not issued."""
    import chain_indexer as ci
    c = MagicMock()
    c.functions.getPost = lambda pid: MagicMock(call=lambda: posts.get(pid, (ZERO, 0, 0, 0, 0)))
    c.functions.getPostTotals = lambda pid: MagicMock(call=lambda: (0, 0))
    c.functions.effectiveVSRay = lambda pid: MagicMock(call=lambda: 0)
    c.functions.getClaim = lambda cid: MagicMock(call=lambda: "the first claim")
    w3 = MagicMock()
    w3.eth.contract = lambda address=None, abi=None: c
    monkeypatch.setattr(ci, "_get_w3", lambda: w3)
    monkeypatch.setattr(ci, "_load_abi", lambda name: [])
    return ci


class TestOnlyIssuedPostsAreIndexed:
    def test_zeros_are_not_a_post(self):
        from chain.registry_reader import is_issued
        assert not is_issued((ZERO, 0, 0, 0, 0)) and not is_issued((None, 0, 0, 0)) and not is_issued(())
        assert not is_issued(("0X" + "0" * 40, 0, 0, 0))
        assert is_issued((ALICE, 1700000000, 1, 7, 0))

    def test_an_unissued_id_writes_nothing(self, monkeypatch):
        ci = _chain(monkeypatch, {1: (ALICE, 1, 0, 0, 0)})
        db = _db(CHAIN_DDL)
        with pytest.raises(ci.NoSuchPost):
            ci.index_post_canonical(db, 59, user_addresses=[ALICE])
        db.rollback()
        for table in ("chain_post", "chain_claim_text", "chain_user_stake"):
            assert db.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar() == 0, table

    def test_the_registry_is_read_before_anything_is_written(self):
        src = (ROOT / "chain_indexer.py").read_text(encoding="utf-8")
        body = src[src.index("def index_post_canonical("):src.index("class NoSuchPost(")]
        assert body.index("if not is_issued(post_data):") < body.index("getPostTotals(post_id)") \
            < body.index("INSERT INTO chain_post")
        assert "creator = None" not in body                                   # no guessed row when the read fails

    def test_a_false_row_is_corrected_when_the_real_post_is_indexed(self, monkeypatch):
        """What the report produced: id 60 stored as a claim by nobody with the first claim's text; then a link is
        created at 60. Indexing it now replaces the type and the creator and removes the text."""
        ci = _chain(monkeypatch, {60: (ALICE, 1767139200, 1, 3, 0)})
        db = _db(CHAIN_DDL)
        db.execute(text("INSERT INTO chain_post (post_id, content_type, creator) VALUES (60, 0, :z)"), {"z": ZERO})
        db.execute(text("INSERT INTO chain_claim_text (post_id, claim_text) VALUES (60, 'the first claim')"))
        db.commit()
        out = ci.index_post_canonical(db, 60)
        db.commit()
        assert out["content_type"] == 1 and out["is_new"] is False
        assert db.execute(text("SELECT content_type, creator, created_epoch FROM chain_post WHERE post_id = 60")).one() \
            == (1, ALICE, 1767139200)
        assert db.execute(text("SELECT COUNT(*) FROM chain_claim_text WHERE post_id = 60")).scalar() == 0

    def test_rows_for_unissued_ids_are_removed_and_nothing_else(self):
        import chain_indexer as ci
        db = _db(CHAIN_DDL)
        for pid in (57, 58, 59, 60):
            db.execute(text("INSERT INTO chain_post (post_id) VALUES (:p)"), {"p": pid})
            db.execute(text("INSERT INTO chain_claim_text (post_id, claim_text) VALUES (:p, 't')"), {"p": pid})
            db.execute(text("INSERT INTO chain_user_stake VALUES ('0xu', :p, 0, 0)"), {"p": pid})
            db.execute(text("INSERT INTO derived_state_queue (post_id, queue_kind, status) VALUES (:p, 'post_create', 'pending')"), {"p": pid})
        db.execute(text("INSERT INTO derived_state_queue (post_id, queue_kind, status) VALUES (60, 'post_create', 'completed')"))
        assert ci.purge_unissued(db, 59) == 8                                  # 59 and 60, in four tables
        db.commit()
        for table in ("chain_post", "chain_claim_text", "chain_user_stake"):
            assert [r[0] for r in db.execute(text(f"SELECT post_id FROM {table} ORDER BY post_id"))] == [57, 58], table
        assert db.execute(text("SELECT COUNT(*) FROM derived_state_queue WHERE post_id >= 59")).scalar() == 1  # history kept

    def test_the_public_route_asks_whether_the_post_exists(self):
        src = (ROOT / "main.py").read_text(encoding="utf-8")
        route = src[src.index("def reindex_post("):src.index('@app.post("/api/claims/stake")')]
        assert "if post_exists(post_id) is False:" in route and "get_claim_text" not in route
        assert route.index("post_exists(post_id)") < route.index("index_post(db, post_id")
        sync = (ROOT / "chain_indexer.py").read_text(encoding="utf-8")
        full = sync[sync.index("def full_sync("):]
        assert full.index("purge_unissued(db, next_post_id)") < full.index("for pid in range(1, next_post_id):")

    def test_claim_text_is_not_answered_for_an_unissued_id(self, monkeypatch):
        from chain import registry_reader as rr
        reg = MagicMock()
        reg.functions.getPost = lambda pid: MagicMock(call=lambda: (ZERO, 0, 0, 0, 0) if pid == 59 else (ALICE, 1, 0, 0, 0))
        reg.functions.getClaim = lambda cid: MagicMock(call=lambda: "the first claim")
        monkeypatch.setattr(rr, "_get_registry", lambda: reg)
        assert rr.get_claim_text(59) is None and rr.get_claim_text(1) == "the first claim"
        assert rr.post_exists(59) is False and rr.post_exists(1) is True and rr.post_exists(0) is False
        monkeypatch.setattr(rr, "_get_registry", lambda: (_ for _ in ()).throw(RuntimeError("rpc down")))
        assert rr.post_exists(1) is None


# ── patch_relay_fee_floor_first ───────────────────────────────────────
class TestFeeFloorBeforePermits:
    FLOOR, STALE = 0.40, 1.5

    def why(self, displayed, exempt=False, ours=False, balance=10 * 10**18, floor=None, onchain=0.0):
        return rp.fee_floor_refusal(self.FLOOR if floor is None else floor, onchain, displayed, exempt, self.STALE, ours, balance)

    def test_a_displayed_fee_of_zero_is_refused_before_any_permit(self):
        assert "fee quote expired" in self.why(0) and "fee quote expired" in self.why(0.39)
        assert "fee quote expired" in self.why(0, ours=True)                   # even a quote the relay issued

    def test_a_fee_that_can_still_be_accepted_goes_on(self):
        assert self.why(0.40) is None and self.why(5) is None and self.why(None) is None
        assert self.why(0.30, ours=True) is None                              # within the relay's own tolerance
        assert self.why(0.30, ours=False) is not None

    def test_nothing_is_refused_when_no_fee_is_due(self):
        assert self.why(0, exempt=True, balance=0) is None
        assert self.why(0, floor=0.0, balance=0) is None                      # fees switched off

    def test_a_wallet_that_cannot_pay_the_least_fee_is_refused(self):
        assert "Insufficient VSP" in self.why(1.0, balance=int(0.39 * 10**18))
        assert self.why(1.0, balance=int(0.40 * 10**18)) is None
        assert "Insufficient VSP" in self.why(1.0, balance=int(0.45 * 10**18), floor=0.5, onchain=0.1)

    def test_the_floor_never_refuses_what_the_real_fee_accepts(self):
        from fee_calculator import FeeQuoteRejected, relay_charge
        for real in (0.40, 0.55, 0.9):
            for shown in (0.0, 0.2, 0.39, 0.40, 0.6, 1.0, None):
                for ours in (False, True):
                    try:
                        relay_charge(real, 0.0, shown, False, self.STALE, quote_is_ours=ours)
                    except FeeQuoteRejected:
                        continue
                    assert self.why(shown, ours=ours) is None, (real, shown, ours)

    def test_every_refusal_after_a_paid_permit_counts(self):
        assert rp.refusal_counts(1, 400) and rp.refusal_counts(2, 409)
        assert not rp.refusal_counts(0, 400)                                  # nothing was paid for
        assert not rp.refusal_counts(1, 503) and not rp.refusal_counts(1, 500)  # the relay's own failure

    def test_the_relay_applies_both(self):
        src = (ROOT / "relay.py").read_text(encoding="utf-8")
        flow = src[src.index("def _relay_verified_flow("):]
        assert flow.index("permits_paid = 0") < flow.index("    try:")
        assert flow.index("fwd.functions.verify(request_data).call()") < flow.index("_refuse_before_permits(body, calldata_hex, _is_exempt)") \
            < flow.index("for _name, _permit in _permits_to_send(body, calldata_hex):")
        foot = flow[flow.index("except HTTPException as refusal:"):]
        assert "relay_permits.refusal_counts(permits_paid, refusal.status_code)" in foot and "record_revert(body.request.from_)" in foot
        between = flow[flow.index("for _name, _permit in _permits_to_send("):flow.index("# Build, sign, submit")]
        assert "record_revert(" not in between                                # one place counts, so nothing counts twice
        early = src[src.index("def _refuse_before_permits("):src.index("def _collect_gas_billed(")]
        assert "_billed_gas(int(req.gas) + RELAY_OUTER_GAS_OVERHEAD, 0)" in early and "_execute_permit" not in early


# ── patch_article_insert_canonical ────────────────────────────────────
ARTICLE_DDL = [
    "CREATE TABLE article_section (section_id INTEGER PRIMARY KEY, article_id INTEGER NOT NULL)",
    "CREATE TABLE article_sentence (sentence_id INTEGER PRIMARY KEY, section_id INTEGER NOT NULL, "
    "sort_order INTEGER NOT NULL DEFAULT 0, text TEXT NOT NULL, post_id INTEGER, replaced_by INTEGER)",
    "INSERT INTO article_section VALUES (1, 10), (2, 10), (3, 20)",
]
CANONICAL = "Water boils at 100 degrees Celsius at sea level."


class TestArticleInsert:
    @pytest.fixture()
    def routes(self, monkeypatch):
        pytest.importorskip("fastapi")
        from articles import article_routes as ar, article_store
        import claim_hide
        from chain import registry_reader
        self.hidden_ids, self.hidden_texts = set(), []
        monkeypatch.setattr(article_store, "ensure_tables", lambda db: None)
        monkeypatch.setattr(ar, "_onchain_post_for_text", lambda t: 7 if " ".join(t.split()) == CANONICAL else None)
        monkeypatch.setattr(ar, "_invalidate_and_rebuild", lambda db, sid: None)
        monkeypatch.setattr(ar, "_ensure_sentence_in_claim_db", lambda db, t: 0)
        monkeypatch.setattr(registry_reader, "get_claim_text", lambda pid: CANONICAL if pid == 7 else None)
        monkeypatch.setattr(claim_hide, "hidden_ids", lambda db, **k: frozenset(self.hidden_ids))
        monkeypatch.setattr(claim_hide, "hidden_texts", lambda db=None, **k: tuple(self.hidden_texts))
        return ar

    def insert(self, ar, db, text_, section=1):
        return ar.insert_sentence_endpoint(ar.InsertRequest(section_id=section, text=text_), db=db)

    def test_the_stored_sentence_is_the_claims_own_text(self, routes):
        db = _db(ARTICLE_DDL)
        out = self.insert(routes, db, CANONICAL.replace(" ", "  "))
        assert out["inserted"][0]["text"] == CANONICAL and out["inserted"][0]["post_id"] == 7
        assert db.execute(text("SELECT text, post_id FROM article_sentence")).all() == [(CANONICAL, 7)]

    def test_a_claim_is_in_an_article_once_however_it_is_spelled(self, routes):
        db = _db(ARTICLE_DDL)
        first = self.insert(routes, db, CANONICAL)["inserted"][0]["sentence_id"]
        for spelling, section in ((CANONICAL.replace(" ", "  "), 1), (CANONICAL.replace(" ", "   "), 2)):
            assert self.insert(routes, db, spelling, section)["inserted"][0]["sentence_id"] == first
        assert db.execute(text("SELECT COUNT(*) FROM article_sentence")).scalar() == 1
        self.insert(routes, db, CANONICAL, 3)                                 # another article: its own sentence
        assert db.execute(text("SELECT COUNT(*) FROM article_sentence")).scalar() == 2

    def test_a_hidden_claim_is_not_added_in_any_spelling(self, routes):
        from fastapi import HTTPException
        db = _db(ARTICLE_DDL)
        for hide in ("id", "text"):
            self.hidden_ids, self.hidden_texts = (({7}, []) if hide == "id" else (set(), [CANONICAL.upper()]))
            for spelling in (CANONICAL, CANONICAL.replace(" ", "  "), "  " + CANONICAL):
                with pytest.raises(HTTPException) as e:
                    self.insert(routes, db, spelling)
                assert e.value.status_code == 409, (hide, spelling)
        assert db.execute(text("SELECT COUNT(*) FROM article_sentence")).scalar() == 0

    def test_a_claim_that_cannot_be_read_is_not_added(self, routes, monkeypatch):
        from fastapi import HTTPException
        from chain import registry_reader
        monkeypatch.setattr(registry_reader, "get_claim_text", lambda pid: None)
        db = _db(ARTICLE_DDL)
        with pytest.raises(HTTPException) as e:
            self.insert(routes, db, CANONICAL)
        assert e.value.status_code == 503
        assert db.execute(text("SELECT COUNT(*) FROM article_sentence")).scalar() == 0


# ── patch_keeper_pass_budget_own ──────────────────────────────────────
class TestRepairsDoNotTakeFromThePass:
    def test_a_repair_is_not_counted_in_the_pass(self, monkeypatch):
        import settle_keeper as stk
        monkeypatch.setattr(stk, "_spent_mem", {})
        w3 = MagicMock()
        w3.eth.get_transaction_receipt.side_effect = RuntimeError("no receipt yet")
        boom = lambda: (_ for _ in ()).throw(RuntimeError("no database"))  # noqa: E731
        assert stk._note_spend(boom, w3, 20454, "0xaa", 4 * 10**16, "repair") == 4 * 10**16
        assert stk._spent_wei(boom, 20454) == 0
        stk._note_spend(boom, w3, 20454, "0xbb", 1 * 10**16, "pass")
        assert stk._spent_wei(boom, 20454) == 1 * 10**16

    def test_the_recorded_sum_leaves_repairs_out(self):
        import settle_keeper as stk
        seen = []

        class DB:
            def execute(self, sql, params=None):
                seen.append(str(sql))
                return types.SimpleNamespace(fetchall=lambda: [(0.01,)])

            def close(self):
                pass
        assert stk._spent_wei(lambda: DB(), 20454) == 10**16
        assert "COALESCE(labels->>'kind', '') <> 'repair'" in seen[0]
        stk._repair_spent_wei(lambda: DB(), 20454)
        assert "labels->>'kind' = 'repair'" in seen[1]                          # and the repair allowance counts only those


# ── patch_article_output_checked ──────────────────────────────────────
class TestGeneratedArticles:
    @pytest.fixture()
    def gen(self):
        pytest.importorskip("requests")
        from articles import article_gen
        return article_gen

    @staticmethod
    def checker(bad=(), down=False, calls=None):
        def check(text_):
            if calls is not None:
                calls.append(text_)
            if down:
                return types.SimpleNamespace(allowed=False, unavailable=True)
            return types.SimpleNamespace(allowed=not any(b in text_ for b in bad), unavailable=False)
        return check

    def test_three_hundred_sentences_become_forty(self, gen):
        sections = [{"heading": f"h{i}", "sentences": [f"Sentence {i}-{j}." for j in range(30)]} for i in range(10)]
        title, out = gen.bound_article("T", sections)
        assert sum(len(s["sentences"]) for s in out) == gen.MAX_ARTICLE_SENTENCES == 40
        assert all(len(s["sentences"]) <= gen.MAX_SECTION_SENTENCES for s in out)

    def test_an_over_long_sentence_is_dropped_and_a_heading_is_cut(self, gen):
        title, out = gen.bound_article("T" * 500, [{"heading": "H" * 500, "sentences": ["ok.", "x" * 501]},
                                                   {"heading": "only long", "sentences": ["y" * 2000]}])
        assert out == [{"heading": "H" * gen.MAX_HEADING_CHARS, "sentences": ["ok."]}] and len(title) == gen.MAX_HEADING_CHARS

    def test_a_refused_sentence_is_left_out_and_the_rest_kept(self, gen):
        calls = []
        sections = [{"heading": "Facts", "sentences": ["Water is wet.", "Jane Doe lives at 1 Main St.", "Ice is cold."]},
                    {"heading": "More", "sentences": ["Jane Doe lives at 1 Main St."]}]
        title, out = gen.moderate_article("Water", sections, check=self.checker(bad=["Jane Doe"], calls=calls))
        assert out == [{"heading": "Facts", "sentences": ["Water is wet.", "Ice is cold."]}]
        assert len(calls) == 1 + 6                                             # one batch, then its six distinct pieces

    def test_a_clean_article_costs_one_check_per_batch(self, gen):
        calls = []
        sections = [{"heading": "h", "sentences": [f"Sentence number {i} is a plain fact about water." for i in range(30)]}]
        title, out = gen.moderate_article("Water", sections, check=self.checker(calls=calls))
        assert out == sections and len(calls) == 1
        assert all(len(c) <= gen.MODERATION_BATCH_CHARS for c in calls)

    def test_nothing_is_stored_when_the_check_is_down_or_the_title_is_refused(self, gen):
        sections = [{"heading": "h", "sentences": ["Water is wet."]}]
        with pytest.raises(gen.ArticleNotChecked):
            gen.moderate_article("Water", sections, check=self.checker(down=True))
        with pytest.raises(gen.ArticleNotChecked):
            gen.moderate_article("Jane Doe", sections, check=self.checker(bad=["Jane Doe"]))

    def test_the_generator_applies_both_to_everything_it_returns(self, gen, monkeypatch):
        import json
        raw = json.dumps({"title": "Water", "sections": [
            {"heading": "A", "sentences": [f"Fact {i}." for i in range(300)] + ["Jane Doe lives at 1 Main St."]},
            "not a section", {"heading": "B", "sentences": "not a list"}]})
        monkeypatch.setattr(gen, "complete", lambda **k: raw)
        import moderation
        monkeypatch.setattr(moderation, "check_content", self.checker(bad=["Jane Doe"]))
        out = gen.generate_article("water")
        assert out["title"] == "Water" and len(out["sections"]) == 1
        assert out["sections"][0]["sentences"] == [f"Fact {i}." for i in range(gen.MAX_SECTION_SENTENCES)]
        src = (ROOT / "articles" / "article_gen.py").read_text(encoding="utf-8")
        body = src[src.index("def generate_article("):src.index("MAX_ARTICLE_SECTIONS = ")]
        assert body.index("bound_article(title, clean_sections)") < body.index("moderate_article(title, clean_sections)") \
            < body.index('return {"title": title, "sections": clean_sections}')


# ── patch_list_limits ─────────────────────────────────────────────────
class TestListLimits:
    def test_a_limit_is_brought_into_range(self):
        from list_limits import MAX_LIST_LIMIT, bounded
        assert MAX_LIST_LIMIT == 500
        assert bounded(100000) == 500 and bounded(500) == 500 and bounded(8) == 8
        assert bounded(0) == 1 and bounded(-5) == 1 and bounded(None) == 1 and bounded("x") == 1
        assert bounded(100000, 50) == 50 and bounded(10, 50) == 10

    def test_the_list_routes_bound_it_before_the_query(self):
        src = (ROOT / "claim_views.py").read_text(encoding="utf-8")
        fast = src[src.index("def claims_fast("):]
        assert fast.index("limit = bounded(limit)") < fast.index("get_all_posts(db, limit=limit")
        search = src[src.index("def search_claims("):src.index("def claims_fast(")]
        assert search.index("limit = bounded(limit)") < search.index("posts[:limit]")
        allc = src[src.index("def all_claims("):src.index('@router.get("/{post_id}/summary")')]
        assert "claims_fast(limit=limit, db=db)" in allc
        topics = (ROOT / "articles" / "article_routes.py").read_text(encoding="utf-8")
        pop = topics[topics.index("def popular_topics("):]
        assert pop.index("limit = bounded(limit, 50)") < pop.index("LIMIT :l")
