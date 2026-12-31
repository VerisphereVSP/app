# app/tests/test_reports_2026_12_25_27.py
"""
The fixes for the reports of 25 and 27 December 2026 that are not in the fee or invite suites:

  patch_safe_fetch_pin_idn     the fetcher's pin covers a name in every form it can be looked up by
  patch_locate_phrase_cap      the locate endpoint cuts its phrase list before anything reads it
  patch_limiter_lock           the rate limiter does not admit past its limit when threads race
  patch_user_stakes_cap        /api/user-stakes: a bounded list, one query
  patch_body_limit             no request body larger than the ceiling is read
  patch_permit_target          a permit only with an action aimed at the contract that has it
  patch_repair_window          links from unstaked parents cannot fill the repair's fetch window
  patch_indexer_savepoints     a best-effort write that fails undoes itself and nothing else
"""
import socket
import sys
import threading
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import relay_permits as rp  # noqa: E402
import safe_fetch  # noqa: E402


# ── patch_safe_fetch_pin_idn ────────────────────────────────────────────────────────────────────────────────────
class TestPinCoversEncodedNames:
    def test_every_form_of_the_name(self):
        forms = safe_fetch._host_forms("Bücher.Example.")
        assert forms[0] == "bücher.example" and "xn--bcher-kva.example" in forms
        assert safe_fetch._host_forms("plain.example") == ["plain.example"]

    def test_the_two_idna_rules_can_differ_and_both_are_pinned(self):
        forms = safe_fetch._host_forms("straße.example")
        assert "strasse.example" in forms and "xn--strae-oqa.example" in forms     # IDNA 2003 and IDNA 2008

    def test_a_lookup_by_the_encoded_form_gets_the_examined_address(self, monkeypatch):
        calls = []
        monkeypatch.setattr(safe_fetch, "_real_getaddrinfo",
                            lambda host, port, *a, **k: calls.append(host) or [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))])
        safe_fetch._install_pin()
        with safe_fetch._pinned("bücher.example", [(socket.AF_INET, "93.184.216.34")]):
            for asked in ("xn--bcher-kva.example", "XN--BCHER-KVA.example.", "bücher.example"):
                assert socket.getaddrinfo(asked, 80, 0, socket.SOCK_STREAM)[0][4][0] == "93.184.216.34", asked
            assert calls == []
        assert socket.getaddrinfo("xn--bcher-kva.example", 80)[0][4][0] == "127.0.0.1"   # gone with the block

    def test_what_the_http_library_asks_for_is_one_of_the_pinned_forms(self):
        from urllib3.util.url import parse_url
        asked = parse_url("http://bücher.example/").host
        assert asked.lower() in safe_fetch._host_forms("bücher.example")

    def test_a_rebinding_idn_name_gets_no_request(self, monkeypatch):
        import http.server
        hits = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path); self.send_response(200); self.end_headers(); self.wfile.write(b"inside")

            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            n = {"k": 0}

            def rebinding(host, port_, *a, **k):
                n["k"] += 1
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.9" if n["k"] == 1 else "127.0.0.1", port_))]
            monkeypatch.setattr(safe_fetch, "_real_getaddrinfo", rebinding)
            safe_fetch._install_pin()
            real_check = safe_fetch._check_ip
            monkeypatch.setattr(safe_fetch, "_check_ip", lambda a: None if a == "203.0.113.9" else real_check(a))
            with pytest.raises(Exception):
                safe_fetch.fetch_text(f"http://bücher.example:{srv.server_address[1]}/admin?do=1", timeout=2)
            assert hits == [] and n["k"] == 1
        finally:
            srv.shutdown()


# ── patch_locate_phrase_cap ─────────────────────────────────────────────────────────────────────────────────────
class TestLocatePhraseCap:
    def test_the_list_is_cut_before_anything_reads_it(self):
        src = (ROOT / "claim_locate.py").read_text(encoding="utf-8")
        body = src[src.index('raw_phrases = body.get("phrases") or []'):]
        cut = body.index("raw_phrases = [p[:MAX_PHRASE_CHARS] for p in raw_phrases[:MAX_RAW_PHRASES] if isinstance(p, str)]")
        assert cut < body.index("page_anchors(") and cut < body.index("_candidate_claims(")
        import claim_locate
        assert 0 < claim_locate.MAX_RAW_PHRASES <= 2000 and 0 < claim_locate.MAX_PHRASE_CHARS <= 500

    def test_a_flood_of_phrases_that_never_qualify_costs_little(self):
        import time
        import claim_locate
        flood = ["zz"] * 200_000                                             # too short to be an anchor: scanned in full before
        cut = [p[:claim_locate.MAX_PHRASE_CHARS] for p in flood[:claim_locate.MAX_RAW_PHRASES] if isinstance(p, str)]
        t = time.perf_counter()
        claim_locate.page_anchors("A Title", cut)
        assert len(cut) == claim_locate.MAX_RAW_PHRASES and time.perf_counter() - t < 0.05


