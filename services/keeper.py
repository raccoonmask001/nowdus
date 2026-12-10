"""Keeper for hash-lock settlement. Anyone can run one: it needs gas on each chain and nothing else,
and it holds no one's funds. It calls only functions anyone may call, and each of them pays only
the parties the lock or bond names, so a keeper can be slow or wrong but never steal.

  - A secret made public on one chain completes the locks under the same hash on the others: a
    reveal on Bittensor claims the matching outside-chain lock for its payee, and a claim on an
    outside chain reveals the matching Bittensor lock for its recipient. So a filler or seller that
    crashed or went offline after the other side completed is still paid.
  - Delivers revealed Bittensor locks (the plain TAO or alpha after the fallback delay if Gamma
    cannot be minted).
  - Refunds locks past their deadline, to whoever made them.
  - Pays out bonds once their outcome is known.

Usage: keeper.py [--name keeper] [--every 1.0]
"""

from __future__ import annotations

import argparse
import time

import hashlock as H
from common import b32, log
from eth_abi import decode
from eth_utils import keccak

from nowdus import evm_key

BONDED = "0x" + keccak(text="Bonded(bytes32,bytes32,address,uint128)").hex()

ap = argparse.ArgumentParser()
ap.add_argument("--name", default="keeper")
ap.add_argument("--every", type=float, default=1.0)
opt = ap.parse_args()
NAME = opt.name
key = evm_key(NAME)
dep = H.deployment()
CHAINS = ["bittensor", *dep["chains"]]

next_block = {c: 0 for c in CHAINS}
locks: dict[tuple[str, str], bytes] = {}  # (chain, lock id) -> hashlock, while open
secrets: dict[bytes, bytes] = {}  # hashlock -> secret, once public anywhere
bonds: set[tuple[str, str]] = set()  # (chain, bond id), while unpaid


def scan(chain: str) -> None:
    ev, c = H.evm(chain), H.contract(dep, chain)
    top = ev.block_number()
    if top < next_block[chain]:
        return
    rng = {"address": c, "fromBlock": hex(next_block[chain]), "toBlock": hex(top)}
    for lg in ev.rpc_result("eth_getLogs", [rng]):
        t0, data = lg["topics"][0], bytes.fromhex(lg["data"][2:])
        lid = lg["topics"][1].lower() if len(lg["topics"]) > 1 else None
        if chain == "bittensor" and t0 == H.LOCKED_BT:
            locks[(chain, lid)] = decode(["uint8", "uint16", "bytes32", "uint64", "uint64"], data)[2]
        elif chain != "bittensor" and t0 == H.LOCKED_BASE:
            locks[(chain, lid)] = decode(["address", "uint128", "uint64", "bytes32"], data)[3]
        elif t0 == H.REVEALED or t0 == H.CLAIMED:
            s = data[:32] if t0 == H.REVEALED else decode(["uint128", "uint128", "bytes32"], data)[2]
            secrets.setdefault(keccak(s), s)
        elif t0 == BONDED:
            bonds.add((chain, lid))
    next_block[chain] = top + 1


def send(chain: str, sig: str, args: tuple, what: str) -> bool:
    """Sends the call if it would succeed now; True if it was sent and succeeded."""
    ev, c = H.evm(chain), H.contract(dep, chain)
    if H.call_error(ev, c, key.address, sig, args):
        return False
    rc = ev.tx(key, c, sig, args)
    log(NAME, f"{what} on {chain}: {rc['transactionHash']} {'ok' if rc['status_ok'] else 'FAILED'}")
    return rc["status_ok"]


def tend_lock(chain: str, lid: str, h: bytes) -> bool:
    """Moves one lock on if it can; True once the lock is finished (paid out either way)."""
    i = bytes.fromhex(lid[2:])
    now, s = H.chain_now(chain), secrets.get(h)
    if chain == "bittensor":
        lk = H.bt_lock(dep, i)
        if lk["state"] == "locked":
            if s and now <= lk["deadline"]:
                send(chain, "reveal(bytes32,bytes32)", (i, s), f"reveal {lid[:10]} with the public secret")
            elif now > lk["deadline"]:
                send(chain, "refund(bytes32)", (i,), f"refund {lid[:10]}")
            return False
        if lk["state"] == "revealed":
            if not send(chain, "deliver(bytes32)", (i,), f"deliver {lid[:10]}"):
                send(chain, "deliverPlain(bytes32)", (i,), f"deliverPlain {lid[:10]}")
            return False
        return lk["state"] in ("delivered", "refunded")
    lk = H.base_lock(dep, i, chain)
    if lk["settled"]:
        return True
    if s and now <= lk["deadline"]:
        send(chain, "claim(bytes32,bytes32)", (i, s), f"claim {lid[:10]} for its payee with the public secret")
    elif now > lk["deadline"]:
        send(chain, "refund(bytes32)", (i,), f"refund {lid[:10]}")
    return False


def tend() -> None:
    for chain in CHAINS:
        scan(chain)
    for (chain, lid), h in list(locks.items()):
        try:
            if tend_lock(chain, lid, b32(h)):
                del locks[(chain, lid)]
        except Exception as e:
            log(NAME, f"lock {lid[:10]} on {chain}: {e}")
    for chain, bid in list(bonds):
        i = bytes.fromhex(bid[2:])
        if H.get_bond(dep, chain, i)["amount"] == 0:
            bonds.discard((chain, bid))
        elif send(chain, "settleBond(bytes32)", (i,), f"settleBond {bid[:10]}"):
            bonds.discard((chain, bid))


def main() -> None:
    log(NAME, f"keeper {key.address} on {', '.join(CHAINS)}: completes locks with public secrets, delivers, "
              f"refunds after deadlines, pays out bonds; holds no funds")
    while True:
        try:
            tend()
        except Exception as e:
            log(NAME, f"tend failed: {e}")
        time.sleep(opt.every)


if __name__ == "__main__":
    main()
