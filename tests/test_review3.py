# app/tests/test_review3.py — fixes for the reports received 15 December 2026 (Rachman Syarifudin)
"""
patch_relay_revert_accounting  a relay transaction that reverts counts toward the hourly spend limit; a request that
                               would revert is refused; the pre-flight uses the signed gas
patch_detect_topic_metered     POST /api/claims/detect-topic is inside the AI budget and answers repeats from storage
patch_claim_status_readonly    GET /api/claim-status/{text} writes nothing and calls no model for unknown text
patch_ondemand_index_budget    the portfolio's on-demand index is bounded for all callers together
patch_hide_everywhere          a hidden claim's text is removed from every response
"""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import claim_hide  # noqa: E402
import rate_limit as rl  # noqa: E402
import relay_accounting as ra  # noqa: E402
import semantic  # noqa: E402
import articles.article_routes as ar  # noqa: E402
import articles.topic_detect as td  # noqa: E402
from test_audit_pass2 import _source_of  # noqa: E402


# ── relay ────────────────────────────────────────────────────────────────────────────────────────────────────────
class ContractLogicError(Exception):
    """Stands in for web3's class of the same name (matched by name, as tx_signer does)."""


class ContractCustomError(ContractLogicError):
    pass


class TestRelayRevertAccounting:
    TX = {"gas": 440_000, "gasPrice": 25 * 10**9}

    def test_preflight_carries_the_signed_gas(self):
        call = ra.preflight_call("0xA", "0xB", "0x1234", 0, 60_000)
        assert call == {"from": "0xA", "to": "0xB", "data": "0x1234", "value": 0, "gas": 60_000}

    def test_execute_that_would_revert_is_refused(self):
        def estimate():
            raise ContractCustomError("0xd6bda275")          # Errors.FailedCall(): the inner call ran out of gas
        with pytest.raises(ra.ExecuteWouldRevert) as e:
            ra.execute_gas(estimate, 60_000, 50_000)
        assert isinstance(e.value.cause, ContractLogicError)

    def test_estimate_unavailable_still_falls_back_to_the_signed_gas(self):
        def estimate():
            raise ConnectionError("rpc down")
        assert ra.execute_gas(estimate, 300_000, 50_000) == 350_000
        assert ra.execute_gas(lambda: 212_345, 300_000, 50_000) == 212_345

    def test_reverted_transaction_costs_what_the_receipt_says(self):
        err = SimpleNamespace(tx_hash="0xabc", receipt={"gasUsed": 209_809, "effectiveGasPrice": 26 * 10**9})
        assert ra.reverted_cost_wei(self.TX, err) == 209_809 * 26 * 10**9

    def test_receipt_without_a_price_uses_the_transaction_price(self):
        err = SimpleNamespace(tx_hash="0xabc", receipt={"gasUsed": 209_809})
        assert ra.reverted_cost_wei(self.TX, err) == 209_809 * 25 * 10**9

    def test_broadcast_without_a_receipt_is_counted_at_the_worst_case(self):
        err = SimpleNamespace(tx_hash="0xabc", receipt=None)
        assert ra.reverted_cost_wei(self.TX, err) == 440_000 * 25 * 10**9

    def test_never_broadcast_costs_nothing(self):
        assert ra.reverted_cost_wei(self.TX, SimpleNamespace(tx_hash=None, receipt=None)) == 0

    def test_five_reverts_are_all_in_the_hourly_limit(self, monkeypatch):
        monkeypatch.setattr(rl, "_spend_window", type(rl._spend_window)())
        err = SimpleNamespace(tx_hash="0xabc", receipt={"gasUsed": 220_000, "effectiveGasPrice": 25 * 10**9})
        for _ in range(5):
            rl.record_relay_spend(ra.reverted_cost_wei(self.TX, err))
        assert rl.relay_spend_last_hour() == 5 * 220_000 * 25 * 10**9      # was 0 before the patch

    def test_the_relay_uses_all_three(self):
        src = (ROOT / "relay.py").read_text(encoding="utf-8")
        revert_branch = src[src.index("except TxRevertedError as e:\n            tx_hash = e.tx_hash"):]
        revert_branch = revert_branch[:revert_branch.index("logger.info(\"Async relay submitted")]
        assert "record_relay_spend(reverted_cost_wei(tx, e))" in revert_branch
        assert "w3.eth.call(preflight_call(" in src and "req.value, req.gas))" in src
        assert "exec_gas = execute_gas(" in src and "except ExecuteWouldRevert as e:" in src
        assert "using the signed gas limit\", str(e)" not in src          # the unconditional fallback is gone


