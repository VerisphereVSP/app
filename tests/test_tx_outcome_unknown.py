"""patch_tx_outcome_unknown + patch_ascii_claim_match.

An RPC failure at or after the broadcast is not "nothing moved": the signer reports it the way it reports a
receipt timeout, so an invitation stays closed and a fee is not collected a second time. Reported by Ibnu
(ibnu76), December 2026, with the fault injection reproduced here: the RPC fails the receipt lookup once,
right after the transaction was accepted.

Text is matched to on-chain claims with ASCII-only case folding, as the registry does."""
import json
import types

import pytest
from sqlalchemy import create_engine, text as sql_text
from sqlalchemy.orm import sessionmaker
from web3 import Web3
from web3.exceptions import TimeExhausted, TransactionNotFound

import tx_signer
from tx_signer import TxOutcomeUnknownError, TxRevertedError, TxTimeoutError, make_sign_and_send

RAW = b"\x02signed-bytes"
HASH = "0x" + Web3.keccak(RAW).hex().lower().removeprefix("0x")
GWEI = 1_000_000_000


class _Account:
    address = "0x000000000000000000000000000000000000bEEF"

    def sign_transaction(self, tx):
        return types.SimpleNamespace(raw_transaction=RAW)


class Chain:
    """A web3 stand-in that records broadcasts and can fail on cue."""

    def __init__(self, *, send_error=None, receipt_errors=(), known=None, status=1):
        self.sent = []            # every raw transaction the "network" accepted
        self.send_error = send_error
        self.receipt_errors = list(receipt_errors)
        self.known = known        # None: lookup itself fails; True/False: node knows / does not know the tx
        self.status = status
        self.eth = types.SimpleNamespace(
            get_block=lambda _t: types.SimpleNamespace(baseFeePerGas=25 * GWEI), max_priority_fee=GWEI,
            gas_price=25 * GWEI, get_transaction_count=lambda _a, _t: 7, chain_id=43114,
            estimate_gas=lambda _tx: 60_000, send_raw_transaction=self._send,
            wait_for_transaction_receipt=self._wait, get_transaction=self._lookup)

    def _send(self, raw):
        if self.send_error is not None:
            err, accepted = self.send_error
            self.send_error = None
            if accepted:
                self.sent.append(raw)
            raise err
        self.sent.append(raw)
        return Web3.keccak(raw)

    def _wait(self, _h, timeout):
        if self.receipt_errors:
            raise self.receipt_errors.pop(0)
        return types.SimpleNamespace(status=self.status, blockNumber=1, gasUsed=50_000)

    def _lookup(self, _h):
        if self.known is None:
            raise ConnectionError("rpc down")
        if not self.known:
            raise TransactionNotFound("not found")
        return {"hash": HASH}


def _send(chain, **kw):
    return make_sign_and_send(account=_Account(), w3=chain, receipt_timeout=60, gas_estimate_fallback=250_000, **kw)


TX = {"from": _Account.address, "to": _Account.address, "data": "0x", "gas": 60_000}


# ── the signer ───────────────────────────────────────────────────────────────────────────────────────

def test_outcome_unknown_is_a_timeout_for_every_existing_handler():
    assert issubclass(TxOutcomeUnknownError, TxTimeoutError)
    e = TxOutcomeUnknownError(HASH, "receipt: ConnectionError: x")
    assert e.tx_hash == HASH and HASH in str(e)


def test_hash_is_the_hash_of_what_was_signed():
    c = Chain()
    assert _send(c)(TX) == HASH and c.sent == [RAW]


def test_rpc_error_while_waiting_returns_the_hash_for_the_relay_family():
    c = Chain(receipt_errors=[ConnectionError("injected: RPC unreachable while waiting for the receipt")])
    assert _send(c)(TX) == HASH        # reported like a receipt timeout: the hash, not "nothing moved"
    assert c.sent == [RAW]


def test_rpc_error_while_waiting_raises_unknown_for_the_keepers():
    c = Chain(receipt_errors=[ConnectionError("down")])
    with pytest.raises(TxTimeoutError) as ei:
        _send(c, on_timeout="raise")(TX)
    assert isinstance(ei.value, TxOutcomeUnknownError) and ei.value.tx_hash == HASH


def test_receipt_timeout_is_unchanged():
    c = Chain(receipt_errors=[TimeExhausted("t")])
    assert _send(c)(TX) == HASH
    c = Chain(receipt_errors=[TimeExhausted("t")])
    with pytest.raises(TxTimeoutError) as ei:
        _send(c, on_timeout="raise")(TX)
    assert not isinstance(ei.value, TxOutcomeUnknownError)


def test_revert_is_unchanged():
    with pytest.raises(TxRevertedError) as ei:
        _send(Chain(status=0))(TX)
    assert ei.value.tx_hash == HASH


