# app/fee_collector.py — patch_relay_gas_fee
"""
Collect the relay's gas-indexed fee AFTER the user's action has confirmed.

The relay quotes the fee at submission (relay.py) and records it on the tx_log
row (fee_charge_vsp, fee_status='pending'). The worker's indexer poll loop
calls collect_due_fees() right after resolve_pending_txs(): for every row that
is now 'confirmed' it sends VSPToken.transferFrom(user -> TREASURY, fee) from
the relay wallet, which the user has authorised with a standing EIP-2612
allowance (the "collector" allowance signed in the client). Reverted or dropped
actions are waived — the user never pays for a failure.

No contract carries any fee knowledge: the amount is the relay's own quote.
patch_fee_collector: with FEE_COLLECTOR_ADDRESS set, the relay calls
FeeCollector.collect(user, amount, ref) — the user's allowance names that
verified contract, which caps every call (5 VSP) and every user per day
(25 VSP) and can be paused by the Guardian. A user whose allowance still names
the relay wallet (permitted before the switch) is collected the legacy way
(transferFrom) until their next action re-permits the contract; clients learn
the new spender from /relay/config and /relay/fee-policy, and a permit naming
the relay wallet from a not-yet-reloaded client is still accepted meanwhile.

Failure policy: a collection that reverts (allowance revoked, balance gone)
counts as an attempt; after MAX_ATTEMPTS the row is 'failed' and left for the
operator (dashboard: fee_status). Nonce collisions with the app process (which
sends from the same relay wallet) surface as send errors and are simply
retried on the next poll.
"""
import logging
import os

from web3 import Web3

from tx_log import (get_fees_due, waive_fees_for_failed, mark_fee_collected, mark_fee_attempt,
                    claim_fee, claimed_at_block, get_fees_collecting, release_fee, known_fee_hashes)

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = int(os.getenv("RELAY_FEE_COLLECT_MAX_ATTEMPTS", "5"))
BATCH = int(os.getenv("RELAY_FEE_COLLECT_BATCH", "10"))

_TRANSFER_FROM_ABI = [{
    "inputs": [{"name": "from", "type": "address"}, {"name": "to", "type": "address"},
               {"name": "value", "type": "uint256"}],
    "name": "transferFrom", "outputs": [{"type": "bool"}],
    "stateMutability": "nonpayable", "type": "function",
}, {
    "inputs": [{"name": "owner", "type": "address"}, {"name": "spender", "type": "address"}],
    "name": "allowance", "outputs": [{"type": "uint256"}], "stateMutability": "view", "type": "function",
}]
# patch_fee_collector: core/src/FeeCollector.sol
_FEE_COLLECTOR_ABI = [{
    "inputs": [{"name": "user", "type": "address"}, {"name": "amount", "type": "uint256"}, {"name": "ref", "type": "bytes32"}],
    "name": "collect", "outputs": [], "stateMutability": "nonpayable", "type": "function",
}, {
    "inputs": [], "name": "paused", "outputs": [{"type": "bool"}], "stateMutability": "view", "type": "function",
}]

# patch_fee_collect_once: a fee is collected at most once per action. The collection is sent first and the row marked
# afterwards, so a send whose confirmation was never seen (connection lost after broadcast, worker restarted) left the
# row pending and the next pass collected again. FeeCollector.collect emits FeeCollected(user, amount, ref, collector)
# with ref = the relayed action's hash; before collecting, the chain is asked whether that event already exists.
FEE_COLLECTED_TOPIC = "0x" + Web3.keccak(text="FeeCollected(address,uint256,bytes32,address)").hex().removeprefix("0x")
COLLECTED_LOOKBACK_BLOCKS = int(os.getenv("RELAY_FEE_COLLECTED_LOOKBACK_BLOCKS", "2000"))  # public RPCs cap log ranges near 2048


