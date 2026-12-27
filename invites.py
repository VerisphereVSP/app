"""app/invites.py — patch_invites (v2 design rev 2, step 4a: sponsored invitations)

A player puts VSP on the table for someone: the amount leaves the sponsor's wallet at once (a signed EIP-2612 permit
to the escrow address + transferFrom, gas paid by the relay), a code comes back, and whoever redeems the code receives
the VSP in their own wallet. Unredeemed by its expiry, or revoked by the sponsor, the VSP goes back.

  GET  /api/invites/config          escrow address + the knobs (the client needs the spender for the permit)
  POST /api/invites                 {amount_vsp, expires_days, permit} → {code, …}         (sponsor = permit.owner)
  GET  /api/invites/peek?code=      {status, amount_vsp, expires_at}  — no sponsor; what the share page shows
  POST /api/invites/redeem          {code, address} → {amount_vsp, tx_hash}
  POST /api/invites/revoke          {code_hash, ts, signature} — personal_sign by the sponsor → refund
  GET  /api/invites?sponsor=0x…     the sponsor's codes (amounts and states; never the plaintext code)
  GET  /api/invites/escrow          reconcile: open escrow total vs the escrow wallet's VSP balance (ops proof)

Escrow for the beta is custodial, in the relay wallet (KMS-signed EOA that already pays gas and used to collect fees);
every movement is a plain ERC-20 transfer on chain and a row here. An on-chain escrow contract is the v3 upgrade.
Knobs (env, read at startup): INVITE_MIN_VSP 0.5, INVITE_MAX_VSP 100, INVITE_MAX_DAYS 365, INVITE_MAX_OUTSTANDING 100,
INVITE_NEWCOMERS_ONLY 0 (patch_invites_4: set to 1 to limit redemption to wallets that hold no VSP and have no stake).
Redemption rules: an open, unexpired code; not the sponsor; any wallet unless INVITE_NEWCOMERS_ONLY is on.
The chain side is behind three module functions (escrow_pull / escrow_pay / vsp_balance) so the rest is unit-testable.
"""
from __future__ import annotations

import hashlib
import logging
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import text as sql_text
from sqlalchemy.orm import Session

from db import get_db
from funnel import count as funnel_count  # patch_funnel

logger = logging.getLogger(__name__)
router = APIRouter()

WEI = 10 ** 18


def _dec_env(name: str, default: str) -> Decimal:
    try:
        return Decimal(os.getenv(name, default))
    except InvalidOperation:
        return Decimal(default)


INVITE_MIN_VSP = _dec_env("INVITE_MIN_VSP", "0.5")
INVITE_MAX_VSP = _dec_env("INVITE_MAX_VSP", "100")
INVITE_MAX_DAYS = int(os.getenv("INVITE_MAX_DAYS", "365"))
INVITE_MAX_OUTSTANDING = int(os.getenv("INVITE_MAX_OUTSTANDING", "100"))
# patch_invites_4 — Lavey 10-30: wallets that already hold VSP may accept invitations; this knob closes that at any time
INVITE_NEWCOMERS_ONLY = os.getenv("INVITE_NEWCOMERS_ONLY", "0").strip().lower() in ("1", "true", "yes", "on")
# patch_invite_metered: how many invitations one sponsor may issue in an hour (each costs the relay gas, and no fee)
INVITE_MAX_PER_HOUR = int(os.getenv("INVITE_MAX_PER_HOUR", "6"))
REVOKE_SIGNATURE_WINDOW_SEC = 600

_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"  # Crockford-like: no 0/O/1/I, 32 symbols → 5 bits each


# ── codes ────────────────────────────────────────────────────────────────────────────────────────────

def new_code() -> str:
    """VSP-XXXX-XXXX-XXXX: 60 random bits, unambiguous letters, easy to read aloud."""
    body = "".join(secrets.choice(_ALPHABET) for _ in range(12))
    return f"VSP-{body[:4]}-{body[4:8]}-{body[8:]}"


def normalize_code(code: str) -> str:
    """Accepts what a human typed or pasted: any case, with or without dashes/spaces or the VSP prefix. The alphabet
    has no 0/O/1/I/L, so a code containing them was mistyped and simply will not match."""
    s = (code or "").strip().upper().replace(" ", "").replace("-", "")
    if s.startswith("VSP"):
        s = s[3:]
    if len(s) != 12 or any(c not in _ALPHABET for c in s):
        raise HTTPException(400, "That does not look like an invitation code (VSP-XXXX-XXXX-XXXX).")
    return f"VSP-{s[:4]}-{s[4:8]}-{s[8:]}"


def code_hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


# ── chain side (replaced in tests) ──────────────────────────────────────────────────────────────────

_ERC20_ABI = [
    {"inputs": [{"name": "from", "type": "address"}, {"name": "to", "type": "address"}, {"name": "value", "type": "uint256"}],
     "name": "transferFrom", "outputs": [{"type": "bool"}], "stateMutability": "nonpayable", "type": "function"},
    {"inputs": [{"name": "to", "type": "address"}, {"name": "value", "type": "uint256"}],
     "name": "transfer", "outputs": [{"type": "bool"}], "stateMutability": "nonpayable", "type": "function"},
    {"inputs": [{"name": "account", "type": "address"}], "name": "balanceOf", "outputs": [{"type": "uint256"}],
     "stateMutability": "view", "type": "function"},
]


