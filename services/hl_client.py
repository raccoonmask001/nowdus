"""Customer side of hash-lock settlement: what a buyer's or seller's wallet does. Each customer
uses only its own key, makes its own secret, and checks the other side's lock on the chain
itself before revealing anything; the gateway is only used to find a counterparty.

  buy()            pay a coin on an outside chain (Base, Arbitrum, BSC, ...: USDC, USDT, ETH, BNB, ...)
                   for Gamma, alpha or TAO of any subnet
  sell()           sell alpha or TAO for a coin on an outside chain (from an EVM key)
  MatchServer      a resting seller that locks its alpha for each buyer the gateway matches it with

Each returns or records what happened, with every transaction, for tests and reports.
"""

from __future__ import annotations

import threading
import time

import hashlock as H
from common import b32, gateway_url, http, hx, log

from nowdus import BT, OUTSIDE, STAKING, WEI_PER_RAO, logs_of

GAS_FOR_FAILING_DELIVER = 1_000_000  # so a deliver that would revert is sent and recorded, not refused


def _tx(rec: dict, chain_name: str, name: str, rc: dict) -> dict:
    rec.setdefault("txs", []).append({"name": name, "chain": chain_name, "tx": rc["transactionHash"],
                                      "block": rc["block"], "gas": rc["gas"], "ok": rc["status_ok"]})
    return rc


def _wait_status(oid: str, statuses: tuple, timeout: float) -> dict | None:
    def f():
        st, o = http("GET", gateway_url(f"/orders/{oid}"))
        return o if st == 200 and o["status"] in statuses else None
    return H.wait(f, timeout, 0.3)


def buy(acct, netuid: int, amount: int, coldkey: bytes, hotkey: bytes | None = None, want: str | None = None,
        min_out: int = 0, reveal: bool = True, deliver: bool = True, token: str = "USDC", chain: str = "base") -> dict:
    """A buyer pays `amount` of `token` on `chain` from `acct` (one EVM key: the coin and gas on that
    chain, a little TAO for gas on Bittensor). Returns the record; rec["status"] says how far it got."""
    dep = H.deployment()
    s, h = H.new_secret()
    rec = {"t0": time.time(), "secret_hash": hx(h)}
    body = {"kind": "pay_in", "netuid": netuid, "chain": chain, "token": token, "amount": amount, "buyer": acct.address,
            "coldkey": hx(coldkey), "hashlock": hx(h), "min_out": min_out}
    if hotkey:
        body["hotkey"] = hx(hotkey)
    if want:
        body["want"] = want
    st, o = http("POST", gateway_url("/orders"), body)
    if st != 200:
        return {**rec, "status": "rejected", "error": o.get("error")}
    rec["order"] = o["id"]
    o = _wait_status(o["id"], ("awarded", "unfilled"), 30)
    if not o or o["status"] != "awarded":
        return {**rec, "status": o["status"] if o else "no_award"}
    a = rec["award"] = o["award"]
    rec["t_awarded"] = time.time()

    deadline = H.base_now(chain) + H.CUSTOMER_DEADLINE_S
    for to, sig, args, value in H.base_lock_calls(dep, token, h, a["payee"], amount, deadline, chain):
        rc = _tx(rec, chain, f"{sig.split('(')[0]} {token} (buyer)", OUTSIDE[chain].tx(acct, to, sig, args,
                                                                                        value_wei=value))
    if not rc["status_ok"]:
        return {**rec, "status": "lock_failed"}
    rec.update(base_lock=hx(H.lock_id(acct.address, h)), base_deadline=deadline, t_locked=time.time())

    # The other side's lock, checked on Bittensor by the buyer itself.
    bt_id = H.lock_id(a["locker"], h)
    rec["bt_lock"] = hx(bt_id)
    if not H.wait(lambda: H.bt_lock(dep, bt_id)["state"] != "none", 90, 0.3):
        return {**rec, "status": "no_counter_lock"}
    err = H.check_bt_lock(dep, bt_id, H.want_bt(o), 120, deadline - H.MARGIN_S)
    if err:
        return {**rec, "status": "bad_counter_lock", "error": err}
    rec["t_counter_locked"] = time.time()
    if not reveal:
        return {**rec, "status": "counter_locked", "secret": hx(s)}

    rc = _tx(rec, "bittensor", "reveal (buyer)", BT.tx(acct, dep["hashpayin"], "reveal(bytes32,bytes32)", (bt_id, s)))
    if not rc["status_ok"]:
        return {**rec, "status": "reveal_failed"}
    rec["t_revealed"] = time.time()
    if not deliver:
        return {**rec, "status": "revealed"}
    rc = _tx(rec, "bittensor", "deliver (buyer)", BT.tx(acct, dep["hashpayin"], "deliver(bytes32)", (bt_id,),
                                                        gas=GAS_FOR_FAILING_DELIVER))
    if not rc["status_ok"]:
        if H.bt_lock(dep, bt_id)["state"] == "delivered":  # someone else delivered first
            return {**rec, "status": "delivered", "t_delivered": time.time()}
        return {**rec, "status": "revealed", "error": "deliver failed; retry, or deliverPlain after the delay"}
    out = logs_of(rc, "Delivered(bytes32,uint64,bool)", ["uint64", "bool"])[0][0]
    return {**rec, "status": "delivered", "delivered": out, "delivery_block": rc["block"], "t_delivered": time.time()}


