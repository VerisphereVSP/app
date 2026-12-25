# app/tests/test_reports_2026_12_22_23.py
"""
The fixes for the reports of 22 and 23 December 2026 that are not in the invite or keeper-budget suites:

  patch_keeper_repair_limits   which links an on-demand repair settles, and when it may send
  patch_ranked_order_watch     the keeper says so when a side holds as many stakers as the contract ranks
  patch_safe_fetch_pinned      the link fetcher connects to the addresses it examined, and to no others
  patch_hide_any_case          a hidden claim's text is removed in any letter case, and cannot be searched for
  patch_relay_known_actions    permits are paid for only with a known action; a duplicate claim costs nothing
"""
import http.server
import json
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

import claim_hide  # noqa: E402
import relay_permits as rp  # noqa: E402
import safe_fetch  # noqa: E402
import settle_keeper as stk  # noqa: E402


# ── patch_keeper_repair_limits ──────────────────────────────────────────────────────────────────────────────────
class TestRepairSelection:
    def test_only_staked_links_from_staked_parents(self):
        rows = [(5, 10, 2.0, 9.0), (6, 11, 0.0, 9.0), (7, 12, 3.0, 0.0), (8, 13, 1.0, 4.0)]
        assert stk.repair_selection(rows, 16) == ([5, 8, 10, 13], 0)

    def test_the_largest_links_are_kept_and_the_rest_counted(self):
        rows = [(100 + i, 200 + i, float(i + 1), 5.0) for i in range(10)]
        hop, left = stk.repair_selection(rows, 3)
        assert hop == [107, 108, 109, 207, 208, 209] and left == 7

    def test_a_parent_shared_by_two_links_is_settled_once(self):
        assert stk.repair_selection([(5, 10, 1.0, 9.0), (5, 11, 2.0, 9.0)], 16) == ([5, 10, 11], 0)

    def test_nothing_staked_means_the_post_alone(self):
        class DB:
            def execute(self, _sql, params=None):
                import types
                return types.SimpleNamespace(fetchall=lambda: [])
        assert stk.repair_hop(DB(), 3) == ([3], 0)

    def test_the_query_never_reads_more_than_a_few_times_the_limit(self):
        seen = {}

        class DB:
            def execute(self, sql, params=None):
                import types
                seen.update(params, sql=str(sql))
                return types.SimpleNamespace(fetchall=lambda: [])
        stk.repair_hop(DB(), 3, limit=16)
        assert seen["n"] == 64 and "LIMIT :n" in seen["sql"] and "> 0" in seen["sql"]


class TestRepairAllowance:
    def test_the_avax_ceiling(self):
        assert stk.repair_may_send(0, 10, 50, 0, 60)
        assert stk.repair_may_send(40, 10, 50, 0, 60)
        assert not stk.repair_may_send(41, 10, 50, 0, 60)

    def test_the_count_ceiling_holds_when_cost_reads_as_zero(self):
        assert stk.repair_may_send(0, 0, 50, 59, 60)
        assert not stk.repair_may_send(0, 0, 50, 60, 60)

    def test_zero_switches_a_ceiling_off(self):
        assert stk.repair_may_send(10**30, 10**30, 0, 0, 60)
        assert stk.repair_may_send(0, 0, 50, 10**6, 0)

    def test_the_defaults_are_small(self):
        assert 0 < stk.REPAIR_BUDGET_WEI <= 10**17 and 0 < stk.REPAIR_MAX_SENDS_PER_DAY <= 200 and 0 < stk.REPAIR_MAX_EDGES <= 64

    def test_the_repair_asks_before_every_send(self):
        src = (ROOT / "settle_keeper.py").read_text(encoding="utf-8")
        body = src[src.index("def repair_async("):src.index("def _alert(")]
        assert "one_hop(db, post_id)" not in body
        assert body.index("repair_hop(db, post_id)") < body.index("repair_may_send(") < body.index("sign_and_send(tx)")


# ── patch_ranked_order_watch ────────────────────────────────────────────────────────────────────────────────────
def test_a_side_is_crowded_at_the_number_the_contract_ranks():
    rows = [(7, 0, 99), (7, 1, 100), (9, 0, 250)]
    assert stk.crowded_sides(rows, 100) == [(7, 1, 100), (9, 0, 250)]
    assert stk.crowded_sides([], 100) == []


