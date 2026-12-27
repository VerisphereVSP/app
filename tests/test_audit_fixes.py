# app/tests/test_audit_fixes.py — fixes from the December 2026 security review
"""
patch_invite_metered      issuing an invitation answers to the relay's pause and spend breaker, and is rate-limited
patch_fee_collect_once    a relay fee already collected on chain is marked, not collected again
patch_supersede_checked   a supersede record must describe real claims and name the new claim's creator
patch_relay_one_in_flight one relay request per sender at a time
patch_validation_finite   a body carrying NaN / Infinity is refused with 422, not 500
"""
import ast
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import invites  # noqa: E402
from test_invites import chain, db_and_client, issue, permit_for, sponsor_account, ESCROW, NEWBIE, _signed_revoke  # noqa: E402,F401


def _source_of(path: str, *names: str) -> str:
    src = (ROOT / path).read_text(encoding="utf-8")
    tree = ast.parse(src)
    out = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name in names:
            out.append(ast.get_source_segment(src, node))
    assert len(out) == len(names), f"{names} not all found in {path}"
    return "\n\n".join(out)


# ── invitations ─────────────────────────────────────────────────────────

class TestInviteMetered:
    def _issue_raw(self, c, amount="2"):
        return c.post("/api/invites", json={"amount_vsp": amount, "expires_days": 30, "permit": permit_for(amount)})

    def test_issuing_stops_while_the_relay_is_paused_or_over_budget(self, chain, db_and_client, monkeypatch):
        _, c = db_and_client
        def closed():
            raise HTTPException(503, "relay paused")
        monkeypatch.setattr(invites, "relay_gate", closed)
        r = self._issue_raw(c)
        assert r.status_code == 503 and chain.pulls == []                    # refused before any gas is spent
        monkeypatch.setattr(invites, "relay_gate", lambda: None)
        assert self._issue_raw(c).status_code == 200

    def test_people_get_their_vsp_back_even_while_issuing_is_closed(self, chain, db_and_client, monkeypatch):
        _, c = db_and_client
        monkeypatch.setattr(invites, "relay_gate", lambda: None)
        a, b = issue(c, amount="3"), issue(c, amount="4")
        def closed():
            raise HTTPException(503, "relay paused")
        monkeypatch.setattr(invites, "relay_gate", closed)
        assert c.post("/api/invites/revoke", json=_signed_revoke(a["code_hash"])).status_code == 200
        assert c.post("/api/invites/redeem", json={"code": b["code"], "address": NEWBIE}).status_code == 200
        assert len(chain.pays) == 2 and chain.balances[ESCROW] == 0

    def test_one_sponsor_gets_a_few_an_hour(self, chain, db_and_client, monkeypatch):
        S, c = db_and_client
        monkeypatch.setattr(invites, "relay_gate", lambda: None)
        monkeypatch.setattr(invites, "INVITE_MAX_PER_HOUR", 3)
        made = [issue(c, amount="1") for _ in range(3)]
        r = self._issue_raw(c, "1")
        assert r.status_code == 429 and "an hour" in r.json()["detail"] and len(chain.pulls) == 3
        # revoking does not win the allowance back: the loop issue → revoke → issue is what the limit is for
        assert c.post("/api/invites/revoke", json=_signed_revoke(made[0]["code_hash"])).status_code == 200
        assert self._issue_raw(c, "1").status_code == 429
        from sqlalchemy import text
        with S() as db:   # an hour later the count starts again
            db.execute(text("UPDATE invite_code SET created_at = '2020-01-01 00:00:00.000000'")); db.commit()
        assert self._issue_raw(c, "1").status_code == 200

    def test_the_gate_consults_the_pause_and_the_breaker(self, monkeypatch):
        import relay_pause, rate_limit
        calls = []
        monkeypatch.setattr(relay_pause, "refuse_if_paused", lambda: calls.append("pause"))
        monkeypatch.setattr(rate_limit, "check_relay_spend_budget", lambda: calls.append("budget") or True)
        invites.relay_gate()
        assert calls == ["pause", "budget"]
        monkeypatch.setattr(rate_limit, "check_relay_spend_budget", lambda: False)
        with pytest.raises(HTTPException) as e:
            invites.relay_gate()
        assert e.value.status_code == 503

    def test_escrow_gas_is_counted_in_the_breaker(self, monkeypatch):
        import rate_limit
        seen = []
        monkeypatch.setattr(rate_limit, "record_relay_spend", lambda wei: seen.append(wei))
        invites._record_spend({"gasUsed": 50_000, "effectiveGasPrice": 8_000_000_000}, {})
        invites._record_spend({"gasUsed": 60_000}, {"maxFeePerGas": 9_000_000_000})
        assert seen == [50_000 * 8_000_000_000, 60_000 * 9_000_000_000]
        src = (ROOT / "invites.py").read_text(encoding="utf-8")
        assert src.count("_record_spend(receipt, tx)  # patch_invite_metered") == 2      # the pull and the payout
        body = src[src.index("def invites_issue("):src.index("def invites_peek(")]
        assert body.index("relay_gate()") < body.index("escrow_pull(")                   # gate before any transaction


