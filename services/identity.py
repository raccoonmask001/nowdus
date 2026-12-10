"""Filler identities: a filler is a miner of the service's subnet, registered from its EVM key.

The miner's UID has the EVM key's mapped account as its coldkey, so anyone (the gateway, a
validator, a customer) can check on chain, with no signature and no list to trust, that an EVM
address quoting or locking belongs to a registered miner, and which UID. Walking away then
costs a filler its UID's standing (strikes at the gateway, its score); a fresh identity costs a
new registration.
"""

from __future__ import annotations

import time

from common import CONFIG

from nowdus import eth_call, mapped_account

METAGRAPH = "0x0000000000000000000000000000000000000802"
IDENTITY = CONFIG.get("identity", {})
NETUID = int(IDENTITY.get("netuid", 2))
REQUIRED = bool(IDENTITY.get("required", False))
_ok: dict[tuple[str, int], float] = {}  # (address, uid) -> when it was last checked good
TTL_S = 60


def coldkey_of_uid(uid: int, netuid: int = NETUID) -> bytes | None:
    return eth_call(METAGRAPH, "getColdkey(uint16,uint16)", (netuid, uid), ("bytes32",))


def uid_of(addr: str, netuid: int = NETUID) -> int | None:
    """The UID on the subnet whose coldkey is `addr`'s mapped account, or None."""
    ck = mapped_account(addr)
    for uid in range(eth_call(METAGRAPH, "getUidCount(uint16)", (netuid,), ("uint16",)) or 0):
        if coldkey_of_uid(uid, netuid) == ck:
            return uid
    return None


def check(addr: str, uid, netuid: int = NETUID) -> str | None:
    """Why `uid` is not a miner UID of `addr` on the subnet, or None (cached for a minute)."""
    if uid is None:
        return f"no miner UID on subnet {netuid} given"
    key = (addr.lower(), int(uid))
    if time.time() - _ok.get(key, 0) < TTL_S:
        return None
    if coldkey_of_uid(int(uid), netuid) != mapped_account(addr):
        return f"UID {uid} on subnet {netuid} is not this EVM key's miner"
    _ok[key] = time.time()
    return None