def test_the_watch_never_raises():
    def broken():
        raise RuntimeError("no database")
    stk._watch_ranked_order(broken, 1)


# ── patch_safe_fetch_pinned ─────────────────────────────────────────────────────────────────────────────────────
class TestPinnedConnection:
    @pytest.fixture
    def inside(self):
        hits = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                self.send_response(200); self.send_header("Content-Type", "text/plain"); self.end_headers()
                self.wfile.write(b"inside")

            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        yield srv.server_address[1], hits
        srv.shutdown()

    def test_a_pinned_name_does_not_reach_the_resolver(self, monkeypatch):
        calls = []
        monkeypatch.setattr(safe_fetch, "_real_getaddrinfo",
                            lambda host, port, *a, **k: calls.append(host) or [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))])
        safe_fetch._install_pin()
        with safe_fetch._pinned("Rebind.Test.", [(socket.AF_INET, "93.184.216.34")]):
            assert socket.getaddrinfo("rebind.test", 80, 0, socket.SOCK_STREAM)[0][4] == ("93.184.216.34", 80)
            assert calls == []
            assert socket.getaddrinfo("other.test", 80)[0][4][0] == "127.0.0.1"      # other names are untouched
        assert socket.getaddrinfo("rebind.test", 80)[0][4][0] == "127.0.0.1"          # and the pin ends with the block

    def test_the_pin_belongs_to_the_thread_that_set_it(self, monkeypatch):
        monkeypatch.setattr(safe_fetch, "_real_getaddrinfo",
                            lambda host, port, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))])
        safe_fetch._install_pin()
        seen = []
        with safe_fetch._pinned("rebind.test", [(socket.AF_INET, "93.184.216.34")]):
            t = threading.Thread(target=lambda: seen.append(socket.getaddrinfo("rebind.test", 80)[0][4][0]))
            t.start(); t.join()
        assert seen == ["127.0.0.1"]

    def test_a_name_that_rebinds_to_an_inside_address_gets_no_request(self, inside, monkeypatch):
        port, hits = inside
        n = {"k": 0}

        def rebinding(host, port_, *a, **k):          # a public answer when examined, loopback at every later lookup
            n["k"] += 1
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.9" if n["k"] == 1 else "127.0.0.1", port_))]
        monkeypatch.setattr(safe_fetch, "_real_getaddrinfo", rebinding)
        safe_fetch._install_pin()
        real_check = safe_fetch._check_ip
        monkeypatch.setattr(safe_fetch, "_check_ip", lambda a: None if a == "203.0.113.9" else real_check(a))
        with pytest.raises(Exception):
            safe_fetch.fetch_text(f"http://rebind.test:{port}/admin?do=1", timeout=2)
        assert hits == [] and n["k"] == 1              # one lookup, and nothing delivered inside

    def test_an_ordinary_fetch_still_works_through_the_pin(self, inside, monkeypatch):
        port, hits = inside
        monkeypatch.setattr(safe_fetch, "_real_getaddrinfo",
                            lambda host, port_, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port_))])
        safe_fetch._install_pin()
        monkeypatch.setattr(safe_fetch, "_check_ip", lambda a: None)       # let the local stand-in count as public
        url, body = safe_fetch.fetch_text(f"http://site.test:{port}/page")
        assert body == b"inside" and hits == ["/page"]

    def test_validate_url_keeps_its_rules(self):
        for bad in ("ftp://example.com/", "http://localhost/", "http://127.0.0.1/", "http://user:pw@example.com/",
                    "http://metadata.google.internal/", "http://169.254.169.254/"):
            with pytest.raises(safe_fetch.UnsafeURL):
                safe_fetch.validate_url(bad)


# ── patch_hide_any_case ─────────────────────────────────────────────────────────────────────────────────────────
HIDDEN = "Jane Roe of 12 Elm Street Stole The Église Funds"
PH = claim_hide.HIDDEN_PLACEHOLDER