def find_collected(user: str, tx_hash: str, wallet=None) -> str | None:
    """The hash of the transaction that already collected the fee for this action, if one is on chain within the
    lookback; None if there is none. Raises if the chain cannot be asked. Only the FeeCollector route leaves such a
    record — with no FeeCollector configured this returns None."""
    from config import FEE_COLLECTOR_ADDRESS
    if not FEE_COLLECTOR_ADDRESS or not tx_hash:
        return None
    w3 = (wallet or _wallet())[0]
    head = int(w3.eth.block_number)
    logs = w3.eth.get_logs({
        "address": Web3.to_checksum_address(FEE_COLLECTOR_ADDRESS),
        "fromBlock": max(0, head - COLLECTED_LOOKBACK_BLOCKS), "toBlock": head,
        "topics": [FEE_COLLECTED_TOPIC,
                   "0x" + Web3.to_checksum_address(user)[2:].lower().rjust(64, "0"),
                   "0x" + _ref_bytes32(tx_hash).hex()],
    })
    if not logs:
        return None
    h = logs[0]["transactionHash"]
    h = h if isinstance(h, str) else h.hex()
    return h if h.startswith("0x") else "0x" + h


# ── patch_fee_claim_before_send (report of 2026-12-25) ───────────────────────────────────────────────────────────
TRANSFER_TOPIC = "0x" + Web3.keccak(text="Transfer(address,address,uint256)").hex().removeprefix("0x")
SETTLE_AFTER_BLOCKS = int(os.getenv("RELAY_FEE_SETTLE_AFTER_BLOCKS", "150"))      # a claim younger than this may still be in flight
SEARCH_MAX_BLOCKS = int(os.getenv("RELAY_FEE_SEARCH_MAX_BLOCKS", "400000"))       # beyond this a claimed row is left for a person
_LOG_CHUNK = 2000                                                                  # public RPCs cap log ranges near 2048


def _topic_addr(a: str) -> str:
    return "0x" + Web3.to_checksum_address(a)[2:].lower().rjust(64, "0")


def _hex(h) -> str:
    h = h if isinstance(h, str) else h.hex()
    return h if h.startswith("0x") else "0x" + h


def find_collection_since(user: str, tx_hash: str, amount_wei: int, from_block: int, known: set, wallet=None,
                          head: int | None = None) -> str | None:
    """The transaction that collected this fee, searched from the height the row was claimed at up to the head:
    a FeeCollected record carrying this action's hash, or (the legacy route leaves no such record) a transfer
    of exactly this amount from the user to the treasury that no other fee row has on record. None when the
    whole range holds neither. Raises if any part of the range cannot be read: 'not found' is only ever
    said of a range that was read in full."""
    from config import FEE_COLLECTOR_ADDRESS, TREASURY_ADDRESS, VSP_TOKEN_ADDRESS
    w3 = (wallet or _wallet())[0]
    head = int(w3.eth.block_number) if head is None else int(head)
    start = max(0, int(from_block))
    if head - start > SEARCH_MAX_BLOCKS:
        raise RuntimeError(f"range {start}-{head} is longer than {SEARCH_MAX_BLOCKS} blocks")
    known = {str(k).lower() for k in (known or ())}
    lo = start
    while lo <= head:
        hi = min(head, lo + _LOG_CHUNK - 1)
        if FEE_COLLECTOR_ADDRESS and tx_hash:
            logs = w3.eth.get_logs({"address": Web3.to_checksum_address(FEE_COLLECTOR_ADDRESS), "fromBlock": lo, "toBlock": hi,
                                    "topics": [FEE_COLLECTED_TOPIC, _topic_addr(user), "0x" + _ref_bytes32(tx_hash).hex()]})
            if logs:
                return _hex(logs[0]["transactionHash"])
        logs = w3.eth.get_logs({"address": Web3.to_checksum_address(VSP_TOKEN_ADDRESS), "fromBlock": lo, "toBlock": hi,
                                "topics": [TRANSFER_TOPIC, _topic_addr(user), _topic_addr(TREASURY_ADDRESS)]})
        for lg in logs:
            data = lg["data"]
            data = data if isinstance(data, (bytes, bytearray)) else bytes.fromhex(str(data).removeprefix("0x"))
            h = _hex(lg["transactionHash"])
            if int.from_bytes(bytes(data)[:32], "big") == int(amount_wei) and h.lower() not in known:
                return h
        lo = hi + 1
    return None