# ── fee collection ───────────────────────────────────────────────────────

class _Db:
    def commit(self): pass
    def rollback(self): pass


def _fee_env(monkeypatch, rows):
    import config, fee_collector as fc
    monkeypatch.setattr(config, "RELAY_FEE_ENABLED", True, raising=False)
    marked, attempts = [], []
    monkeypatch.setattr(fc, "waive_fees_for_failed", lambda db: 0)
    monkeypatch.setattr(fc, "get_fees_due", lambda db, limit, max_attempts: rows)
    monkeypatch.setattr(fc, "mark_fee_collected", lambda db, i, h, amt: marked.append((i, h, amt)) or True)
    monkeypatch.setattr(fc, "mark_fee_attempt", lambda db, i, err, final: attempts.append((i, final)))
    monkeypatch.setattr(fc, "claim_fee", lambda db, i, at_block: True)   # patch_fee_claim_before_send: the row is free
    return fc, marked, attempts


def _row(i=1, attempts=0):
    return SimpleNamespace(id=i, tx_hash="0x" + "aa" * 32, user_address="0x" + "11" * 20, fee_charge_vsp=0.25, fee_attempts=attempts)


class TestFeeCollectedOnce:
    def test_a_fee_already_on_chain_is_marked_and_not_sent_again(self, monkeypatch):
        fc, marked, _ = _fee_env(monkeypatch, [_row()])
        sent = []
        out = fc.collect_due_fees(_Db(), send=lambda u, a: sent.append((u, a)) or "0xnew", find=lambda u, h: "0x" + "cc" * 32)
        assert sent == [] and marked == [(1, "0x" + "cc" * 32, 0.25)] and out["found"] == 1 and out["collected"] == 0

    def test_nothing_on_chain_means_collect_as_before(self, monkeypatch):
        fc, marked, _ = _fee_env(monkeypatch, [_row()])
        sent = []
        out = fc.collect_due_fees(_Db(), send=lambda u, a: sent.append((u, a)) or "0xnew", find=lambda u, h: None)
        assert sent == [("0x" + "11" * 20, 250000000000000000)] and marked == [(1, "0xnew", 0.25)] and out["collected"] == 1

    def test_a_retry_is_not_sent_blind_when_the_chain_cannot_be_asked(self, monkeypatch):
        def down(u, h):
            raise RuntimeError("rpc down")
        fc, marked, attempts = _fee_env(monkeypatch, [_row(attempts=1)])
        sent = []
        out = fc.collect_due_fees(_Db(), send=lambda u, a: sent.append(1) or "0xnew", find=down)
        assert sent == [] and marked == [] and attempts == [] and out["retried"] == 1
        # a first attempt has no earlier send to fear: it goes ahead
        fc, marked, _ = _fee_env(monkeypatch, [_row(attempts=0)])
        out = fc.collect_due_fees(_Db(), send=lambda u, a: sent.append(1) or "0xnew", find=down)
        assert sent == [1] and out["collected"] == 1

    def test_the_lookup_asks_for_this_user_and_this_action(self, monkeypatch):
        import config, fee_collector as fc
        monkeypatch.setattr(config, "FEE_COLLECTOR_ADDRESS", "0x" + "fc" * 20, raising=False)
        asked = {}
        class Eth:
            block_number = 10_000
            def get_logs(self, f):
                asked.update(f); return [{"transactionHash": bytes.fromhex("dd" * 32)}]
        w3 = SimpleNamespace(eth=Eth())
        user, action = "0x" + "11" * 20, "0x" + "aa" * 32
        assert fc.find_collected(user, action, wallet=(w3, None, None, None)) == "0x" + "dd" * 32
        assert asked["fromBlock"] == 10_000 - fc.COLLECTED_LOOKBACK_BLOCKS and asked["toBlock"] == 10_000
        assert asked["topics"] == [fc.FEE_COLLECTED_TOPIC, "0x" + "00" * 12 + "11" * 20, "0x" + "aa" * 32]
        assert fc.FEE_COLLECTED_TOPIC.startswith("0x") and len(fc.FEE_COLLECTED_TOPIC) == 66
        Eth.get_logs = lambda self, f: []
        assert fc.find_collected(user, action, wallet=(w3, None, None, None)) is None
        monkeypatch.setattr(config, "FEE_COLLECTOR_ADDRESS", "", raising=False)
        assert fc.find_collected(user, action, wallet=(w3, None, None, None)) is None     # legacy route leaves no record