# patch_invite_metered: an invitation costs the relay gas three times over (the permit, the pull into escrow, and the
# payout or refund) and charges no fee. Issuing therefore answers to the same two switches as the relay itself — the
# operator's pause and the hourly spend breaker — and every escrow transaction is counted in that breaker. Redeeming and
# revoking are NOT gated: they return people's own VSP, and neither can start a new cycle.

def _record_spend(receipt, tx) -> None:
    try:
        from rate_limit import record_relay_spend
        price = int(receipt.get("effectiveGasPrice", 0) or tx.get("gasPrice", 0) or tx.get("maxFeePerGas", 0) or 0)
        record_relay_spend(int(receipt["gasUsed"]) * price)
    except Exception:
        logger.debug("invites: spend accounting skipped", exc_info=True)


def relay_gate() -> None:
    """Raises 503 while the relay is paused or over its hourly spend budget. Replaced in tests."""
    from relay_pause import refuse_if_paused
    from rate_limit import check_relay_spend_budget
    refuse_if_paused()
    if not check_relay_spend_budget():
        raise HTTPException(503, "Invitations are paused for the moment — the relay's hourly spend budget is used up. Try again later.")


def issued_last_hour(db: Session, sponsor: str) -> int:
    since = _now() - timedelta(hours=1)
    return int(db.execute(sql_text("SELECT COUNT(*) FROM invite_code WHERE sponsor = :s AND created_at >= :t"),
                          {"s": sponsor.lower(), "t": since}).scalar() or 0)


def escrow_address() -> str:
    from relay_wallet import account
    return account.address


def _token():
    from web3 import Web3
    from relay_wallet import w3
    from config import VSP_TOKEN_ADDRESS
    return w3.eth.contract(address=Web3.to_checksum_address(VSP_TOKEN_ADDRESS), abi=_ERC20_ABI)


class EscrowUnconfirmed(HTTPException):
    """patch_invite_row_first: the pull was SENT and its outcome was not seen. Carries the hash, so the row
    that was written before the pull can keep it for reconciliation."""

    def __init__(self, tx_hash: str):
        super().__init__(502, f"The escrow transfer was sent but not confirmed (tx {tx_hash}). No invitation was "
                              "created. If the VSP left your wallet, contact support with this hash.")
        self.tx_hash = tx_hash


# patch_invite_row_first: rows that never became an invitation. They exist so that a pull is never made without a
# row (report of 2026-12-16: VSP reached escrow, the INSERT then failed, and nothing recorded it), and so that an
# attempt that cost the relay gas counts toward the sponsor's hourly limit. No reader treats them as invitations.
NOT_AN_INVITATION = ("pending", "failed", "unconfirmed")
POST_ID_MAX = 2 ** 53  # far above any real post id, far below what the column holds


def valid_post_id(post_id) -> bool:
    return post_id is None or (isinstance(post_id, int) and not isinstance(post_id, bool) and 1 <= post_id <= POST_ID_MAX)


def escrow_precheck(sponsor: str, amount_wei: int, permit) -> None:
    """patch_invite_row_first: everything that can be known about the permit without spending gas — it is for the
    VSP token, from this sponsor, to the escrow, for enough, and the token would accept it now (so the sponsor
    really signed it). Run before the attempt is recorded: an attempt naming a wallet that did not sign leaves
    no row and does not count against that wallet's hourly limit."""
    from relay import _constrain_permit, _permit_static_check
    from relay_wallet import account
    _constrain_permit(permit, sponsor)
    if (permit.spender or "").lower() != account.address.lower():
        raise HTTPException(400, "Permit spender must be the escrow address")
    if int(permit.value) < amount_wei:
        raise HTTPException(400, "Permit value is below the invitation amount")
    _permit_static_check(permit)


# patch_invite_reconcile: set by invites_issue for the length of one attempt; called with the transfer's hash as
# soon as it has been sent, before its receipt is awaited, so the attempt's row carries the hash even if this
# process stops while waiting.
import contextvars
_on_sent: contextvars.ContextVar = contextvars.ContextVar("invite_on_sent", default=None)


