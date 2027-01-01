# app/relay.py
"""
Gasless meta-transaction relay.
Pattern: submit tx -> wait for receipt -> update DB -> return authoritative state.
"""

import json
import logging
import os  # patch_postreview_memo_dark
from pathlib import Path

from fastapi import APIRouter, HTTPException, Depends, Request, Query
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from web3 import Web3
from web3.logs import DISCARD

from config import FORWARDER_ADDRESS, POST_REGISTRY_ADDRESS
from db import get_db
from relay_wallet import w3, account as _relay_account, sign_and_send, TxRevertedError  # patch_bundle10_relay_key_separation
from fee_calculator import is_fee_exempt, quote_relay_fee, FeeOracleUnavailable, billed_gas as _billed_gas  # patch_relay_gas_fee / _4
from fee_calculator import QuoteBook  # patch_relay_quote_book
from config import RELAY_FEE_QUOTE_TTL_SEC  # patch_relay_quote_book

# patch_relay_quote_book: the quotes this relay issued, so a submission is held to them and not to the client's word
_quote_book = QuoteBook(ttl_sec=RELAY_FEE_QUOTE_TTL_SEC)

# patch_relay_one_in_flight: one request per sender at a time. The same signed request sent several times at once
# passed verification each time (the nonce is only spent on chain), and every copy but one reverted at the relay's
# expense. A wallet signs its actions one after another, so a second request while one is in flight is refused.
import threading as _threading
_in_flight: set[str] = set()
_in_flight_lock = _threading.Lock()


def _enter_flight(sender: str) -> bool:
    k = (sender or "").lower()
    with _in_flight_lock:
        if k in _in_flight:
            return False
        _in_flight.add(k)
        return True


def _leave_flight(sender: str) -> None:
    with _in_flight_lock:
        _in_flight.discard((sender or "").lower())
from config import VSP_ADDRESS  # patch_bundle10_relay_key_separation: dropped unused MM fee-wallet alias
from moderation import check_content
from rate_limit import relay_rate_limit
from relay_pause import refuse_if_paused as _refuse_if_paused  # patch_relay_pause
from relay_guard import check_relay_request, GuardError, record_revert  # patch_f7rg_relay_guard_wirein
import relay_guard  # patch_relay_permit_means
import relay_permits  # patch_relay_permit_means

logger = logging.getLogger(__name__)

# patch_bundle04b2: /api/relay (sync) + _relay_sync + _get_post_registry
# + trigger_reindex import removed. Frontend now calls /api/relay/async
# exclusively (since bundle 4b-1). The synchronous post-success path
# (receipt wait, reindex, cache busts) was duplicated work — the
# indexer's normal poll cycle handles all of it.

# VSP token ABI for fee collection
_VSP_FEE_ABI = [
    {"inputs":[{"name":"from","type":"address"},{"name":"to","type":"address"},
               {"name":"value","type":"uint256"}],
     "name":"transferFrom","outputs":[{"type":"bool"}],
     "stateMutability":"nonpayable","type":"function"},
    {"inputs":[{"name":"owner","type":"address"},{"name":"spender","type":"address"}],
     "name":"allowance","outputs":[{"type":"uint256"}],
     "stateMutability":"view","type":"function"},
    {"inputs":[{"name":"account","type":"address"}],
     "name":"balanceOf","outputs":[{"type":"uint256"}],
     "stateMutability":"view","type":"function"},
]

def _detect_tx_type(calldata_hex, to_addr):
    """Detect transaction type and value from calldata."""
    sel = calldata_hex[:8].lower()  # patch_relay_selector_case
    tx_type = "unknown"
    tx_value_vsp = 0
    if sel == "84c08ed3":  # createClaim(string)
        tx_type = "claim"
    elif sel == "b6f0b787":  # createLink(uint256,uint256,bool)
        tx_type = "link"
    elif sel == "f99b7d75":  # stake(uint256,uint8,uint256) — legacy
        tx_type = "stake"
        try:
            from eth_abi import decode
            _, _, amt = decode(["uint256","uint8","uint256"], bytes.fromhex(calldata_hex[8:]))
            tx_value_vsp = amt / 1e18
        except: pass
    elif sel == "b1cf8aac":  # setStake(uint256,int256) — current
        tx_type = "stake"
        try:
            from eth_abi import decode
            _, target = decode(["uint256","int256"], bytes.fromhex(calldata_hex[8:]))
            # target is signed; absolute value for telemetry
            tx_value_vsp = abs(target) / 1e18
        except: pass
    elif sel in ("34a33867", "97be5523", "441a3e70"):  # withdraw(uint256,uint8,uint256,bool) + legacy variants
        tx_type = "unstake"
        try:
            from eth_abi import decode
            _, _, amt, _ = decode(["uint256","uint8","uint256","bool"], bytes.fromhex(calldata_hex[8:]))
            tx_value_vsp = amt / 1e18
        except: pass
    elif sel == "095ea7b3":  # approve
        tx_type = "approve"
    elif sel == "a9059cbb":  # transfer
        tx_type = "transfer"
        try:
            from eth_abi import decode
            _, amt = decode(["address","uint256"], bytes.fromhex(calldata_hex[8:]))
            tx_value_vsp = amt / 1e18
        except: pass
    return tx_type, tx_value_vsp

# Known custom errors — selector → human message
from relay_errors import _KNOWN_ERRORS, _decode_revert_reason, _revert_selector_and_arg, SETTLE_FIRST_SELECTOR  # patch_game_b: testable without RPC
from relay_accounting import ExecuteWouldRevert, execute_gas, preflight_call, reverted_cost_wei  # patch_relay_revert_accounting

router = APIRouter()

RECEIPT_TIMEOUT = 30

# Error selectors
DUPLICATE_CLAIM_SELECTOR = "c314bc02"


def _load_abi(name):
    # Resolves in both Docker (/core mount) and bare local runs.
    from chain.abi import load_abi_optional
    return load_abi_optional(name)


FORWARDER_ABI = _load_abi("VerisphereForwarder") or [
    {"inputs":[{"components":[
        {"name":"from","type":"address"},{"name":"to","type":"address"},
        {"name":"value","type":"uint256"},{"name":"gas","type":"uint256"},
        {"name":"deadline","type":"uint48"},{"name":"data","type":"bytes"},
        {"name":"signature","type":"bytes"}
    ],"name":"request","type":"tuple"}],
    "name":"execute","outputs":[],"stateMutability":"payable","type":"function"},
    {"inputs":[{"components":[
        {"name":"from","type":"address"},{"name":"to","type":"address"},
        {"name":"value","type":"uint256"},{"name":"gas","type":"uint256"},
        {"name":"deadline","type":"uint48"},{"name":"data","type":"bytes"},
        {"name":"signature","type":"bytes"}
    ],"name":"request","type":"tuple"}],
    "name":"verify","outputs":[{"name":"","type":"bool"}],"stateMutability":"view","type":"function"},
    {"inputs":[{"name":"owner","type":"address"}],"name":"nonces",
     "outputs":[{"name":"","type":"uint256"}],"stateMutability":"view","type":"function"},
    {"inputs":[{"name":"innerData","type":"bytes"}],"name":"estimateFee",
     "outputs":[{"name":"","type":"uint256"}],"stateMutability":"view","type":"function"},
]

