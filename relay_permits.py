# app/relay_permits.py — patch_relay_permit_means
"""
What the relay may pay for before it knows a request will succeed, as pure functions (no chain, no
database), so the rules can be tested by themselves.

A permit is a transaction the relay pays for. It has to be sent before the action can be simulated,
because the action may need the allowance the permit grants. So the relay sends a permit only when

  1. it raises the allowance (a permit for an amount the spender is already allowed changes nothing
     the action needs; one for less, or for zero, lowers an allowance at the relay's cost), and
  2. the wallet has the means to do what it asks: the VSP the action will pull, or, for a reduction,
     a stake to reduce. A wallet with neither cannot succeed, and its permit is refused.

When a permit was paid for and the action then fails its simulation, the failure counts toward the
wallet's revert throttle, as a transaction that reverted on chain does.

The same figures feed the fee: the quote includes the gas of the permits the relay will send, the gas
limit of the collection call actually used, and the priority fee the signer really pays.
"""

SEL_CREATE_CLAIM = "84c08ed3"  # createClaim(string)
SEL_CREATE_LINK = "b6f0b787"   # createLink(uint256,uint256,bool)
SEL_STAKE = "f99b7d75"         # stake(uint256,uint8,uint256)             (legacy)
SEL_WITHDRAW = "34a33867"      # withdraw(uint256,uint8,uint256,bool)     (legacy)
SEL_SET_STAKE = "b1cf8aac"     # setStake(uint256,int256)                 (current)

_WORD = 64


def _word(calldata_hex: str, i: int):
    """The i-th 32-byte argument as an unsigned integer, or None when the calldata is too short."""
    start = 8 + i * _WORD
    chunk = calldata_hex[start:start + _WORD]
    if len(chunk) != _WORD:
        return None
    try:
        return int(chunk, 16)
    except ValueError:
        return None


def selector_of(calldata_hex: str) -> str:
    return calldata_hex[:8].lower() if len(calldata_hex) >= 8 else ""


def parse_set_stake(calldata_hex: str):
    """(post_id, target) of a setStake call; target is signed (negative = challenge, 0 = exit)."""
    post_id, raw = _word(calldata_hex, 0), _word(calldata_hex, 1)
    if post_id is None or raw is None:
        return None
    return post_id, (raw - (1 << 256) if raw >= (1 << 255) else raw)


def post_id_of(calldata_hex: str):
    """The post a staking call is about (first argument of setStake, stake and withdraw), else None."""
    if selector_of(calldata_hex) in (SEL_SET_STAKE, SEL_STAKE, SEL_WITHDRAW):
        return _word(calldata_hex, 0)
    return None


def action_pull_wei(calldata_hex: str, held_wei: int, posting_fee_wei: int) -> int:
    """The VSP the action itself takes from the wallet. `held_wei` is the wallet's stake on the post
    the call names (both sides), which a setStake target is measured against."""
    sel = selector_of(calldata_hex)
    if sel in (SEL_CREATE_CLAIM, SEL_CREATE_LINK):
        return int(posting_fee_wei)
    if sel == SEL_STAKE:
        return _word(calldata_hex, 2) or 0
    if sel == SEL_SET_STAKE:
        parsed = parse_set_stake(calldata_hex)
        if parsed is None:
            return 0
        return max(0, abs(parsed[1]) - int(held_wei))
    return 0


def raises_allowance(current_wei: int, permit_value_wei: int) -> bool:
    return int(current_wei) < int(permit_value_wei)


def has_means(balance_wei: int, held_wei: int) -> bool:
    """Can this wallet do anything the relay would be paid for? It holds VSP, or it holds a stake on
    the post it is acting on (so a full exit with a fee permit is still served)."""
    return int(balance_wei) > 0 or int(held_wei) > 0


# patch_relay_known_actions (report of 2026-12-23): the calls a permit may accompany. A permit is paid for
# before the action can be simulated, so it is only sent with an action whose needs are known and were checked:
# an unknown function on an allowed contract used to get its permits paid and then fail its simulation.
PERMIT_SELECTORS = frozenset({SEL_CREATE_CLAIM, SEL_CREATE_LINK, SEL_STAKE, SEL_SET_STAKE, SEL_WITHDRAW})


def permit_target_ok(selector: str, to: str, registry: str, engine: str) -> bool:
    """patch_permit_target (report of 2026-12-25): is this known action aimed at the contract that has it?
    A known selector sent to the other contract cannot succeed; its permits used to be paid for before the
    simulation said so."""
    sel, to = (selector or "").lower(), (to or "").lower()
    if sel in (SEL_CREATE_CLAIM, SEL_CREATE_LINK):
        return bool(registry) and to == registry.lower()
    if sel in (SEL_STAKE, SEL_SET_STAKE, SEL_WITHDRAW):
        return bool(engine) and to == engine.lower()
    return False