def settle_claimed(db, *, find_since=None, head=None, limit: int = BATCH) -> dict:
    """Rows left 'collecting' by a pass that did not finish: recorded as collected if the chain shows the
    collection, due again if the chain, read in full since the claim, shows none. A row whose range cannot be
    read stays as it is: it is never sent again on a guess."""
    out = {"found": 0, "released": 0, "waiting": 0}
    rows = get_fees_collecting(db, limit=limit)
    if not rows:
        return out
    wallet = None
    if head is None:
        wallet = _wallet()
        head = int(wallet[0].eth.block_number)
    for row in rows:
        at = claimed_at_block(getattr(row, "fee_error", None))
        if at is None or int(head) - at < SETTLE_AFTER_BLOCKS:
            out["waiting"] += 1
            continue
        amount_wei = int(round(float(row.fee_charge_vsp) * 1e18))
        try:
            known = known_fee_hashes(db, row.user_address)
            if find_since is not None:
                prior = find_since(row.user_address, getattr(row, "tx_hash", "") or "", amount_wei, at, known)
            else:
                wallet = wallet or _wallet()
                prior = find_collection_since(row.user_address, getattr(row, "tx_hash", "") or "", amount_wei, at, known,
                                              wallet, head)
        except Exception as e:
            logger.error("fee_collector: cannot settle claimed tx_log %d (claimed at block %d): %s — left as it is",
                         row.id, at, e)
            out["waiting"] += 1
            continue
        if prior:
            mark_fee_collected(db, row.id, prior, float(row.fee_charge_vsp))
            db.commit()
            out["found"] += 1
            logger.warning("fee collection found on chain for claimed tx_log %d: %s — recorded", row.id, prior)
        else:
            release_fee(db, row.id, f"claimed at block {at}: no collection on chain up to {int(head)}")
            db.commit()
            out["released"] += 1
            logger.warning("no collection on chain for claimed tx_log %d since block %d — due again", row.id, at)
    return out


def collect_route(fee_collector: str, allowance_contract: int, allowance_legacy: int, amount_wei: int) -> str:
    """Pure: which path collects this fee. 'contract' when the FeeCollector is deployed and the user's allowance
    to it covers the fee; 'legacy' (relay-wallet transferFrom) only while the contract is unset, or for a user
    whose allowance still names the relay wallet and not yet the contract; 'none' when neither can pay (the
    attempt is still made on the preferred path so the revert is recorded)."""
    if not fee_collector:
        return "legacy"
    if allowance_contract >= amount_wei:
        return "contract"
    if allowance_legacy >= amount_wei:
        return "legacy"
    return "contract"


def fee_allowance_wei(allowance_of, user: str, collector: str, legacy: str, needed_wei: int) -> int:
    """patch_fee_collector_2: the allowance that will pay this fee — the user's allowance to the advertised
    collector (the FeeCollector contract once deployed), or, during the transition, to the relay wallet for
    a user who has not re-permitted yet. Mirrors collect_route: the pre-flight check and the collector agree.
    `allowance_of(user, spender) -> int` is injected (the relay passes the token contract's call)."""
    have = int(allowance_of(user, collector))
    if have < needed_wei and legacy and legacy.lower() != (collector or "").lower():
        have = max(have, int(allowance_of(user, legacy)))
    return have


def _ref_bytes32(tx_hash: str) -> bytes:
    """The relayed action's tx hash as the FeeCollected ref (zero-padded if shorter)."""
    h = (tx_hash or "").lower().removeprefix("0x")
    try:
        b = bytes.fromhex(h)
    except ValueError:
        b = b""
    return b[:32].rjust(32, b"\0")