POST_REGISTRY_ABI = _load_abi("PostRegistry") or [
    {"type":"event","name":"PostCreated","anonymous":False,"inputs":[
        {"name":"postId","type":"uint256","indexed":True},
        {"name":"creator","type":"address","indexed":True},
        {"name":"contentType","type":"uint8","indexed":False}
    ]},
]

# Function selectors (first 4 bytes of keccak256)
CREATE_CLAIM_SELECTOR = "84c08ed3"  # keccak256("createClaim(string)")[:4]; was "4a3e1b89" (wrong -> gate skipped)

# patch_postreview_memo_dark: setMemo ships DARK (2026-07-15 ruling). The app
# neither offers memo-writing nor displays memo content until counsel opines
# on intermediary liability — and that must include the RELAY: without this
# gate, a hand-crafted setMemo meta-tx would make this service the publisher-
# of-record for arbitrary third-party content. Relaying is refused unless
# VSP_RELAY_MEMO_ENABLED=true; the screening hook below exists NOW so that
# enabling later is a config switch plus a screening policy — not a rebuild.
SET_MEMO_SELECTOR = "4bc0dd65"  # keccak256("setMemo(uint256,bytes32,string)")[:4]


def _screen_memo(calldata_hex: str) -> None:
    """Memo-content screening hook (no-op placeholder). When memo relaying is
    enabled (VSP_RELAY_MEMO_ENABLED=true, post counsel sign-off), implement the
    screening policy HERE (decode uri/contentHash from the calldata; reuse
    moderation.check_content or a memo-specific policy). Wired into the relay
    path via _gate_memo so the plumbing is already load-bearing.
    patch_postreview_memo_dark."""
    return None


def _gate_memo(calldata_hex: str) -> None:
    """Refuse to relay setMemo while memos ship dark; route through the
    screening hook once explicitly enabled. patch_postreview_memo_dark."""
    if calldata_hex[:8].lower() != SET_MEMO_SELECTOR:
        return
    if os.getenv("VSP_RELAY_MEMO_ENABLED", "false").strip().lower() not in ("1", "true", "yes"):
        raise HTTPException(
            403,
            "Memo relaying is not enabled on this service. "
            "You may interact with the protocol contract directly.",
        )
    _screen_memo(calldata_hex)


class ForwardRequestPayload(BaseModel):
    model_config = {"populate_by_name": True}
    from_: str = Field(alias="from")
    to: str
    value: int
    gas: int
    nonce: int
    deadline: int
    data: str = Field(max_length=int(os.getenv("RELAY_MAX_DATA_CHARS", "16384")))  # patch_claim_length_before_moderation


class PermitPayload(BaseModel):
    token: str
    owner: str
    spender: str
    value: str  # String to handle large numbers
    deadline: int
    v: int
    r: str
    s: str


class RelayRequest(BaseModel):
    request: ForwardRequestPayload
    signature: str
    permit: PermitPayload | None = None
    fee_permit: PermitPayload | None = None  # patch_relay_gas_fee: standing allowance to the COLLECTOR (relay wallet)
    # patch_relay_gas_fee: the total the client displayed before signing.
    # patch_relay_fee_quote_floor: zero or more, and a finite number — a negative one used to zero the charge (VS-C2).
    fee_quote_vsp: float | None = Field(default=None, ge=0, allow_inf_nan=False)


MAX_RELAY_GAS = 3_000_000  # review F #4: req.gas is signed by the user; bound what the relay will pay for


def _constrain_permit(permit, from_addr: str) -> None:
    """Review F #3: permits ride the relay only for the VSP token, only for the
    protocol's spenders, only from the request signer."""
    if permit is None:
        return
    from config import VSP_TOKEN_ADDRESS, POST_REGISTRY_ADDRESS, STAKE_ENGINE_ADDRESS, DEPLOYED
    fwd_addr = (DEPLOYED.get("Forwarder") or os.getenv("FORWARDER_ADDRESS", "") or "").lower()
    # patch_relay_gas_fee: the fee collector's allowance is the standing fee permit. patch_fee_collector: the
    # advertised collector is the FeeCollector contract once deployed; a permit naming the relay wallet (what a
    # client that loaded its config before the switch still asks for) stays accepted during the transition — every
    # existing user already holds that allowance, and such a user is collected the legacy way until they re-permit.
    collector = _collector_address().lower()
    legacy = (_relay_account.address or "").lower()
    spenders = {a.lower() for a in (POST_REGISTRY_ADDRESS, STAKE_ENGINE_ADDRESS, fwd_addr, collector, legacy) if a}
    if (permit.token or "").lower() != (VSP_TOKEN_ADDRESS or "").lower():
        raise HTTPException(400, "Permit token must be the VSP token")
    if (permit.spender or "").lower() not in spenders:
        raise HTTPException(400, "Permit spender must be a protocol contract")
    if (permit.owner or "").lower() != (from_addr or "").lower():
        raise HTTPException(400, "Permit owner must be the request signer")


def _relay_targets() -> set[str]:
    """F-1: the only contracts the relay will forward to. Anything else — in
    particular an attacker's own contract that answers isTrustedForwarder —
    is refused before any gas is spent."""
    from config import POST_REGISTRY_ADDRESS, STAKE_ENGINE_ADDRESS, LINK_GRAPH_ADDRESS
    return {a.lower() for a in (POST_REGISTRY_ADDRESS, STAKE_ENGINE_ADDRESS, LINK_GRAPH_ADDRESS) if a}


def _reject_value_and_unknown_target(body: "RelayRequest") -> None:
    req = body.request
    if int(req.gas or 0) > MAX_RELAY_GAS:
        raise HTTPException(400, f"Relay gas limit exceeds {MAX_RELAY_GAS}")
    if int(req.value or 0) != 0:
        raise HTTPException(400, "Relay requests must carry value 0: the protocol takes no native value")
    if (req.to or "").lower() not in _relay_targets():
        raise HTTPException(400, "Relay target is not a protocol contract")


class NonceResponse(BaseModel):
    nonce: int


_forwarder = None


def _get_forwarder():
    global _forwarder
    if _forwarder is None:
        if not FORWARDER_ADDRESS:
            raise HTTPException(500, "Forwarder address not configured")
        _forwarder = w3.eth.contract(
            address=Web3.to_checksum_address(FORWARDER_ADDRESS), abi=FORWARDER_ABI)
    return _forwarder


def _decode_claim_text(calldata_hex):
    """Decode claim text from createClaim(string) calldata."""
    data = bytes.fromhex(calldata_hex)
    offset = int.from_bytes(data[4:36], "big")
    str_start = 4 + offset
    str_len = int.from_bytes(data[str_start:str_start + 32], "big")
    return data[str_start + 32:str_start + 32 + str_len].decode("utf-8")


def _mark_claim_on_chain(db, claim_text, post_id):
    from semantic import ensure_claim, get_post_id
    from sqlalchemy import text as sql_text
    cid = ensure_claim(db, claim_text)
    existing = get_post_id(db, cid)
    if existing is None:
        db.execute(sql_text(
            "UPDATE claim SET post_id = :pid WHERE claim_id = :cid"
        ), {"pid": post_id, "cid": cid})
        db.commit()
        logger.info("Marked claim on-chain: claim_id=%d post_id=%d", cid, post_id)


