# app/tests/test_invites.py — patch_invites
"""
Sponsored invitations against a real (sqlite) session running the migration's DDL (adapted for sqlite types) with the
three chain functions replaced by a fake escrow ledger. No RPC, no KMS, no Postgres.
"""
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import invites  # noqa: E402
from db import get_db  # noqa: E402

ESCROW = "0x000000000000000000000000000000000000e5c0"
SPONSOR_KEY = "0x" + "11" * 32
NEWBIE = "0x00000000000000000000000000000000000000ab"


def sqlite_ddl() -> str:
    raw = (ROOT / "ops" / "compose" / "migrations" / "350_invite_code.sql").read_text() + (ROOT / "ops" / "compose" / "migrations" / "351_invite_code_post.sql").read_text() \
        + (ROOT / "ops" / "compose" / "migrations" / "360_funnel_daily.sql").read_text()  # patch_funnel: the hooks count here
    ddl = "\n".join(l for l in raw.splitlines() if not l.startswith("--")).replace("ADD COLUMN IF NOT EXISTS", "ADD COLUMN")
    ddl = ddl.replace("BIGSERIAL PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT")
    ddl = ddl.replace("TIMESTAMPTZ NOT NULL DEFAULT now()", "TEXT NOT NULL DEFAULT (datetime('now'))")
    ddl = ddl.replace("TIMESTAMPTZ", "TEXT").replace("NUMERIC(78,0)", "TEXT")
    return ddl


class FakeChain:
    """What the escrow wallet and the token would do, as a ledger."""
    def __init__(self):
        self.balances = {}          # address → wei
        self.pulls, self.pays = [], []
        self.fail_pay = False
        self.fail_pull = None
        self.n = 0

    def tx(self):
        self.n += 1
        return "0x" + f"{self.n:064x}"

    def escrow_precheck(self, sponsor, amount_wei, permit):  # patch_invite_row_first: the free checks, by themselves
        from fastapi import HTTPException
        if permit.owner.lower() != sponsor or permit.spender.lower() != ESCROW or int(permit.value) < amount_wei:
            raise HTTPException(400, "bad permit")  # what the real one does via _constrain_permit and the static call

    def escrow_pull(self, sponsor, amount_wei, permit):
        self.escrow_precheck(sponsor, amount_wei, permit)
        if self.fail_pull is not None:
            raise self.fail_pull
        self.pulls.append((sponsor, amount_wei))
        self.balances[ESCROW] = self.balances.get(ESCROW, 0) + amount_wei
        return self.tx()

    def escrow_pay(self, to, amount_wei):
        if self.fail_pay:
            raise RuntimeError("rpc down")
        self.pays.append((to.lower(), amount_wei))
        self.balances[ESCROW] -= amount_wei
        self.balances[to.lower()] = self.balances.get(to.lower(), 0) + amount_wei
        return self.tx()

    def vsp_balance(self, address):
        return self.balances.get(address.lower(), 0)


@pytest.fixture
def chain(monkeypatch):
    c = FakeChain()
    monkeypatch.setattr(invites, "escrow_pull", c.escrow_pull)
    monkeypatch.setattr(invites, "escrow_precheck", c.escrow_precheck)
    monkeypatch.setattr(invites, "escrow_pay", c.escrow_pay)
    monkeypatch.setattr(invites, "vsp_balance", c.vsp_balance)
    monkeypatch.setattr(invites, "escrow_address", lambda: ESCROW)
    monkeypatch.setattr(invites, "_tx_log", lambda *a, **k: None)
    c.balances[sponsor_account().address.lower()] = 1_000 * 10 ** 18  # patch_invite_balance: a funded sponsor by default
    return c