# ── detect-topic ─────────────────────────────────────────────────────────────────────────────────────────────────
class _Rows:
    def __init__(self, row=None, rowcount=0):
        self._row, self.rowcount = row, rowcount

    def fetchone(self):
        return self._row


class _TopicDb:
    """Answers the two lookups the route makes; records writes."""
    def __init__(self, stored=None, placed=False):
        self.stored, self.placed, self.writes = stored, placed, 0

    def execute(self, stmt, params=None):
        sql = str(stmt)
        if sql.startswith("SELECT topic FROM claim"):
            return _Rows((self.stored,) if self.stored else None)
        if sql.startswith("SELECT 1 FROM article_sentence"):
            return _Rows((1,) if self.placed else None)
        if sql.startswith("UPDATE claim SET topic"):
            self.writes += 1
            self.stored = params["t"]
        return _Rows()

    def commit(self):
        pass

    def rollback(self):
        pass


@pytest.fixture
def topic_route(monkeypatch):
    calls = SimpleNamespace(llm=0, ensure=0, spent=0, budget=10**9)

    def spend(request, bucket="ai"):
        if calls.spent >= calls.budget:
            raise HTTPException(429, "Too many AI requests")
        calls.spent += 1

    def llm(text):
        calls.llm += 1
        return "Bitcoin"

    def ensure(db, claim_text, post_id, topic):
        calls.ensure += 1

    monkeypatch.setattr(ar, "spend_ai_budget", spend)
    monkeypatch.setattr(ar, "_require_text_matches_post", lambda db, text, post_id: text)
    monkeypatch.setattr(td, "detect_topic", llm)
    monkeypatch.setattr(td, "snap_topic", lambda db, post_id, threshold=None: None)
    monkeypatch.setattr(td, "ensure_article_for_claim", ensure)
    return calls


class TestDetectTopicMetered:
    REQ = dict(claim_text="Bitcoin was first mined in 2009", post_id=7)

    def _call(self, db):
        return ar.detect_topic_endpoint(ar.DetectTopicRequest(**self.REQ), request=None, db=db)

    def test_first_call_is_charged_once_and_stores_the_topic(self, topic_route):
        db = _TopicDb()
        assert self._call(db) == {"topic": "Bitcoin", "status": "ok"}
        assert (topic_route.spent, topic_route.llm, topic_route.ensure, db.writes) == (1, 1, 1, 1)

    def test_repeats_of_a_finished_claim_call_nothing(self, topic_route):
        db = _TopicDb(stored="Bitcoin", placed=True)
        for _ in range(5):
            assert self._call(db) == {"topic": "Bitcoin", "status": "ok"}
        assert (topic_route.spent, topic_route.llm, topic_route.ensure) == (0, 0, 0)     # was 5 model calls, 0 spent

    def test_stored_topic_is_never_asked_of_the_model_again(self, topic_route):
        db = _TopicDb(stored="Bitcoin", placed=False)        # topic known, article still being generated
        for _ in range(5):
            self._call(db)
        assert topic_route.llm == 0
        assert topic_route.spent == topic_route.ensure == 5  # each attempt to place it is charged

    def test_an_empty_budget_stops_the_call_before_the_model(self, topic_route):
        topic_route.budget = 2
        db = _TopicDb()
        db.execute = lambda stmt, params=None: _Rows()       # nothing is ever stored: every call is a first call
        self._call(db); self._call(db)
        with pytest.raises(HTTPException) as e:
            self._call(db)
        assert e.value.status_code == 429
        assert (topic_route.spent, topic_route.llm) == (2, 2)