def escrow_pull(sponsor: str, amount_wei: int, permit) -> str:
    """permit(sponsor → escrow) then transferFrom(sponsor, escrow, amount). Returns the transferFrom tx hash."""
    from web3 import Web3
    from relay import _execute_permit
    from relay_wallet import w3, account, sign_and_send
    escrow_precheck(sponsor, amount_wei, permit)
    _execute_permit(permit)
    tx = _token().functions.transferFrom(Web3.to_checksum_address(sponsor), account.address, amount_wei) \
        .build_transaction({"from": account.address, "gas": 120_000})
    tx_hash = sign_and_send(tx)
    h = tx_hash if isinstance(tx_hash, str) else tx_hash.hex()
    on_sent = _on_sent.get()
    if on_sent is not None:
        try:
            on_sent(h)
        except Exception:
            logger.error("invites: could not record the sent escrow transfer %s", h, exc_info=True)
    try:
        receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=60)
    except Exception as e:
        # patch_tx_outcome_unknown: the pull was sent and its outcome is unseen. No invitation is created,
        # so if it lands the sponsor's VSP sits in escrow with no code: log it for a manual refund.
        logger.error("invite escrow pull %s from %s (%d wei) sent but UNCONFIRMED — no invitation created; "
                     "refund by hand if it landed: %s", h, sponsor, amount_wei, e)
        raise EscrowUnconfirmed(h)
    _record_spend(receipt, tx)  # patch_invite_metered
    if receipt.status == 0:
        raise HTTPException(502, "Escrow transfer reverted on-chain")
    return h


class PayoutUnconfirmed(Exception):
    """patch_invite_claim_first: the payout transaction was SENT but no receipt arrived in time, so the VSP may still
    move. The invitation must stay closed (reopening it could pay twice); the hash is kept for reconciliation."""

    def __init__(self, tx_hash: str):
        super().__init__(f"payout {tx_hash} sent, not confirmed")
        self.tx_hash = tx_hash


def escrow_pay(to: str, amount_wei: int) -> str:
    """transfer(escrow → to, amount). Returns the tx hash once the transfer is confirmed.
    Raises PayoutUnconfirmed if it was sent and its outcome was not seen — a receipt timeout, or an RPC failure at
    or after the broadcast (do NOT reopen the invitation). Any other exception means nothing moved: the node
    refused the transaction, or the transfer reverted. patch_tx_outcome_unknown"""
    from web3 import Web3
    from relay_wallet import w3, account, sign_and_send
    tx = _token().functions.transfer(Web3.to_checksum_address(to), amount_wei) \
        .build_transaction({"from": account.address, "gas": 120_000})
    try:
        tx_hash = sign_and_send(tx)
    except Exception as e:
        if getattr(e, "tx_hash", None) and any(c.__name__ == "TxTimeoutError" for c in type(e).__mro__):
            raise PayoutUnconfirmed(str(e.tx_hash))
        raise
    h = tx_hash if isinstance(tx_hash, str) else tx_hash.hex()
    try:
        receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=60)
    except Exception:
        raise PayoutUnconfirmed(h)
    _record_spend(receipt, tx)  # patch_invite_metered
    if receipt.status == 0:
        raise HTTPException(502, "Escrow payout reverted on-chain")
    return h


def vsp_balance(address: str) -> int:
    from web3 import Web3
    return int(_token().functions.balanceOf(Web3.to_checksum_address(address)).call())


# ── data ─────────────────────────────────────────────────────────────────────────────────────────────

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(v) -> str | None:
    if v is None:
        return None
    v = _as_dt(v)
    return v.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _as_dt(v) -> datetime:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(str(v).replace("Z", "+00:00"))


def _vsp(amount_wei) -> str:
    d = Decimal(int(amount_wei)) / WEI
    s = f"{d.normalize():f}"
    return s if "." in s else s


def _row(r) -> dict:
    m = r._mapping if hasattr(r, "_mapping") else r
    return {
        "id": int(m["id"]), "code_hash": m["code_hash"], "sponsor": m["sponsor"], "amount_vsp": _vsp(m["amount_wei"]),
        "amount_wei": str(int(m["amount_wei"])), "created_at": _iso(m["created_at"]), "expires_at": _iso(m["expires_at"]),
        "status": m["status"], "redeemed_by": m["redeemed_by"], "redeemed_at": _iso(m["redeemed_at"]),
        "escrow_tx": m["escrow_tx"], "redeem_tx": m["redeem_tx"], "refund_tx": m["refund_tx"], "closed_at": _iso(m["closed_at"]),
        "post_id": int(m["post_id"]) if m["post_id"] is not None else None,
    }


def _get_by_hash(db: Session, h: str):
    # patch_invite_row_first: an attempt that never became an invitation is not one
    r = db.execute(sql_text("SELECT * FROM invite_code WHERE code_hash = :h AND status NOT IN ('pending', 'failed', 'unconfirmed')"),
                   {"h": h}).first()
    return _row(r) if r else None


def open_count(db: Session, sponsor: str) -> int:
    return int(db.execute(sql_text("SELECT COUNT(*) FROM invite_code WHERE sponsor = :s AND status = 'open'"),
                          {"s": sponsor.lower()}).scalar() or 0)


def held_slots(db: Session, sponsor: str) -> int:
    """patch_invite_reconcile: the sponsor's open invitations plus the attempts still in flight. The limits are
    measured on this, after the attempt's own row is written (see invites_issue)."""
    return int(db.execute(sql_text("SELECT COUNT(*) FROM invite_code WHERE sponsor = :s AND status IN ('open', 'pending')"),
                          {"s": sponsor.lower()}).scalar() or 0)


