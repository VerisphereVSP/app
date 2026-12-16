# app/relay_accounting.py
"""What a relay transaction costs the relay wallet when it does not succeed, and when not to send one.

patch_relay_revert_accounting (reported by Rachman Syarifudin, 2026-12-15). A signed request whose gas was a little
too low for its call passed the pre-flight (which simulated the call with no gas limit), made the gas estimate of
Forwarder.execute fail, and was submitted anyway on the signed gas. It reverted on chain: the relay paid the gas,
charged no fee, and the forwarder nonce was not consumed, so the same signed request could be sent again. The
hourly spend limit recorded a transaction only when it succeeded, so none of this counted toward it.

Three rules, each in a function here so it can be tested without a chain:
  - the pre-flight simulates the call with the gas the request was signed with (preflight_call);
  - a request whose execute would revert is refused, not submitted (execute_gas);
  - a transaction that does revert is counted in the spend limit at what it cost (reverted_cost_wei).
Kept free of RPC and key imports, like relay_errors.
"""
from __future__ import annotations

from typing import Callable


class ExecuteWouldRevert(Exception):
    """The gas estimate of Forwarder.execute reverted: on chain the request would fail and the relay would pay."""

    def __init__(self, cause: Exception):
        self.cause = cause
        super().__init__(str(cause))


def is_revert(err: Exception) -> bool:
    """True when a call or estimate failed because the contract reverted, as opposed to the RPC failing."""
    return any(c.__name__ == "ContractLogicError" for c in type(err).__mro__)


def preflight_call(from_: str, to: str, data: str, value: int, gas: int) -> dict:
    """The eth_call that stands in for the forwarded call: same sender, target, data and value, and the signed gas."""
    return {"from": from_, "to": to, "data": data, "value": int(value), "gas": int(gas)}


def execute_gas(estimate: Callable[[], int], signed_gas: int, forward_overhead: int) -> int:
    """Gas of Forwarder.execute for the fee quote. A revert raises ExecuteWouldRevert; when the estimate is merely
    unavailable (RPC error) the signed gas limit stands in, as before."""
    try:
        return int(estimate())
    except Exception as e:
        if is_revert(e):
            raise ExecuteWouldRevert(e) from e
        return int(signed_gas) + int(forward_overhead)


def _price(tx: dict) -> int:
    return int(tx.get("gasPrice") or tx.get("maxFeePerGas") or 0)


def reverted_cost_wei(tx: dict, err) -> int:
    """What a relay transaction that raised TxRevertedError cost: the receipt's figure when there is one, the
    worst case (gas limit x price) when it was broadcast without one, nothing when it never left."""
    receipt = getattr(err, "receipt", None)
    if receipt:
        used = int(receipt.get("gasUsed") or 0)
        price = int(receipt.get("effectiveGasPrice") or 0) or _price(tx)
        if used and price:
            return used * price
    if getattr(err, "tx_hash", None):
        return int(tx.get("gas") or 0) * _price(tx)
    return 0
