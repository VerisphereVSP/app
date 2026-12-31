# app/tests/test_audit_pass2.py — fixes from the second pass of the December 2026 security review
"""
patch_relay_limit_keys         the relay's per-IP bucket is keyed on the client, and its per-wallet controls on a verified sender
patch_relay_free_checks_first  the memo gate and moderation run before the relay pays for a permit
patch_ai_budget_everywhere     every route that reaches a paid model call is metered
patch_ai_ip_daily              one address cannot spend a whole day's shared budget
patch_moderation_breaker_scope only a failed provider call counts toward the moderation breaker
patch_article_write_gate       an article accepts only text that is an on-chain claim; the edit route is retired
patch_article_cache_helper     the cache helper no longer calls itself
patch_funnel_report_admin      reading the funnel report needs the admin key
patch_safe_fetch_peer          the link fetcher checks the address it actually connected to
"""
import ast
import asyncio
import http.server
import sys
import threading
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import rate_limit as rl  # noqa: E402
import safe_fetch  # noqa: E402
import articles.article_routes as ar  # noqa: E402
from db import get_db  # noqa: E402
from test_funnel import ADMIN_KEY, harness, stub_reads  # noqa: E402,F401


def _source_of(path: str, *names: str) -> str:
    src = (ROOT / path).read_text(encoding="utf-8")
    tree = ast.parse(src)
    out = [ast.get_source_segment(src, n) for n in tree.body
           if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    assert len(out) == len(names), f"{names} not all found in {path}"
    return "\n\n".join(out)


@pytest.fixture(autouse=True)
def fresh_limiter(monkeypatch):
    rl._limiter._hits.clear(); rl._limiter._weighted.clear()
    monkeypatch.setattr(rl, "check_relay_spend_budget", lambda: True)
    monkeypatch.setattr(rl, "check_mm_balance", lambda: True)
    yield
    rl._limiter._hits.clear(); rl._limiter._weighted.clear()


class _Req:
    """What the app sees behind the proxy: one socket peer for everybody, the client in X-Forwarded-For."""
    def __init__(self, client_ip, peer="172.18.0.6"):
        self.client = SimpleNamespace(host=peer)
        self.headers = {"x-forwarded-for": client_ip}


def _relay_body(sender):
    return SimpleNamespace(request=SimpleNamespace(from_=sender))


# ── relay limits ─────────────────────────────────────────────────────────────────────

class TestRelayLimitKeys:
    def _handler(self):
        @rl.relay_rate_limit
        async def handler(body, request):
            return "ok"
        return handler

    def test_one_client_filling_its_bucket_does_not_lock_out_another(self, monkeypatch):
        monkeypatch.setattr(rl, "TRUSTED_PROXY_HOPS", 1)
        h = self._handler()
        for i in range(rl.RELAY_RATE_LIMIT):
            assert asyncio.run(h(body=_relay_body("0x%040x" % (i + 1)), request=_Req("203.0.113.9"))) == "ok"
        with pytest.raises(HTTPException) as e:
            asyncio.run(h(body=_relay_body("0x" + "11" * 20), request=_Req("203.0.113.9")))
        assert e.value.status_code == 429
        assert asyncio.run(h(body=_relay_body("0x" + "ab" * 20), request=_Req("198.51.100.77"))) == "ok"

    def test_naming_a_wallet_in_unverified_requests_spends_none_of_its_allowance(self, monkeypatch):
        monkeypatch.setattr(rl, "TRUSTED_PROXY_HOPS", 1)
        h = self._handler()
        victim = "0x" + "cd" * 20
        for i in range(rl.RELAY_RATE_LIMIT * 3):                      # from many addresses, so no per-IP bucket fills
            asyncio.run(h(body=_relay_body(victim), request=_Req("203.0.113.%d" % (i % 250 + 1))))
        assert not any(k.startswith("relay:0x") for k in rl._limiter._hits)
        assert rl.relay_sender_allowed(victim) is True

    def test_the_wallet_bucket_still_limits_a_verified_sender(self):
        w = "0x" + "Ef" * 20
        assert all(rl.relay_sender_allowed(w) for _ in range(rl.RELAY_RATE_LIMIT))
        assert rl.relay_sender_allowed(w.lower()) is False             # same wallet, any case
        assert rl.relay_sender_allowed("0x" + "01" * 20) is True

    def _relay_ns(self, allowed=True):
        ns = {"_in_flight": set(), "_in_flight_lock": threading.Lock(), "HTTPException": HTTPException, "RelayRequest": object, "Session": object}
        fake_rl = types.ModuleType("rate_limit")
        fake_rl.RELAY_RATE_LIMIT, fake_rl.RELAY_RATE_WINDOW = 60, 300
        fake_rl.relay_sender_allowed = lambda a: allowed
        ns["_fake_rl"] = fake_rl
        exec(_source_of("relay.py", "_enter_flight", "_leave_flight", "_admit_sender", "_relay_async_sync"), ns)
        return ns, fake_rl

    def test_admit_takes_the_lock_once_and_the_wrapper_releases_it(self, monkeypatch):
        ns, fake_rl = self._relay_ns()
        monkeypatch.setitem(sys.modules, "rate_limit", fake_rl)
        seen = {}
        def flow(body, db, held):
            ns["_admit_sender"]("0xAbC", held)
            seen["during"] = set(ns["_in_flight"])
            with pytest.raises(HTTPException) as e:                    # a second request while the first is in flight
                ns["_admit_sender"]("0xabc", [])
            seen["second"] = e.value.status_code
            raise RuntimeError("the send failed")
        ns["_relay_verified_flow"] = flow
        with pytest.raises(RuntimeError):
            ns["_relay_async_sync"](None, None)
        assert seen == {"during": {"0xabc"}, "second": 429}
        assert ns["_in_flight"] == set()                               # released although the flow raised

    def test_a_rate_limited_sender_holds_no_lock(self, monkeypatch):
        ns, fake_rl = self._relay_ns(allowed=False)
        monkeypatch.setitem(sys.modules, "rate_limit", fake_rl)
        held = []
        with pytest.raises(HTTPException) as e:
            ns["_admit_sender"]("0xabc", held)
        assert e.value.status_code == 429 and held == [] and ns["_in_flight"] == set()

    def test_order_in_the_relay(self):
        src = (ROOT / "relay.py").read_text(encoding="utf-8")
        flow = src[src.index("def _relay_verified_flow("):]
        i = flow.index
        assert i("fwd.functions.verify(request_data).call()") < i("_admit_sender(req.from_, held)")
        # patch_relay_free_checks_first: nothing the relay pays for runs before the free refusals
        assert i("_admit_sender(req.from_, held)") < i("_gate_memo(calldata_hex)") < i("_moderate_claim(calldata_hex)") < i("_permits_to_send(body, calldata_hex)") < i("_execute_permit(_permit)")  # patch_relay_permit_means
        handler = src[src.index("async def relay_async("):src.index("def _admit_sender(")]
        assert "_enter_flight" not in handler and "from_" not in handler


# ── AI budgets ───────────────────────────────────────────────────────────────────────

class TestAiBudgets:
    def test_one_address_cannot_take_the_whole_day(self, monkeypatch):
        monkeypatch.setattr(rl, "TRUSTED_PROXY_HOPS", 1)
        monkeypatch.setattr(rl, "AI_RATE_LIMIT", 1000)                 # the short window is not what is under test
        monkeypatch.setattr(rl, "AI_DAILY_BUDGET", 50)
        share = rl._ip_daily_cap(50)
        assert share == 50 // rl.AI_IP_DAILY_DIVISOR and share < 50
        for _ in range(share):
            rl.spend_ai_budget(_Req("203.0.113.9"))
        with pytest.raises(HTTPException) as e:
            rl.spend_ai_budget(_Req("203.0.113.9"))
        assert e.value.status_code == 429
        rl.spend_ai_budget(_Req("198.51.100.77"))                      # everyone else still has a budget
        assert len(rl._limiter._hits["ai:global:daily"]) == share + 1  # the refused call drew nothing down

    def test_the_day_budget_still_stops_everyone(self, monkeypatch):
        monkeypatch.setattr(rl, "TRUSTED_PROXY_HOPS", 1)
        monkeypatch.setattr(rl, "AI_DAILY_BUDGET", 10)
        for i in range(10):
            rl.spend_ai_budget(_Req("203.0.113.%d" % (i + 1)))
        with pytest.raises(HTTPException) as e:
            rl.spend_ai_budget(_Req("203.0.113.200"))
        assert e.value.status_code == 503

    def test_the_decorator_and_the_sentence_tier_use_the_same_share(self, monkeypatch):
        monkeypatch.setattr(rl, "TRUSTED_PROXY_HOPS", 1)
        monkeypatch.setattr(rl, "AI_RATE_LIMIT", 1000)
        monkeypatch.setattr(rl, "AI_DAILY_BUDGET", 20)
        @rl.ai_rate_limit
        def route(request):
            return "ok"
        for _ in range(rl._ip_daily_cap(20)):
            assert route(request=_Req("203.0.113.9")) == "ok"
        with pytest.raises(HTTPException):
            route(request=_Req("203.0.113.9"))
        per_ip, window, daily = rl._AI_BATCH_BUDGETS["locate"]
        rl._spend("locate", "203.0.113.9", rl._ip_daily_cap(daily), 10**9, window, daily, "sentences", units=True)
        with pytest.raises(HTTPException) as e:
            rl._spend("locate", "203.0.113.9", 1, 10**9, window, daily, "sentences", units=True)
        assert e.value.status_code == 429

    def test_moderate_has_its_own_budget(self, monkeypatch):
        monkeypatch.setattr(rl, "TRUSTED_PROXY_HOPS", 1)
        per_ip, _, _ = rl._AI_BUDGETS["moderate"]
        for _ in range(per_ip):
            rl.spend_ai_budget(_Req("203.0.113.9"), "moderate")
        with pytest.raises(HTTPException):
            rl.spend_ai_budget(_Req("203.0.113.9"), "moderate")
        assert "ai:global:daily" not in rl._limiter._hits               # and it does not touch the generation budget


# ── article routes ───────────────────────────────────────────────────────────────────

class _DB:
    """Answers each query from `rows`, a function of the SQL text."""
    def __init__(self, rows=lambda sql: None):
        self.rows, self.sql = rows, []
    def execute(self, stmt, params=None):
        self.sql.append(str(stmt))
        row = self.rows(str(stmt))
        return SimpleNamespace(fetchone=lambda: row, fetchall=lambda: [row] if row else [])
    def commit(self): pass
    def rollback(self): pass


@pytest.fixture
def article_client(monkeypatch):
    import articles.article_store as store
    monkeypatch.setattr(store, "ensure_tables", lambda db: None)
    state = SimpleNamespace(db=_DB(), spent=[], generated=[], inserted=[], linked=[], refuse=None)
    def spend(request, bucket="ai"):
        if state.refuse:
            raise HTTPException(state.refuse, "budget")
        state.spent.append(bucket)
    monkeypatch.setattr(ar, "spend_ai_budget", spend)
    monkeypatch.setattr(ar, "_generate_and_store", lambda topic, db, refresh: state.generated.append(topic) or {"title": topic})
    monkeypatch.setattr(ar, "_increment_view_count", lambda db, aid: None)
    monkeypatch.setattr(ar, "_ensure_sentence_in_claim_db", lambda db, t: 1)
    monkeypatch.setattr(ar, "_invalidate_and_rebuild", lambda db, sid: None)
    monkeypatch.setattr(store, "get_article", lambda db, topic: None)
    monkeypatch.setattr(store, "insert_sentence", lambda db, sec, after, text: state.inserted.append((sec, after, text)) or 77)
    monkeypatch.setattr(store, "update_sentence_post_id", lambda db, sid, pid: state.linked.append((sid, pid)))
    app = FastAPI()
    app.include_router(ar.router)
    app.dependency_overrides[get_db] = lambda: state.db
    return state, TestClient(app)


class TestArticleGeneration:
    def test_a_first_visit_is_charged_before_anything_is_generated(self, article_client):
        st, c = article_client
        assert c.get("/api/article/Coffee").json() == {"title": "Coffee"}
        assert st.spent == ["ai"] and st.generated == ["Coffee"]

    def test_over_budget_generates_nothing(self, article_client):
        st, c = article_client
        st.refuse = 429
        assert c.get("/api/article/https://example.com/page").status_code == 429
        assert st.generated == []

    def test_reading_an_existing_article_is_free(self, article_client):
        st, c = article_client
        st.db = _DB(lambda sql: (5, {"title": "Coffee", "cached": True}) if "cached_response" in sql else None)
        st.refuse = 429                                                # even with the budget gone
        assert c.get("/api/article/Coffee").json()["cached"] is True
        assert st.spent == [] and st.generated == []

    def test_refresh_and_moderate_are_metered(self, article_client, monkeypatch):
        st, c = article_client
        assert getattr(ar.refresh_article_endpoint, "__wrapped__", None) is not None      # wears ai_rate_limit
        calls = []
        fake = types.ModuleType("moderation")
        fake.check_content = lambda text: calls.append(text) or SimpleNamespace(allowed=True, reason=None)
        fake.check_content_fast = lambda text: SimpleNamespace(allowed=True, reason=None)
        monkeypatch.setitem(sys.modules, "moderation", fake)
        assert c.post("/api/moderate", json={"text": "x"}).json() == {"allowed": True, "reason": None}
        assert st.spent == ["moderate"] and calls == ["x"]
        st.refuse = 503
        assert c.post("/api/moderate", json={"text": "y"}).status_code == 503 and calls == ["x"]


class TestArticleWriteGate:
    def test_text_that_is_not_an_onchain_claim_is_refused(self, article_client, monkeypatch):
        st, c = article_client
        monkeypatch.setattr(ar, "_onchain_post_for_text", lambda t: None)
        r = c.post("/api/article/sentence/insert", json={"section_id": 3, "text": "Buy my coin at example.com"})
        assert r.status_code == 409 and st.inserted == [] and st.linked == []

    @staticmethod
    def _chain_text(monkeypatch, text):
        """since 2026-12-31 the route stores the claim's text as the registry holds it, and asks whether it is hidden"""
        import claim_hide
        from chain import registry_reader
        monkeypatch.setattr(registry_reader, "get_claim_text", lambda pid: text)
        monkeypatch.setattr(claim_hide, "hidden_ids", lambda db, **k: frozenset())
        monkeypatch.setattr(claim_hide, "hidden_texts", lambda db=None, **k: ())

    def test_an_onchain_claim_goes_in_as_one_linked_sentence(self, article_client, monkeypatch):
        st, c = article_client
        monkeypatch.setattr(ar, "_onchain_post_for_text", lambda t: 142)
        text = "Coffee lowers stroke risk. It also tastes good."         # two sentences, one claim: not split
        self._chain_text(monkeypatch, text)
        r = c.post("/api/article/sentence/insert", json={"section_id": 3, "after_sentence_id": 9, "text": "  " + text + " "})
        assert r.status_code == 200 and r.json() == {"inserted": [{"sentence_id": 77, "text": text, "post_id": 142}]}
        assert st.inserted == [(3, 9, text)] and st.linked == [(77, 142)]

    def test_a_claim_is_added_to_a_section_once(self, article_client, monkeypatch):
        st, c = article_client
        monkeypatch.setattr(ar, "_onchain_post_for_text", lambda t: 142)
        self._chain_text(monkeypatch, "Coffee lowers stroke risk.")
        st.db = _DB(lambda sql: (55,) if "FROM article_sentence s" in sql and "s.post_id = :p" in sql else None)
        r = c.post("/api/article/sentence/insert", json={"section_id": 3, "text": "Coffee lowers stroke risk."})
        assert r.json()["inserted"][0]["sentence_id"] == 55 and st.inserted == []

    def test_length_and_emptiness(self, article_client, monkeypatch):
        st, c = article_client
        looked_up = []
        monkeypatch.setattr(ar, "_onchain_post_for_text", lambda t: looked_up.append(t) or 1)
        assert c.post("/api/article/sentence/insert", json={"section_id": 3, "text": "x" * 501}).status_code == 422
        assert c.post("/api/article/sentence/insert", json={"section_id": 3, "text": "   "}).status_code == 422
        assert looked_up == [] and st.inserted == []                    # refused before any chain read

    def test_the_edit_route_is_retired(self, article_client):
        st, c = article_client
        assert c.post("/api/article/sentence/5/edit", json={"new_text": "anything"}).status_code == 410
        assert st.db.sql == []


def test_the_cache_helper_does_not_call_itself(monkeypatch):
    import articles.article_store as store
    seen = []
    monkeypatch.setattr(store, "invalidate_article_cache", lambda db, sid: seen.append(sid))
    fake_db_mod = types.ModuleType("db")
    fake_db_mod.get_session_factory = lambda: None
    fake_db_mod.get_db = get_db
    monkeypatch.setitem(sys.modules, "db", fake_db_mod)
    ar._invalidate_and_rebuild(_DB(), 12)                               # no article row: nothing to rebuild
    assert seen == [12]


# ── moderation breaker ───────────────────────────────────────────────────────────────

class TestModerationBreaker:
    @pytest.fixture
    def mod(self, monkeypatch):
        import moderation
        monkeypatch.setattr(moderation, "_circuit_failures", [])
        monkeypatch.setattr(moderation, "_circuit_open", False)
        monkeypatch.setattr(moderation, "_circuit_open_until", 0.0)
        llm = types.ModuleType("llm_provider")
        monkeypatch.setitem(sys.modules, "llm_provider", llm)
        return moderation, llm

    def test_replies_that_cannot_be_read_never_open_it(self, mod):
        moderation, llm = mod
        replies = iter(["I will not answer in JSON.", '{"verdict": "maybe"}', "{not json"] * 5)
        llm.complete = lambda **kw: next(replies)
        for _ in range(15):
            r = moderation._llm_check("some crafted text")
            assert r.allowed is False and r.unavailable is True          # still fails closed for that text
        assert moderation._circuit_open is False and moderation._circuit_failures == []
        llm.complete = lambda **kw: '{"allowed": true}'
        assert moderation._llm_check("an ordinary claim").allowed is True

    def test_a_provider_that_is_down_still_opens_it(self, mod):
        moderation, llm = mod
        def down(**kw):
            raise ConnectionError("provider unreachable")
        llm.complete = down
        for _ in range(moderation._CIRCUIT_BREAKER_THRESHOLD):
            assert moderation._llm_check("x").unavailable is True
        assert moderation._circuit_open is True


# ── funnel report ────────────────────────────────────────────────────────────────────

class TestFunnelReportAdmin:
    def test_reading_needs_the_key_and_counting_does_not(self, harness, monkeypatch):
        _, c = harness
        anon = TestClient(c.app)
        assert anon.get("/api/funnel").status_code == 403
        assert anon.get("/api/funnel?wallets=1&days=90").status_code == 403
        assert anon.get("/api/funnel", headers={"X-Admin-Key": ADMIN_KEY + "x"}).status_code == 403
        assert anon.get("/api/funnel", headers={"X-Admin-Key": ADMIN_KEY}).status_code == 200
        assert anon.post("/api/funnel", json={"step": "app_visit"}).status_code == 204
        assert anon.get("/api/funnel/px.gif?step=www_visit").status_code == 200
        monkeypatch.delenv("ADMIN_API_KEY")
        assert anon.get("/api/funnel", headers={"X-Admin-Key": ""}).status_code == 403   # no key configured: closed


# ── link fetcher ─────────────────────────────────────────────────────────────────────

class TestSafeFetchPeer:
    @pytest.fixture
    def local_url(self, monkeypatch):
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                body = b"<p>internal page</p>"
                self.send_response(200); self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
            def log_message(self, *a): pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.delenv(k, raising=False)
        # a name that passed the DNS check and then answers with a private address when the client connects
        monkeypatch.setattr(safe_fetch, "validate_url", lambda url: url)
        yield "http://127.0.0.1:%d/" % srv.server_port
        srv.shutdown()

    def test_a_connection_that_lands_on_a_private_address_is_refused(self, local_url):
        with pytest.raises(safe_fetch.UnsafeURL) as e:
            safe_fetch.fetch_text(local_url)
        assert "127.0.0.1" in str(e.value)

    def test_the_address_is_read_off_a_real_connection(self, local_url, monkeypatch):
        seen = []
        monkeypatch.setattr(safe_fetch, "_check_ip", lambda addr: seen.append(addr))
        _, body = safe_fetch.fetch_text(local_url)
        # once when the URL is examined (patch_safe_fetch_pinned), once off the connected socket
        assert seen == ["127.0.0.1", "127.0.0.1"] and body == b"<p>internal page</p>"

    def test_an_unreadable_address_is_refused(self, local_url, monkeypatch):
        monkeypatch.setattr(safe_fetch, "_peer_address", lambda resp: None)
        with pytest.raises(safe_fetch.UnsafeURL):
            safe_fetch.fetch_text(local_url)