def stranded_total_wei(db: Session) -> int:
    """patch_invite_reconcile: VSP that may be in escrow for attempts that never became invitations (a transfer
    was sent; the row is not yet settled either way)."""
    rows = db.execute(sql_text("SELECT amount_wei FROM invite_code WHERE (status IN ('pending', 'unconfirmed') "
                               "AND escrow_tx IS NOT NULL AND refund_tx IS NULL) "
                               "OR (status = 'failed' AND refund_tx = 'returning')")).all()
    return sum(int(r[0]) for r in rows)


def interrupted_returns(db: Session, older_than_s: int | None = None) -> list:
    """patch_invite_return_interrupted (report of 2026-12-25): attempts the reconciler claimed for return and never
    recorded a payment for (the process stopped between the claim and the payment). Whether the payment went out
    is not known from here, so they are NOT paid again automatically: they count as owed (stranded_total_wei),
    and every sweep reports them until a person settles them."""
    age = STRANDED_AFTER_S if older_than_s is None else int(older_than_s)
    rows = db.execute(sql_text("SELECT code_hash, sponsor, amount_wei FROM invite_code WHERE status = 'failed' "
                               "AND refund_tx = 'returning' AND closed_at < :t"),
                      {"t": _now() - timedelta(seconds=age)}).all()
    return [(r[0], r[1], int(r[2])) for r in rows]


def open_total_wei(db: Session) -> int:
    rows = db.execute(sql_text("SELECT amount_wei FROM invite_code WHERE status = 'open'")).all()
    return sum(int(r[0]) for r in rows)


def _has_stake(db: Session, address: str) -> bool:
    try:
        n = db.execute(sql_text("SELECT COUNT(*) FROM chain_user_stake WHERE lower(user_address) = :a AND amount > 0"),
                       {"a": address.lower()}).scalar()
        return int(n or 0) > 0
    except Exception:  # table absent in a bare test DB
        db.rollback()
        return False


# patch_invite_claim_first: an invitation's VSP leaves escrow at most once. Every payout — redemption, revocation,
# expiry refund — first CLAIMS the row with a conditional update (status = 'open' → its final status) and pays only if
# that update changed exactly one row. Before this, revocation and expiry paid first and closed afterwards, so two
# requests in flight (the payout waits for a receipt) each saw 'open' and each paid: a sponsor could be refunded more
# than once, or be refunded while the code was being redeemed, out of other people's escrow.

def _claim(db: Session, h: str, status: str) -> bool:
    """open → status, atomically. True for the one caller that may pay."""
    n = db.execute(sql_text("UPDATE invite_code SET status = :st, closed_at = :now WHERE code_hash = :h AND status = 'open'"),
                   {"st": status, "now": _now(), "h": h}).rowcount
    db.commit()
    return n == 1


def _reopen(db: Session, h: str, status: str) -> None:
    """Undo a claim whose payout moved nothing (and only then)."""
    db.execute(sql_text("UPDATE invite_code SET status = 'open', closed_at = NULL WHERE code_hash = :h AND status = :st AND refund_tx IS NULL"),
               {"h": h, "st": status})
    db.commit()


def _record_refund(db: Session, h: str, tx: str) -> None:
    db.execute(sql_text("UPDATE invite_code SET refund_tx = :tx WHERE code_hash = :h"), {"tx": tx, "h": h})
    db.commit()


def _refund(db: Session, row: dict, status: str) -> tuple[str, bool]:
    """Claim, then pay the sponsor back. Returns (tx hash, confirmed). Raises HTTPException(409) if the invitation is
    no longer open, and whatever the payout raised if nothing moved (the invitation is open again)."""
    h = row["code_hash"]
    if not _claim(db, h, status):
        raise HTTPException(409, "This invitation is no longer open")
    try:
        tx = escrow_pay(row["sponsor"], int(row["amount_wei"]))
    except PayoutUnconfirmed as u:
        _record_refund(db, h, u.tx_hash)
        logger.error("invite refund %s for %s sent but UNCONFIRMED — invitation stays %s; reconcile", u.tx_hash, h[:12], status)
        return u.tx_hash, False
    except Exception:
        _reopen(db, h, status)
        raise
    _record_refund(db, h, tx)
    return tx, True


def expire_due(db: Session, limit: int = 50) -> int:
    """Refund open codes past their expiry. Called by the worker hourly and lazily by the list/peek routes."""
    # patch_invite_sweep_off_loop (report of 2026-12-25): only the rows that are due, oldest first, and no more
    # than one sweep handles. It used to load every open invitation each time.
    now = _now(); n = 0
    rows = db.execute(sql_text("SELECT * FROM invite_code WHERE status = 'open' AND expires_at <= :now "
                               "ORDER BY expires_at LIMIT :n"), {"now": now, "n": int(limit)}).all()
    for r in rows:
        row = _row(r)
        if _as_dt(row["expires_at"]) <= now:
            try:
                _refund(db, row, "expired")
            except HTTPException as e:
                if e.status_code != 409:   # 409: another request is refunding or redeeming it — theirs to pay
                    logger.warning("invite expiry refund failed for %s: %s", row["code_hash"][:12], e.detail)
                continue
            except Exception as e:
                logger.warning("invite expiry refund failed for %s: %s", row["code_hash"][:12], e)
                continue
            n += 1
            if n >= limit:
                break
    return n