def sell(acct, netuid: int, amount: int, stake_hotkey: bytes | None, payout, min_amount: int = 0, rest: bool = False,
         token: str = "USDC", chain: str = "base") -> dict:
    """A seller sells `amount` of alpha, its EVM key's stake on `stake_hotkey` in `netuid`, or with
    `stake_hotkey` None, `amount` rao of its EVM key's TAO; paid in `token` on `chain` to `payout`'s
    address (`payout` also sends the claim). A resting order returns at once: see MatchServer."""
    dep = H.deployment()
    s, h = H.new_secret()
    rec = {"t0": time.time(), "secret_hash": hx(h)}
    tao = stake_hotkey is None
    body = {"kind": "cash_out", "netuid": netuid, "seller": acct.address, "payout": payout.address, "chain": chain,
            "token": token,
            "min_amount": min_amount, "rest": rest, "hashlock": hx(h)}
    body.update({"asset": "tao", "tao": amount} if tao else {"alpha": amount, "stake_hotkey": hx(stake_hotkey)})
    st, o = http("POST", gateway_url("/orders"), body)
    if st != 200:
        return {**rec, "status": "rejected", "error": o.get("error")}
    rec["order"] = o["id"]
    o = _wait_status(o["id"], ("awarded", "resting"), 30)
    if not o or o["status"] != "awarded":
        return {**rec, "status": o["status"] if o else "no_award"}
    a = rec["award"] = o["award"]
    rec["t_awarded"] = time.time()

    hp = dep["hashpayin"]
    deadline = H.bt_now() + H.CUSTOMER_DEADLINE_S
    if tao:
        rc = _tx(rec, "bittensor", "lockTao (seller)", BT.tx(
            acct, hp, H.LOCK_TAO, (h, 0, b32(a["deliver_to"]), H.ZERO32, 0, deadline), value_wei=amount * WEI_PER_RAO))
    else:
        _tx(rec, "bittensor", "approve alpha (seller)", BT.tx(acct, STAKING, "approve(address,uint256,uint256)",
                                                              (hp, netuid, amount)))
        rc = _tx(rec, "bittensor", "lockAlpha (seller)", BT.tx(
            acct, hp, H.LOCK_ALPHA, (h, netuid, b32(a["deliver_to"]), H.ZERO32, stake_hotkey, amount, 0, deadline)))
    if not rc["status_ok"]:
        return {**rec, "status": "lock_failed"}
    bt_id = H.lock_id(acct.address, h)
    rec.update(bt_lock=hx(bt_id), bt_deadline=deadline, lock_block=rc["block"], t_locked=time.time())

    base_id = H.lock_id(a["payer"], h)
    rec["base_lock"] = hx(base_id)
    if not H.wait(lambda: H.base_lock(dep, base_id, chain)["exists"], 90, 0.3):
        return {**rec, "status": "no_counter_lock"}
    err = H.check_base_lock(dep, base_id, payout.address, token, a["amount"], h, 120, chain=chain)
    if not err and H.base_lock(dep, base_id, chain)["deadline"] > deadline - H.MARGIN_S:
        err = f"the {chain} lock outlives the seller's lock"
    if err:
        return {**rec, "status": "bad_counter_lock", "error": err}
    rec["t_counter_locked"] = time.time()
    rc = _tx(rec, chain, "claim (seller)", OUTSIDE[chain].tx(payout, H.escrow(dep, chain), "claim(bytes32,bytes32)",
                                                             (base_id, s)))
    if not rc["status_ok"]:
        return {**rec, "status": "claim_failed"}
    return {**rec, "status": "claimed", "amount": a["amount"], "t_claimed": time.time()}