# ── claim-status ─────────────────────────────────────────────────────────────────────────────────────────────────
class _ClaimDb:
    def __init__(self, known=None):
        self.known, self.inserts, self.statements = known or {}, 0, []

    def execute(self, stmt, params=None):
        sql = str(stmt)
        self.statements.append(sql)
        if sql.startswith("SELECT claim_id FROM claim WHERE content_hash"):
            cid = self.known.get(params["h"])
            return _Rows((cid,) if cid else None)
        if sql.startswith("INSERT INTO claim ("):
            self.inserts += 1
            return _Rows((99,))
        return _Rows()

    def commit(self):
        pass


class TestClaimStatusReadOnly:
    def test_unknown_text_writes_nothing_and_embeds_nothing(self, monkeypatch):
        embeds = []
        monkeypatch.setattr(semantic, "embed", lambda t: embeds.append(t) or [0.0])
        db = _ClaimDb()
        for i in range(5):
            out = semantic.compute_one(db, f"planted text number {i}", top_k=5, create=False)
            assert out["claim_id"] is None and out["post_id"] is None and out["similar"] == []
            assert out["classification"] == "new"
        assert db.inserts == 0 and embeds == []                            # was 5 rows and 5 paid embeddings
        assert not any(s.startswith(("INSERT", "UPDATE", "DELETE")) for s in db.statements)

    def test_find_claim_matches_ensure_claim_lookup(self):
        h = semantic.content_hash("Known claim")
        assert semantic.find_claim(_ClaimDb({h: 12}), "Known claim") == 12
        assert semantic.find_claim(_ClaimDb(), "Known claim") is None

    def test_other_callers_still_create(self, monkeypatch):
        monkeypatch.setattr(semantic, "embed", lambda t: [0.0])
        db = _ClaimDb()
        assert semantic.ensure_claim(db, "A claim being posted") == 99 and db.inserts == 1

    def test_the_route_asks_for_a_lookup_only(self):
        src = _source_of("main.py", "claim_status")
        assert "compute_one(db, claim_text, top_k=5, create=False)" in src


# ── portfolio on-demand index ────────────────────────────────────────────────────────────────────────────────────
@pytest.fixture
def ondemand(monkeypatch):
    monkeypatch.setattr(rl, "_ondemand_seen", {})
    monkeypatch.setattr(rl, "_ondemand_recent", [])
    monkeypatch.setattr(rl, "ONDEMAND_INDEX_TTL", 600)
    monkeypatch.setattr(rl, "ONDEMAND_INDEX_PER_MIN", 6)


def _addr(i):
    return "0x" + f"{i:040x}"


