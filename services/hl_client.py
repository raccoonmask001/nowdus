"""Customer side of hash-lock settlement: what a buyer's or seller's wallet does. Each customer
uses only its own key, makes its own secret, and checks the other side's lock on the chain
itself before revealing anything; the gateway is only used to find a counterparty.

  buy()            pay a coin on an outside chain (Base, Arbitrum, BSC, ...: USDC, USDT, ETH, BNB, ...)
                   for Gamma, alpha or TAO of any subnet
  sell()           sell alpha or TAO for a coin on an outside chain (from an EVM key)
  MatchServer      a resting seller that locks its alpha for each buyer the gateway matches it with
  resume_buy()     finish a buy after a restart: check the filler's lock, reveal, deliver
  resume_sell()    finish a sale after a restart: check the filler's lock, claim

Each returns or records what happened, with every transaction, for tests and reports. A
`journal(rec)` callback gets the record as the trade goes (order made, awarded, locked); the
record then holds `o`, the order as awarded, which with the secret is all a resume needs. Keep the
secret until the trade ends: without it, the customer can't finish, and its bond pays the filler.
"""

from __future__ import annotations

import threading
import time

import hashlock as H
import subnets
from common import b32, gateway_url, http, hx, log, post_signed

from chain import BT, OUTSIDE, STAKING, WEI_PER_RAO, calldata

GAS_FOR_FAILING_DELIVER = 3_000_000  # so a deliver that would revert is sent and recorded, not refused


def _tx(rec: dict, chain_name: str, name: str, rc: dict) -> dict:
    rec.setdefault("txs", []).append({"name": name, "chain": chain_name, "tx": rc["transactionHash"],
                                      "block": rc["block"], "gas": rc["gas"], "ok": rc["status_ok"]})
    return rc


def _wait_status(oid: str, statuses: tuple, timeout: float) -> dict | None:
    def f():
        st, o = http("GET", gateway_url(f"/orders/{oid}"))
        return o if st == 200 and o["status"] in statuses else None
    return H.wait(f, timeout, 0.3)


def _bond(rec: dict, acct, dep: dict, leg: dict, amount: int, window: int, lock_by: int, who: str) -> dict:
    chain = leg["chain"]
    rc = _tx(rec, chain, f"bond ({who})", H.evm(chain).tx(acct, H.contract(dep, chain), H.BOND_SIG,
                                                          H.bond_args(leg, lock_by, window), value_wei=amount))
    rec["bond"] = {"chain": chain, "id": hx(H.bond_id(acct.address, leg["id"])), "wei": amount}
    return rc


def _bonds_fair(o: dict, amount: int | None = None) -> str | None:
    return H.bonds_fair(o, "customer", amount)


def _journal(journal, rec: dict) -> None:
    if journal:
        journal(rec)


def _settle_own_bond(rec: dict, acct, dep: dict) -> None:
    b = rec.get("bond")
    if b:
        rc = H.settle_bond_if_due(acct, dep, b["chain"], bytes.fromhex(b["id"][2:]))
        if rc and rc["status_ok"]:  # a keeper may have paid it out a moment earlier
            _tx(rec, b["chain"], "settleBond (customer)", rc)