class MatchServer:
    """A resting seller online: for each pay-in the gateway matches with its order, it checks the
    buyer's lock on Base, locks its alpha on Bittensor under the buyer's hash (burned into
    the buyer's Gamma, or sent as alpha), and claims the buyer's coin once the buyer reveals."""

    def __init__(self, name: str, acct, payout, order_id: str):
        self.name, self.acct, self.payout, self.order_id = name, acct, payout, order_id
        self.records: dict[str, dict] = {}
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)

    def start(self) -> "MatchServer":
        self.thread.start()
        return self

    def _loop(self) -> None:
        while not self.stop.wait(0.3):
            st, r = http("GET", gateway_url("/orders"))
            if st != 200:
                continue
            for o in r["orders"]:
                m = (o.get("award") or {}).get("match")
                if o["kind"] == "pay_in" and o["status"] == "locked" and m and m["cash_out"] == self.order_id \
                        and o["id"] not in self.records:
                    self.records[o["id"]] = {"order": o["id"], "status": "seen"}
                    threading.Thread(target=self._fill, args=(o,), daemon=True).start()

    def _fill(self, o: dict) -> None:
        rec = self.records[o["id"]]
        try:
            self._fill_inner(o, rec)
        except Exception as e:
            rec.update(status="error", error=repr(e))
            log(self.name, f"match {o['id']} failed: {e!r}")

    def _fill_inner(self, o: dict, rec: dict) -> None:
        dep, a, h, netuid = H.deployment(), o["award"], b32(o["hashlock"]), o["netuid"]
        base_id = H.lock_id(o["buyer"], h)
        err = H.check_base_lock(dep, base_id, self.payout.address, o["token"], o["amount"], h,
                                H.COUNTER_DEADLINE_S + H.MARGIN_S, chain=o["chain"])
        if err:
            rec.update(status="not_locked", error=err)
            return
        hp, alpha, shk = dep["hashpayin"], a["alpha"], b32(a["stake_hotkey"])
        deadline = H.bt_now() + H.COUNTER_DEADLINE_S
        _tx(rec, "bittensor", "approve alpha (seller)", BT.tx(self.acct, STAKING, "approve(address,uint256,uint256)",
                                                              (hp, netuid, alpha)))
        gamma = a["lock_kind"] == "alpha_to_gamma"
        rc = BT.tx(self.acct, hp, H.LOCK_ALPHA, (h, netuid, b32(o["coldkey"]), b32(o["hotkey"]) if gamma else H.ZERO32,
                                                 shk, alpha, a["out"] if gamma else 0, deadline))
        _tx(rec, "bittensor", f"{a['lock_kind']} lock (seller)", rc)
        bt_id = H.lock_id(self.acct.address, h)
        rec.update(status="locked", bt_lock=hx(bt_id))
        log(self.name, f"locked {alpha} alpha for matched pay_in {o['id']}")
        while True:
            s = H.revealed_secret(dep, bt_id, max(0, rc["block"] - 1))
            if s:
                break
            if H.bt_now() > deadline:
                _tx(rec, "bittensor", "refund (seller)", BT.tx(self.acct, hp, "refund(bytes32)", (bt_id,)))
                rec["status"] = "refunded"
                return
            time.sleep(0.5)
        rc = _tx(rec, o["chain"], "claim (seller)", OUTSIDE[o["chain"]].tx(
            self.payout, H.escrow(dep, o["chain"]), "claim(bytes32,bytes32)", (base_id, s)))
        rec["status"] = "claimed" if rc["status_ok"] else "claim_failed"
        log(self.name, f"claimed the {o['token']} for matched pay_in {o['id']}: {rc['transactionHash']}")