class TestOndemandIndexBudget:
    def test_fresh_addresses_no_longer_each_start_a_walk(self, ondemand):
        started = sum(rl.ondemand_index_allowed(_addr(i), now=1000.0 + i * 0.1) for i in range(100))
        assert started == 6                                                # was 100

    def test_the_budget_refills_with_time(self, ondemand):
        assert sum(rl.ondemand_index_allowed(_addr(i), now=1000.0) for i in range(10)) == 6
        assert sum(rl.ondemand_index_allowed(_addr(100 + i), now=1061.0) for i in range(10)) == 6

    def test_one_address_is_walked_once_per_ttl(self, ondemand):
        assert rl.ondemand_index_allowed(_addr(1), now=1000.0) is True
        assert rl.ondemand_index_allowed(_addr(1).upper().replace("0X", "0x"), now=1100.0) is False
        assert rl.ondemand_index_allowed(_addr(1), now=1601.0) is True

    def test_a_string_that_is_not_an_address_starts_nothing(self, ondemand):
        for junk in ("", "abc", "0x123", "0x" + "g" * 40, _addr(1) + "00", None):
            assert rl.ondemand_index_allowed(junk, now=1000.0) is False
        assert rl._ondemand_recent == []

    def test_the_handler_walks_only_when_allowed(self, ondemand):
        src = _source_of("portfolio_views.py", "portfolio_fast")
        indexed = []
        fake_indexer = SimpleNamespace(index_post=lambda db, pid, user_addresses=None: indexed.append(pid))
        fake_chain_db = SimpleNamespace(get_user_positions=lambda db, address: [])

        class Db:
            def execute(self, stmt, params=None):
                sql = str(stmt)
                rows = [(i,) for i in range(50)] if "FROM chain_post" in sql else []
                return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: rows)

        ns = {"router": SimpleNamespace(get=lambda *a, **k: (lambda f: f)), "Depends": lambda f: None,
              "get_db": None, "Session": object, "_truncate": lambda t, n: t, "_ray_to_pct": lambda v: 0.0}
        saved = {k: sys.modules.get(k) for k in ("chain_indexer", "chain.chain_db")}
        sys.modules["chain_indexer"], sys.modules["chain.chain_db"] = fake_indexer, fake_chain_db
        try:
            exec(compile(src, "portfolio_views.py", "exec"), ns)
            for i in range(20):
                ns["portfolio_fast"](_addr(i), Db())
        finally:
            for k, v in saved.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v
        assert len(indexed) == 6 * 50                                      # was 20 * 50

    def test_only_one_walk_runs_at_a_time(self, ondemand):
        src = _source_of("portfolio_views.py", "portfolio_fast")
        indexed, inner = [], []
        ns = {"router": SimpleNamespace(get=lambda *a, **k: (lambda f: f)), "Depends": lambda f: None,
              "get_db": None, "Session": object, "_truncate": lambda t, n: t, "_ray_to_pct": lambda v: 0.0}

        class Db:
            def execute(self, stmt, params=None):
                rows = [(i,) for i in range(3)] if "FROM chain_post" in str(stmt) else []
                return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: rows)

        def index_post(db, pid, user_addresses=None):
            indexed.append((user_addresses[0], pid))
            if pid == 0 and not inner:                       # a second visitor arrives while this walk is running
                inner.append(ns["portfolio_fast"](_addr(2), Db()))

        saved = {k: sys.modules.get(k) for k in ("chain_indexer", "chain.chain_db")}
        sys.modules["chain_indexer"] = SimpleNamespace(index_post=index_post)
        sys.modules["chain.chain_db"] = SimpleNamespace(get_user_positions=lambda db, address: [])
        try:
            exec(compile(src, "portfolio_views.py", "exec"), ns)
            ns["portfolio_fast"](_addr(1), Db())
            assert inner and {a for a, _ in indexed} == {_addr(1)}        # the second visitor was answered, not walked
            assert _addr(2) not in rl._ondemand_seen                       # and is not marked as walked
            assert not rl.ondemand_index_lock.locked()
            ns["portfolio_fast"](_addr(2), Db())                           # so its walk happens once the first is done
            assert {a for a, _ in indexed} == {_addr(1), _addr(2)}
        finally:
            for k, v in saved.items():
                if v is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = v

    def test_the_lock_is_released_when_a_walk_fails(self, ondemand):
        src = _source_of("portfolio_views.py", "portfolio_fast")
        ns = {"router": SimpleNamespace(get=lambda *a, **k: (lambda f: f)), "Depends": lambda f: None,
              "get_db": None, "Session": object, "_truncate": lambda t, n: t, "_ray_to_pct": lambda v: 0.0}

        class Db:
            def execute(self, stmt, params=None):
                if "FROM chain_post" in str(stmt):
                    raise RuntimeError("database went away")
                return SimpleNamespace(fetchone=lambda: None, fetchall=lambda: [])

        saved = sys.modules.get("chain.chain_db")
        sys.modules["chain.chain_db"] = SimpleNamespace(get_user_positions=lambda db, address: [])
        try:
            exec(compile(src, "portfolio_views.py", "exec"), ns)
            ns["portfolio_fast"](_addr(1), Db())
        finally:
            if saved is None:
                sys.modules.pop("chain.chain_db", None)
            else:
                sys.modules["chain.chain_db"] = saved
        assert not rl.ondemand_index_lock.locked()