def _get_claim_state(post_id, user_address=None):
    from db import get_session_factory
    from chain.chain_db import get_stake_totals, get_user_stake
    _db = get_session_factory()()
    try:
        support, challenge = get_stake_totals(_db, post_id)
        result = {
            "post_id": post_id,
            "text": "",
            "creator": "",
            "support_total": support,
            "challenge_total": challenge,
            "user_support": 0,
            "user_challenge": 0,
        }
        if user_address:
            try:
                result["user_support"] = get_user_stake(_db, user_address, post_id, 0)
                result["user_challenge"] = get_user_stake(_db, user_address, post_id, 1)
            except Exception:
                pass
        return result
    finally:
        _db.close()


def _check_duplicate_claim(calldata_hex, req_from, db):
    """
    Do a static call to createClaim. If it reverts with DuplicateClaim(postId),
    recover the existing post_id and return a success response.
    """
    try:
        claim_text = _decode_claim_text(calldata_hex)
        reg_address = Web3.to_checksum_address(POST_REGISTRY_ADDRESS)
        try:
            w3.eth.call({
                "to": reg_address,
                "from": Web3.to_checksum_address(req_from),
                "data": "0x" + calldata_hex,
            })
            return None
        except Exception as call_err:
            err_data = ""
            if hasattr(call_err, 'data') and isinstance(call_err.data, str):
                err_data = call_err.data.removeprefix("0x")
            elif hasattr(call_err, 'args') and call_err.args:
                for arg in call_err.args:
                    s = str(arg)
                    if DUPLICATE_CLAIM_SELECTOR in s:
                        idx = s.find(DUPLICATE_CLAIM_SELECTOR)
                        err_data = s[idx:]
                        cleaned = ""
                        for c in err_data:
                            if c in "0123456789abcdefABCDEF":
                                cleaned += c
                            else:
                                break
                        err_data = cleaned
                        break

            if not err_data or DUPLICATE_CLAIM_SELECTOR not in err_data:
                err_str = str(call_err)
                if DUPLICATE_CLAIM_SELECTOR in err_str:
                    idx = err_str.find(DUPLICATE_CLAIM_SELECTOR)
                    err_data = err_str[idx:]
                    cleaned = ""
                    for c in err_data:
                        if c in "0123456789abcdefABCDEF":
                            cleaned += c
                        else:
                            break
                    err_data = cleaned

            if err_data.startswith(DUPLICATE_CLAIM_SELECTOR) and len(err_data) >= 72:
                post_id = int(err_data[8:72], 16)
                logger.info(
                    "DuplicateClaim detected: text='%s' existing post_id=%d",
                    claim_text[:50], post_id)
                _mark_claim_on_chain(db, claim_text, post_id)
                claim_state = _get_claim_state(post_id, req_from)
                claim_state["text"] = claim_text
                claim_state["creator"] = req_from
                return {
                    "ok": True,
                    "tx_hash": None,
                    "duplicate": True,
                    "claim": claim_state,
                }
    except Exception as e:
        logger.warning("DuplicateClaim check failed: %s", e)
    return None





_PERMIT_GAS_LIMIT = 120_000


def _permit_call(permit):
    """The token contract and the permit() arguments for this permit."""
    token_addr = Web3.to_checksum_address(permit.token)
    owner_addr = Web3.to_checksum_address(permit.owner)
    spender_addr = Web3.to_checksum_address(permit.spender)
    value = int(permit.value)
    r_bytes = bytes.fromhex(permit.r.removeprefix("0x"))
    s_bytes = bytes.fromhex(permit.s.removeprefix("0x"))
    permit_abi = [{
        "inputs": [
            {"name": "owner", "type": "address"},
            {"name": "spender", "type": "address"},
            {"name": "value", "type": "uint256"},
            {"name": "deadline", "type": "uint256"},
            {"name": "v", "type": "uint8"},
            {"name": "r", "type": "bytes32"},
            {"name": "s", "type": "bytes32"},
        ],
        "name": "permit",
        "outputs": [],
        "stateMutability": "nonpayable",
        "type": "function",
    }]
    contract = w3.eth.contract(address=token_addr, abi=permit_abi)
    return contract, (owner_addr, spender_addr, value, permit.deadline, permit.v, r_bytes, s_bytes)


def _permit_static_check(permit) -> None:
    """Would this permit be accepted by the token right now? A free call; raises 400 when it would revert (a bad
    signature, a used nonce, an expired deadline). patch_invite_row_first: callable by itself, so a caller can
    prove the owner signed before it records anything against that owner."""
    contract, args = _permit_call(permit)
    token_addr, owner_addr = contract.address, args[0]
    try:
        contract.functions.permit(*args).call({"from": _relay_account.address})
    except Exception as static_err:
        logger.warning("Permit static call failed: %s", static_err)
        try:
            nonce_data = w3.eth.call({"to": token_addr,
                "data": "0x7ecebe00" + encode(["address"], [owner_addr]).hex()})
            logger.warning("  On-chain permit nonce: %d", int.from_bytes(nonce_data, "big"))
        except:
            pass
        raise HTTPException(400, f"Permit would revert: {str(static_err)[:300]}")


def _execute_permit(permit):
    """Execute an EIP-2612 permit on behalf of the user. Relay pays gas."""
    contract, args = _permit_call(permit)
    owner_addr, spender_addr, value = args[0], args[1], args[2]
    token_addr = contract.address
    relayer_addr = _relay_account.address  # patch_bundle10_relay_key_separation: relay/gas-payer = dedicated relay EOA, not MM

    # Debug: log permit details
    logger.info("Executing permit: token=%s owner=%s spender=%s value=%d deadline=%d v=%d",
        token_addr[:10], owner_addr[:10], spender_addr[:10], value, permit.deadline, permit.v)

    # Static call to catch revert reason before spending gas
    _permit_static_check(permit)

    tx = contract.functions.permit(*args).build_transaction({"from": relayer_addr, "gas": _PERMIT_GAS_LIMIT})

    tx_hash = sign_and_send(tx)
    receipt = w3.eth.wait_for_transaction_receipt(tx_hash, timeout=30)
    try:  # spend-rate breaker accounting (security follow-up 2026-09-10)
        from rate_limit import record_relay_spend
        record_relay_spend(int(receipt["gasUsed"]) * int(receipt.get("effectiveGasPrice", 0) or tx.get("gasPrice", 0) or 0))
    except Exception:
        logger.debug("spend accounting skipped", exc_info=True)
    if receipt.status == 0:
        raise HTTPException(400, "Permit transaction reverted on-chain")
    logger.info("Permit executed: token=%s owner=%s spender=%s tx=%s",
                permit.token[:10], permit.owner[:10], permit.spender[:10], tx_hash)


def _vsp_reads():
    return w3.eth.contract(address=Web3.to_checksum_address(VSP_ADDRESS), abi=_VSP_FEE_ABI)


