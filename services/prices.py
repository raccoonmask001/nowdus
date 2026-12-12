"""Prices the parties and the validators agree on: each is read from a chain, at a block.

- TAO/USD: the Bittensor chain's own oracle, the price Gamma is minted at (SubtensorModule's
  TaoUsdPrice, read from storage). A price fed more than `bittensor.price_max_age_blocks` blocks
  before (300, Gamma's own limit) is refused.
- Any other coin: a Chainlink-style feed on the coin's own chain (`latestRoundData`), named in the
  deployment (`chains.<chain>.feeds.<coin>`). A price older than the chain's `price_max_age_s` is
  refused. A coin with no feed has the config's fixed price (`prices_usd`; stablecoins at 1 USD).

A refused price stops quotes and orders in that coin, and the scorer leaves such trades unscored:
no price is better than a wrong one. Read at a block, every validator gets the same price.
"""

from __future__ import annotations

import struct
import time

from common import CONFIG

from chain import BT, CHAIN_CONFIG, OUTSIDE

# twox128("SubtensorModule") + twox128("TaoUsdPrice"): the storage key of the TAO/USD price, a
# struct of three little-endian u64s (accepted price, latest feed, block of the latest feed).
TAO_USD_KEY = "0x658faa385070e074c85bf6b568cf0555bea0656f32d46efc56c6d58db0c9a610"
FIXED = CONFIG["prices_usd"]
TAO_MAX_AGE_BLOCKS = CONFIG.get("bittensor", {}).get("price_max_age_blocks", 300)
MAX_AGE_S = CONFIG.get("price_max_age_s", 3600)
CACHE_S = 3.0
ROUND = ("uint80", "int256", "uint256", "uint256", "uint80")
_cache: dict = {}


class StalePrice(ValueError):
    """No price that can be trusted now: too old, never set, or not positive."""


def _cached(key, read):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_S:
        return hit[1]
    v = read()
    _cache[key] = (time.time(), v)
    return v


def tao_usd(block: int | None = None, fresh: bool = True) -> int:
    """USD per TAO, x 1e9 (Gamma's units), as the chain accepted it at `block` (default: now).
    fresh=False takes the last accepted price however old it is: for valuing an epoch's emission,
    where any price the chain agreed on beats none; never for pricing a trade."""
    def read() -> int:
        params = [TAO_USD_KEY]
        if block is not None:
            params.append(BT.rpc_result("chain_getBlockHash", [block]))
        raw = BT.rpc_result("state_getStorage", params)
        if not raw:
            raise StalePrice("TAO/USD was never fed")
        accepted, _feed, fed_at = struct.unpack("<QQQ", bytes.fromhex(raw[2:]))
        now = block if block is not None else BT.block_number()
        if not accepted or (fresh and now - fed_at > TAO_MAX_AGE_BLOCKS):
            raise StalePrice(f"TAO/USD was last fed {now - fed_at} blocks ago")
        return accepted
    return read() if block is not None else _cached(("TAO", fresh), read)


def feed_of(dep: dict, chain: str, coin: str) -> str | None:
    return dep["chains"][chain].get("feeds", {}).get(coin)


def coin_usd6(dep: dict, chain: str, coin: str, block: int | None = None) -> int:
    """USD per whole coin, x 1e6, on `chain` at `block` (default: now)."""
    feed = feed_of(dep, chain, coin)
    if not feed:
        return round(FIXED[coin] * 10**6)

    def read() -> int:
        ev = OUTSIDE[chain]
        dec = ev.call(feed, "decimals()", (), ("uint8",), block=block)
        r = ev.call(feed, "latestRoundData()", (), ROUND, block=block)
        if dec is None or r is None or r[1] <= 0:
            raise StalePrice(f"no {coin} price on {chain}")
        blk = ev.rpc_result("eth_getBlockByNumber", [hex(block) if block is not None else "latest", False])
        age = int(blk["timestamp"], 16) - r[3]
        if age > CHAIN_CONFIG[chain].get("price_max_age_s", MAX_AGE_S):
            raise StalePrice(f"the {coin} price on {chain} is {age} s old")
        return r[1] * 10**6 // 10**dec
    return read() if block is not None else _cached((chain, coin), read)