# ── hidden claim text ────────────────────────────────────────────────────────────────────────────────────────────
HIDDEN = 'Jane Roe of 12 Elm Street, Springfield is a "fraud" — call 555-0100'
SHORT = "Too short"
PH = claim_hide.HIDDEN_PLACEHOLDER


class TestScrub:
    def _json(self, obj, **kw):
        return json.dumps(obj, ensure_ascii=False, **kw).encode("utf-8")

    def test_a_whole_value_is_replaced(self):
        out = json.loads(claim_hide.scrub(self._json({"canonical": {"text": HIDDEN}, "n": 3}), (HIDDEN,)))
        assert out == {"canonical": {"text": PH}, "n": 3}

    def test_text_inside_longer_text_is_replaced(self):
        out = json.loads(claim_hide.scrub(self._json({"link": f"{HIDDEN} → Another claim"}), (HIDDEN,)))
        assert out == {"link": f"{PH} → Another claim"}

    def test_a_cut_off_copy_in_the_stored_form_leaves_no_tail(self):
        cached = json.dumps({"snippet": HIDDEN[:62] + "…", "kept": "—"}).encode("utf-8")   # cut after the dash
        assert json.loads(claim_hide.scrub(cached, (HIDDEN,))) == {"snippet": PH, "kept": "—"}

    def test_a_cut_off_snippet_is_replaced(self):
        for snippet in (HIDDEN[:40] + "…", HIDDEN[:60] + "...", HIDDEN[:30]):
            body = claim_hide.scrub(self._json({"snippet": snippet, "other": "kept"}), (HIDDEN,))
            assert json.loads(body) == {"snippet": PH, "other": "kept"}

    def test_the_stored_article_form_is_replaced(self):
        cached = json.dumps({"sections": [{"sentences": [{"text": HIDDEN, "post_id": 9}]}]}).encode("utf-8")
        assert b"\\u2014" in cached                                        # non-ASCII escaped, as jsonb text is written
        out = json.loads(claim_hide.scrub(cached, (HIDDEN,)))
        assert out["sections"][0]["sentences"][0] == {"text": PH, "post_id": 9}

    def test_html_is_replaced(self):
        import html
        page = f"<meta property='og:description' content='{html.escape(HIDDEN)}'>".encode("utf-8")
        out = claim_hide.scrub(page, (HIDDEN,)).decode("utf-8")
        assert "Jane Roe" not in out and html.escape(PH) in out

    def test_a_short_text_is_only_replaced_as_a_whole_value(self):
        body = self._json({"text": SHORT, "note": f"{SHORT} to judge", "label": "Too"})
        assert json.loads(claim_hide.scrub(body, (SHORT,))) == {"text": PH, "note": f"{SHORT} to judge", "label": "Too"}

    def test_nothing_else_changes(self):
        body = self._json({"text": "An ordinary claim about Jane Austen", "items": [1, 2, {"a": None}]})
        assert claim_hide.scrub(body, (HIDDEN, SHORT)) == body
        assert claim_hide.scrub(body, ()) == body

    def test_no_copy_of_the_text_survives_in_any_form(self):
        body = self._json({"a": HIDDEN, "b": [HIDDEN, f"x {HIDDEN} y", HIDDEN[:50] + "…"], "c": {"d": HIDDEN}})
        assert b"Jane Roe" not in claim_hide.scrub(body, (HIDDEN,))