def _held_on_post(user: str, calldata_hex: str) -> int:
    """The wallet's stake on the post a staking call names (0 for any other call)."""
    post_id = relay_permits.post_id_of(calldata_hex)
    return relay_guard._get_post_stake(user, post_id) if post_id is not None else 0


def _permits_to_send(body, calldata_hex: str) -> list:
    """patch_relay_permit_means: the permits the relay will pay for, in order — only those that raise an
    allowance, and only for a wallet with the means to do what it asks (see relay_permits). Raises 400 for a
    wallet that has neither VSP nor a stake to reduce."""
    vsp = _vsp_reads()
    owner = Web3.to_checksum_address(body.request.from_)
    wanted = []
    for name in ("permit", "fee_permit"):
        permit = getattr(body, name, None)
        if permit is None:
            continue
        try:
            value = int(permit.value)
        except (TypeError, ValueError):
            raise HTTPException(400, "Permit value is not a number")
        current = int(vsp.functions.allowance(owner, Web3.to_checksum_address(permit.spender)).call())
        if relay_permits.raises_allowance(current, value):
            wanted.append((name, permit))
        else:
            logger.info("%s not sent for %s: allowance %d already covers %d", name, owner[:10], current, value)
    if wanted:
        balance = int(vsp.functions.balanceOf(owner).call())
        held = _held_on_post(owner, calldata_hex)
        if not relay_permits.has_means(balance, held):
            raise HTTPException(400, "This wallet holds no VSP and has no stake on this post, so there is nothing "
                                     "a permit could be used for.")
        # patch_permit_target: and only when that action is aimed at the contract that has it
        from config import STAKE_ENGINE_ADDRESS as _engine_address
        if not relay_permits.permit_target_ok(relay_permits.selector_of(calldata_hex), body.request.to,
                                              POST_REGISTRY_ADDRESS, _engine_address):
            raise HTTPException(400, "A permit can only accompany creating a claim or link, or a staking action.")
        # patch_relay_known_actions: only with an action whose needs are known, and only when the wallet can meet them
        why = relay_permits.permit_refusal(relay_permits.selector_of(calldata_hex), balance, held,
                                           relay_permits.action_pull_wei(calldata_hex, held, relay_guard.POSTING_FEE_WEI))
        if why:
            raise HTTPException(400, why)
    return wanted


def _permit_gas_units(count: int) -> int:
    from config import RELAY_FEE_PERMIT_GAS
    return relay_permits.permit_gas_units(count, _PERMIT_GAS_LIMIT, RELAY_FEE_PERMIT_GAS)


def _refuse_before_permits(body, calldata_hex: str, exempt: bool) -> None:
    """patch_relay_fee_floor_first: raise 400 for a request the fee rules will refuse whatever a permit grants."""
    from config import RELAY_FEE_QUOTE_STALE_FACTOR, RELAY_OUTER_GAS_OVERHEAD
    req = body.request
    onchain_fee_vsp = _onchain_fee_vsp(bytes.fromhex(calldata_hex))
    floor_units = _billed_gas(int(req.gas) + RELAY_OUTER_GAS_OVERHEAD, 0) + _collect_gas_billed()
    floor = _quote_or_503(floor_units, onchain_fee_vsp)
    # patch_quote_named_for_permits: this request comes with permits, so only a quote issued to this sender counts
    ours = _quote_book.issued(req.from_, req.to, calldata_hex, body.fee_quote_vsp, named_only=True)
    owner = Web3.to_checksum_address(req.from_)
    balance = int(_vsp_reads().functions.balanceOf(owner).call())
    # patch_fee_and_action_together (report of 2027-01-01): the wallet has to cover what the action takes AND
    # the least fee. Each was checked against the balance by itself, so a wallet that could pay either one but
    # not both still had its permits paid for, and was refused afterwards.
    pull = relay_permits.action_pull_wei(calldata_hex, _held_on_post(owner, calldata_hex), relay_guard.POSTING_FEE_WEI)
    why = relay_permits.fee_floor_refusal(floor["fee_total_vsp"], onchain_fee_vsp, body.fee_quote_vsp, exempt,
                                          RELAY_FEE_QUOTE_STALE_FACTOR, ours, balance, pull_wei=pull)
    if why:
        raise HTTPException(400, why)


def _collect_gas_billed() -> int:
    """patch_relay_permit_means: the collection call the relay will really make — FeeCollector.collect once the
    contract is the collector (its own, larger gas limit), the plain transferFrom before that."""
    from config import RELAY_FEE_COLLECT_GAS, RELAY_FEE_COLLECT_GAS_CONTRACT, FEE_COLLECTOR_ADDRESS
    limit = int(RELAY_FEE_COLLECT_GAS_CONTRACT) if FEE_COLLECTOR_ADDRESS else int(RELAY_FEE_COLLECT_GAS)
    return _billed_gas(limit, limit)


def _moderate_claim(calldata_hex: str) -> None:
    """Check if createClaim calldata contains blocked content. Raises HTTPException if blocked."""
    # patch_bundle06_moderation_fail_closed: fail CLOSED. A createClaim whose
    # content we cannot verify (LLM unavailable) or cannot even decode must be
    # rejected, not waved through. 503 = could not verify (retry); 400 = violation.
    try:
        selector = calldata_hex[:8]
        if selector.lower() != CREATE_CLAIM_SELECTOR:
            return  # Not a createClaim call, skip moderation
        claim_text = _decode_claim_text(calldata_hex)
        # patch_claim_length_before_moderation (report of 2026-12-25): the registry refuses a claim longer than
        # this, so there is nothing to moderate. Sent on regardless, an oversized text made the provider reject
        # the request, and five of those opened the moderation breaker for everyone.
        if relay_permits.claim_too_long(claim_text):
            raise HTTPException(400, f"Claim text is longer than {relay_permits.MAX_CLAIM_BYTES} bytes.")
        result = check_content(claim_text)
        if getattr(result, "unavailable", False):
            raise HTTPException(503, "Moderation temporarily unavailable - please retry shortly.")
        if not result.allowed:
            raise HTTPException(400, f"Content blocked: {result.reason}")
    except HTTPException:
        raise
    except Exception as e:
        logger.warning(f"Moderation could not evaluate createClaim (failing closed): {e}")
        raise HTTPException(503, "Moderation could not evaluate this content - please retry.")


@router.get("/api/relay/nonce/{address}")
async def get_nonce(address: str):
    try:
        fwd = _get_forwarder()
        nonce = fwd.functions.nonces(Web3.to_checksum_address(address)).call()
        return NonceResponse(nonce=nonce)
    except Exception as e:
        logger.exception("Failed to get nonce")
        raise HTTPException(500, str(e))



# ── patch_relay_gas_fee: the relay quotes its own gas-indexed fee ───────────
# Default gas per action when the inner call cannot be estimated before the
# user has signed (typically: allowance not yet granted). Generous, so a
# pre-signature quote errs high and the submission charge (min(displayed,
# recomputed)) comes down to the real figure.
_DEFAULT_INNER_GAS = {"claim": 450_000, "link": 350_000, "stake": 300_000, "withdraw": 250_000}