class TestHiddenInAnyCase:
    def out(self, obj, **kw):
        return json.loads(claim_hide.scrub(json.dumps(obj, **kw).encode("utf-8"), (HIDDEN,)))

    def test_the_lowercased_key_is_removed(self):
        got = self.out({"results": [{"key": HIDDEN.lower(), "title": HIDDEN, "source": "claim"}]}, ensure_ascii=False)
        assert got == {"results": [{"key": PH, "title": PH, "source": "claim"}]}

    def test_any_mix_of_case(self):
        mixed = "".join(c.upper() if i % 2 else c.lower() for i, c in enumerate(HIDDEN))
        assert self.out({"a": HIDDEN.upper(), "b": mixed}, ensure_ascii=False) == {"a": PH, "b": PH}

    def test_escaped_json_and_a_cut_off_copy(self):
        assert self.out({"k": HIDDEN.lower()}) == {"k": PH}
        assert self.out({"s": HIDDEN.lower()[:30] + "\u2026"}, ensure_ascii=False) == {"s": PH}

    def test_other_text_is_untouched(self):
        body = json.dumps({"a": "Jane went home", "b": "the église is old"}, ensure_ascii=False).encode()
        assert claim_hide.scrub(body, (HIDDEN,)) == body

    def test_a_short_hidden_text_is_still_replaced_only_as_a_whole_value(self):
        got = json.loads(claim_hide.scrub(json.dumps({"t": "too bad", "n": "Too Bad to judge"}).encode(), ("Too bad",)))
        assert got == {"t": PH, "n": "Too Bad to judge"}

    @pytest.fixture
    def db(self):
        eng = create_engine("sqlite://", future=True, connect_args={"check_same_thread": False}, poolclass=StaticPool)
        with eng.begin() as c:
            c.execute(text("CREATE TABLE chain_claim_text (post_id INTEGER PRIMARY KEY, claim_text TEXT, admin_hidden BOOLEAN DEFAULT 0, "
                           "admin_hidden_reason TEXT, admin_hidden_at TEXT)"))
            c.execute(text("CREATE TABLE claim (claim_text TEXT, post_id INTEGER)"))
            c.execute(text("CREATE TABLE topic_article (topic_key TEXT, title TEXT, updated_at TEXT)"))
            c.execute(text("INSERT INTO chain_claim_text (post_id, claim_text, admin_hidden) VALUES (1, :t, 1), (2, 'The sky is blue', 0)"), {"t": HIDDEN})
            c.execute(text("INSERT INTO claim (claim_text, post_id) VALUES (:t, 1), ('The sky is blue', 2)"), {"t": HIDDEN})
        claim_hide.invalidate()
        claim_hide._cache = (0.0, frozenset()); claim_hide._text_cache = (0.0, ())
        s = sessionmaker(bind=eng, future=True)()
        yield s
        s.close()
        claim_hide._cache = (0.0, frozenset()); claim_hide._text_cache = (0.0, ())

    def test_visible_drops_hidden_rows(self, db):
        rows = [(1, HIDDEN), (2, "The sky is blue"), (None, "no id")]
        assert claim_hide.visible(db, rows) == [(2, "The sky is blue"), (None, "no id")]
        assert claim_hide.visible(db, [{"post_id": 1}, {"post_id": 2}], key=lambda r: r["post_id"]) == [{"post_id": 2}]

    def test_is_hidden_text_ignores_case_and_spacing(self, db):
        assert claim_hide.is_hidden_text(db, "  jane roe of 12 elm street   stole the église funds ")
        assert not claim_hide.is_hidden_text(db, "The sky is blue")

    def test_the_typeahead_does_not_offer_a_hidden_claim(self, db, monkeypatch):
        from articles import article_store
        got = article_store.disambiguate(db, "jane")
        assert got == []
        assert [r["title"] for r in article_store.disambiguate(db, "sky")] == ["The sky is blue"]

    def test_the_places_that_search_text_leave_hidden_claims_out(self):
        for name, marks in (("claim_locate.py", 2), ("semantic_dedup.py", 2)):
            assert (ROOT / name).read_text(encoding="utf-8").count("claim_hide.visible(db, rows)") == marks, name
        views = (ROOT / "claim_views.py").read_text(encoding="utf-8")
        assert 'p["post_id"] not in _hidden and ql in p["text"].lower()' in views


# ── patch_relay_known_actions ───────────────────────────────────────────────────────────────────────────────────
V = 10 ** 18