def _wallet():
    """The relay wallet (KMS-backed, patch_kms_relay) — imported lazily so the
    worker only touches the signer when there is a fee to collect."""
    # patch_fee_send_confirmed: the signer that raises when the receipt does not arrive — a fee is recorded as
    # collected only once its transaction is seen to have succeeded
    from relay_wallet import w3, account, sign_and_send_confirmed, TxRevertedError
    return w3, account, sign_and_send_confirmed, TxRevertedError


def _send_collect(user: str, amount_wei: int, treasury: str, token: str, wallet=None, tx_hash: str = "") -> str:
    w3, account, sign_and_send, _ = wallet or _wallet()
    from config import RELAY_FEE_COLLECT_GAS, RELAY_FEE_COLLECT_GAS_CONTRACT, FEE_COLLECTOR_ADDRESS
    tok = w3.eth.contract(address=Web3.to_checksum_address(token), abi=_TRANSFER_FROM_ABI)
    u = Web3.to_checksum_address(user)
    route = "legacy"
    if FEE_COLLECTOR_ADDRESS:
        fc_addr = Web3.to_checksum_address(FEE_COLLECTOR_ADDRESS)
        a_new = tok.functions.allowance(u, fc_addr).call()
        a_old = tok.functions.allowance(u, account.address).call()
        route = collect_route(FEE_COLLECTOR_ADDRESS, a_new, a_old, int(amount_wei))
    if route == "contract":
        fc = w3.eth.contract(address=fc_addr, abi=_FEE_COLLECTOR_ABI)
        tx = fc.functions.collect(u, int(amount_wei), _ref_bytes32(tx_hash)).build_transaction(
            {"from": account.address, "gas": int(RELAY_FEE_COLLECT_GAS_CONTRACT)})
        logger.info("fee collect via FeeCollector %s user=%s", fc_addr, user[:10])
    else:
        tx = tok.functions.transferFrom(u, Web3.to_checksum_address(treasury), int(amount_wei)).build_transaction(
            {"from": account.address, "gas": int(RELAY_FEE_COLLECT_GAS)})
        if FEE_COLLECTOR_ADDRESS:
            logger.info("fee collect legacy transferFrom (allowance not yet on the FeeCollector) user=%s", user[:10])
    return sign_and_send(tx)


def sent_unconfirmed(err) -> bool:
    """patch_fee_send_confirmed: was the transaction handed to the network without its outcome being seen? Then
    the row stays claimed and a later pass settles it from the chain; nothing is sent again on this error."""
    try:
        from tx_signer import TxTimeoutError
    except Exception:
        return False
    return isinstance(err, TxTimeoutError)