@pytest.fixture
def hide_app(monkeypatch):
    app = FastAPI()
    state = SimpleNamespace(texts=())
    monkeypatch.setattr(claim_hide, "hidden_texts", lambda db=None, force=False: state.texts)

    @app.get("/api/dupe-group/{pid}")
    def dupe_group(pid: int):
        return {"canonical": {"post_id": pid, "text": HIDDEN}, "members": [{"text": HIDDEN}, {"text": "Kept"}]}

    @app.get("/api/activity")
    def activity():
        return [{"snippet": HIDDEN[:45] + "…"}]

    @app.get("/api/admin/claims/raw")
    def admin_raw():
        return {"text": HIDDEN}

    @app.get("/c/{pid}", response_class=HTMLResponse)
    def share_page(pid: int):
        import html
        return f"<title>{html.escape(HIDDEN)}</title>"

    claim_hide.install(app)
    return TestClient(app), state


class TestHideEverywhere:
    def test_before_the_takedown_the_text_is_served(self, hide_app):
        client, _ = hide_app
        assert client.get("/api/dupe-group/9").json()["canonical"]["text"] == HIDDEN

    def test_after_it_no_route_returns_the_text(self, hide_app):
        client, state = hide_app
        state.texts = (HIDDEN,)
        r = client.get("/api/dupe-group/9")
        assert r.status_code == 200 and int(r.headers["content-length"]) == len(r.content)
        assert r.json() == {"canonical": {"post_id": 9, "text": PH}, "members": [{"text": PH}, {"text": "Kept"}]}
        assert client.get("/api/activity").json() == [{"snippet": PH}]
        assert "Jane Roe" not in client.get("/c/9").text

    def test_the_operator_still_sees_it(self, hide_app):
        client, state = hide_app
        state.texts = (HIDDEN,)
        assert client.get("/api/admin/claims/raw").json() == {"text": HIDDEN}

    def test_unhide_restores_it(self, hide_app):
        client, state = hide_app
        state.texts = (HIDDEN,)
        assert client.get("/api/dupe-group/9").json()["canonical"]["text"] == PH
        state.texts = ()
        assert client.get("/api/dupe-group/9").json()["canonical"]["text"] == HIDDEN

    def test_the_app_installs_it_and_set_hidden_drops_both_caches(self, monkeypatch):
        src = (ROOT / "main.py").read_text(encoding="utf-8")
        assert src.index("_claim_hide.install(app)") < src.index("app.add_middleware(RateLimitMiddleware)")
        monkeypatch.setattr(claim_hide, "_cache", (10**12, frozenset({1})))
        monkeypatch.setattr(claim_hide, "_text_cache", (10**12, ("x" * 20,)))
        claim_hide.invalidate()
        assert claim_hide._cache[0] == 0.0 and claim_hide._text_cache[0] == 0.0

    def test_hidden_texts_reads_the_flagged_rows(self, monkeypatch):
        from sqlalchemy import create_engine, text as sql_text
        from sqlalchemy.orm import sessionmaker
        eng = create_engine("sqlite://")
        db = sessionmaker(bind=eng)()
        db.execute(sql_text("CREATE TABLE chain_claim_text (post_id INTEGER, claim_text TEXT, admin_hidden BOOLEAN)"))
        db.execute(sql_text("INSERT INTO chain_claim_text VALUES (1, 'Shown', 0), (2, :h, 1), (3, 'Also hidden claim', 1)"),
                   {"h": HIDDEN})
        db.commit()
        monkeypatch.setattr(claim_hide, "_text_cache", (0.0, ()))
        assert claim_hide.hidden_texts(db, force=True) == (HIDDEN, "Also hidden claim")