class TestPermitsOnlyWithAKnownAction:
    def test_an_unknown_function_gets_no_permit_whatever_the_wallet_holds(self):
        assert rp.permit_refusal("deadbeef", 1000 * V, 0, 0)
        assert rp.permit_refusal("", 1000 * V, 5 * V, 0)

    def test_the_known_actions(self):
        assert rp.permit_refusal(rp.SEL_CREATE_CLAIM, 2 * V, 0, 1 * V) is None
        assert rp.permit_refusal(rp.SEL_CREATE_LINK, 2 * V, 0, 1 * V) is None
        assert rp.permit_refusal(rp.SEL_STAKE, 5 * V, 0, 5 * V) is None
        assert rp.permit_refusal(rp.SEL_SET_STAKE, 5 * V, 2 * V, 3 * V) is None
        assert rp.permit_refusal(rp.SEL_SET_STAKE, 0, 2 * V, 0) is None          # a full exit with a fee permit
        assert rp.permit_refusal(rp.SEL_WITHDRAW, 0, 2 * V, 0) is None

    def test_dust_is_not_means(self):
        assert rp.permit_refusal(rp.SEL_STAKE, 1, 0, 5 * V)                       # holds 1 wei, the action takes 5 VSP
        assert rp.permit_refusal(rp.SEL_WITHDRAW, 1, 0, 0)                        # nothing staked to withdraw
        assert rp.permit_refusal(rp.SEL_SET_STAKE, 0, 0, 0)

    def test_the_relay_applies_it_and_answers_a_duplicate_before_it_pays(self):
        src = (ROOT / "relay.py").read_text(encoding="utf-8")
        chooser = src[src.index("def _permits_to_send("):src.index("def _permit_gas_units(")]
        assert "relay_permits.permit_refusal(" in chooser
        flow = src[src.index("_moderate_claim(calldata_hex)  # Content moderation gate"):]
        assert flow.index("dup = _check_duplicate_claim(") < flow.index("for _name, _permit in _permits_to_send(body, calldata_hex):")
        assert src.count("dup = _check_duplicate_claim(") == 1


# ── reports of 2026-12-25 ───────────────────────────────────────────────────────────────────────────────────────
class TestSelectorCase:
    """patch_relay_selector_case: the duplicate check was skipped for a createClaim written with an uppercase selector."""

    def test_the_calldata_is_lowercased_once_where_it_enters_the_flow(self):
        src = (ROOT / "relay.py").read_text(encoding="utf-8")
        assert 'calldata_hex = req.data.removeprefix("0x").removeprefix("0X").lower()' in src
        assert 'calldata_hex = calldata.removeprefix("0x").lower()' in src
        import re
        for m in re.finditer(r"calldata_hex\[:8\][^\n]*", src):          # no comparison is left to the sender's spelling
            line = m.group(0)
            assert ".lower()" in line or "==" not in line and "!=" not in line, line

    def test_the_pure_rules_already_ignore_case(self):
        up = rp.SEL_CREATE_CLAIM.upper() + "00" * 32
        assert rp.selector_of(up) == rp.SEL_CREATE_CLAIM
        assert rp.permit_refusal(rp.selector_of(up), 2 * V, 0, 1 * V) is None

    def test_the_type_label_ignores_case(self):
        src = (ROOT / "relay.py").read_text(encoding="utf-8")
        assert "sel = calldata_hex[:8].lower()" in src[src.index("def _detect_tx_type("):src.index("def _detect_tx_type(") + 400]