# ── patch_limiter_lock ──────────────────────────────────────────────────────────────────────────────────────────
class TestLimiterUnderThreads:

    def test_the_last_unit_is_admitted_once(self):
        import rate_limit
        for _round in range(30):
            lim = rate_limit.SlidingWindow()
            for _ in range(9):
                assert lim.check_weighted("k", 1, 10, 60)[0]
            admitted, start = [], threading.Barrier(40)

            def go():
                start.wait()
                if lim.check_weighted("k", 1, 10, 60)[0]:
                    admitted.append(1)
            ts = [threading.Thread(target=go) for _ in range(40)]
            for t in ts: t.start()
            for t in ts: t.join()
            assert len(admitted) == 1

    def test_the_plain_counter_too(self):
        import rate_limit
        for _round in range(30):
            lim = rate_limit.SlidingWindow()
            admitted, start = [], threading.Barrier(40)

            def go():
                start.wait()
                if lim.check("k", 5, 60)[0]:
                    admitted.append(1)
            ts = [threading.Thread(target=go) for _ in range(40)]
            for t in ts: t.start()
            for t in ts: t.join()
            assert len(admitted) == 5

    def test_the_three_steps_are_under_one_lock(self):
        src = (ROOT / "rate_limit.py").read_text(encoding="utf-8")
        cls = src[src.index("class SlidingWindow:"):src.index("_limiter = SlidingWindow()")]
        assert cls.count("with self._lock:") == 3 and "threading.RLock()" in cls


# ── patch_user_stakes_cap ───────────────────────────────────────────────────────────────────────────────────────
class TestUserStakes:
    @pytest.fixture
    def db(self):
        eng = create_engine("sqlite://", future=True, connect_args={"check_same_thread": False}, poolclass=StaticPool)
        with eng.begin() as c:
            c.execute(text("CREATE TABLE chain_user_stake (user_address TEXT, post_id INTEGER, side INTEGER, amount REAL)"))
            c.execute(text("INSERT INTO chain_user_stake VALUES ('0xabc', 1, 0, 2.5), ('0xabc', 1, 1, 0.5), ('0xabc', 7, 1, 4.0), ('0xother', 1, 0, 9.0)"))
        s = sessionmaker(bind=eng, future=True)()
        yield s
        s.close()

    def fn(self):
        import ast
        src = (ROOT / "main.py").read_text(encoding="utf-8")
        node = next(n for n in ast.parse(src).body if isinstance(n, ast.FunctionDef) and n.name == "user_stakes_for")
        ns = {}
        exec(ast.get_source_segment(src, node), ns)
        return ns["user_stakes_for"]

    def test_one_query_for_the_whole_list(self, db):
        seen = []
        real = db.execute
        db.execute = lambda *a, **k: seen.append(1) or real(*a, **k)
        got = self.fn()(db, "0xABC", [1, 7, 99, 1])
        assert len(seen) == 1
        assert got == {"1": {"user_support": 2.5, "user_challenge": 0.5}, "7": {"user_support": 0, "user_challenge": 4.0},
                       "99": {"user_support": 0, "user_challenge": 0}}

    def test_the_handler_refuses_a_long_list_before_the_database(self):
        src = (ROOT / "main.py").read_text(encoding="utf-8")
        h = src[src.index("def get_user_stakes_batch("):src.index('@app.get("/api/claims/{post_id}/debug")')]
        assert h.index("if len(post_ids) > USER_STAKES_MAX_POSTS:") < h.index("user_stakes_for(db, user, clean)")
        assert "raise HTTPException(413" in h and "db_user(db, user, pid" not in h