def permit_refusal(selector: str, balance_wei: int, held_wei: int, pull_wei: int):
    """Why the relay will not pay for a permit with this call, or None when it will. `pull_wei` is what
    the action takes from the wallet (action_pull_wei), `held_wei` the wallet's stake on the post."""
    if (selector or "").lower() not in PERMIT_SELECTORS:
        return "A permit can only accompany creating a claim or link, or a staking action."
    if not has_means(balance_wei, held_wei):
        return ("This wallet holds no VSP and has no stake on this post, so there is nothing "
                "a permit could be used for.")
    if int(pull_wei) > 0 and int(balance_wei) < int(pull_wei):
        return "This wallet holds less VSP than the action takes."
    if int(pull_wei) == 0 and int(held_wei) == 0:
        return "This wallet has no stake on this post to change."
    return None


MAX_CLAIM_BYTES = 1000  # PostRegistry.MAX_CLAIM_LENGTH


def claim_too_long(text: str) -> bool:
    """patch_claim_length_before_moderation: longer, in bytes, than the registry accepts."""
    return len((text or "").encode("utf-8")) > MAX_CLAIM_BYTES


def quoted_gas_price_wei(base_fee_wei: int, suggested_priority_wei: int, priority_floor_wei: int) -> int:
    """The price tx_signer pays: base fee + max(1.5 x suggested priority, the floor)."""
    return int(base_fee_wei) + max(int(suggested_priority_wei) * 150 // 100, int(priority_floor_wei))


def quoted_legacy_gas_price_wei(gas_price_wei: int, priority_floor_wei: int) -> int:
    """tx_signer's legacy fallback: max(1.2 x gasPrice, gasPrice + the floor)."""
    gp = int(gas_price_wei)
    return max(gp * 120 // 100, gp + int(priority_floor_wei))


def permit_gas_units(count: int, gas_limit: int, gas_used_estimate: int) -> int:
    """Billed gas of `count` permit transactions: Avalanche bills max(used, limit / 2) for each."""
    return max(0, int(count)) * max(int(gas_used_estimate), int(gas_limit) // 2)


def with_permit_cost(total_vsp: float, charge_vsp: float, full_total_vsp: float, displayed_vsp, exempt: bool):
    """Add the permits' share to a charge already settled by fee_calculator.relay_charge.

    `total_vsp`/`charge_vsp` are relay_charge's result for the quote WITHOUT permits (that call decides
    whether the displayed quote is honoured, exactly as before). `full_total_vsp` is the same quote
    with the permits' gas included. The user still never pays more than was displayed: the addition is
    whatever room the displayed total leaves, and it never refuses a request."""
    if exempt:
        return total_vsp, charge_vsp
    extra = max(0.0, float(full_total_vsp) - float(total_vsp))
    if displayed_vsp is not None:
        try:
            room = max(0.0, float(displayed_vsp) - float(total_vsp))
        except (TypeError, ValueError):
            room = 0.0
        extra = min(extra, room)
    extra = round(extra, 6)
    return total_vsp + extra, charge_vsp + extra


def fee_floor_refusal(floor_total_vsp: float, onchain_fee_vsp: float, displayed_vsp, exempt: bool,
                      stale_factor: float, quote_is_ours: bool, balance_wei: int, pull_wei: int = 0):
    """patch_relay_fee_floor_first: why a request is refused BEFORE the relay pays for a permit, or None.

    `floor_total_vsp` is the fee for the least gas this request can be billed (half its gas limit plus the
    collection). The real fee is that or more, so a displayed total the charge rule refuses at the floor is one
    it refuses at the real figure too — and no permit changes that. The same holds for a wallet that holds less
    VSP than the floor fee: a permit grants an allowance, not a balance."""
    from fee_calculator import FeeQuoteRejected, relay_charge
    try:
        total, charge = relay_charge(floor_total_vsp, onchain_fee_vsp, displayed_vsp, exempt, stale_factor,
                                     quote_is_ours=quote_is_ours)
    except FeeQuoteRejected as e:
        return str(e)
    # patch_fee_and_action_together: what the action itself takes from the wallet (`pull_wei`: the stake, or the
    # posting fee — which is the on-chain fee, so the larger of the two is counted, not both) plus the least fee
    need_wei = int(round(charge * 1e18)) + max(int(round(float(onchain_fee_vsp) * 1e18)), int(pull_wei))
    if int(balance_wei) < need_wei:
        return (f"Insufficient VSP for this action and its relay fee: need at least {need_wei / 1e18:.4f} VSP, "
                f"have {int(balance_wei) / 1e18:.4f}")
    return None


def refusal_counts(permits_paid: int, status_code: int) -> bool:
    """patch_relay_fee_floor_first: does a refused request feed the revert throttle? Yes when the relay paid for
    a permit and the refusal is the request's own (4xx) — not when the relay itself could not answer (5xx)."""
    return int(permits_paid) > 0 and 400 <= int(status_code) < 500
