# app/tests/test_nonce_lock.py — patch_nonce_lock
"""
One signing address, several requests at once (relay actions and invitations share the relay address): each
transaction must get its own nonce. Before, two threads could both read the pending nonce before either had
broadcast, and one transaction was refused or replaced the other (reported 2026-12-16; our own audit, 2026-12-13).
"""
import threading
import time
import types

from web3 import Web3

import tx_signer
from tx_signer import make_sign_and_send

GWEI = 1_000_000_000


class Account:
    def __init__(self, address, sign_delay=0.05):
        self.address = address
        self.sign_delay = sign_delay

    def sign_transaction(self, tx):
        time.sleep(self.sign_delay)                       # a KMS round trip: the window the race lived in
        return types.SimpleNamespace(raw_transaction=f"{self.address}:{tx['nonce']}".encode())


class Node:
    """Counts accepted transactions per address, as a node's pending nonce does."""

    def __init__(self):
        self.accepted = {}                                # address → [nonce, ...] in broadcast order
        self.receipts_waited = 0
        self.guard = threading.Lock()
        self.eth = types.SimpleNamespace(
            get_block=lambda _t: types.SimpleNamespace(baseFeePerGas=25 * GWEI), max_priority_fee=GWEI,
            gas_price=25 * GWEI, chain_id=43114, estimate_gas=lambda _tx: 60_000,
            get_transaction_count=self._count, send_raw_transaction=self._send,
            wait_for_transaction_receipt=self._wait, get_transaction=lambda _h: None)

    def _count(self, address, _tag):
        with self.guard:
            return len(self.accepted.get(address.lower(), []))

    def _send(self, raw):
        address, nonce = raw.decode().rsplit(":", 1)
        with self.guard:
            self.accepted.setdefault(address.lower(), []).append(int(nonce))
        return Web3.keccak(raw)

    def _wait(self, _h, timeout):
        self.receipts_waited += 1
        time.sleep(0.05)
        return types.SimpleNamespace(status=1)


def signer(node, account):
    return make_sign_and_send(account=account, w3=node, receipt_timeout=5, gas_estimate_fallback=None)


def burst(fn, n):
    start = threading.Barrier(n)
    errors = []

    def one():
        start.wait()
        try:
            fn({"to": "0x" + "00" * 20, "data": "0x", "gas": 60_000})
        except Exception as e:                            # pragma: no cover - reported by the assertion
            errors.append(e)

    threads = [threading.Thread(target=one) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    return errors


A = "0x00000000000000000000000000000000000000A1"
B = "0x00000000000000000000000000000000000000B2"


def test_a_burst_from_one_address_gets_consecutive_nonces():
    node = Node()
    send = signer(node, Account(A))
    assert burst(send, 6) == []
    assert node.accepted[A.lower()] == [0, 1, 2, 3, 4, 5]


def test_two_signers_for_the_same_address_share_the_lock():
    # relay_wallet and any other module that builds its own sign_and_send for the same account
    node = Node()
    first, second = signer(node, Account(A)), signer(node, Account(A.lower()))
    start = threading.Barrier(2)
    def run(fn):
        start.wait()
        fn({"to": "0x" + "00" * 20, "data": "0x", "gas": 60_000})
    t1, t2 = threading.Thread(target=run, args=(first,)), threading.Thread(target=run, args=(second,))
    t1.start(); t2.start(); t1.join(10); t2.join(10)
    assert sorted(node.accepted[A.lower()]) == [0, 1]


def test_different_addresses_do_not_wait_for_each_other():
    node = Node()
    slow, fast = signer(node, Account(A, sign_delay=0.6)), signer(node, Account(B, sign_delay=0.0))
    t = threading.Thread(target=slow, args=({"to": "0x" + "00" * 20, "data": "0x", "gas": 60_000},))
    t.start()
    time.sleep(0.1)                                       # A is signing, holding its lock
    began = time.monotonic()
    fast({"to": "0x" + "00" * 20, "data": "0x", "gas": 60_000})
    assert time.monotonic() - began < 0.4                 # B did not queue behind A
    t.join(10)
    assert node.accepted[A.lower()] == [0] and node.accepted[B.lower()] == [0]


def test_the_lock_is_released_when_signing_fails():
    node = Node()
    class Broken(Account):
        def sign_transaction(self, tx):
            raise RuntimeError("kms down")
    try:
        signer(node, Broken(A))({"to": "0x" + "00" * 20, "data": "0x", "gas": 60_000})
    except RuntimeError:
        pass
    assert not tx_signer._address_lock(A).locked()
    signer(node, Account(A))({"to": "0x" + "00" * 20, "data": "0x", "gas": 60_000})
    assert node.accepted[A.lower()] == [0]


def test_the_receipt_is_awaited_outside_the_lock():
    node = Node()
    held_during_wait = []
    real_wait = node.eth.wait_for_transaction_receipt
    def wait(h, timeout):
        held_during_wait.append(tx_signer._address_lock(A).locked())
        return real_wait(h, timeout=timeout)
    node.eth.wait_for_transaction_receipt = wait
    signer(node, Account(A))({"to": "0x" + "00" * 20, "data": "0x", "gas": 60_000})
    assert held_during_wait == [False]