# ── patch_body_limit ────────────────────────────────────────────────────────────────────────────────────────────
class TestBodyLimit:
    @pytest.fixture
    def client(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        import body_limit
        app = FastAPI()

        @app.post("/echo")
        def echo(body: dict):
            return {"n": len(body.get("items", []))}

        @app.get("/ping")
        def ping():
            return {"ok": True}
        app.add_middleware(body_limit.BodyLimitMiddleware, max_bytes=1000)
        return TestClient(app)

    def test_a_small_body_passes_and_a_large_one_is_refused(self, client):
        assert client.post("/echo", json={"items": [1, 2, 3]}).json() == {"n": 3}
        r = client.post("/echo", json={"items": list(range(2000))})
        assert r.status_code == 413 and "larger than 1000 bytes" in r.json()["detail"]
        assert client.get("/ping").json() == {"ok": True}

    def test_a_body_without_a_declared_length_is_cut_off_at_the_limit(self, client):
        def chunks():
            for _ in range(50):
                yield b"x" * 100
        r = client.post("/echo", content=chunks(), headers={"content-type": "application/json"})
        assert r.status_code == 413

    def test_it_is_installed_on_the_api(self):
        src = (ROOT / "main.py").read_text(encoding="utf-8")
        assert "_body_limit.install(app)" in src
        import body_limit
        assert 64 * 1024 <= body_limit.MAX_BODY_BYTES <= 8 * 1024 * 1024


# ── patch_permit_target ─────────────────────────────────────────────────────────────────────────────────────────
def test_a_permit_only_with_an_action_aimed_at_the_contract_that_has_it():
    reg, eng = "0x" + "aa" * 20, "0x" + "BB" * 20
    assert rp.permit_target_ok(rp.SEL_CREATE_CLAIM, reg.upper().replace("0X", "0x"), reg, eng)
    assert rp.permit_target_ok(rp.SEL_CREATE_LINK, reg, reg, eng)
    for sel in (rp.SEL_STAKE, rp.SEL_SET_STAKE, rp.SEL_WITHDRAW):
        assert rp.permit_target_ok(sel, eng.lower(), reg, eng) and not rp.permit_target_ok(sel, reg, reg, eng)
    assert not rp.permit_target_ok(rp.SEL_CREATE_CLAIM, eng, reg, eng)
    assert not rp.permit_target_ok("deadbeef", reg, reg, eng) and not rp.permit_target_ok(rp.SEL_STAKE, eng, reg, "")
    src = (ROOT / "relay.py").read_text(encoding="utf-8")
    chooser = src[src.index("def _permits_to_send("):src.index("def _permit_gas_units(")]
    assert chooser.index("relay_permits.permit_target_ok(") < chooser.index("relay_permits.permit_refusal(")


# ── patch_repair_window ─────────────────────────────────────────────────────────────────────────────────────────
def test_the_repair_query_leaves_out_links_from_unstaked_parents():
    import settle_keeper as stk
    seen = {}

    class DB:
        def execute(self, sql, params=None):
            import types
            seen["sql"] = str(sql)
            return types.SimpleNamespace(fetchall=lambda: [])
    stk.repair_hop(DB(), 3)
    q = seen["sql"]
    assert "COALESCE(pp.support_total, 0) + COALESCE(pp.challenge_total, 0) > 0" in q
    assert q.index("pp.challenge_total, 0) > 0") < q.index("LIMIT :n")


# ── patch_indexer_savepoints ────────────────────────────────────────────────────────────────────────────────────
class TestIndexerSavepoints:
    def test_every_best_effort_write_is_inside_a_savepoint(self):
        src = (ROOT / "chain_indexer.py").read_text(encoding="utf-8")
        assert src.count("with db.begin_nested():") == 9      # 8, and one added on 2026-12-31 (a link has no claim text)
        for fn, marks in (("def _index_user_stake_canonical(", 1), ("def _embed_claim_text(", 2), ("def index_global_stats_canonical(", 3)):
            body = src[src.index(fn):]
            body = body[:body.index("\ndef ", 10)]
            assert body.count("with db.begin_nested():") == marks, fn
        poll = src[src.index("def poll_events_atomic("):src.index("def _derived_state_complete(")]
        assert poll.index("with db.begin_nested():") < poll.index("_record_chain_tx_for_event(db, w3, _ev")

    def test_a_failed_write_in_a_savepoint_leaves_the_rest_of_the_transaction_usable(self):
        eng = create_engine("sqlite://", future=True, connect_args={"check_same_thread": False}, poolclass=StaticPool)
        with eng.begin() as c:
            c.execute(text("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT NOT NULL)"))
        db = sessionmaker(bind=eng, future=True)()
        db.execute(text("INSERT INTO t VALUES (1, 'kept')"))
        try:
            with db.begin_nested():
                db.execute(text("INSERT INTO t VALUES (2, 'undone')"))
                db.execute(text("INSERT INTO t VALUES (3, NULL)"))            # fails
        except Exception:
            pass
        db.execute(text("INSERT INTO t VALUES (4, 'cursor')"))                # the transaction goes on
        db.commit()
        assert [r[0] for r in db.execute(text("SELECT id FROM t ORDER BY id")).all()] == [1, 4]
        db.close()