def buy(acct, netuid: int, amount: int, coldkey: bytes, hotkey: bytes | None = None, want: str | None = None,
        min_out: int = 0, reveal: bool = True, deliver: bool = True, token: str = "USDC", chain: str = "base",
        reveal_delay: float = 0.0, secret: bytes | None = None, journal=None) -> dict:
    """A buyer pays `amount` of `token` on `chain` from `acct` (one EVM key: the coin and gas on that
    chain, and TAO on Bittensor for its bond and gas). Returns the record; rec["status"] says how far
    it got. `reveal_delay` waits before revealing (tests of a late reveal). `secret`: one the caller
    made and saved (default: a new one); `journal`: see the module's docstring."""
    dep = H.deployment()
    s, h = (secret, H.hash_of(secret)) if secret else H.new_secret()
    rec = {"t0": time.time(), "kind": "pay_in", "secret_hash": hx(h)}
    body = {"kind": "pay_in", "netuid": netuid, "chain": chain, "token": token, "amount": amount, "buyer": acct.address,
            "coldkey": hx(coldkey), "hashlock": hx(h), "min_out": min_out}
    if hotkey:
        body["hotkey"] = hx(hotkey)
    if want:
        body["want"] = want
    blocked = H.token_blocked(dep, chain, token, [acct.address])
    if blocked:
        return {**rec, "status": "rejected", "error": blocked}
    st, o = post_signed(acct, "/orders", body)
    if st != 200:
        return {**rec, "status": "rejected", "error": o.get("error")}
    rec["order"] = o["id"]
    _journal(journal, rec)
    o = _wait_status(o["id"], ("awarded", "unfilled"), 60)
    if not o or o["status"] != "awarded":
        return {**rec, "status": o["status"] if o else "no_award"}
    a = rec["award"] = o["award"]
    rec.update(t_awarded=time.time(), o=o)
    _journal(journal, rec)
    p, legs = H.plan(o), H.legs(dep, o)
    err = _bonds_fair(o) or subnets.order_risk(o)
    if err:
        return {**rec, "status": "bad_award", "error": err}

    # 1. Bond on Bittensor on the filler's lock to come; 2. the filler's bond on this chain on ours.
    _bond(rec, acct, dep, legs["counter"], a["bonds"]["customer"], p["customer_window"],
          H.bt_now() + p["lock_by"], "buyer")
    ok = H.wait(lambda: H.check_bond(dep, legs["customer"], a["bonds"]["counter"] * 9 // 10, p["counter_window"],
                                     H.base_now(chain) + 2) is None, p["step"], 0.3)
    if not ok:
        return {**rec, "status": "no_counter_bond",
                "error": H.check_bond(dep, legs["customer"], 0, p["counter_window"], 0)}

    # 3. Lock the coin, for long enough that the filler's bond binds and the filler can claim.
    risk = subnets.order_risk(o)  # nothing is locked yet, so both bonds come back
    if risk:
        return {**rec, "status": "not_locked", "error": risk}
    deadline = H.base_now(chain) + p["customer_life"]
    for to, sig, args, value in H.base_lock_calls(dep, token, h, a["payee"], amount, deadline, chain):
        rc = _tx(rec, chain, f"{sig.split('(')[0]} {token} (buyer)", OUTSIDE[chain].tx(acct, to, sig, args,
                                                                                        value_wei=value))
    if not rc["status_ok"]:
        return {**rec, "status": "lock_failed"}
    rec.update(base_lock=hx(H.lock_id(acct.address, h)), base_deadline=deadline, t_locked=time.time())
    _journal(journal, rec)
    return _finish_buy(acct, dep, rec, o, s, reveal, deliver, reveal_delay)


def _finish_buy(acct, dep: dict, rec: dict, o: dict, s: bytes, reveal: bool = True, deliver: bool = True,
                reveal_delay: float = 0.0) -> dict:
    """Steps 4-6 of a buy, once the coin is locked: check the filler's lock, reveal, deliver."""
    p, legs, deadline = H.plan(o), H.legs(dep, o), rec["base_deadline"]

    # 4. The other side's lock, checked on Bittensor by the buyer itself, in a final block.
    bt_id = legs["counter"]["id"]
    rec["bt_lock"] = hx(bt_id)
    if not H.wait(lambda: H.bt_lock(dep, bt_id)["state"] != "none", p["lock_by"], 0.3):
        return {**rec, "status": "no_counter_lock"}
    err = H.check_bt_lock(dep, bt_id, H.want_bt(o), p["safe"], deadline - p["margin"]) or H.bond_binds(dep, legs["counter"])
    if not err and not H.wait_final(dep, "bittensor", bt_id, p["customer_window"]):
        err = "the counter lock is not final"
    if err:
        return {**rec, "status": "bad_counter_lock", "error": err}
    rec["t_counter_locked"] = time.time()
    if not reveal:
        return {**rec, "status": "counter_locked", "secret": hx(s)}
    time.sleep(reveal_delay)
    if H.bt_now() > H.bt_lock(dep, bt_id)["deadline"] - p["safe"]:
        return {**rec, "status": "too_late", "error": "too close to the counter lock's deadline to reveal safely"}

    rc = _tx(rec, "bittensor", "reveal (buyer)", BT.tx(acct, dep["hashpayin"], "reveal(bytes32,bytes32)", (bt_id, s)))
    if not rc["status_ok"]:
        return {**rec, "status": "reveal_failed"}
    rec["t_revealed"] = time.time()
    if not deliver:
        _settle_own_bond(rec, acct, dep)
        return {**rec, "status": "revealed"}
    return _deliver(acct, dep, rec, bt_id)


