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

A party can run one for its own trades only (`only`): every filler does, inside its own process, so
its trades finish without anyone else's keeper. The keeper reads the contracts' logs in short block
ranges (public RPCs refuse long ones) from their deployment, and saves how far it has read, with the
locks and bonds still open, so a restart picks up where it stopped.

Usage: keeper.py [--name keeper] [--every 1.0] [--only ADDRESS_OR_COLDKEY ...]
"""

from __future__ import annotations

import argparse
import json
import threading
import time
from contextlib import nullcontext

import hashlock as H
from common import STATE_DIR, b32, log
from eth_abi import decode
from eth_utils import keccak

BONDED = "0x" + keccak(text="Bonded(bytes32,bytes32,address,uint128)").hex()
SECRET_KEEP_S = 86_400  # a public secret is kept this long for locks under its hash still to be read


class Keeper:
    def __init__(self, name: str, key, dep: dict, only: set[str] | None = None,
                 send_locks: dict[str, threading.Lock] | None = None):
        self.name, self.key, self.dep = name, key, dep
        self.only = {x.lower() for x in only} if only else None  # EVM addresses and Bittensor coldkeys (hex)
        self.send_locks = send_locks or {}
        self.chains = ["bittensor", *dep["chains"]]
        self.state_file = STATE_DIR / f"{name}-state.json"
        self.next_block = {c: H.start_block(dep, c) for c in self.chains}
        self.locks: dict[str, str] = {}  # "chain lock-id" -> hashlock, while open
        self.secrets: dict[str, list] = {}  # hashlock -> [secret, first seen], once public anywhere
        self.bonds: set[str] = set()  # "chain bond-id", while unpaid
        self._load()

    # ---------- saved progress ----------

    def _contracts(self) -> dict:
        return {c: H.contract(self.dep, c).lower() for c in self.chains}

    def _load(self) -> None:
        try:
            s = json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return
        if s.get("contracts") != self._contracts() or s.get("only") != sorted(self.only or []):
            return  # another deployment, or another party's view
        self.next_block.update(s["next_block"])
        self.locks, self.secrets, self.bonds = s["locks"], s["secrets"], set(s["bonds"])

    def _save(self) -> None:
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps({"contracts": self._contracts(), "only": sorted(self.only or []),
                                   "next_block": self.next_block, "locks": self.locks, "secrets": self.secrets,
                                   "bonds": sorted(self.bonds)}))
        tmp.replace(self.state_file)

    # ---------- reading the chains ----------

    def _mine_lock(self, chain: str, lg: dict) -> bool:
        """Whether a lock concerns this keeper's parties: as locker, payer or payee, or as the
        Bittensor coldkey the lock pays."""
        if self.only is None:
            return True
        if {"0x" + t[-40:] for t in lg["topics"][2:]} & self.only:
            return True
        return chain == "bittensor" and "0x" + H.bt_lock(self.dep, b32(lg["topics"][1]))["coldkey"].hex() in self.only

    def scan(self, chain: str) -> None:
        ev, c = H.evm(chain), H.contract(self.dep, chain)
        top, n = ev.block_number(), H._chain_config(chain).get("log_chunk", H.LOG_CHUNK)
        while self.next_block[chain] <= top:
            lo = self.next_block[chain]
            hi = min(top, lo + n - 1)
            for lg in H._get_logs(chain, c, [], lo, hi):
                self._read(chain, lg)
            self.next_block[chain] = hi + 1

    def _read(self, chain: str, lg: dict) -> None:
        t0, data = lg["topics"][0], bytes.fromhex(lg["data"][2:])
        lid = lg["topics"][1].lower() if len(lg["topics"]) > 1 else None
        if chain == "bittensor" and t0 == H.LOCKED_BT:
            if self._mine_lock(chain, lg):
                self.locks[f"{chain} {lid}"] = "0x" + decode(["uint8", "uint16", "bytes32", "uint64", "uint64"],
                                                             data)[2].hex()
        elif chain != "bittensor" and t0 == H.LOCKED_BASE:
            if self._mine_lock(chain, lg):
                self.locks[f"{chain} {lid}"] = "0x" + decode(["address", "uint128", "uint64", "bytes32"], data)[3].hex()
        elif t0 == H.REVEALED or t0 == H.CLAIMED:
            s = data[:32] if t0 == H.REVEALED else decode(["uint128", "uint128", "bytes32"], data)[2]
            self.secrets.setdefault("0x" + keccak(s).hex(), ["0x" + s.hex(), time.time()])
        elif t0 == BONDED:
            self.bonds.add(f"{chain} {lid}")

    # ---------- acting ----------

    def send(self, chain: str, sig: str, args: tuple, what: str) -> bool:
        """Sends the call if it would succeed now; True if it was sent and succeeded."""
        ev, c = H.evm(chain), H.contract(self.dep, chain)
        with self.send_locks.get(chain) or nullcontext():
            if H.call_error(ev, c, self.key.address, sig, args):
                return False
            try:
                rc = ev.tx(self.key, c, sig, args)
            except RuntimeError as e:
                if H.done_by_another(e):
                    return False
                raise
        log(self.name, f"{what} on {chain}: {rc['transactionHash']} {'ok' if rc['status_ok'] else 'FAILED'}")
        return rc["status_ok"]

    def tend_lock(self, chain: str, lid: str, h: str) -> bool:
        """Moves one lock on if it can; True once the lock is finished (paid out either way)."""
        i = bytes.fromhex(lid[2:])
        now, sec = H.chain_now(chain), self.secrets.get(h)
        s = bytes.fromhex(sec[0][2:]) if sec else None
        if chain == "bittensor":
            lk = H.bt_lock(self.dep, i)
            if lk["state"] == "locked":
                if s and now <= lk["deadline"]:
                    self.send(chain, "reveal(bytes32,bytes32)", (i, s), f"reveal {lid[:10]} with the public secret")
                elif now > lk["deadline"]:
                    self.send(chain, "refund(bytes32)", (i,), f"refund {lid[:10]}")
                return False
            if lk["state"] == "revealed":
                if not self.send(chain, "deliver(bytes32)", (i,), f"deliver {lid[:10]}"):
                    self.send(chain, "deliverPlain(bytes32)", (i,), f"deliverPlain {lid[:10]}")
                return False
            return lk["state"] in ("delivered", "refunded")
        lk = H.base_lock(self.dep, i, chain)
        if lk["settled"]:
            return True
        if s and now <= lk["deadline"]:
            self.send(chain, "claim(bytes32,bytes32)", (i, s), f"claim {lid[:10]} for its payee with the public secret")
        elif now > lk["deadline"]:
            self.send(chain, "refund(bytes32)", (i,), f"refund {lid[:10]}")
        return False

    def _mine_bond(self, chain: str, b: dict) -> bool:
        """Whether a bond concerns this keeper's parties: as depositor, or as maker of the lock it
        is on (who is paid the bond if the other side does not complete)."""
        if self.only is None or b["depositor"] in self.only:
            return True
        if chain == "bittensor":
            return H.bt_lock(self.dep, b["lock_id"])["locker"] in self.only
        lk = H.base_lock(self.dep, b["lock_id"], chain)
        return lk["exists"] and lk["payer"].lower() in self.only

    def tend(self) -> None:
        for chain in self.chains:
            self.scan(chain)
        for k, h in list(self.locks.items()):
            chain, lid = k.split()
            try:
                if self.tend_lock(chain, lid, h):
                    del self.locks[k]
            except Exception as e:
                log(self.name, f"lock {lid[:10]} on {chain}: {e}")
        for k in sorted(self.bonds):
            chain, bid = k.split()
            i = bytes.fromhex(bid[2:])
            try:
                b = H.get_bond(self.dep, chain, i)
                if b["amount"] == 0:  # paid out
                    self.bonds.discard(k)
                    continue
                if not self._mine_bond(chain, b):
                    if H.chain_now(chain) > b["lock_by"]:  # its lock was never made, or is someone else's
                        self.bonds.discard(k)
                    continue
                if self.send(chain, "settleBond(bytes32)", (i,), f"settleBond {bid[:10]}"):
                    self.bonds.discard(k)
            except Exception as e:
                log(self.name, f"bond {bid[:10]} on {chain}: {e}")
        old = time.time() - SECRET_KEEP_S
        self.secrets = {h: v for h, v in self.secrets.items() if v[1] > old}
        self._save()

    def run(self, every: float = 1.0) -> None:
        what = "its parties' trades" if self.only else "every trade"
        log(self.name, f"keeper {self.key.address} on {', '.join(self.chains)}, for {what}: completes locks with "
                       f"public secrets, delivers, refunds after deadlines, pays out bonds; holds no funds")
        while True:
            try:
                self.tend()
            except Exception as e:
                log(self.name, f"tend failed: {e}")
            time.sleep(every)


def main() -> None:
    """The repository's own keeper, with a local test key. The CLI's `keeper` command runs one for a
    trader's key."""
    from nowdus import evm_key  # repository only
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", default="keeper")
    ap.add_argument("--every", type=float, default=1.0)
    ap.add_argument("--only", nargs="*", help="EVM addresses and Bittensor coldkeys (hex) to keep for")
    opt = ap.parse_args()
    Keeper(opt.name, evm_key(opt.name), H.deployment(), set(opt.only) if opt.only else None).run(opt.every)


if __name__ == "__main__":
    main()