class TestClaimLengthBeforeModeration:
    """patch_claim_length_before_moderation"""

    def test_the_limit_is_the_registrys_and_is_in_bytes(self):
        assert rp.MAX_CLAIM_BYTES == 1000
        assert not rp.claim_too_long("x" * 1000) and rp.claim_too_long("x" * 1001)
        assert rp.claim_too_long("\u00e9" * 501) and not rp.claim_too_long("\u00e9" * 500)   # two bytes each
        assert not rp.claim_too_long("")

    def test_an_oversized_claim_is_refused_before_the_provider_is_called(self):
        src = (ROOT / "relay.py").read_text(encoding="utf-8")
        body = src[src.index("def _moderate_claim("):src.index('@router.get("/api/relay/nonce/{address}")')]
        assert body.index("relay_permits.claim_too_long(claim_text)") < body.index("check_content(claim_text)")
        assert "raise HTTPException(400, f\"Claim text is longer than" in body

    def test_the_request_model_limits_calldata(self):
        src = (ROOT / "relay.py").read_text(encoding="utf-8")
        model = src[src.index("class ForwardRequestPayload(BaseModel):"):src.index("class ForwardRequestPayload(BaseModel):") + 500]
        assert 'data: str = Field(max_length=int(os.getenv("RELAY_MAX_DATA_CHARS", "16384")))' in model

    def test_a_rejected_request_does_not_count_toward_the_breaker(self, monkeypatch):
        import moderation as m
        import llm_provider

        class Rejected(Exception):
            status_code = 400

        def too_long(**kw):
            raise Rejected("context_length_exceeded: this model's maximum context length is 128000 tokens")
        monkeypatch.setattr(llm_provider, "complete", too_long)
        monkeypatch.setattr(m, "_circuit_failures", [])
        monkeypatch.setattr(m, "_circuit_open", False)
        for _ in range(8):
            r = m.check_content("an ordinary sentence that passes the keyword filter")
            assert r.unavailable and not r.allowed                             # still fails closed for this text
        assert m._circuit_failures == [] and m._circuit_open is False          # and the breaker has not moved

    def test_a_provider_that_is_down_still_counts(self, monkeypatch):
        import moderation as m
        import llm_provider

        def down(**kw):
            raise TimeoutError("timed out")
        monkeypatch.setattr(llm_provider, "complete", down)
        monkeypatch.setattr(m, "_circuit_failures", [])
        monkeypatch.setattr(m, "_circuit_open", False)
        for _ in range(m._CIRCUIT_BREAKER_THRESHOLD):
            m.check_content("an ordinary sentence that passes the keyword filter")
        assert m._circuit_open is True
        monkeypatch.setattr(m, "_circuit_open", False)

    def test_which_failures_say_the_provider_is_down(self):
        import moderation as m

        class E(Exception):
            def __init__(self, msg, code=None):
                super().__init__(msg); self.status_code = code
        assert m.provider_is_down(TimeoutError("timed out")) and m.provider_is_down(E("overloaded", 529))
        assert m.provider_is_down(E("rate limited", 429)) and m.provider_is_down(E("bad gateway", 502))
        assert not m.provider_is_down(E("bad request", 400)) and not m.provider_is_down(E("payload too large", 413))
        assert not m.provider_is_down(E("prompt is too long: 250000 tokens > 200000 maximum"))

    def test_moderation_itself_refuses_very_long_text_without_a_call(self, monkeypatch):
        import moderation as m
        import llm_provider
        monkeypatch.setattr(llm_provider, "complete", lambda **kw: (_ for _ in ()).throw(AssertionError("called")))
        r = m.check_content("word " * 2000)
        assert not r.allowed and not r.unavailable


class TestSweepOffTheLoop:
    """patch_invite_sweep_off_loop"""

    def test_the_api_process_runs_the_sweep_on_a_thread(self):
        src = (ROOT / "main.py").read_text(encoding="utf-8")
        body = src[src.index("async def _invite_expiry_sweep():"):src.index("_aio.create_task(_invite_expiry_sweep())")]
        assert "await _aio.to_thread(sweep_once)" in body
        assert "expire_due(" not in body and "reconcile_stranded(" not in body

    def test_the_loop_stays_responsive_while_a_sweep_blocks(self):
        import asyncio
        import time

        def slow_sweep():
            time.sleep(0.5)

        async def run():
            beats, stop = [], False

            async def heartbeat():
                while not stop:
                    beats.append(time.monotonic()); await asyncio.sleep(0.01)
            task = asyncio.create_task(heartbeat())
            await asyncio.sleep(0.03)
            await asyncio.to_thread(slow_sweep)
            stop = True; task.cancel()
            return max(b - a for a, b in zip(beats, beats[1:]))
        assert asyncio.run(run()) < 0.2

    def test_only_due_rows_are_read_and_no_more_than_the_limit(self):
        src = (ROOT / "invites.py").read_text(encoding="utf-8")
        body = src[src.index("def expire_due("):src.index("def sweep_once(")]
        assert "status = 'open' AND expires_at <= :now" in body and "LIMIT :n" in body
        assert "SELECT * FROM invite_code WHERE status = 'open'\")" not in body


def test_the_locate_log_carries_counts_and_no_page_title():
    """patch_locate_log_no_title"""
    src = (ROOT / "claim_locate.py").read_text(encoding="utf-8")
    call = src[src.index('        "locate: %d sentences -> %d candidates'):]
    call = call[:call.index("    )")]
    assert "title" not in call and "url" not in call
    assert "\"locate: '%s'" not in src