def collect_due_fees(db, *, send=None, find=None, find_since=None, head=None, limit: int = BATCH) -> dict:
    """One pass. `send` is injectable for tests: send(user, amount_wei) -> tx hash; so is `find`:
    find(user, action_tx_hash) -> the hash of an existing collection, or None; and `find_since`/`head` for the
    rows an earlier pass claimed and did not finish (see settle_claimed).
    Returns counts {waived, collected, failed, retried} (+ "found": collections that were already on chain,
    "released"/"waiting" for claimed rows)."""
    from config import RELAY_FEE_ENABLED, TREASURY_ADDRESS, VSP_TOKEN_ADDRESS
    out = {"waived": 0, "collected": 0, "failed": 0, "retried": 0}
    try:
        out["waived"] = waive_fees_for_failed(db)
        db.commit()
    except Exception as e:
        logger.warning("fee_collector: waive sweep failed: %s", e)
        db.rollback()
    if not RELAY_FEE_ENABLED:
        return out
    # patch_fee_claim_before_send: first, the rows an earlier pass claimed and never recorded
    try:
        if send is None or find_since is not None:
            st = settle_claimed(db, find_since=find_since, head=head, limit=limit)
            for k, v in st.items():
                if v:
                    out[k] = out.get(k, 0) + v
    except Exception as e:
        logger.warning("fee_collector: settling claimed rows failed: %s", e)
        db.rollback()
    rows = get_fees_due(db, limit=limit, max_attempts=MAX_ATTEMPTS)
    if not rows:
        return out
    wallet = None
    for row in rows:
        amount_wei = int(round(float(row.fee_charge_vsp) * 1e18))
        # patch_fee_collect_once: never collect what the chain says was already collected
        action_hash = getattr(row, "tx_hash", "") or ""
        try:
            if find is not None:
                prior = find(row.user_address, action_hash)
            elif send is None:
                wallet = wallet or _wallet()
                prior = find_collected(row.user_address, action_hash, wallet)
            else:
                prior = None
        except Exception as e:
            if int(row.fee_attempts or 0) > 0:
                # a retry whose earlier send may have landed: without the chain's answer, do not send again
                logger.warning("fee_collector: cannot check for an earlier collection of tx_log %d (%s) — skipped this pass", row.id, e)
                out["retried"] += 1
                continue
            prior = None
        if prior:
            mark_fee_collected(db, row.id, prior, float(row.fee_charge_vsp))
            db.commit()
            out["found"] = out.get("found", 0) + 1
            logger.warning("fee already collected on chain: tx_log %d user=%s tx=%s — marked, not sent again", row.id, row.user_address[:10], prior)
            continue
        # patch_fee_claim_before_send: the row is claimed, and the claim committed, before anything is sent.
        # A pass that cannot claim it (another pass has) leaves it alone.
        try:
            if head is not None:
                at_block = int(head)
            elif send is None:
                wallet = wallet or _wallet()
                at_block = int(wallet[0].eth.block_number)
            else:
                at_block = 0
            if not claim_fee(db, row.id, at_block):
                db.rollback()
                continue
            db.commit()
        except Exception as e:
            db.rollback()
            logger.warning("fee_collector: could not claim tx_log %d (%s) — skipped this pass", row.id, e)
            out["retried"] += 1
            continue
        try:
            if send is not None:
                fee_tx = send(row.user_address, amount_wei)
            else:
                wallet = wallet or _wallet()
                fee_tx = _send_collect(row.user_address, amount_wei, TREASURY_ADDRESS, VSP_TOKEN_ADDRESS, wallet,
                                       tx_hash=getattr(row, "tx_hash", "") or "")
            mark_fee_collected(db, row.id, fee_tx, float(row.fee_charge_vsp))
            db.commit()
            out["collected"] += 1
            logger.info("fee collected: tx_log %d user=%s fee=%.6f VSP tx=%s",
                        row.id, row.user_address[:10], float(row.fee_charge_vsp), fee_tx)
        except Exception as e:
            db.rollback()
            # patch_fee_send_confirmed: TxTimeoutError, the base class, so a plain receipt timeout is handled the
            # same way as an RPC failure after the broadcast (its subclass): in both the transfer may still land
            if sent_unconfirmed(e):
                # sent, outcome not seen: the row stays claimed and is settled from the chain by a later pass
                out["retried"] += 1
                logger.warning("fee collection sent but not confirmed: tx_log %d (%s) — left claimed", row.id, e)
                continue
            # a revert (allowance revoked / balance gone) is final after MAX_ATTEMPTS; a
            # transport or nonce error is retried next pass (mark_fee_attempt makes the claimed row due again)
            final = (int(row.fee_attempts) + 1) >= MAX_ATTEMPTS
            try:
                mark_fee_attempt(db, row.id, f"{type(e).__name__}: {e}", final)
                db.commit()
            except Exception as e2:
                logger.warning("fee_collector: could not record attempt for %d: %s", row.id, e2)
                db.rollback()
            out["failed" if final else "retried"] += 1
            logger.warning("fee collection %s: tx_log %d user=%s fee=%.6f: %s",
                           "FAILED (final)" if final else "retry", row.id, row.user_address[:10],
                           float(row.fee_charge_vsp), e)
    return out