def _deliver(acct, dep: dict, rec: dict, bt_id: bytes) -> dict:
    # Estimated: a Gamma mint costs about a million gas on the testnet, more than a fixed limit
    # that was enough locally. A deliver that would revert cannot be estimated: it is sent with a
    # high limit, so the attempt is recorded.
    est = BT.rpc("eth_estimateGas", [{"from": acct.address, "to": dep["hashpayin"],
                                      "data": "0x" + calldata("deliver(bytes32)", (bt_id,)).hex()}])
    gas = int(int(est["result"], 16) * 1.3) if est.get("result") else GAS_FOR_FAILING_DELIVER
    rc = _tx(rec, "bittensor", "deliver (buyer)", BT.tx(acct, dep["hashpayin"], "deliver(bytes32)", (bt_id,), gas=gas))
    _settle_own_bond(rec, acct, dep)
    # anyone may deliver: the filler or a keeper may have been first, in a block the node we ask
    # has not shown yet; look for a few blocks before calling it failed
    d, end = H.delivery(dep, bt_id), time.time() + (0 if rc["status_ok"] else 40)
    while not d and time.time() < end:
        time.sleep(4)
        d = H.delivery(dep, bt_id)
    if not d:
        return {**rec, "status": "revealed", "error": "deliver failed; retry, or deliverPlain after the delay"}
    return {**rec, "status": "delivered", "delivered": d["out"], "delivery_block": d["block"],
            "delivered_by_buyer": rc["status_ok"], "t_delivered": time.time()}


def sell(acct, netuid: int, amount: int, stake_hotkey: bytes | None, payout, min_amount: int = 0, rest: bool = False,
         token: str = "USDC", chain: str = "base", claim: bool = True, secret: bytes | None = None,
         journal=None) -> dict:
    """A seller sells `amount` of alpha, its EVM key's stake on `stake_hotkey` in `netuid`, or with
    `stake_hotkey` None, `amount` rao of its EVM key's TAO; paid in `token` on `chain` to `payout`'s
    address (`payout` also bonds there and sends the claim). A resting order returns at once: see
    MatchServer. `claim` False stops before claiming (tests of a seller that walks away). `secret`
    and `journal`: as for buy()."""
    dep = H.deployment()
    s, h = (secret, H.hash_of(secret)) if secret else H.new_secret()
    rec = {"t0": time.time(), "kind": "cash_out", "secret_hash": hx(h)}
    tao = stake_hotkey is None
    blocked = H.token_blocked(dep, chain, token, [payout.address])
    if blocked:
        return {**rec, "status": "rejected", "error": blocked}
    body = {"kind": "cash_out", "netuid": netuid, "seller": acct.address, "payout": payout.address, "chain": chain,
            "token": token,
            "min_amount": min_amount, "rest": rest, "hashlock": hx(h)}
    body.update({"asset": "tao", "tao": amount} if tao else {"alpha": amount, "stake_hotkey": hx(stake_hotkey)})
    st, o = post_signed(acct, "/orders", body)
    if st != 200:
        return {**rec, "status": "rejected", "error": o.get("error")}
    rec["order"] = o["id"]
    _journal(journal, rec)
    o = _wait_status(o["id"], ("awarded", "resting", "unfilled"), 60)
    if not o or o["status"] != "awarded":
        return {**rec, "status": o["status"] if o else "no_award"}
    a = rec["award"] = o["award"]
    rec.update(t_awarded=time.time(), o=o)
    _journal(journal, rec)
    p, legs = H.plan(o), H.legs(dep, o)
    err = _bonds_fair(o, a["amount"]) or subnets.order_risk(o)
    if err:
        return {**rec, "status": "bad_award", "error": err}

    # 1. Bond on the coin's chain on the filler's lock to come; 2. the filler's bond on Bittensor on ours.
    _bond(rec, payout, dep, legs["counter"], a["bonds"]["customer"], p["customer_window"],
          H.base_now(chain) + p["lock_by"], "seller")
    ok = H.wait(lambda: H.check_bond(dep, legs["customer"], a["bonds"]["counter"] * 9 // 10, p["counter_window"],
                                     H.bt_now() + 2) is None, p["step"], 0.3)
    if not ok:
        return {**rec, "status": "no_counter_bond", "error": H.check_bond(dep, legs["customer"], 0, p["counter_window"], 0)}

    # 3. Lock the alpha or TAO for the filler's coldkey.
    risk = subnets.order_risk(o)
    if risk:
        return {**rec, "status": "not_locked", "error": risk}
    hp = dep["hashpayin"]
    deadline = H.bt_now() + p["customer_life"]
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
    bt_id = legs["customer"]["id"]
    rec.update(bt_lock=hx(bt_id), bt_deadline=deadline, lock_block=rc["block"], t_locked=time.time())
    _journal(journal, rec)
    return _finish_sell(payout, dep, rec, o, s, claim)


