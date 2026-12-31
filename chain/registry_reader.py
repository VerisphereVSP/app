# app/chain/registry_reader.py — read-only PostRegistry access (no wallet).
# security review 2026-09 (M4): link_post falls back to a live getClaim()
# when the indexer has not caught up yet. Deliberately does NOT import
# mm_wallet (which is being retired) — it reuses the pool reader's shared
# read-only Web3 provider.
from web3 import Web3
from .abi import POST_REGISTRY_ABI
from .pool_price import _get_w3
from config import POST_REGISTRY_ADDRESS

_registry = None


def _get_registry():
    global _registry
    if _registry is None:
        _registry = _get_w3().eth.contract(
            address=Web3.to_checksum_address(POST_REGISTRY_ADDRESS), abi=POST_REGISTRY_ABI
        )
    return _registry


ZERO_ADDRESS = "0x" + "0" * 40


def is_issued(post) -> bool:
    """patch_reindex_issued_only: does this getPost() answer describe a post the registry has issued?
    The registry answers a read of an id it has not issued with zeros instead of reverting, and zeros read as
    "a claim, content 0" — the first claim. A post that exists always has a creator."""
    try:
        creator = post[0]
    except (TypeError, IndexError):
        return False
    if not creator:
        return False
    return str(creator).lower() != ZERO_ADDRESS


def post_exists(post_id: int) -> bool | None:
    """True / False from the registry; None when it could not be read."""
    try:
        if int(post_id) <= 0:
            return False
        return is_issued(_get_registry().functions.getPost(int(post_id)).call())
    except Exception:
        return None


def get_claim_text(post_id: int) -> str | None:
    """On-chain claim text for a POST id, or None if the post is not a claim
    or unreadable. 2026-09-15 fix: getClaim() takes the claim's CONTENT index,
    not the post id — resolve via getPost(post_id).contentId, as the indexer
    does. (The previous version returned the wrong claim's text for post 1
    and reverted for post 2.)"""
    try:
        reg = _get_registry()
        post = reg.functions.getPost(int(post_id)).call()
        if not is_issued(post):  # patch_reindex_issued_only: zeros are not "the first claim"
            return None
        content_type, content_id = post[2], post[3]
        if content_type != 0:
            return None
        t = reg.functions.getClaim(int(content_id)).call()
        return t if t else None
    except Exception:
        return None