def sweep_once() -> dict:
    """patch_invite_sweep_off_loop: one pass of the hourly sweep, with its own database session: refund what has
    expired, then settle the attempts that never became invitations. Blocking (it waits for receipts): the API
    process runs it on a worker thread."""
    from db import get_session_factory
    db = get_session_factory()()
    try:
        n = expire_due(db)
        if n:
            print(f"invites: refunded {n} expired invitation(s)")
        r = reconcile_stranded(db)
        if r["failed"] or r["returned"] or r["waiting"] or r.get("interrupted"):
            print(f"invites: stranded attempts — closed {r['failed']}, returned {r['returned']}, waiting {r['waiting']}, "
                  f"interrupted {r.get('interrupted', 0)}")
        return {"expired": n, **r}
    finally:
        db.close()


# ── routes ───────────────────────────────────────────────────────────────────────────────────────────

class PermitIn(BaseModel):
    token: str
    owner: str
    spender: str
    value: str
    deadline: int
    v: int
    r: str
    s: str


class IssueIn(BaseModel):
    amount_vsp: str
    expires_days: int = 30
    permit: PermitIn
    post_id: int | None = None  # patch_invites_2: the claim this was shared from, if any


class RedeemIn(BaseModel):
    code: str
    address: str


class RevokeIn(BaseModel):
    code_hash: str
    ts: int
    signature: str


def revoke_message(h: str, ts: int) -> str:
    return f"Verisphere invitation revoke\ncode_hash: {h}\nts: {ts}"


def _is_address(a: str) -> bool:
    return isinstance(a, str) and len(a) == 42 and a.startswith("0x") and all(c in "0123456789abcdefABCDEF" for c in a[2:])


@router.get("/api/invites/config")
def invites_config():
    return {"escrow_address": escrow_address(), "min_vsp": str(INVITE_MIN_VSP), "max_vsp": str(INVITE_MAX_VSP),
            "max_days": INVITE_MAX_DAYS, "max_outstanding": INVITE_MAX_OUTSTANDING, "default_days": 30,
            "newcomers_only": INVITE_NEWCOMERS_ONLY}


def _close_attempt(db: Session, h: str, status: str, tx_hash) -> None:
    try:
        db.execute(sql_text("UPDATE invite_code SET status = :st, escrow_tx = :tx, closed_at = :now "
                            "WHERE code_hash = :h AND status = 'pending'"), {"st": status, "tx": tx_hash, "now": _now(), "h": h})
        db.commit()
    except Exception:
        logger.error("invites: could not mark attempt %s as %s", h[:12], status, exc_info=True)
        db.rollback()


def _note_sent(db: Session, h: str, tx_hash: str) -> None:
    """patch_invite_reconcile: the transfer for this attempt has been sent; keep its hash on the pending row."""
    db.execute(sql_text("UPDATE invite_code SET escrow_tx = :tx WHERE code_hash = :h AND status = 'pending'"),
               {"tx": tx_hash, "h": h})
    db.commit()


STRANDED_AFTER_S = int(os.getenv("INVITE_STRANDED_AFTER_S", "900"))


def _receipt_status(tx_hash: str):
    """1 or 0 once the transaction is mined, None while it is not known. Replaced in tests."""
    from relay_wallet import w3
    try:
        r = w3.eth.get_transaction_receipt(tx_hash)
    except Exception:
        return None
    return None if r is None else int(r.status)