def _finish_sell(payout, dep: dict, rec: dict, o: dict, s: bytes, claim: bool = True) -> dict:
    """Step 4 of a sale, once the alpha or TAO is locked: check the filler's coin lock, claim it."""
    p, legs, a, deadline = H.plan(o), H.legs(dep, o), o["award"], rec["bt_deadline"]
    chain, token, h = o["chain"], o["token"], b32(o["hashlock"])

    # 4. The filler's coin lock, checked by the seller itself, in a final block; then claim it.
    base_id = legs["counter"]["id"]
    rec["base_lock"] = hx(base_id)
    if not H.wait(lambda: H.base_lock(dep, base_id, chain)["exists"], p["lock_by"], 0.3):
        return {**rec, "status": "no_counter_lock"}
    err = H.check_base_lock(dep, base_id, payout.address, token, a["amount"], h, p["safe"], chain=chain)
    if not err and H.base_lock(dep, base_id, chain)["deadline"] > deadline - p["margin"]:
        err = f"the {chain} lock outlives the seller's lock"
    err = err or H.bond_binds(dep, legs["counter"])
    if not err and not H.wait_final(dep, chain, base_id, p["customer_window"]):
        err = "the counter lock is not final"
    if err:
        return {**rec, "status": "bad_counter_lock", "error": err}
    rec["t_counter_locked"] = time.time()
    if not claim:
        return {**rec, "status": "counter_locked", "secret": hx(s)}
    rc = _tx(rec, chain, "claim (seller)", OUTSIDE[chain].tx(payout, H.escrow(dep, chain), "claim(bytes32,bytes32)",
                                                             (base_id, s)))
    if not rc["status_ok"]:
        return {**rec, "status": "claim_failed"}
    _settle_own_bond(rec, payout, dep)
    return {**rec, "status": "claimed", "amount": a["amount"], "t_claimed": time.time()}


def resume_buy(acct, rec: dict, secret: bytes) -> dict:
    """Finishes a buy from its journal record and secret: after a crash or restart, while the
    filler's lock is still open. Safe to run more than once."""
    dep, o = H.deployment(), rec.get("o")
    if not o or "base_deadline" not in rec:
        return {**rec, "status": rec.get("status", "not_locked"),
                "error": "the coin was never locked: nothing to finish (a bond paid now comes back after its window)"}
    bt_id = H.legs(dep, o)["counter"]["id"]
    rec = {**rec, "bt_lock": hx(bt_id)}
    if H.bt_lock(dep, bt_id)["state"] in ("revealed", "delivered"):  # revealed before the crash
        return _deliver(acct, dep, rec, bt_id)
    return _finish_buy(acct, dep, rec, o, secret)


def resume_sell(payout, rec: dict, secret: bytes) -> dict:
    """Finishes a sale from its journal record and secret: claims the filler's coin lock."""
    dep, o = H.deployment(), rec.get("o")
    if not o or "bt_deadline" not in rec:
        return {**rec, "status": rec.get("status", "not_locked"), "error": "nothing was locked: nothing to finish"}
    base_id = H.legs(dep, o)["counter"]["id"]
    if H.base_lock(dep, base_id, o["chain"])["settled"] and H.claimed_secret(dep, base_id, o["chain"]):
        return {**rec, "status": "claimed", "amount": o["award"]["amount"]}
    return _finish_sell(payout, dep, rec, o, secret)


def cancel(acct, order_id: str) -> tuple[int, dict]:
    """Withdraws an open or resting order of `acct`'s."""
    return post_signed(acct, f"/orders/{order_id}/cancel", {})