def test_broadcast_dropped_connection_is_unknown_when_the_chain_cannot_say():
    # the node took the transaction, then the connection died; the lookup fails too
    c = Chain(send_error=(ConnectionError("reset"), True), known=None)
    assert _send(c)(TX) == HASH
    c = Chain(send_error=(ConnectionError("reset"), True), known=None)
    with pytest.raises(TxOutcomeUnknownError):
        _send(c, on_timeout="raise")(TX)


def test_broadcast_error_but_node_knows_the_transaction_waits_for_it():
    # e.g. a failover re-send answered "already known"
    c = Chain(send_error=(ValueError({"code": -32000, "message": "already known"}), True), known=True)
    assert _send(c)(TX) == HASH


def test_broadcast_transport_error_and_not_found_is_still_unknown():
    # no answer from the node, and a lookup that finds nothing may simply be early: do not call it unsent
    c = Chain(send_error=(ConnectionError("reset"), False), known=False)
    assert _send(c)(TX) == HASH


def test_node_refusal_means_nothing_was_sent():
    err = ValueError({"code": -32000, "message": "nonce too low"})
    c = Chain(send_error=(err, False), known=False)
    with pytest.raises(ValueError):
        _send(c)(TX)
    assert c.sent == []


def test_a_garbled_reply_is_not_a_refusal():
    c = Chain(send_error=(json.JSONDecodeError("cut off", "", 0), True), known=False)
    assert _send(c)(TX) == HASH        # JSONDecodeError is a ValueError, but it is no answer from the node
    assert tx_signer._node_refused(ValueError({"code": -32000, "message": "underpriced"}))
    assert not tx_signer._node_refused(json.JSONDecodeError("x", "", 0))
    assert not tx_signer._node_refused(ConnectionError("x"))


# ── the fee collector: one action, one fee (Ibnu's Finding 4) ────────────────────────────────────────

SCHEMA = """
CREATE TABLE tx_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, tx_hash TEXT NOT NULL UNIQUE, user_address TEXT NOT NULL,
  to_address TEXT NOT NULL, calldata TEXT NOT NULL, action_type TEXT NOT NULL, action_value REAL,
  status TEXT NOT NULL DEFAULT 'pending', block_number INTEGER, gas_used INTEGER, post_id INTEGER,
  error_message TEXT, submitted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, resolved_at TEXT,
  fee_quote_vsp REAL, fee_charge_vsp REAL, fee_status TEXT NOT NULL DEFAULT 'none',
  fee_tx_hash TEXT, fee_attempts INTEGER NOT NULL DEFAULT 0, fee_error TEXT
);
CREATE TABLE relay_fee_log (id INTEGER PRIMARY KEY AUTOINCREMENT, tx_hash TEXT, user_address TEXT,
  fee_charged_vsp REAL, tx_type TEXT);
"""


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:", future=True)
    with engine.begin() as conn:
        for stmt in SCHEMA.split(";"):
            if stmt.strip():
                conn.execute(sql_text(stmt))
    s = sessionmaker(bind=engine, future=True)()
    yield s
    s.close()


def test_fee_is_collected_once_when_the_rpc_drops_after_broadcast(db, monkeypatch):
    import config
    import fee_collector
    import tx_log
    monkeypatch.setattr(config, "RELAY_FEE_ENABLED", True, raising=False)
    rid = tx_log.record_pending(db, "0x" + "ab" * 32, "0x" + "11" * 20, "0xTarget", "0x00", action_type="stake",
                                action_value=1.0, fee_quote_vsp=0.75, fee_charge_vsp=0.75)
    db.execute(sql_text("UPDATE tx_log SET status='confirmed' WHERE id=:i"), {"i": rid})
    db.execute(sql_text("INSERT INTO relay_fee_log (tx_hash, user_address, tx_type) VALUES (:h, 'u', 'stake')"),
               {"h": "0x" + "ab" * 32})
    db.commit()

    chain = Chain(receipt_errors=[ConnectionError("injected: RPC unreachable while waiting for the receipt")])
    signer = _send(chain)   # the relay wallet's policy: on_timeout="return"

    def send(_user, _amount_wei):          # the legacy transferFrom: no FeeCollected event to find later
        return signer(dict(TX))

    first = fee_collector.collect_due_fees(db, send=send, find=lambda _u, _h: None)
    second = fee_collector.collect_due_fees(db, send=send, find=lambda _u, _h: None)
    row = db.execute(sql_text("SELECT fee_status, fee_tx_hash FROM tx_log WHERE id=:i"), {"i": rid}).fetchone()
    assert len(chain.sent) == 1, "the fee transfer was broadcast twice"
    assert first["collected"] == 1 and second["collected"] == 0
    assert tuple(row) == ("collected", HASH)


# ── invitations: sent-but-unseen keeps the invitation closed (Ibnu's Finding 3) ──────────────────────