# ── supersede records ─────────────────────────────────────────────────────

@pytest.fixture
def supersede_client(monkeypatch):
    import supersedes
    from chain import chain_db
    from db import get_db
    posts = {1: {"content_type": 0, "creator": "0xAAAA"}, 2: {"content_type": 0, "creator": "0xBbBb"}, 3: {"content_type": 1, "creator": "0xbbbb"}}
    monkeypatch.setattr(chain_db, "get_post_info", lambda db, pid: posts.get(pid))
    monkeypatch.setattr(supersedes, "INDEX_WAIT_SEC", 0)
    recorded = []
    monkeypatch.setattr(supersedes, "record_supersede", lambda db, o, n, by: recorded.append((o, n, by)) or 7)
    app = FastAPI(); app.include_router(supersedes.router)
    app.dependency_overrides[get_db] = lambda: None
    return TestClient(app), recorded


class TestSupersedeChecked:
    def test_recorded_only_for_real_claims_and_the_new_claims_creator(self, supersede_client):
        c, recorded = supersede_client
        ok = c.post("/api/supersede", json={"old_post_id": 1, "new_post_id": 2, "created_by": "0xbbbb"})
        assert ok.status_code == 200 and ok.json() == {"supersede_id": 7, "ok": True} and recorded == [(1, 2, "0xbbbb")]
        assert c.post("/api/supersede", json={"old_post_id": 1, "new_post_id": 2, "created_by": "0xcccc"}).status_code == 403
        assert c.post("/api/supersede", json={"old_post_id": 1, "new_post_id": 99, "created_by": "0xbbbb"}).status_code == 404
        assert c.post("/api/supersede", json={"old_post_id": 99, "new_post_id": 2, "created_by": "0xbbbb"}).status_code == 404
        assert c.post("/api/supersede", json={"old_post_id": 1, "new_post_id": 3, "created_by": "0xbbbb"}).status_code == 404   # a link, not a claim
        assert c.post("/api/supersede", json={"old_post_id": 2, "new_post_id": 2, "created_by": "0xbbbb"}).status_code == 400
        assert len(recorded) == 1

    def test_a_just_created_claim_is_waited_for(self, supersede_client, monkeypatch):
        c, recorded = supersede_client
        from chain import chain_db
        calls = {"n": 0}
        def late(db, pid):
            if pid == 1:
                return {"content_type": 0, "creator": "0xaaaa"}
            calls["n"] += 1
            return {"content_type": 0, "creator": "0xbbbb"} if calls["n"] >= 3 else None     # indexed on the third look
        monkeypatch.setattr(chain_db, "get_post_info", late)
        assert c.post("/api/supersede", json={"old_post_id": 1, "new_post_id": 5, "created_by": "0xbbbb"}).status_code == 200
        assert recorded == [(1, 5, "0xbbbb")]

    def test_unsigned_responses_are_closed(self, supersede_client):
        c, _ = supersede_client
        r = c.post("/api/supersedes/respond", json={"supersede_id": 7, "user_address": "0xaaaa", "response": "accept"})
        assert r.status_code == 410