@pytest.fixture
def db_and_client():
    eng = create_engine("sqlite://", future=True, connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with eng.begin() as c:
        for stmt in sqlite_ddl().split(";"):
            if stmt.strip():
                c.execute(text(stmt))
        c.execute(text("CREATE TABLE chain_user_stake (user_address TEXT, post_id INTEGER, side INTEGER, amount REAL)"))
    SessionLocal = sessionmaker(bind=eng, future=True)
    app = FastAPI()
    app.include_router(invites.router)
    def _db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()
    app.dependency_overrides[get_db] = _db
    return SessionLocal, TestClient(app)


def sponsor_account():
    from eth_account import Account
    return Account.from_key(SPONSOR_KEY)


def permit_for(amount_vsp: str, spender=ESCROW):
    acct = sponsor_account()
    return {"token": "0x0000000000000000000000000000000000000001", "owner": acct.address, "spender": spender,
            "value": str(int(float(amount_vsp) * 10 ** 18)), "deadline": int(time.time()) + 3600, "v": 27, "r": "0x" + "00" * 32, "s": "0x" + "00" * 32}


def issue(client, amount="2", days=30, post_id=None):
    r = client.post("/api/invites", json={"amount_vsp": amount, "expires_days": days, "permit": permit_for(amount), "post_id": post_id})
    assert r.status_code == 200, r.text
    return r.json()


class TestCodes:
    def test_format_and_normalisation(self):
        c = invites.new_code()
        assert len(c) == 18 and c.startswith("VSP-") and all(ch in invites._ALPHABET for ch in c.replace("VSP-", "").replace("-", ""))
        assert invites.normalize_code(c.lower().replace("-", " ")) == c
        assert invites.normalize_code(c.replace("VSP-", "")) == c
        for bad in ("VSP-1111-2222-3333", "hello", "", "VSP-ABCD-EFGH"):
            with pytest.raises(Exception):
                invites.normalize_code(bad)
        assert invites.code_hash(c) != invites.code_hash(invites.new_code())


class TestIssue:
    def test_config(self, chain, db_and_client):
        _, c = db_and_client
        d = c.get("/api/invites/config").json()
        assert d["escrow_address"] == ESCROW and d["min_vsp"] == "0.5" and d["max_vsp"] == "100" and d["max_days"] == 365 and d["max_outstanding"] == 100
        assert d["newcomers_only"] is False  # patch_invites_4: the default lets holders redeem

    def test_issue_escrows_and_returns_a_code(self, chain, db_and_client):
        _, c = db_and_client
        d = issue(c, "2.5", 10)
        assert d["code"].startswith("VSP-") and d["amount_vsp"] == "2.5" and d["sponsor"] == sponsor_account().address.lower()
        assert chain.pulls == [(sponsor_account().address.lower(), 2_500_000_000_000_000_000)]
        assert chain.balances[ESCROW] == 2_500_000_000_000_000_000
        exp = datetime.fromisoformat(d["expires_at"].replace("Z", "+00:00"))
        assert timedelta(days=9, hours=23) < exp - datetime.now(timezone.utc) <= timedelta(days=10)
        lst = c.get(f"/api/invites?sponsor={sponsor_account().address}").json()
        assert lst["open"] == 1 and lst["invites"][0]["status"] == "open" and "code" not in lst["invites"][0]
        assert lst["invites"][0]["code_hash"] == d["code_hash"]  # the hash, never the plaintext

    def test_knobs(self, chain, db_and_client, monkeypatch):
        _, c = db_and_client
        assert c.post("/api/invites", json={"amount_vsp": "0.1", "expires_days": 30, "permit": permit_for("0.1")}).status_code == 400
        assert c.post("/api/invites", json={"amount_vsp": "101", "expires_days": 30, "permit": permit_for("101")}).status_code == 400
        assert c.post("/api/invites", json={"amount_vsp": "1", "expires_days": 400, "permit": permit_for("1")}).status_code == 400
        assert c.post("/api/invites", json={"amount_vsp": "abc", "expires_days": 30, "permit": permit_for("1")}).status_code == 400
        monkeypatch.setattr(invites, "INVITE_MAX_OUTSTANDING", 2)
        issue(c); issue(c)
        assert c.post("/api/invites", json={"amount_vsp": "1", "expires_days": 30, "permit": permit_for("1")}).status_code == 429
        assert chain.balances[ESCROW] == 4 * 10 ** 18  # the refused one escrowed nothing

    def test_a_sponsor_short_of_vsp_is_told_before_any_gas_is_spent(self, chain, db_and_client):  # patch_invite_balance
        _, c = db_and_client
        chain.balances[sponsor_account().address.lower()] = 16_040_000_000_000_000_000  # 16.04 VSP
        r = c.post("/api/invites", json={"amount_vsp": "20", "expires_days": 30, "permit": permit_for("20")})
        assert r.status_code == 400 and r.json()["detail"] == "You hold 16.04 VSP; the invitation needs 20"
        assert chain.pulls == []  # no permit, no transfer
        assert issue(c, "16", 30)["amount_vsp"] == "16"  # exactly affordable goes through

    def test_balance_read_failure_refuses_rather_than_burning_gas(self, chain, db_and_client, monkeypatch):  # patch_invite_balance
        _, c = db_and_client
        def down(_a): raise RuntimeError("rpc down")
        monkeypatch.setattr(invites, "vsp_balance", down)
        r = c.post("/api/invites", json={"amount_vsp": "1", "expires_days": 30, "permit": permit_for("1")})
        assert r.status_code == 503 and chain.pulls == []

    def test_permit_must_name_the_escrow(self, chain, db_and_client):
        _, c = db_and_client
        r = c.post("/api/invites", json={"amount_vsp": "1", "expires_days": 30, "permit": permit_for("1", spender="0x00000000000000000000000000000000000000ff")})
        assert r.status_code == 400


class TestRowBeforePull:
    """patch_invite_row_first (report of 2026-12-16): the sponsor's VSP never moves without a row to show for it."""

    def rows(self, db_and_client):
        S, _ = db_and_client
        with S() as db:
            return [dict(r._mapping) for r in db.execute(text("SELECT * FROM invite_code ORDER BY id")).all()]

    def post(self, c, post_id=None, amount="1"):
        return c.post("/api/invites", json={"amount_vsp": amount, "expires_days": 30, "permit": permit_for(amount), "post_id": post_id})

    def test_a_post_id_the_column_cannot_hold_is_refused_before_anything_moves(self, chain, db_and_client):
        _, c = db_and_client
        for bad in (2 ** 63, 2 ** 53 + 1, 0, -1):
            r = self.post(c, post_id=bad)
            assert r.status_code == 400 and r.json()["detail"] == "post_id is not a valid post", (bad, r.text)
        assert chain.pulls == [] and self.rows(db_and_client) == []
        assert self.post(c, post_id=2 ** 53).status_code == 200 and self.post(c, post_id=1).status_code == 200

    def test_valid_post_id(self):
        assert invites.valid_post_id(None) and invites.valid_post_id(1) and invites.valid_post_id(2 ** 53)
        assert not invites.valid_post_id(0) and not invites.valid_post_id(2 ** 53 + 1) and not invites.valid_post_id(True)

    def test_if_the_row_cannot_be_written_nothing_is_pulled(self, chain, db_and_client, monkeypatch):
        _, c = db_and_client
        first = issue(c)
        monkeypatch.setattr(invites, "code_hash", lambda code: first["code_hash"])   # the INSERT will hit UNIQUE
        with pytest.raises(Exception):
            self.post(c)
        assert len(chain.pulls) == 1                                                  # only the first one's
        assert [r["status"] for r in self.rows(db_and_client)] == ["open"]

    def test_the_row_is_open_only_after_the_pull_confirmed(self, chain, db_and_client, monkeypatch):
        _, c = db_and_client
        seen = []
        real = chain.escrow_pull
        def pull(sponsor, amount_wei, permit):
            seen.append([(r["status"], r["escrow_tx"]) for r in self.rows(db_and_client)])
            return real(sponsor, amount_wei, permit)
        monkeypatch.setattr(invites, "escrow_pull", pull)
        d = issue(c)
        assert seen == [[("pending", None)]]                                          # written first, without a hash
        (row,) = self.rows(db_and_client)
        assert row["status"] == "open" and row["escrow_tx"] == d["escrow_tx"]

    def test_a_pull_that_fails_leaves_a_record_that_is_not_an_invitation(self, chain, db_and_client):
        from fastapi import HTTPException
        _, c = db_and_client
        chain.fail_pull = HTTPException(502, "Escrow transfer reverted on-chain")
        assert self.post(c).status_code == 502
        (row,) = self.rows(db_and_client)
        assert row["status"] == "failed" and row["escrow_tx"] is None and row["closed_at"] is not None
        lst = c.get(f"/api/invites?sponsor={sponsor_account().address}").json()
        assert lst["open"] == 0 and lst["invites"] == []                              # not listed
        with db_and_client[0]() as db:
            assert invites.open_count(db, sponsor_account().address.lower()) == 0      # not outstanding
            assert invites.open_total_wei(db) == 0                                    # not owed by the escrow
            assert invites._get_by_hash(db, row["code_hash"]) is None                 # not redeemable or revocable

    def test_an_attempt_that_cost_gas_counts_toward_the_hourly_limit(self, chain, db_and_client, monkeypatch):
        from fastapi import HTTPException
        _, c = db_and_client
        monkeypatch.setattr(invites, "INVITE_MAX_PER_HOUR", 2)
        chain.fail_pull = HTTPException(502, "Escrow transfer reverted on-chain")
        assert self.post(c).status_code == 502 and self.post(c).status_code == 502
        chain.fail_pull = None
        r = self.post(c)
        assert r.status_code == 429 and "an hour" in r.json()["detail"]

    def test_an_attempt_the_owner_never_signed_leaves_no_row(self, chain, db_and_client, monkeypatch):
        _, c = db_and_client
        monkeypatch.setattr(invites, "INVITE_MAX_PER_HOUR", 2)
        bad = {"amount_vsp": "1", "expires_days": 30, "permit": permit_for("1", spender="0x00000000000000000000000000000000000000ff")}
        for _ in range(5):
            assert c.post("/api/invites", json=bad).status_code == 400
        assert self.rows(db_and_client) == []                                         # a stranger cannot use up a sponsor's limit
        assert self.post(c).status_code == 200

    def test_a_pull_sent_but_not_seen_keeps_its_hash(self, chain, db_and_client):
        _, c = db_and_client
        chain.fail_pull = invites.EscrowUnconfirmed("0x" + "ab" * 32)
        r = self.post(c)
        assert r.status_code == 502 and "sent but not confirmed" in r.json()["detail"]
        (row,) = self.rows(db_and_client)
        assert row["status"] == "unconfirmed" and row["escrow_tx"] == "0x" + "ab" * 32

    def test_source_order(self):
        src = (ROOT / "invites.py").read_text()
        f = src[src.index("def invites_issue("):src.index('@router.get("/api/invites/peek")')]
        assert f.index("valid_post_id(body.post_id)") < f.index("relay_gate()") < f.index("escrow_precheck(sponsor, amount_wei, body.permit)") \
            < f.index("NULL, 'pending', :p)") < f.index("tx = escrow_pull(sponsor, amount_wei, body.permit)") < f.index("SET status = 'open'")


class TestRedeem:
    def test_peek_and_redeem(self, chain, db_and_client):
        _, c = db_and_client
        d = issue(c, "3")
        p = c.get(f"/api/invites/peek?code={d['code'].lower()}").json()
        assert p == {"status": "open", "amount_vsp": "3", "expires_at": d["expires_at"], "post_id": None}
        assert c.get("/api/invites/peek?code=VSP-AAAA-BBBB-CCCC").status_code == 404
        r = c.post("/api/invites/redeem", json={"code": d["code"].replace("-", ""), "address": NEWBIE})
        assert r.status_code == 200 and r.json()["amount_vsp"] == "3"
        assert chain.pays == [(NEWBIE, 3 * 10 ** 18)] and chain.balances[NEWBIE] == 3 * 10 ** 18
        assert c.get(f"/api/invites/peek?code={d['code']}").json()["status"] == "redeemed"
        assert c.post("/api/invites/redeem", json={"code": d["code"], "address": "0x00000000000000000000000000000000000000cd"}).status_code == 409
        lst = c.get(f"/api/invites?sponsor={sponsor_account().address}").json()["invites"][0]
        assert lst["status"] == "redeemed" and lst["redeemed_by"] == NEWBIE and lst["redeem_tx"].startswith("0x")
        # patch_funnel: issue and redemption are counted as daily totals only (no who)
        SessionLocal = db_and_client[0]
        with SessionLocal() as db:
            rows = {r[0]: r[1] for r in db.execute(text("SELECT step, n FROM funnel_daily")).fetchall()}
        assert rows == {"invite_issued": 1, "invite_redeemed": 1}
        with SessionLocal() as db:
            assert [c[1] for c in db.execute(text("PRAGMA table_info(funnel_daily)")).fetchall()] == ["day", "step", "n"]

    def test_holders_may_redeem_unless_the_knob_says_newcomers_only(self, chain, db_and_client, monkeypatch):  # patch_invites_4
        SessionLocal, c = db_and_client
        holder, staker = "0x00000000000000000000000000000000000000ee", "0x00000000000000000000000000000000000000dd"
        chain.balances[holder] = 5
        with SessionLocal() as db:
            db.execute(text("INSERT INTO chain_user_stake VALUES ('0x00000000000000000000000000000000000000dd', 1, 0, 2.0)")); db.commit()
        # the sponsor never redeems their own code, whatever the knob says
        d = issue(c, "1")
        assert c.post("/api/invites/redeem", json={"code": d["code"], "address": sponsor_account().address}).status_code == 400
        # default (knob off): a wallet that holds VSP and one that has staked both redeem
        assert c.post("/api/invites/redeem", json={"code": d["code"], "address": holder}).status_code == 200
        assert chain.balances[holder] == 5 + 10**18
        d2 = issue(c, "1")
        assert c.post("/api/invites/redeem", json={"code": d2["code"], "address": staker}).status_code == 200
        # knob on: holders and stakers are turned away, a fresh wallet still redeems
        monkeypatch.setattr(invites, "INVITE_NEWCOMERS_ONLY", True)
        d3 = issue(c, "1")
        r = c.post("/api/invites/redeem", json={"code": d3["code"], "address": holder})
        assert r.status_code == 409 and "newcomers" in r.json()["detail"]
        assert c.post("/api/invites/redeem", json={"code": d3["code"], "address": staker}).status_code == 409
        assert c.post("/api/invites/redeem", json={"code": d3["code"], "address": NEWBIE}).status_code == 200
        assert c.get("/api/invites/config").json()["newcomers_only"] is True

    def test_payout_failure_reopens(self, chain, db_and_client):
        _, c = db_and_client
        d = issue(c, "1")
        chain.fail_pay = True
        assert c.post("/api/invites/redeem", json={"code": d["code"], "address": NEWBIE}).status_code == 502
        assert c.get(f"/api/invites/peek?code={d['code']}").json()["status"] == "open"
        chain.fail_pay = False
        assert c.post("/api/invites/redeem", json={"code": d["code"], "address": NEWBIE}).status_code == 200

    def test_expired(self, chain, db_and_client):
        SessionLocal, c = db_and_client
        d = issue(c, "1")
        with SessionLocal() as db:
            db.execute(text("UPDATE invite_code SET expires_at = :e"), {"e": datetime.now(timezone.utc) - timedelta(minutes=1)}); db.commit()
        assert c.get(f"/api/invites/peek?code={d['code']}").json()["status"] == "expired"
        assert c.post("/api/invites/redeem", json={"code": d["code"], "address": NEWBIE}).status_code == 409
        lst = c.get(f"/api/invites?sponsor={sponsor_account().address}").json()  # the list sweeps and refunds
        assert lst["invites"][0]["status"] == "expired" and lst["invites"][0]["refund_tx"]
        assert chain.pays == [(sponsor_account().address.lower(), 10 ** 18)] and chain.balances[ESCROW] == 0


class TestRevoke:
    def test_sponsor_signature_refunds(self, chain, db_and_client):
        from eth_account import Account
        from eth_account.messages import encode_defunct
        _, c = db_and_client
        d = issue(c, "4")
        ts = int(time.time())
        sig = Account.sign_message(encode_defunct(text=invites.revoke_message(d["code_hash"], ts)), SPONSOR_KEY).signature.hex()
        other = Account.sign_message(encode_defunct(text=invites.revoke_message(d["code_hash"], ts)), "0x" + "22" * 32).signature.hex()
        assert c.post("/api/invites/revoke", json={"code_hash": d["code_hash"], "ts": ts, "signature": other}).status_code == 403
        assert c.post("/api/invites/revoke", json={"code_hash": d["code_hash"], "ts": ts - 3600, "signature": sig}).status_code == 400
        r = c.post("/api/invites/revoke", json={"code_hash": d["code_hash"], "ts": ts, "signature": sig})
        assert r.status_code == 200 and r.json()["status"] == "revoked"
        assert chain.pays == [(sponsor_account().address.lower(), 4 * 10 ** 18)]
        assert c.post("/api/invites/revoke", json={"code_hash": d["code_hash"], "ts": ts, "signature": sig}).status_code == 409
        assert c.post("/api/invites/redeem", json={"code": d["code"], "address": NEWBIE}).status_code == 409


class TestClaimTie:
    def test_invitation_remembers_the_claim_it_was_shared_from(self, chain, db_and_client):  # patch_invites_2
        _, c = db_and_client
        d = issue(c, "1", post_id=116)
        assert d["post_id"] == 116
        assert c.get(f"/api/invites/peek?code={d['code']}").json()["post_id"] == 116
        rows = c.get(f"/api/invites?sponsor={sponsor_account().address}").json()["invites"]
        assert rows[0]["post_id"] == 116
        d2 = issue(c, "1")  # from Positions: no claim
        assert d2["post_id"] is None


class TestEscrow:
    def test_reconcile(self, chain, db_and_client):
        _, c = db_and_client
        issue(c, "2"); issue(c, "3")
        d = c.get("/api/invites/escrow").json()
        assert d == {"escrow_address": ESCROW, "open_vsp": "5", "unsettled_vsp": "0", "escrow_balance_vsp": "5", "covered": True}
        chain.balances[ESCROW] = 10 ** 18
        assert c.get("/api/invites/escrow").json()["covered"] is False

    def test_wording_and_privacy(self, chain, db_and_client):
        """No person: the rows hold two addresses and amounts, nothing else; no IP, no contact, no name."""
        raw = (ROOT / "ops" / "compose" / "migrations" / "350_invite_code.sql").read_text().lower()
        ddl = "\n".join(l for l in raw.splitlines() if not l.startswith("--"))
        for banned in ("ip ", "email", "phone", "name ", "cookie", "user_agent"):
            assert banned not in ddl, banned


# ── patch_invite_claim_first: an invitation's VSP leaves escrow at most once ────────────────────────────────────────────
# The payout waits for a receipt, so a second request can arrive while the first is paying. These tests force that
# interleaving: the second request is made from inside the (fake) payout of the first.

def _signed_revoke(h):
    from eth_account.messages import encode_defunct
    ts = int(time.time())
    sig = sponsor_account().sign_message(encode_defunct(text=invites.revoke_message(h, ts))).signature.hex()
    return {"code_hash": h, "ts": ts, "signature": sig if sig.startswith("0x") else "0x" + sig}


def _interleave(monkeypatch, chain, second_request):
    """While the first payout is in flight, run second_request(); returns a dict that receives its response."""
    real_pay = chain.escrow_pay
    state = {"depth": 0, "inner": None}

    def pay(to, amount):
        if state["depth"] == 0:
            state["depth"] = 1
            state["inner"] = second_request()
        return real_pay(to, amount)

    monkeypatch.setattr(invites, "escrow_pay", pay)
    return state


class TestOnePayoutPerInvitation:
    def test_two_revokes_in_flight_refund_once(self, chain, db_and_client, monkeypatch):
        _, c = db_and_client
        inv = issue(c, amount="100")
        body = _signed_revoke(inv["code_hash"])
        state = _interleave(monkeypatch, chain, lambda: c.post("/api/invites/revoke", json=body))
        r = c.post("/api/invites/revoke", json=body)
        assert r.status_code == 200 and state["inner"].status_code == 409
        assert len(chain.pays) == 1 and chain.balances[ESCROW] == 0

    def test_revoke_and_redeem_in_flight_pay_once(self, chain, db_and_client, monkeypatch):
        _, c = db_and_client
        inv = issue(c, amount="100")
        body = _signed_revoke(inv["code_hash"])
        state = _interleave(monkeypatch, chain, lambda: c.post("/api/invites/redeem", json={"code": inv["code"], "address": NEWBIE}))
        r = c.post("/api/invites/revoke", json=body)
        assert r.status_code == 200 and state["inner"].status_code == 409
        assert len(chain.pays) == 1 and chain.balances[ESCROW] == 0
        assert chain.balances.get(NEWBIE, 0) == 0

    def test_redeem_and_revoke_in_flight_pay_once(self, chain, db_and_client, monkeypatch):
        _, c = db_and_client
        inv = issue(c, amount="100")
        body = _signed_revoke(inv["code_hash"])
        state = _interleave(monkeypatch, chain, lambda: c.post("/api/invites/revoke", json=body))
        r = c.post("/api/invites/redeem", json={"code": inv["code"], "address": NEWBIE})
        assert r.status_code == 200 and state["inner"].status_code == 409
        assert chain.pays == [(NEWBIE, 100 * 10 ** 18)] and chain.balances[ESCROW] == 0

    def test_expiry_refund_from_two_requests_pays_once(self, chain, db_and_client, monkeypatch):
        S, c = db_and_client
        inv = issue(c, amount="100", days=1)
        with S() as db:
            db.execute(text("UPDATE invite_code SET expires_at = '2020-01-01T00:00:00+00:00'")); db.commit()
        sponsor = sponsor_account().address
        state = _interleave(monkeypatch, chain, lambda: c.get("/api/invites", params={"sponsor": sponsor}))
        r = c.get("/api/invites", params={"sponsor": sponsor})
        assert r.status_code == 200 and state["inner"].status_code == 200
        assert len(chain.pays) == 1 and chain.balances[ESCROW] == 0
        with S() as db:
            row = db.execute(text("SELECT status, refund_tx FROM invite_code WHERE code_hash = :h"), {"h": inv["code_hash"]}).first()
        assert row[0] == "expired" and row[1]

    def test_expiry_and_revoke_in_flight_pay_once(self, chain, db_and_client, monkeypatch):
        S, c = db_and_client
        inv = issue(c, amount="100", days=1)
        body = _signed_revoke(inv["code_hash"])
        with S() as db:
            db.execute(text("UPDATE invite_code SET expires_at = '2020-01-01T00:00:00+00:00'")); db.commit()
        state = _interleave(monkeypatch, chain, lambda: c.post("/api/invites/revoke", json=body))
        r = c.get("/api/invites", params={"sponsor": sponsor_account().address})
        assert r.status_code == 200 and state["inner"].status_code == 409
        assert len(chain.pays) == 1 and chain.balances[ESCROW] == 0

    def test_the_same_signed_revoke_cannot_be_replayed(self, chain, db_and_client):
        _, c = db_and_client
        inv = issue(c, amount="5")
        body = _signed_revoke(inv["code_hash"])
        assert c.post("/api/invites/revoke", json=body).status_code == 200
        for _ in range(3):
            assert c.post("/api/invites/revoke", json=body).status_code == 409
        assert len(chain.pays) == 1


class TestPayoutOutcome:
    def test_a_payout_that_moved_nothing_reopens_the_invitation(self, chain, db_and_client):
        S, c = db_and_client
        inv = issue(c, amount="5")
        chain.fail_pay = True
        assert c.post("/api/invites/revoke", json=_signed_revoke(inv["code_hash"])).status_code == 502
        assert c.post("/api/invites/redeem", json={"code": inv["code"], "address": NEWBIE}).status_code == 502
        with S() as db:
            row = db.execute(text("SELECT status, closed_at, redeemed_by, refund_tx, redeem_tx FROM invite_code")).first()
        assert tuple(row) == ("open", None, None, None, None)
        chain.fail_pay = False
        assert c.post("/api/invites/redeem", json={"code": inv["code"], "address": NEWBIE}).status_code == 200
        assert len(chain.pays) == 1

    def test_a_sent_but_unconfirmed_refund_keeps_the_invitation_closed(self, chain, db_and_client, monkeypatch):
        S, c = db_and_client
        inv = issue(c, amount="5")
        def unconfirmed(to, amount):
            raise invites.PayoutUnconfirmed("0x" + "ab" * 32)
        monkeypatch.setattr(invites, "escrow_pay", unconfirmed)
        r = c.post("/api/invites/revoke", json=_signed_revoke(inv["code_hash"]))
        assert r.status_code == 200 and r.json()["pending"] is True and r.json()["refund_tx"] == "0x" + "ab" * 32
        with S() as db:
            row = db.execute(text("SELECT status, refund_tx FROM invite_code")).first()
        assert tuple(row) == ("revoked", "0x" + "ab" * 32)
        monkeypatch.setattr(invites, "escrow_pay", chain.escrow_pay)
        assert c.post("/api/invites/revoke", json=_signed_revoke(inv["code_hash"])).status_code == 409
        assert c.post("/api/invites/redeem", json={"code": inv["code"], "address": NEWBIE}).status_code == 409
        assert chain.pays == []

    def test_a_sent_but_unconfirmed_payout_keeps_the_code_redeemed(self, chain, db_and_client, monkeypatch):
        S, c = db_and_client
        inv = issue(c, amount="5")
        def unconfirmed(to, amount):
            raise invites.PayoutUnconfirmed("0x" + "cd" * 32)
        monkeypatch.setattr(invites, "escrow_pay", unconfirmed)
        r = c.post("/api/invites/redeem", json={"code": inv["code"], "address": NEWBIE})
        assert r.status_code == 200 and r.json()["pending"] is True
        with S() as db:
            row = db.execute(text("SELECT status, redeemed_by, redeem_tx FROM invite_code")).first()
        assert tuple(row) == ("redeemed", NEWBIE, "0x" + "cd" * 32)
        monkeypatch.setattr(invites, "escrow_pay", chain.escrow_pay)
        assert c.post("/api/invites/redeem", json={"code": inv["code"], "address": NEWBIE}).status_code == 409
        assert c.post("/api/invites/revoke", json=_signed_revoke(inv["code_hash"])).status_code == 409
        assert chain.pays == []

    def test_source_pays_only_after_a_claim(self):
        src = (ROOT / "invites.py").read_text(encoding="utf-8")
        assert "def _close(" not in src                                   # the pay-then-close helper is gone
        assert src.count("escrow_pay(") == 4                              # its definition, the redemption, _refund, and the reconciler
        k = src.index("def reconcile_stranded("); rec = src[k:src.index("@router.post(\"/api/invites\")")]
        assert rec.index("refund_tx = 'returning'") < rec.index("escrow_pay(")   # the reconciler claims the row before it pays
        i = src.index("def _refund("); body = src[i:src.index("def expire_due(")]
        assert body.index("_claim(db, h, status)") < body.index("escrow_pay(")
        j = src.index("def invites_redeem("); red = src[j:src.index("def invites_revoke(")]
        assert red.index("AND status = 'open'") < red.index("escrow_pay(")


# ── patch_invite_reconcile (report of 2026-12-23) ───────────────────────────────────────────────────────────────
class TestLimitsHoldForRequestsSentTogether:
    """The limits were read before the attempt's row was written, with nothing held in between: requests sent
    together each read the same counts and all passed."""

    def rows(self, db_and_client):
        with db_and_client[0]() as db:
            return [dict(r._mapping) for r in db.execute(text("SELECT * FROM invite_code ORDER BY id")).all()]

    def test_an_attempt_in_flight_counts_toward_the_open_limit(self, chain, db_and_client, monkeypatch):
        _, c = db_and_client
        monkeypatch.setattr(invites, "INVITE_MAX_OUTSTANDING", 2)
        monkeypatch.setattr(invites, "INVITE_MAX_PER_HOUR", 0)
        issue(c)
        codes, real = [], chain.escrow_pull

        def pull(sponsor, amount_wei, permit):
            # a second and third request arrive while this one's transfer is still on its way
            if not codes:
                codes.append("busy")
                codes.append(c.post("/api/invites", json={"amount_vsp": "2", "expires_days": 30, "permit": permit_for("2")}).status_code)
            return real(sponsor, amount_wei, permit)
        monkeypatch.setattr(invites, "escrow_pull", pull)
        r = c.post("/api/invites", json={"amount_vsp": "2", "expires_days": 30, "permit": permit_for("2")})
        assert r.status_code == 200 and codes == ["busy", 429]
        assert [x["status"] for x in self.rows(db_and_client)].count("open") == 2      # never above the limit
        assert len(chain.pulls) == 2                                                    # the refused one moved nothing

    def test_the_limits_are_measured_again_after_the_row_is_written(self):
        src = (ROOT / "invites.py").read_text(encoding="utf-8")
        body = src[src.index("def invites_issue("):src.index("def invites_peek(")]
        insert = body.index("NULL, 'pending', :p)")
        assert insert < body.index("if held_slots(db, sponsor) > INVITE_MAX_OUTSTANDING:") < body.index("tx = escrow_pull(")
        assert insert < body.index("issued_last_hour(db, sponsor) > INVITE_MAX_PER_HOUR") < body.index("tx = escrow_pull(")

    def test_the_hourly_limit_holds_too(self, chain, db_and_client, monkeypatch):
        _, c = db_and_client
        monkeypatch.setattr(invites, "INVITE_MAX_PER_HOUR", 1)
        seen, real_count = [], invites.issued_last_hour

        def racing_count(db, sponsor):        # the read before the insert sees nothing: another request is "ahead"
            seen.append(1)
            return 0 if len(seen) == 1 else real_count(db, sponsor) + 1
        monkeypatch.setattr(invites, "issued_last_hour", racing_count)
        r = c.post("/api/invites", json={"amount_vsp": "2", "expires_days": 30, "permit": permit_for("2")})
        assert r.status_code == 429 and chain.pulls == []
        assert [x["status"] for x in self.rows(db_and_client)] == ["failed"]


class TestStrandedAttempts:
    """A row left 'pending' or 'unconfirmed' was never looked at again."""

    def rows(self, db_and_client):
        with db_and_client[0]() as db:
            return [dict(r._mapping) for r in db.execute(text("SELECT * FROM invite_code ORDER BY id")).all()]

    def strand(self, db_and_client, status, tx, age_s=3600, amount=2 * 10 ** 18):
        with db_and_client[0]() as db:
            created = datetime.now(timezone.utc) - timedelta(seconds=age_s)
            db.execute(text("INSERT INTO invite_code (code_hash, sponsor, amount_wei, created_at, expires_at, escrow_tx, status) "
                            "VALUES (:h, :s, :a, :c, :e, :tx, :st)"),
                       {"h": f"{status}-{tx}-{age_s}", "s": sponsor_account().address.lower(), "a": str(amount), "c": created,
                        "e": created + timedelta(days=30), "tx": tx, "st": status})
            db.commit()

    def run(self, db_and_client, monkeypatch, receipts):
        monkeypatch.setattr(invites, "_receipt_status", lambda tx: receipts.get(tx))
        with db_and_client[0]() as db:
            return invites.reconcile_stranded(db)

    def test_the_hash_is_on_the_row_before_the_receipt_is_awaited(self, chain, db_and_client, monkeypatch):
        _, c = db_and_client
        seen, real = [], chain.escrow_pull

        def pull(sponsor, amount_wei, permit):
            invites._on_sent.get()("0xsent")                                           # what the real pull does once it has sent
            seen.append([(r["status"], r["escrow_tx"]) for r in self.rows(db_and_client)])
            return real(sponsor, amount_wei, permit)
        monkeypatch.setattr(invites, "escrow_pull", pull)
        issue(c)
        assert seen == [[("pending", "0xsent")]]

    def test_nothing_was_sent(self, chain, db_and_client, monkeypatch):
        self.strand(db_and_client, "pending", None)
        assert self.run(db_and_client, monkeypatch, {}) == {"failed": 1, "returned": 0, "waiting": 0}
        (row,) = self.rows(db_and_client)
        assert row["status"] == "failed" and row["refund_tx"] is None and chain.pays == []

    def test_the_transfer_reverted(self, chain, db_and_client, monkeypatch):
        self.strand(db_and_client, "unconfirmed", "0xaa")
        assert self.run(db_and_client, monkeypatch, {"0xaa": 0})["failed"] == 1
        assert self.rows(db_and_client)[0]["status"] == "failed" and chain.pays == []

    def test_the_transfer_landed_so_the_vsp_goes_back_once(self, chain, db_and_client, monkeypatch):
        chain.balances[ESCROW] = 2 * 10 ** 18
        self.strand(db_and_client, "pending", "0xbb")
        assert self.run(db_and_client, monkeypatch, {"0xbb": 1}) == {"failed": 0, "returned": 1, "waiting": 0}
        (row,) = self.rows(db_and_client)
        assert row["status"] == "failed" and row["refund_tx"] not in (None, "returning")
        assert chain.pays == [(sponsor_account().address.lower(), 2 * 10 ** 18)]
        assert self.run(db_and_client, monkeypatch, {"0xbb": 1}) == {"failed": 0, "returned": 0, "waiting": 0}
        assert len(chain.pays) == 1                                                     # a second sweep pays nothing

    def test_a_transfer_not_yet_known_is_left_alone(self, chain, db_and_client, monkeypatch):
        self.strand(db_and_client, "unconfirmed", "0xcc")
        assert self.run(db_and_client, monkeypatch, {}) == {"failed": 0, "returned": 0, "waiting": 1}
        assert self.rows(db_and_client)[0]["status"] == "unconfirmed" and chain.pays == []

    def test_a_recent_attempt_is_not_touched(self, chain, db_and_client, monkeypatch):
        self.strand(db_and_client, "pending", None, age_s=30)                          # a request still in flight
        assert self.run(db_and_client, monkeypatch, {}) == {"failed": 0, "returned": 0, "waiting": 0}
        assert self.rows(db_and_client)[0]["status"] == "pending"

    def test_a_return_that_moved_nothing_is_tried_again(self, chain, db_and_client, monkeypatch):
        chain.balances[ESCROW] = 2 * 10 ** 18
        self.strand(db_and_client, "pending", "0xdd")
        chain.fail_pay = True
        assert self.run(db_and_client, monkeypatch, {"0xdd": 1})["waiting"] == 1
        (row,) = self.rows(db_and_client)
        assert row["status"] == "unconfirmed" and row["refund_tx"] is None
        chain.fail_pay = False
        assert self.run(db_and_client, monkeypatch, {"0xdd": 1})["returned"] == 1 and len(chain.pays) == 1

    def test_a_request_that_finishes_after_its_row_was_settled_hands_out_no_code(self, chain, db_and_client, monkeypatch):
        _, c = db_and_client
        real = chain.escrow_pull

        def pull(sponsor, amount_wei, permit):
            with db_and_client[0]() as db:                                            # the reconciler got there first
                db.execute(text("UPDATE invite_code SET status = 'failed' WHERE status = 'pending'")); db.commit()
            return real(sponsor, amount_wei, permit)
        monkeypatch.setattr(invites, "escrow_pull", pull)
        r = c.post("/api/invites", json={"amount_vsp": "2", "expires_days": 30, "permit": permit_for("2")})
        assert r.status_code == 502 and "code" not in r.json()

    def test_escrow_coverage_counts_what_is_owed_for_stranded_attempts(self, chain, db_and_client):
        _, c = db_and_client
        issue(c, "2")
        self.strand(db_and_client, "unconfirmed", "0xee", amount=3 * 10 ** 18)
        d = c.get("/api/invites/escrow").json()
        assert d["open_vsp"] == "2" and d["unsettled_vsp"] == "3" and d["covered"] is False   # escrow holds 2, owes up to 5


# ── patch_invite_return_interrupted (report of 2026-12-25) ──────────────────────────────────────────────────────
class TestInterruptedReturn(TestStrandedAttempts):
    """The reconciler claims a stranded row, commits, then pays. A process that stopped between the two left a row
    no sweep looked at again, and the escrow total read as covered while the sponsor was still owed."""

    def interrupt(self, db_and_client, age_s=3600, amount=3 * 10 ** 18):
        with db_and_client[0]() as db:
            t = datetime.now(timezone.utc) - timedelta(seconds=age_s)
            db.execute(text("INSERT INTO invite_code (code_hash, sponsor, amount_wei, created_at, expires_at, escrow_tx, status, closed_at, refund_tx) "
                            "VALUES ('stuck', :s, :a, :c, :e, '0xpull', 'failed', :c, 'returning')"),
                       {"s": sponsor_account().address.lower(), "a": str(amount), "c": t, "e": t + timedelta(days=30)})
            db.commit()

    def test_it_is_reported_every_sweep_and_never_paid_on_a_guess(self, chain, db_and_client, monkeypatch):
        self.interrupt(db_and_client)
        for _ in range(2):
            out = self.run(db_and_client, monkeypatch, {"0xpull": 1})
            assert out["interrupted"] == 1 and out["returned"] == 0
        assert chain.pays == []
        with db_and_client[0]() as db:
            assert invites.interrupted_returns(db) == [("stuck", sponsor_account().address.lower(), 3 * 10 ** 18)]

    def test_it_counts_as_owed(self, chain, db_and_client):
        _, c = db_and_client
        self.interrupt(db_and_client)
        d = c.get("/api/invites/escrow").json()
        assert d["unsettled_vsp"] == "3" and d["covered"] is False

    def test_a_return_in_progress_is_not_reported(self, chain, db_and_client, monkeypatch):
        self.interrupt(db_and_client, age_s=20)                                # claimed seconds ago: the payment is on its way
        assert "interrupted" not in self.run(db_and_client, monkeypatch, {})