def _collector_address() -> str:
    """patch_fee_collector: the FeeCollector contract when deployed, else the relay wallet (legacy)."""
    from config import FEE_COLLECTOR_ADDRESS
    return FEE_COLLECTOR_ADDRESS if FEE_COLLECTOR_ADDRESS else _relay_account.address


def _onchain_fee_vsp(calldata_bytes: bytes) -> float:
    """What the Forwarder still charges by itself. 0 once governance has run
    setFeeConfig(0, 0, false); subtracted from the quote during the transition
    so the user pays exactly the displayed total either way."""
    try:
        return _get_forwarder().functions.estimateFee(calldata_bytes).call() / 1e18
    except Exception as e:
        raise HTTPException(400, f"Forwarder rejects this call: {e}")


def _gas_price_wei() -> int:
    """patch_relay_gas_fee_2: the price the relay will actually pay. sign_and_send
    (tx_signer) sends EIP-1559 with maxFeePerGas = baseFee + 1.5 × priority, so the
    quote uses the same figure; eth_gasPrice × 1.2 is its own legacy fallback. On
    Fuji the base fee can sit near zero — the quote is then legitimately tiny.
    patch_relay_gas_fee_3: RELAY_FEE_GAS_PRICE_OVERRIDE_WEI (testnet only, refused on
    mainnet in config.py) replaces the read so the Fuji rehearsal exercises collection."""
    from config import RELAY_FEE_GAS_PRICE_OVERRIDE_WEI
    if RELAY_FEE_GAS_PRICE_OVERRIDE_WEI:
        return int(RELAY_FEE_GAS_PRICE_OVERRIDE_WEI)
    try:
        # patch_relay_permit_means: tx_signer pays max(1.5 x suggested, TX_PRIORITY_FLOOR); the quote left the
        # floor out, so at a low base fee the relay paid more per gas than it quoted (report of 2026-12-16)
        from tx_signer import TX_PRIORITY_FLOOR_WEI
        price = relay_permits.quoted_gas_price_wei(int(w3.eth.get_block("latest").baseFeePerGas),
                                                   int(w3.eth.max_priority_fee), TX_PRIORITY_FLOOR_WEI)
        if price > 0:
            return price
    except Exception:
        pass
    try:
        from tx_signer import TX_PRIORITY_FLOOR_WEI
        return relay_permits.quoted_legacy_gas_price_wei(int(w3.eth.gas_price), TX_PRIORITY_FLOOR_WEI)
    except Exception as e:
        raise HTTPException(503, f"gas price unavailable: {e}")


def _quote_or_503(gas_units: int, onchain_fee_vsp: float) -> dict:
    try:
        return quote_relay_fee(gas_units, _gas_price_wei(), onchain_fee_vsp)
    except FeeOracleUnavailable as e:
        raise HTTPException(503, f"fee oracle unavailable — try again shortly ({e})")


@router.get("/api/relay/fee-policy")
async def fee_policy():
    """What the client needs to sign the standing fee allowance and to label the
    quote: the collector (spender) address and the one knob."""
    from config import RELAY_FEE_ENABLED, RELAY_FEE_MARKUP, RELAY_FEE_CAP_VSP
    return {
        "collector": _collector_address(),
        "token": VSP_ADDRESS,
        "enabled": RELAY_FEE_ENABLED,
        "markup": RELAY_FEE_MARKUP,
        "cap_vsp": RELAY_FEE_CAP_VSP,
        "basis": "gas",  # fee = relay gas cost in VSP x (1 + markup); no floor, no percentage of value
    }


def _permits_expected(db, from_addr: str, to: str, calldata_hex: str, fee_total_vsp: float) -> int:
    """How many permits the relay will send for this wallet and call: one when the target's allowance does not
    cover what the action takes, one when the collector's does not cover the fee. Best effort — a read that
    fails counts as none, and the relay's own charge never exceeds what was displayed."""
    try:
        owner = Web3.to_checksum_address(from_addr)
        vsp = _vsp_reads()
        n = 0
        pull = relay_permits.action_pull_wei(calldata_hex, _held_on_post(owner, calldata_hex), relay_guard.POSTING_FEE_WEI)
        if pull > 0 and int(vsp.functions.allowance(owner, Web3.to_checksum_address(to)).call()) < pull:
            n += 1
        fee_wei = int(round(float(fee_total_vsp) * 1e18))
        if fee_wei > 0 and not is_fee_exempt(db, owner):
            from fee_collector import fee_allowance_wei
            have = fee_allowance_wei(
                lambda u, s: vsp.functions.allowance(Web3.to_checksum_address(u), Web3.to_checksum_address(s)).call(),
                owner, _collector_address(), _relay_account.address, fee_wei)
            if have < fee_wei:
                n += 1
        return n
    except Exception:
        logger.debug("permits_expected: read failed, quoting without permits", exc_info=True)
        return 0


@router.get("/api/relay/estimate-fee")
async def estimate_fee(to: str, calldata: str, from_: str | None = Query(None, alias="from"), db: Session = Depends(get_db)):
    """The fee the relay will charge for this action, computed from gas, BEFORE
    the user signs. Shown by the client; the client sends it back as
    fee_quote_vsp and is never charged more than it displayed."""
    from config import RELAY_FEE_COLLECT_GAS, RELAY_FEE_FORWARD_OVERHEAD_GAS
    calldata_hex = calldata.removeprefix("0x").lower()  # patch_relay_selector_case
    try:
        calldata_bytes = bytes.fromhex(calldata_hex)
    except ValueError:
        raise HTTPException(400, "calldata is not hex")
    onchain = _onchain_fee_vsp(calldata_bytes)
    action_type, _ = _detect_tx_type(calldata_hex, to)
    inner_gas = None
    if from_:
        try:
            inner_gas = int(w3.eth.estimate_gas({
                "from": Web3.to_checksum_address(from_), "to": Web3.to_checksum_address(to),
                "data": "0x" + calldata_hex,
            }))
        except Exception:
            inner_gas = None  # allowance not granted yet, or the call would revert: use the default
    estimated = inner_gas is not None
    if inner_gas is None:
        inner_gas = _DEFAULT_INNER_GAS.get(action_type, 400_000)
    # patch_relay_gas_fee_4: the gas the client should SIGN (request.gas) — estimate × margin, never below the
    # minimum — and the gas the chain will bill: max(used, limit / 2) for the execute tx plus the collection tx.
    from config import RELAY_OUTER_GAS_OVERHEAD, RELAY_REQUEST_GAS_MARGIN, RELAY_REQUEST_GAS_MIN
    gas_suggest = max(int(inner_gas * RELAY_REQUEST_GAS_MARGIN), RELAY_REQUEST_GAS_MIN)
    outer_limit = gas_suggest + RELAY_OUTER_GAS_OVERHEAD
    gas_units = _billed_gas(outer_limit, inner_gas + RELAY_FEE_FORWARD_OVERHEAD_GAS) + _collect_gas_billed()
    q = _quote_or_503(gas_units, onchain)
    # patch_relay_permit_means: the quote now includes the permits the relay will have to send for this wallet
    # (the action's allowance, the fee's allowance), judged the way the relay will judge them.
    permits_expected = _permits_expected(db, from_, to, calldata_hex, q["fee_total_vsp"]) if from_ else 0
    if permits_expected:
        q = _quote_or_503(gas_units + _permit_gas_units(permits_expected), onchain)
    q["permits_expected"] = permits_expected
    q.update({"action_type": action_type, "collector": _collector_address(), "valid_for_sec": 120,
              "gas_estimated": estimated, "gas_suggest": gas_suggest, "outer_limit": outer_limit})
    # back-compat keys the old client read
    q["fee_wei"] = str(int(round(q["fee_total_vsp"] * 1e18)))
    _quote_book.remember(from_, to, calldata_hex, q["fee_total_vsp"])  # patch_relay_quote_book
    return q