# ── relay: one in flight ────────────────────────────────────────────────────

class TestOneInFlight:
    def test_a_second_request_from_the_same_sender_waits(self):
        ns = {"_in_flight": set(), "_in_flight_lock": __import__("threading").Lock()}
        exec(_source_of("relay.py", "_enter_flight", "_leave_flight"), ns)
        assert ns["_enter_flight"]("0xAbC") is True
        assert ns["_enter_flight"]("0xabc") is False          # same wallet, any case
        assert ns["_enter_flight"]("0xdef") is True           # another wallet is unaffected
        ns["_leave_flight"]("0xABC")
        assert ns["_enter_flight"]("0xabc") is True

    def test_the_handler_releases_the_sender_whatever_happens(self):
        # patch_relay_limit_keys: the lock is taken by _admit_sender once the signature has verified, and
        # _relay_async_sync releases whatever was taken (tests/test_audit_pass2.py exercises the behaviour)
        src = (ROOT / "relay.py").read_text(encoding="utf-8")
        wrapper = src[src.index("def _relay_async_sync("):src.index("def _relay_verified_flow(")]
        assert "finally:\n        for sender in held:\n            _leave_flight(sender)" in wrapper
        flow = src[src.index("def _relay_verified_flow("):]
        assert flow.index("fwd.functions.verify(request_data).call()") < flow.index("_admit_sender(req.from_, held)") < flow.index("_permits_to_send(body, calldata_hex)")  # patch_relay_permit_means: permits go through one chooser
        handler = src[src.index("async def relay_async("):src.index("def _admit_sender(")]
        assert "_enter_flight" not in handler                                           # nothing is held on an unverified name


# ── validation errors with NaN / Infinity ────────────────────────────────────────────

class TestValidationFinite:
    def _handler_app(self):
        from pydantic import BaseModel, Field
        from fastapi import Request
        from fastapi.exceptions import RequestValidationError
        from fastapi.responses import JSONResponse
        from fastapi.encoders import jsonable_encoder
        ns = {}
        exec(_source_of("main.py", "finite_json"), ns)
        finite_json = ns["finite_json"]

        class Body(BaseModel):
            signature: str
            fee_quote_vsp: float | None = Field(default=None, ge=0, allow_inf_nan=False)

        app = FastAPI()

        @app.exception_handler(RequestValidationError)
        async def h(request: Request, exc: RequestValidationError):
            return JSONResponse(status_code=422, content={"detail": finite_json(jsonable_encoder(exc.errors()))})

        @app.post("/x")
        def x(body: Body):
            return {"ok": True}

        return TestClient(app, raise_server_exceptions=False), finite_json

    def test_nan_and_infinity_are_refused_with_422(self):
        c, _ = self._handler_app()
        for raw in ('{"fee_quote_vsp": NaN}', '{"fee_quote_vsp": Infinity}', '{"fee_quote_vsp": -Infinity}',
                    '{"signature": "0x", "fee_quote_vsp": NaN}'):
            r = c.post("/x", content=raw, headers={"Content-Type": "application/json"})
            assert r.status_code == 422, (raw, r.status_code)
            assert any(e["loc"][-1] == "fee_quote_vsp" for e in r.json()["detail"])
        assert c.post("/x", json={"signature": "0x", "fee_quote_vsp": 1.5}).status_code == 200

    def test_finite_json(self):
        _, f = self._handler_app()
        assert f({"a": [1.5, float("nan"), {"b": float("-inf")}], "c": "x", "d": (float("inf"),)}) == \
            {"a": [1.5, "nan", {"b": "-inf"}], "c": "x", "d": ["inf"]}

    def test_main_registers_the_handler(self):
        src = (ROOT / "main.py").read_text(encoding="utf-8")
        assert "@app.exception_handler(_RVE)" in src and "finite_json(_jsonable(exc.errors()))" in src