def reconcile_stranded(db: Session, older_than_s: int | None = None) -> dict:
    """patch_invite_reconcile (report of 2026-12-23): settle the attempts that never became invitations.

    An attempt's row is written before the sponsor's VSP moves. If the process stops between the transfer and
    the row's last update, or the receipt is not seen in time, the row stays 'pending' or 'unconfirmed' and
    nothing looked at it again: VSP could sit in escrow with no code issued and no record that it was owed.

    For each such row older than `older_than_s`:
      no transfer was sent           -> 'failed' (nothing moved)
      the transfer reverted          -> 'failed' (nothing moved)
      the transfer confirmed         -> the VSP is returned to the sponsor (the code was never given to
                                        anyone), the row is 'failed' with the refund hash on it
      the transfer is not yet known  -> left for the next sweep
    A row is claimed with a conditional update before anything is paid, so two sweeps cannot both pay."""
    age = STRANDED_AFTER_S if older_than_s is None else int(older_than_s)
    cutoff = _now() - timedelta(seconds=age)
    rows = db.execute(sql_text("SELECT * FROM invite_code WHERE status IN ('pending', 'unconfirmed') "
                               "AND refund_tx IS NULL AND created_at < :t"), {"t": cutoff}).all()
    out = {"failed": 0, "returned": 0, "waiting": 0}
    try:  # patch_invite_return_interrupted
        stuck = interrupted_returns(db, age)
        if stuck:
            out["interrupted"] = len(stuck)
            logger.error("invites: %d return(s) were claimed and never recorded as paid — check the escrow wallet's "
                         "transfers and settle by hand: %s", len(stuck), [(h[:12], s_, a) for h, s_, a in stuck[:10]])
            try:
                import notify
                notify.send_alert("invite_return_interrupted",
                                  f"{len(stuck)} invitation return(s) need settling by hand", count=len(stuck))
            except Exception:
                pass
    except Exception:
        logger.warning("invites: could not look for interrupted returns", exc_info=True)
    for r in rows:
        row = _row(r)
        h, tx = row["code_hash"], row.get("escrow_tx")
        status = _receipt_status(tx) if tx else 0
        if status is None:
            out["waiting"] += 1
            continue
        if status == 0:
            n = db.execute(sql_text("UPDATE invite_code SET status = 'failed', closed_at = :now WHERE code_hash = :h "
                                    "AND status IN ('pending', 'unconfirmed') AND refund_tx IS NULL"),
                           {"now": _now(), "h": h}).rowcount
            db.commit()
            out["failed"] += 1 if n == 1 else 0
            continue
        # the sponsor's VSP is in escrow and no one holds the code: claim the row, then pay it back
        n = db.execute(sql_text("UPDATE invite_code SET status = 'failed', closed_at = :now, refund_tx = 'returning' "
                                "WHERE code_hash = :h AND status IN ('pending', 'unconfirmed') AND refund_tx IS NULL"),
                       {"now": _now(), "h": h}).rowcount
        db.commit()
        if n != 1:
            continue
        try:
            paid = escrow_pay(row["sponsor"], int(row["amount_wei"]))
        except PayoutUnconfirmed as u:
            _record_refund(db, h, u.tx_hash)
            logger.error("invites: return %s of stranded attempt %s sent but UNCONFIRMED; reconcile by hand", u.tx_hash, h[:12])
            out["returned"] += 1
            continue
        except Exception:
            # nothing moved: put the row back as it was so the next sweep tries again
            db.execute(sql_text("UPDATE invite_code SET status = 'unconfirmed', closed_at = NULL, refund_tx = NULL "
                                "WHERE code_hash = :h AND status = 'failed' AND refund_tx = 'returning'"), {"h": h})
            db.commit()
            logger.error("invites: could not return stranded attempt %s; will retry", h[:12], exc_info=True)
            out["waiting"] += 1
            continue
        _record_refund(db, h, paid)
        logger.warning("invites: returned %s wei to %s for stranded attempt %s (tx %s)", row["amount_wei"],
                       row["sponsor"], h[:12], paid)
        out["returned"] += 1
    return out