# ── /api/relay/async (Bundle 4a) ────────────────────────────────────
# Submits a meta-transaction and returns immediately with tx_hash and a
# tx_log row id. The chain indexer's poll cycle resolves the row by
# fetching the receipt later, and the frontend polls
# /api/notifications/{address} to learn the outcome.
#
# Code is DUPLICATED from /api/relay's _relay_sync rather than shared via a
# helper. The two paths will diverge during the transition: /api/relay keeps
# all its post-submit work (receipt wait, reindex, cache busts), this one
# does none of that. After the frontend cuts over and /api/relay is
# deleted, the duplication goes away.
#
# NOT replicated from /api/relay: the TIMING: prints, DuplicateClaim
# recovery on revert, post-success state attachment in the response.
# Those were UX optimizations for synchronous responses that no longer
# apply in the async flow.

@router.post("/api/relay/async")
@relay_rate_limit
async def relay_async(body: RelayRequest, request: Request, db: Session = Depends(get_db)):
    _refuse_if_paused()  # patch_relay_pause: the operator's switch, checked before anything else runs
    _reject_value_and_unknown_target(body)  # F-1
    """Async relay: submit tx, record tx_log row, return immediately."""
    import asyncio
    return await asyncio.to_thread(_relay_async_sync, body, db)


def _admit_sender(sender: str, held: list) -> None:
    """patch_relay_limit_keys: the two per-wallet controls — the rate bucket and the one-request-in-flight lock
    (patch_relay_one_in_flight). Both used to be taken on the sender NAMED in the request, before anything proved
    the caller held that wallet, so a stranger could spend a wallet's allowance or keep its lock busy. This runs
    only after the forwarder signature has verified. `held` records the lock so the caller releases it."""
    from rate_limit import RELAY_RATE_LIMIT, RELAY_RATE_WINDOW, relay_sender_allowed
    if not relay_sender_allowed(sender):
        raise HTTPException(429, f"Too many relay requests from this address. Limit: {RELAY_RATE_LIMIT} per {RELAY_RATE_WINDOW}s.")
    if not _enter_flight(sender):
        raise HTTPException(429, "A request from this wallet is still being sent. Wait for it to finish, then try again.")
    held.append(sender)


def _relay_async_sync(body: RelayRequest, db: Session):
    held: list = []
    try:
        return _relay_verified_flow(body, db, held)
    finally:
        for sender in held:
            _leave_flight(sender)