def test_escrow_pay_reports_unconfirmed_when_the_outcome_is_unseen(monkeypatch):
    import sys
    import invites
    chain = Chain(receipt_errors=[ConnectionError("down"), ConnectionError("still down")])
    fake = types.ModuleType("relay_wallet")
    fake.w3, fake.account, fake.sign_and_send = chain, _Account(), _send(chain)
    monkeypatch.setitem(sys.modules, "relay_wallet", fake)
    token = types.SimpleNamespace(functions=types.SimpleNamespace(
        transfer=lambda _to, _amt: types.SimpleNamespace(build_transaction=lambda d: dict(TX, **d))))
    monkeypatch.setattr(invites, "_token", lambda: token)
    with pytest.raises(invites.PayoutUnconfirmed) as ei:
        invites.escrow_pay("0x" + "22" * 20, 10 * 10**18)
    assert ei.value.tx_hash == HASH and len(chain.sent) == 1


def test_escrow_pay_maps_a_raised_unknown_outcome_too(monkeypatch):
    import sys
    import invites
    chain = Chain()
    fake = types.ModuleType("relay_wallet")
    fake.w3, fake.account = chain, _Account()

    def raising(_tx):
        raise TxOutcomeUnknownError(HASH, "receipt: ConnectionError")
    fake.sign_and_send = raising
    monkeypatch.setitem(sys.modules, "relay_wallet", fake)
    token = types.SimpleNamespace(functions=types.SimpleNamespace(
        transfer=lambda _to, _amt: types.SimpleNamespace(build_transaction=lambda d: dict(TX, **d))))
    monkeypatch.setattr(invites, "_token", lambda: token)
    with pytest.raises(invites.PayoutUnconfirmed) as ei:
        invites.escrow_pay("0x" + "22" * 20, 1)
    assert ei.value.tx_hash == HASH


def test_escrow_pay_still_reopens_on_a_node_refusal(monkeypatch):
    import sys
    import invites
    chain = Chain(send_error=(ValueError({"code": -32000, "message": "insufficient funds"}), False), known=False)
    fake = types.ModuleType("relay_wallet")
    fake.w3, fake.account, fake.sign_and_send = chain, _Account(), _send(chain)
    monkeypatch.setitem(sys.modules, "relay_wallet", fake)
    token = types.SimpleNamespace(functions=types.SimpleNamespace(
        transfer=lambda _to, _amt: types.SimpleNamespace(build_transaction=lambda d: dict(TX, **d))))
    monkeypatch.setattr(invites, "_token", lambda: token)
    with pytest.raises(ValueError):       # not PayoutUnconfirmed: nothing was sent, the invitation may reopen
        invites.escrow_pay("0x" + "22" * 20, 1)
    assert chain.sent == []


# ── look-alike claims (Ibnu's Finding 2) ─────────────────────────────────────────────────────────────

HONEST = "Kyiv is the capital of Ukraine"
LOOKALIKE = "Kyiv is the capital of Ukraine"     # U+212A KELVIN SIGN renders as "K"


def test_ascii_lower_folds_ascii_only():
    from text_match import ascii_lower
    assert ascii_lower("KYIV Is") == "kyiv is"
    assert ascii_lower(LOOKALIKE) != ascii_lower(HONEST)
    assert LOOKALIKE.lower() == HONEST.lower()          # what the old comparison did
    assert ascii_lower("École") == "École"     # non-ASCII is left alone, as on chain
    assert ascii_lower(None) == ""


def test_sql_fold_expression_per_dialect(db):
    from text_match import sql_ascii_lower
    assert sql_ascii_lower("TRIM(x)", db) == "LOWER(TRIM(x))"        # SQLite: LOWER is ASCII-only
    pg = sql_ascii_lower("TRIM(x)")
    assert pg.startswith("translate(TRIM(x), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')")
    row = db.execute(sql_text("SELECT " + sql_ascii_lower(":a", db) + " = " + sql_ascii_lower(":b", db)),
                     {"a": LOOKALIKE, "b": HONEST}).fetchone()
    assert row[0] == 0, "a look-alike must not match the honest text"
    row = db.execute(sql_text("SELECT " + sql_ascii_lower(":a", db) + " = " + sql_ascii_lower(":b", db)),
                     {"a": HONEST.upper(), "b": HONEST}).fetchone()
    assert row[0] == 1, "an ASCII case variant still matches"


def test_no_unicode_folding_left_where_text_is_bound_to_a_claim():
    import pathlib
    root = pathlib.Path(__file__).resolve().parent.parent
    for rel in ("articles/article_store.py", "main.py", "semantic.py", "cleanup_articles.py", "articles/claim_indexer.py"):
        src = (root / rel).read_text()
        assert "LOWER(TRIM(" not in src, rel + " still folds case with LOWER()"
        assert "text_match" in src, rel
    store = (root / "articles/article_store.py").read_text()
    assert ".strip().lower() == normalized.lower()" not in store