@router.post("/api/invites")
def invites_issue(body: IssueIn, db: Session = Depends(get_db)):
    try:
        amount = Decimal(body.amount_vsp)
    except InvalidOperation:
        raise HTTPException(400, "amount_vsp must be a number")
    if not (INVITE_MIN_VSP <= amount <= INVITE_MAX_VSP):
        raise HTTPException(400, f"Amount must be between {INVITE_MIN_VSP} and {INVITE_MAX_VSP} VSP")
    if not (1 <= body.expires_days <= INVITE_MAX_DAYS):
        raise HTTPException(400, f"Expiry must be between 1 and {INVITE_MAX_DAYS} days")
    sponsor = (body.permit.owner or "").lower()
    if not _is_address(sponsor):
        raise HTTPException(400, "Permit owner must be an address")
    if not valid_post_id(body.post_id):  # patch_invite_row_first: refused before anything is spent or moved
        raise HTTPException(400, "post_id is not a valid post")
    if held_slots(db, sponsor) >= INVITE_MAX_OUTSTANDING:
        raise HTTPException(429, f"You already have {INVITE_MAX_OUTSTANDING} open invitations; revoke or wait for some to be redeemed")
    # patch_invite_metered: issuing spends relay gas and pays no fee — it stops when the relay is paused or over budget,
    # and one sponsor gets a few an hour
    relay_gate()
    if INVITE_MAX_PER_HOUR > 0 and issued_last_hour(db, sponsor) >= INVITE_MAX_PER_HOUR:
        raise HTTPException(429, f"You can issue {INVITE_MAX_PER_HOUR} invitations an hour; try again later")
    amount_wei = int(amount * WEI)
    # patch_invite_balance: say it before any gas is spent. Without this, a sponsor short of VSP got a permit executed
    # (relay gas) and a transferFrom that reverted on chain (relay gas again), a 60 s wait, and a 502 the browser had
    # usually given up on — i.e. no message at all.
    try:
        held = vsp_balance(sponsor)
    except Exception as e:
        logger.warning("invites: balance read failed for %s: %s", sponsor[:10], e)
        raise HTTPException(503, "Could not read your VSP balance right now; try again in a moment")
    if held < amount_wei:
        raise HTTPException(400, f"You hold {_vsp(held)} VSP; the invitation needs {_vsp(amount_wei)}")
    # patch_invite_row_first: the row is written BEFORE the sponsor's VSP moves, as 'pending', and becomes 'open'
    # only once the pull has confirmed. If the row cannot be written, nothing is pulled. If the pull fails, the row
    # stays as a record ('failed', or 'unconfirmed' with the hash when the transfer was sent and not seen).
    escrow_precheck(sponsor, amount_wei, body.permit)
    code = new_code()
    h = code_hash(code)
    expires = _now() + timedelta(days=body.expires_days)
    db.execute(sql_text(
        "INSERT INTO invite_code (code_hash, sponsor, amount_wei, created_at, expires_at, escrow_tx, status, post_id) "
        "VALUES (:h, :s, :a, :c, :e, NULL, 'pending', :p)"),
        {"h": h, "s": sponsor, "a": str(amount_wei), "c": _now(), "e": expires, "p": body.post_id})
    db.commit()
    # patch_invite_reconcile (report of 2026-12-23): the limits are measured again now that this attempt's row is
    # on record. Checked only before the insert, requests sent together each read the same counts and all passed.
    # Measured after it, each sees the others: sent together they may all be refused, never all admitted.
    if held_slots(db, sponsor) > INVITE_MAX_OUTSTANDING:
        _close_attempt(db, h, "failed", None)
        raise HTTPException(429, f"You already have {INVITE_MAX_OUTSTANDING} open invitations; revoke or wait for some to be redeemed")
    if INVITE_MAX_PER_HOUR > 0 and issued_last_hour(db, sponsor) > INVITE_MAX_PER_HOUR:
        _close_attempt(db, h, "failed", None)
        raise HTTPException(429, f"You can issue {INVITE_MAX_PER_HOUR} invitations an hour; try again later")
    _token_sent = _on_sent.set(lambda sent: _note_sent(db, h, sent))
    try:
        tx = escrow_pull(sponsor, amount_wei, body.permit)
    except EscrowUnconfirmed as e:
        _close_attempt(db, h, "unconfirmed", e.tx_hash)
        raise
    except Exception:
        _close_attempt(db, h, "failed", None)
        raise
    finally:
        _on_sent.reset(_token_sent)
    opened = db.execute(sql_text("UPDATE invite_code SET status = 'open', escrow_tx = :tx WHERE code_hash = :h AND status = 'pending'"),
                        {"tx": tx, "h": h}).rowcount
    db.commit()
    if opened != 1:
        # the attempt was settled by the reconciler while this request was still waiting: no code is handed out
        raise HTTPException(502, f"The escrow transfer confirmed late (tx {tx}) and the attempt had been closed. "
                                 "No invitation was created; any VSP that reached escrow is returned automatically.")
    _tx_log(db, tx, sponsor, "invite_escrow", amount)
    funnel_count(db, "invite_issued")  # patch_funnel
    return {"code": code, "code_hash": h, "amount_vsp": _vsp(amount_wei), "expires_at": _iso(expires), "escrow_tx": tx,
            "sponsor": sponsor, "post_id": body.post_id}


@router.get("/api/invites/peek")
def invites_peek(code: str = Query(...), db: Session = Depends(get_db)):
    row = _get_by_hash(db, code_hash(normalize_code(code)))
    if not row:
        raise HTTPException(404, "No such invitation")
    status = row["status"]
    if status == "open" and _as_dt(row["expires_at"]) <= _now():
        status = "expired"
    return {"status": status, "amount_vsp": row["amount_vsp"], "expires_at": row["expires_at"], "post_id": row["post_id"]}