def _relay_verified_flow(body: RelayRequest, db: Session, held: list):
    from tx_log import record_pending
    permits_paid = 0
    try:
        fwd = _get_forwarder()
        req = body.request
        sig_bytes = bytes.fromhex(body.signature.removeprefix("0x"))
        # patch_relay_selector_case (report of 2026-12-25): hex is the same call in either letter case, and the
        # checks below compare it with lowercase selectors. One of them did not lowercase first: a createClaim
        # written 84C08ED3… skipped the duplicate check and had its permit paid. The calldata is lowercased once,
        # here, so no comparison further down depends on how the sender wrote it. (What is signed and executed
        # is the bytes of req.data, which letter case does not change.)
        calldata_hex = req.data.removeprefix("0x").removeprefix("0X").lower()

        request_data = (
            Web3.to_checksum_address(req.from_),
            Web3.to_checksum_address(req.to),
            req.value,
            req.gas,
            req.deadline,
            bytes.fromhex(calldata_hex),
            sig_bytes,
        )

        # patch_bundle06_relay_flow_permit_auth: assert permit owner matches request.from.
        # An attacker can otherwise attach a victim's outstanding signed permit
        # to their own relay request, burning the victim's permit nonce slot.
        # The on-chain ERC20 permit() signature check rejects forged permits
        # (so this is not a fund-theft path) but the nonce-burn is a real grief.
        # Check is intentionally OUTSIDE the fee_permit non-fatal try/except
        # below: an owner-mismatch on either permit must fail loud, not slide
        # silently through the 'fee permit skip' path.
        _req_from_lower = req.from_.lower()
        if body.permit is not None and body.permit.owner.lower() != _req_from_lower:
            raise HTTPException(
                400,
                "permit.owner must match request.from (got "
                f"{body.permit.owner} vs {req.from_})",
            )
        if body.fee_permit is not None and body.fee_permit.owner.lower() != _req_from_lower:
            raise HTTPException(
                400,
                "fee_permit.owner must match request.from (got "
                f"{body.fee_permit.owner} vs {req.from_})",
            )

        # patch_f7rg_relay_guard_wirein: pre-flight economic guards (balance,
        # allowance, fee viability, revert-throttle, min-stake). Run BEFORE
        # permits execute — permits cost gas, so rejecting after executing them
        # would defeat the purpose. has_permit/has_fee_permit tell the guard an
        # allowance may arrive via the permit in THIS request (so it must not
        # reject on current on-chain allowance); fee-exempt users are told the
        # fee check is moot so a zero Forwarder allowance doesn't lock them out.
        try:
            _is_exempt = is_fee_exempt(db, req.from_)
        except Exception:
            _is_exempt = False
        try:
            check_relay_request(
                user_address=req.from_,
                target_contract=req.to,
                calldata_hex=calldata_hex,
                has_permit=body.permit is not None,
                has_fee_permit=(body.fee_permit is not None) or _is_exempt,
            )
        except GuardError as ge:
            raise HTTPException(ge.code, ge.message)

        # Review F (2026-09-18) #3: nothing the relay PAYS for happens before the
        # user's forwarder signature is verified (a free eth_call), and permits
        # are constrained to the protocol's own token and spenders — otherwise
        # the relay EOA would submit permit() to any contract a caller named,
        # burning gas and tripping the hourly spend breaker for everyone.
        try:
            is_valid = fwd.functions.verify(request_data).call()
        except Exception as e:
            raise HTTPException(400, f"Signature verification failed: {e}")
        if not is_valid:
            raise HTTPException(400, "Invalid signature")
        _admit_sender(req.from_, held)  # patch_relay_limit_keys: per-wallet limits, now that the wallet is proven
        _constrain_permit(body.permit, req.from_)
        _constrain_permit(body.fee_permit, req.from_)

        # patch_relay_free_checks_first: the memo gate and content moderation need nothing a permit grants, so
        # they run BEFORE the relay pays gas for one. They used to run after: a request that was always going to
        # be refused here still cost the relay its permit transactions. (The simulation further down cannot move
        # up the same way — the action it simulates may need the allowance the permit is about to grant.)
        _gate_memo(calldata_hex)  # patch_postreview_memo_dark: memo dark-gate (see _gate_memo above)
        _moderate_claim(calldata_hex)  # Content moderation gate

        # patch_relay_known_actions: a claim that already exists is answered here, before the relay pays for a
        # permit. The registry reports a duplicate before it takes the posting fee, so this free call needs no
        # allowance. It used to run after the permits: a duplicate cost the relay two transactions, took no fee
        # and fed no throttle.
        is_create = (
            req.to.lower() == POST_REGISTRY_ADDRESS.lower()
            and calldata_hex[:8].lower() == CREATE_CLAIM_SELECTOR
        )
        if is_create:
            dup = _check_duplicate_claim(calldata_hex, req.from_, db)
            if dup:
                logger.info("Pre-flight: claim already exists on-chain, returning existing")
                # In async mode the frontend wasn't waiting for a result. Return
                # the duplicate marker; client can route accordingly.
                return {"status": "duplicate_claim", "claim": dup.get("claim")}

        # patch_relay_fee_floor_first (reports of 2026-12-29 and 2026-12-30): the fee checks ran after the
        # permits, so a request whose displayed fee could never be accepted (0, say) was refused only once the
        # relay had paid for two permit transactions — and that refusal fed no throttle. The least this request
        # can cost is known before any permit: the chain bills at least half the gas limit, which is fixed by
        # the signed request. A displayed total below that least fee, or a balance below it, is refused here.
        if body.permit is not None or body.fee_permit is not None:
            _refuse_before_permits(body, calldata_hex, _is_exempt)

        # Permits (gasless pre-grant of allowances)
        # patch_relay_permit_means: only a permit that raises an allowance is sent, and only for a wallet that
        # could go on to succeed; `permits_paid` counts what the relay paid for in this request.
        for _name, _permit in _permits_to_send(body, calldata_hex):
            if _name == "permit":
                _execute_permit(_permit)
                permits_paid += 1
            else:
                try:
                    _execute_permit(_permit)
                    permits_paid += 1
                    logger.info("Fee permit executed for %s", req.from_[:10])
                except Exception as e:
                    logger.warning("Fee permit skipped (non-fatal): %s", e)

        # patch_bundle06_relay_flow_verify_failclosed: any exception from verify() now
        # raises 400. Previously, exception messages lacking 'invalid' or
        # 'revert' fell through to 'proceeding anyway'. The on-chain re-verify
        # inside execute() catches forged signatures regardless, so the prior
        # behavior wasn't a theft path — but it wasted gas on bogus relay
        # attempts (the eventual execute() call burns up to req.gas + 800k on
        # a doomed tx) and polluted tx logs with reverts the FE then has to
        # surface as user-visible failures. Failing closed at verify-time
        # rejects the user cleanly; the FE retries.
        # (signature verification moved BEFORE permits — review F #3, 2026-09-18)

        # (the createClaim duplicate check now runs before the permits — patch_relay_known_actions)

        # Pre-flight simulation for non-create calls
        if not is_create:
            try:
                # patch_relay_revert_accounting: simulated with the gas the request was signed with, so a
                # request that cannot finish on that gas fails here and not on chain at the relay's cost
                w3.eth.call(preflight_call(Web3.to_checksum_address(req.from_), Web3.to_checksum_address(req.to),
                                           "0x" + calldata_hex, req.value, req.gas))
            except Exception as sim_err:
                reason = _decode_revert_reason(sim_err)
                logger.info("Pre-flight simulation reverted: %s", reason)
                # patch_settlement_snapshots: SettleFirst(postId) means a counted snapshot is stale or
                # the post is unseeded — settle its one hop from the keeper now so the retry succeeds
                sel, pid = _revert_selector_and_arg(sim_err)
                if sel == SETTLE_FIRST_SELECTOR and pid is not None:
                    try:
                        import settle_keeper
                        from db import get_session_factory
                        if settle_keeper.repair_async(get_session_factory(), pid):
                            logger.info("Pre-flight: SettleFirst(%d) — keeper one-hop repair started", pid)
                    except Exception as rep_err:
                        logger.warning("Pre-flight: SettleFirst repair not started: %s", rep_err)
                raise HTTPException(400, reason)  # with a permit paid, counted by the handler at the foot

        # patch_relay_gas_fee: the relay's own gas-indexed quote, recomputed here with the
        # real gas of Forwarder.execute; the user is never charged more than the client
        # displayed (body.fee_quote_vsp). The Forwarder's own on-chain fee (0 once
        # governance switched it off) is subtracted so the total equals the quote.
        user_addr = Web3.to_checksum_address(req.from_)
        calldata_bytes = bytes.fromhex(calldata_hex)
        onchain_fee_vsp = _onchain_fee_vsp(calldata_bytes)
        onchain_fee_wei = int(round(onchain_fee_vsp * 1e18))
        from config import (RELAY_FEE_COLLECT_GAS, RELAY_FEE_FORWARD_OVERHEAD_GAS, RELAY_FEE_QUOTE_STALE_FACTOR,
                            RELAY_OUTER_GAS_OVERHEAD)
        try:
            # patch_relay_revert_accounting: an execute that reverts in the estimate would revert on chain,
            # where the relay pays and the request can be sent again; it is refused here
            exec_gas = execute_gas(
                lambda: fwd.functions.execute(request_data).estimate_gas({"from": _relay_account.address}),
                req.gas, RELAY_FEE_FORWARD_OVERHEAD_GAS)
        except ExecuteWouldRevert as e:
            reason = _decode_revert_reason(e.cause)
            logger.info("execute would revert (from=%s to=%s): %s", req.from_, req.to, reason)
            raise HTTPException(400, f"This request would fail on chain and was not sent: {reason}")
        # patch_relay_gas_fee_4: the outer limit is the signed request gas + a fixed overhead (the Forwarder must be
        # able to forward the full signed gas); the chain bills max(used, limit / 2) — quote exactly that.
        outer_limit = int(req.gas) + RELAY_OUTER_GAS_OVERHEAD
        _base_units = _billed_gas(outer_limit, exec_gas) + _collect_gas_billed()
        quote = _quote_or_503(_base_units, onchain_fee_vsp)
        # patch_relay_fee_quote_floor: one function decides the charge (fee_calculator.relay_charge) — the displayed
        # total caps it, a negative or non-finite one is refused, and neither figure can go below zero.
        from fee_calculator import FeeQuoteRejected, relay_charge
        try:
            # patch_relay_quote_book: the stale-factor tolerance applies only to a quote this relay issued itself
            fee_total_vsp, fee_charge_vsp = relay_charge(quote["fee_total_vsp"], onchain_fee_vsp, body.fee_quote_vsp,
                                                         _is_exempt, RELAY_FEE_QUOTE_STALE_FACTOR,
                                                         quote_is_ours=_quote_book.issued(
                                                             req.from_, req.to, calldata_hex, body.fee_quote_vsp,
                                                             named_only=permits_paid > 0))  # patch_quote_named_for_permits
        except FeeQuoteRejected as fq_err:
            raise HTTPException(400, str(fq_err))
        if permits_paid:
            # patch_relay_permit_means: the permits were relay transactions too. Their gas is added only as far as
            # the displayed total allows, so it never refuses a request the line above accepted.
            _full = _quote_or_503(_base_units + _permit_gas_units(permits_paid), onchain_fee_vsp)
            fee_total_vsp, fee_charge_vsp = relay_permits.with_permit_cost(
                fee_total_vsp, fee_charge_vsp, _full["fee_total_vsp"], body.fee_quote_vsp, _is_exempt)
        fee_charge_wei = int(round(fee_charge_vsp * 1e18))

        vsp_c = w3.eth.contract(
            address=Web3.to_checksum_address(VSP_ADDRESS), abi=_VSP_FEE_ABI)
        user_balance = vsp_c.functions.balanceOf(user_addr).call()
        need_wei = fee_charge_wei + onchain_fee_wei
        if user_balance < need_wei:
            raise HTTPException(400,
                f'Insufficient VSP for relay fee: need {need_wei / 1e18:.4f} VSP, '
                f'have {user_balance / 1e18:.4f}')
        # patch_relay_permit_means: the fee is collected AFTER the action, from what the action leaves. The check
        # above counted the fee alone, so a stake of nearly the whole balance passed it and left less than the
        # fee behind (report of 2026-12-16). Count what the action itself takes as well.
        if need_wei > 0:
            _pull_wei = relay_permits.action_pull_wei(calldata_hex, _held_on_post(user_addr, calldata_hex),
                                                      relay_guard.POSTING_FEE_WEI)
            if user_balance < need_wei + _pull_wei:
                raise HTTPException(400,
                    f'Insufficient VSP for this action and its relay fee: the action takes {_pull_wei / 1e18:.4f} VSP '
                    f'and the fee is {need_wei / 1e18:.4f} VSP; you have {user_balance / 1e18:.4f}. '
                    f'Reduce the amount by the fee.')
        if onchain_fee_wei > 0:  # transition: the Forwarder still pulls its own fee
            fwd_allowance = vsp_c.functions.allowance(
                user_addr, Web3.to_checksum_address(FORWARDER_ADDRESS)).call()
            if fwd_allowance < onchain_fee_wei:
                raise HTTPException(400,
                    f'Insufficient VSP allowance for the Forwarder fee: need {onchain_fee_wei / 1e18:.4f} VSP, '
                    f'allowance {fwd_allowance / 1e18:.4f}. Sign a fee permit.')
        if fee_charge_wei > 0:
            # patch_fee_collector_2: check the allowance that will actually pay — the advertised collector (the
            # FeeCollector contract), falling back to the relay wallet for a not-yet-re-permitted user. The old line
            # read the relay wallet only, so a wallet that had permitted only the contract was refused (prod 10-20/21).
            from fee_collector import fee_allowance_wei
            coll_allowance = fee_allowance_wei(
                lambda u, s: vsp_c.functions.allowance(Web3.to_checksum_address(u), Web3.to_checksum_address(s)).call(),
                user_addr, _collector_address(), _relay_account.address, fee_charge_wei)
            if coll_allowance < fee_charge_wei:
                raise HTTPException(400,
                    f'Insufficient VSP allowance for relay fee: need {fee_charge_vsp:.4f} VSP, '
                    f'allowance {coll_allowance / 1e18:.4f}. Sign a fee permit.')

        # Build, sign, submit
        # F-1 (private disclosure 2026-09): NEVER forward native value from the
        # relayer wallet — the protocol takes none from users. Belt: value is
        # rejected at request validation; braces: it is pinned to 0 here too.
        tx = fwd.functions.execute(request_data).build_transaction({
            "from": _relay_account.address,  # patch_bundle10_relay_key_separation
            "value": 0,
            "gas":   outer_limit,  # patch_relay_gas_fee_4: was req.gas + 800_000 — billed at half the limit on Avalanche
        })
        # patch_bundle04_6_relay_revert_catch: catch on-chain revert so tx_log still records the hash.
        # The unified resolve_pending_txs / chain_indexer pipeline will see the
        # failed receipt and surface it via the verisphere:tx-confirmed FE event;
        # the only thing we need to do here is make sure the row exists.
        try:
            tx_hash = sign_and_send(tx)
            tx_status = "submitted"
            try:  # spend-rate breaker: the forward tx settles async, so account its WORST-CASE cost now
                from rate_limit import record_relay_spend
                _gp = int(tx.get("gasPrice") or tx.get("maxFeePerGas") or 0)
                record_relay_spend(int(tx.get("gas", 0)) * _gp)
            except Exception:
                logger.debug("spend accounting skipped", exc_info=True)
        except TxRevertedError as e:
            tx_hash = e.tx_hash
            tx_status = "reverted"
            record_revert(req.from_)  # patch_f7rg_relay_guard_wirein: feed the throttle
            try:  # patch_relay_revert_accounting: a reverted transaction cost gas too; count it in the hourly limit
                from rate_limit import record_relay_spend
                record_relay_spend(reverted_cost_wei(tx, e))
            except Exception:
                logger.debug("spend accounting skipped", exc_info=True)
            logger.warning(
                "Async relay tx reverted on-chain (from=%s to=%s tx=%s); "
                "recording tx_log row so unified pipeline can surface failure",
                req.from_, req.to, tx_hash,
            )
        logger.info("Async relay submitted: from=%s to=%s tx=%s status=%s",
                    req.from_, req.to, tx_hash, tx_status)

        # Record pending tx_log row (resolve_pending_txs will move it to confirmed/failed).
        action_type, action_value = _detect_tx_type(calldata_hex, req.to)
        tx_log_id = record_pending(
            db,
            tx_hash=tx_hash,
            user_address=req.from_,
            to_address=req.to,
            calldata=calldata_hex,
            action_type=action_type,
            action_value=action_value,
            fee_quote_vsp=fee_total_vsp,                                   # patch_relay_gas_fee
            fee_charge_vsp=fee_charge_vsp if tx_status == "submitted" else 0.0,
        )
        db.commit()
        logger.info("relay fee quote: total=%.6f VSP (relay %.6f, on-chain %.6f) billed_gas=%d (exec est %d, outer limit %d) gwei=%.3f avax=%.2f vsp=%.4f",
                    fee_total_vsp, fee_charge_vsp, onchain_fee_vsp, quote["gas_units"], exec_gas, outer_limit,
                    quote["gas_price_gwei"], quote["avax_price_usd"], quote["vsp_price_usd"])

        return {
            "tx_hash":      tx_hash,
            "tx_log_id":    tx_log_id,
            "action_type":  action_type,
            "action_value": action_value,
            "status":       tx_status,
            "fee_vsp":      fee_total_vsp,   # patch_relay_gas_fee: what the user pays (collected after confirmation)
        }
    except HTTPException as refusal:
        # patch_relay_fee_floor_first: EVERY refusal of the request that comes after the relay paid for a permit
        # feeds the revert throttle. Two of them did (the simulation and the gas estimate); the fee, balance and
        # allowance refusals between the permits and the send did not.
        if relay_permits.refusal_counts(permits_paid, refusal.status_code):
            record_revert(body.request.from_)
        raise
    except Exception as e:
        logger.exception("Async relay failed")
        raise HTTPException(500, f"Relay error: {e}")