class MatchServer:
    """A resting seller online: for each pay-in the gateway matches with its order, it bonds on the
    buyer's lock, checks that lock on the buyer's chain, locks its alpha on Bittensor under the
    buyer's hash (burned into the buyer's Gamma, or sent as alpha), and claims the buyer's coin once
    the buyer reveals."""

    def __init__(self, name: str, acct, payout, order_id: str):
        self.name, self.acct, self.payout, self.order_id = name, acct, payout, order_id
        self.records: dict[str, dict] = {}
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)

    def start(self) -> "MatchServer":
        self.thread.start()
        return self

    def _loop(self) -> None:
        said = 0.0
        while not self.stop.wait(0.3):
            if time.time() - said > 2:  # the gateway matches only sellers it has seen lately
                said = time.time()
                post_signed(self.acct, f"/orders/{self.order_id}/online", {"t": said})
            st, r = http("GET", gateway_url("/orders"))
            if st != 200:
                continue
            for o in r["orders"]:
                m = (o.get("award") or {}).get("match")
                if o["kind"] == "pay_in" and o["status"] == "awarded" and m and m["cash_out"] == self.order_id \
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
        dep, a, h, netuid, chain = H.deployment(), o["award"], b32(o["hashlock"]), o["netuid"], o["chain"]
        p, legs = H.plan(o), H.legs(dep, o)
        risk = subnets.order_risk(o)
        if risk:
            rec.update(status="not_locked", error=risk)
            return
        ok = H.wait(lambda: H.check_bond(dep, legs["counter"], a["bonds"]["customer"] * 9 // 10, p["customer_window"],
                                         H.bt_now() + p["step"]) is None, p["step"], 0.3)
        if not ok:
            rec.update(status="no_customer_bond", error=H.check_bond(dep, legs["counter"], 0, p["customer_window"], 0))
            return
        _bond(rec, self.payout, dep, legs["customer"], a["bonds"]["counter"], p["counter_window"],
              H.base_now(chain) + 2 * p["step"], "seller")
        base_id = legs["customer"]["id"]
        if not H.wait(lambda: H.base_lock(dep, base_id, chain)["exists"], 2 * p["step"], 0.3):
            rec.update(status="not_locked")
            return
        err = H.check_base_lock(dep, base_id, self.payout.address, o["token"], o["amount"], h,
                                p["counter_life"] + p["margin"], chain=chain)
        if not err and not H.wait_final(dep, chain, base_id, p["step"]):
            err = "the buyer's lock is not final"
        err = err or H.too_late_to_lock(dep, o) or subnets.order_risk(o)
        if err:
            rec.update(status="not_locked", error=err)
            return
        hp, alpha, shk = dep["hashpayin"], a["alpha"], b32(a["stake_hotkey"])
        deadline = H.bt_now() + p["counter_life"]
        _tx(rec, "bittensor", "approve alpha (seller)", BT.tx(self.acct, STAKING, "approve(address,uint256,uint256)",
                                                              (hp, netuid, alpha)))
        gamma = a["lock_kind"] == "alpha_to_gamma"
        rc = BT.tx(self.acct, hp, H.LOCK_ALPHA, (h, netuid, b32(o["coldkey"]), b32(o["hotkey"]) if gamma else H.ZERO32,
                                                 shk, alpha, a["out"] if gamma else 0, deadline))
        _tx(rec, "bittensor", f"{a['lock_kind']} lock (seller)", rc)
        bt_id = legs["counter"]["id"]
        rec.update(status="locked", bt_lock=hx(bt_id))
        log(self.name, f"locked {alpha} alpha for matched pay_in {o['id']}")
        while True:
            s = H.revealed_secret(dep, bt_id, max(0, rc["block"] - 1))
            if s:
                break
            if H.bt_now() > deadline:
                if H.bt_lock(dep, bt_id)["state"] == "locked":  # or a keeper already refunded it
                    _tx(rec, "bittensor", "refund (seller)", BT.tx(self.acct, hp, "refund(bytes32)", (bt_id,)))
                H.reclaim_alpha(self.acct, dep, netuid, shk)  # refunded alpha comes back on the pool hotkey
                rec["status"] = "refunded"
                return
            time.sleep(0.5)
        if not H.base_lock(dep, base_id, chain)["settled"]:  # a keeper may have claimed it for the seller already
            rc = _tx(rec, chain, "claim (seller)", OUTSIDE[chain].tx(
                self.payout, H.escrow(dep, chain), "claim(bytes32,bytes32)", (base_id, s)))
        rec["status"] = "claimed" if H.claimed_secret(dep, base_id, chain) else "claim_failed"
        _settle_own_bond(rec, self.payout, dep)
        log(self.name, f"claimed the {o['token']} for matched pay_in {o['id']}")