@router.post("/api/invites/redeem")
def invites_redeem(body: RedeemIn, db: Session = Depends(get_db)):
    addr = (body.address or "").lower()
    if not _is_address(addr):
        raise HTTPException(400, "address must be a wallet address")
    h = code_hash(normalize_code(body.code))
    row = _get_by_hash(db, h)
    if not row:
        raise HTTPException(404, "No such invitation")
    if row["status"] != "open":
        raise HTTPException(409, f"This invitation was already {row['status']}")
    if _as_dt(row["expires_at"]) <= _now():
        raise HTTPException(409, "This invitation has expired")
    if addr == row["sponsor"]:
        raise HTTPException(400, "An invitation cannot be redeemed by its sponsor")
    if INVITE_NEWCOMERS_ONLY and (vsp_balance(addr) > 0 or _has_stake(db, addr)):  # patch_invites_4: knob, default off
        raise HTTPException(409, "Invitations are for newcomers: this wallet already holds or has staked VSP")
    # claim the row first (one redemption per code even under concurrent requests), then pay
    n = db.execute(sql_text(
        "UPDATE invite_code SET status = 'redeemed', redeemed_by = :a, redeemed_at = :now WHERE code_hash = :h AND status = 'open'"),
        {"a": addr, "now": _now(), "h": h}).rowcount
    db.commit()
    if n != 1:
        raise HTTPException(409, "This invitation was just redeemed")
    try:
        tx = escrow_pay(addr, int(row["amount_wei"]))
    except PayoutUnconfirmed as u:
        # patch_invite_claim_first: sent but not confirmed — the code stays redeemed (reopening it could pay twice)
        db.execute(sql_text("UPDATE invite_code SET redeem_tx = :tx WHERE code_hash = :h"), {"tx": u.tx_hash, "h": h})
        db.commit()
        logger.error("invite payout %s for %s sent but UNCONFIRMED — invitation stays redeemed; reconcile", u.tx_hash, h[:12])
        _tx_log(db, u.tx_hash, addr, "invite_redeem", Decimal(int(row["amount_wei"])) / WEI)
        return {"amount_vsp": row["amount_vsp"], "tx_hash": u.tx_hash, "status": "redeemed", "pending": True}
    except Exception as e:
        db.execute(sql_text("UPDATE invite_code SET status = 'open', redeemed_by = NULL, redeemed_at = NULL "
                            "WHERE code_hash = :h AND status = 'redeemed' AND redeemed_by = :a AND redeem_tx IS NULL"), {"h": h, "a": addr})
        db.commit()
        raise HTTPException(502, f"Payout failed, the invitation is still open: {str(e)[:200]}")
    db.execute(sql_text("UPDATE invite_code SET redeem_tx = :tx WHERE code_hash = :h"), {"tx": tx, "h": h})
    db.commit()
    _tx_log(db, tx, addr, "invite_redeem", Decimal(int(row["amount_wei"])) / WEI)
    funnel_count(db, "invite_redeemed")  # patch_funnel
    return {"amount_vsp": row["amount_vsp"], "tx_hash": tx, "status": "redeemed"}


@router.post("/api/invites/revoke")
def invites_revoke(body: RevokeIn, db: Session = Depends(get_db)):
    row = _get_by_hash(db, body.code_hash)
    if not row:
        raise HTTPException(404, "No such invitation")
    if abs(int(time.time()) - int(body.ts)) > REVOKE_SIGNATURE_WINDOW_SEC:
        raise HTTPException(400, "Signature is too old; sign again")
    from eth_account import Account
    from eth_account.messages import encode_defunct
    try:
        signer = Account.recover_message(encode_defunct(text=revoke_message(body.code_hash, body.ts)), signature=body.signature).lower()
    except Exception:
        raise HTTPException(400, "Bad signature")
    if signer != row["sponsor"]:
        raise HTTPException(403, "Only the sponsor can revoke this invitation")
    if row["status"] != "open":
        raise HTTPException(409, f"This invitation was already {row['status']}")
    # patch_invite_claim_first: claim the row, then pay — one refund per invitation even with requests in flight
    try:
        tx, confirmed = _refund(db, row, "revoked")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"Refund failed, the invitation is still open: {str(e)[:200]}")
    _tx_log(db, tx, row["sponsor"], "invite_refund", Decimal(int(row["amount_wei"])) / WEI)
    out = {"status": "revoked", "refund_tx": tx, "amount_vsp": row["amount_vsp"]}
    if not confirmed:
        out["pending"] = True
    return out


@router.get("/api/invites")
def invites_list(sponsor: str = Query(...), db: Session = Depends(get_db)):
    s = (sponsor or "").lower()
    if not _is_address(s):
        raise HTTPException(400, "sponsor must be a wallet address")
    expire_due(db)
    # patch_invite_row_first: attempts that never became an invitation are not listed
    rows = db.execute(sql_text("SELECT * FROM invite_code WHERE sponsor = :s AND status NOT IN ('pending', 'failed', 'unconfirmed') "
                               "ORDER BY created_at DESC LIMIT 200"), {"s": s}).all()
    out = []
    for r in rows:
        d = _row(r)
        d.pop("sponsor", None)
        out.append(d)
    return {"sponsor": s, "open": sum(1 for d in out if d["status"] == "open"), "max_outstanding": INVITE_MAX_OUTSTANDING, "invites": out}


@router.get("/api/invites/escrow")
def invites_escrow(db: Session = Depends(get_db)):
    """Reconcile: the escrow wallet must hold at least the open total (it may hold more: legacy fee VSP)."""
    open_wei = open_total_wei(db)
    stranded_wei = stranded_total_wei(db)  # patch_invite_reconcile: owed too, until the reconciler settles them
    bal = vsp_balance(escrow_address())
    return {"escrow_address": escrow_address(), "open_vsp": _vsp(open_wei), "unsettled_vsp": _vsp(stranded_wei),
            "escrow_balance_vsp": _vsp(bal), "covered": bal >= open_wei + stranded_wei}


def _tx_log(db: Session, tx_hash: str, user: str, action: str, amount_vsp: Decimal) -> None:
    """Show the movement in the user's Transactions view (the watcher confirms it). Best effort."""
    try:
        from config import VSP_TOKEN_ADDRESS
        from tx_log import record_pending
        record_pending(db, tx_hash, user, VSP_TOKEN_ADDRESS or "0x", "0x", action, float(amount_vsp))
        db.commit()
    except Exception:
        db.rollback()
        logger.debug("tx_log skipped for %s", action, exc_info=True)
