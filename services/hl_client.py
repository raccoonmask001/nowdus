"""Customer side of hash-lock settlement: what a buyer's or seller's wallet does. Each customer
uses only its own key and makes its own secret; it shares only that secret's hash. It locks
first. Once it has checked the filler's lock on the other chain itself (right, outliving its own
by the margin, final), it hands its secret to the gateway for the filler. The filler takes the
customer's lock with both secrets, which publishes them, and completes its own lock for the
customer; anyone (a keeper, the customer) can complete it with the published secrets. The
customer holds only one secret, so it can never take both sides; it needs only the coin it pays
with: no bond, and no gas on the other chain.

  buy()            pay a coin on an outside chain (Base, Arbitrum, BSC, ...: USDC, USDT, ETH, BNB, ...)
                   for Gamma, alpha or TAO of any subnet: one signature where the coin takes
                   signed locks (USDC), else its own approve and lock
  sell()           sell alpha or TAO for a coin on an outside chain
  MatchServer      a resting seller: the filler of each buyer the gateway matches with its order
  resume_buy()     finish a buy after a restart: check the filler's lock, hand over the secret
  resume_sell()    the same for a sale

Each returns or records what happened, with every transaction, for tests and reports. A
`journal(rec)` callback gets the record as the trade goes (order made, awarded, locked); the
record then holds `o`, the order as awarded, which with the secret is all a resume needs. Keep the
secret until the trade ends: without it the trade cannot finish, and every lock goes back after
its deadline.
"""

from __future__ import annotations

import threading
import time
from decimal import Decimal

import estimates
import hashlock as H
import subnets
from common import CONFIG, b32, gateway_url, http, hx, log, post_signed

from chain import BT, OUTSIDE, STAKING, WEI_PER_RAO

ENDED = ("settled", "unfilled", "expired", "no_counter_lock", "bad_lock", "bad_counter_lock", "refunded",
         "cancelled", "filled")


def _tx(rec: dict, chain_name: str, name: str, rc: dict | None) -> dict | None:
    if rc:
        rec.setdefault("txs", []).append({"name": name, "chain": chain_name, "tx": rc["transactionHash"],
                                          "block": rc["block"], "gas": rc["gas"], "ok": rc["status_ok"]})
    return rc


def _order(oid: str) -> dict | None:
    st, o = http("GET", gateway_url(f"/orders/{oid}"))
    return o if st == 200 else None


def _wait_status(oid: str, statuses: tuple, timeout: float) -> dict | None:
    def f():
        o = _order(oid)
        return o if o and o["status"] in statuses else None
    return H.wait(f, timeout, 0.3)


def _journal(journal, rec: dict) -> None:
    if journal:
        journal(rec)


def _ours(o: dict, h: bytes) -> str | None:
    """Why the award's hashlock is not one our secret is part of (None if it is)."""
    if b32(o["hashlock"]) != H.lock_hash(b32(o["award"]["filler_hash"]), h):
        return "the award's hashlock is not made with our secret's hash"
    return None


CLIENT_SLACK_BPS = 50  # the pool may move this much between the gateway's floor and our own check
LOCK_KINDS = {"gamma": ("tao_to_gamma", "alpha_to_gamma"), "alpha": ("alpha",), "tao": ("tao",)}


def least_for(pool: int) -> int:
    """The least an award may give where the pool gives `pool` now: the pool after the fee, less
    the most a filler may quote under it, and a little for the pool moving since the gateway priced it."""
    keep = (10_000 - CONFIG["escrow"]["fee_bps"]) * (10_000 - CONFIG["max_spread_bps"] - CLIENT_SLACK_BPS)
    return pool * keep // 10**8


def _same(o: dict, body: dict, keys: tuple) -> str | None:
    for k in keys:
        if str(o.get(k)).lower() != str(body[k]).lower():
            return f"the gateway's order has another {k} than ours"
    return None


def _buy_award_error(o: dict, body: dict) -> str | None:
    """Why an awarded buy is not the order we posted, or gives too little (None if all is right).
    The gateway is trusted with nothing: the filler's lock is checked against terms from here, and
    the price against the chain's own pool."""
    err = _same(o, body, ("kind", "netuid", "chain", "token", "amount", "buyer", "coldkey")) or \
        _same(o, body, tuple(k for k in ("hotkey", "want") if k in body))
    if err:
        return err
    if o.get("want") not in LOCK_KINDS or o["award"].get("lock_kind") not in LOCK_KINDS[o["want"]]:
        return "the award locks something other than what we buy"
    try:
        pool = int(Decimal(str(estimates.buy(o["netuid"], o["chain"], o["token"], o["amount"], o["want"])["pool_out"]))
                   * 10**9)
    except Exception as e:
        return f"cannot read the pool to check the price ({e})"
    least = max(int(body.get("min_out") or 0), least_for(pool))
    if int(o["award"]["out"]) < least:
        return f"the award gives {o['award']['out']}, less than the least we take ({least})"
    return None


def _sell_award_error(o: dict, body: dict) -> str | None:
    """As _buy_award_error, for a sale."""
    asset = body.get("asset", "alpha")
    err = _same(o, body, ("kind", "netuid", "chain", "token", "seller", "payout")) or \
        _same(o, {**body, "asset": asset}, ("asset", "tao") if asset == "tao" else ("asset", "alpha", "stake_hotkey"))
    if err:
        return err
    amount = body["tao" if asset == "tao" else "alpha"]
    try:
        est = estimates.sell(o["netuid"], asset, amount, o["chain"], o["token"])
        pool = int(Decimal(str(est["pool_out"])) * 10 ** H.decimals(o["chain"], o["token"]))
    except Exception as e:
        return f"cannot read the pool to check the price ({e})"
    least = max(int(body.get("min_amount") or 0), least_for(pool))
    if int(o["award"]["amount"]) < least:
        return f"the award pays {o['award']['amount']}, less than the least we take ({least})"
    return None


def _try(rec: dict, acct, chain: str, name: str, to: str, sig: str, args: tuple) -> dict | None:
    """A call anyone may send, sent by the customer as a backup: None if someone was first, or the
    customer has no gas there."""
    try:
        return _tx(rec, chain, name, H.try_send(acct, chain, to, sig, args))
    except RuntimeError as e:
        rec.setdefault("notes", []).append(f"{name}: {e}"[:200])
        return None


def _release(rec: dict, o: dict, s: bytes, timeout: float) -> str | None:
    """Hands the secret to the gateway, which takes it only once it too has seen the filler's lock
    right and final: retried until then. None if taken, else why not."""
    end, err = time.time() + timeout, "no answer"
    while time.time() < end:
        st, r = http("POST", gateway_url(f"/orders/{o['id']}/release"), {"secret": hx(s)})
        if st == 200:
            rec["t_released"] = time.time()
            return None
        err = r.get("error", str(st))
        cur = _order(o["id"])
        if cur and cur["status"] in ENDED:
            return f"the order is {cur['status']}: {err}"
        time.sleep(1)
    return err


def _complete_bt(rec: dict, acct, dep: dict, bt_id: bytes, secrets: tuple) -> None:
    """Completes a Bittensor lock with the published secrets, as anyone may."""
    lk = H.bt_lock(dep, bt_id)
    if lk["state"] == "locked":
        _try(rec, acct, "bittensor", "reveal (customer)", dep["hashpayin"], H.REVEAL, (bt_id, *secrets))
        lk = H.bt_lock(dep, bt_id)
    if lk["state"] == "revealed":
        _try(rec, acct, "bittensor", "deliver (customer)", dep["hashpayin"], "deliver(bytes32)", (bt_id,))


# ---------- buying ----------

def buy(acct, netuid: int, amount: int, coldkey: bytes, hotkey: bytes | None = None, want: str | None = None,
        min_out: int = 0, release: bool = True, wait_delivery: bool = True, token: str = "USDC", chain: str = "base",
        release_delay: float = 0.0, secret: bytes | None = None, journal=None, sign: bool | None = None) -> dict:
    """A buyer pays `amount` of `token` on `chain` from `acct`, its EVM key. Where the coin takes
    signed locks, it signs once (no gas: the filler sends it); else it approves and locks itself.
    Returns the record; rec["status"] says how far it got. `release` False stops before handing
    over the secret (tests of a buyer that walks away); `release_delay` waits before it. `secret`:
    one the caller made and saved (default: a new one); `sign`: force signing or not."""
    dep = H.deployment()
    s, h = (secret, H.hash_of(secret)) if secret else H.new_secret()
    rec = {"t0": time.time(), "kind": "pay_in", "secret_hash": hx(h)}
    body = {"kind": "pay_in", "netuid": netuid, "chain": chain, "token": token, "amount": amount, "buyer": acct.address,
            "coldkey": hx(coldkey), "customer_hash": hx(h), "min_out": min_out}
    if hotkey:
        body["hotkey"] = hx(hotkey)
    if want:
        body["want"] = want
    blocked = H.token_blocked(dep, chain, token, [acct.address])
    if blocked:
        return {**rec, "status": "rejected", "error": blocked}
    st, o = http("POST", gateway_url("/orders"), body)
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
    err = _ours(o, h) or _buy_award_error(o, body) or subnets.order_risk(o)
    if err:
        return {**rec, "status": "bad_award", "error": err}
    p, hl = H.plan(o), b32(o["hashlock"])
    base_id = H.legs(dep, o)["customer"]["id"]

    # 1. Lock the coin for the filler: by one signature the filler sends, or our own transactions.
    deadline = H.base_now(chain) + p["customer_life"]
    if H.signs_for(chain, token) if sign is None else sign:
        valid_before = H.base_now(chain) + p["sign_s"]
        typed = H.authorization(dep, chain, token, acct.address, hl, a["payee"], amount, deadline, valid_before)
        st, r = http("POST", gateway_url(f"/orders/{o['id']}/authorize"),
                     {**H.sign_authorization(acct, typed), "deadline": deadline, "valid_before": valid_before})
        if st != 200:
            return {**rec, "status": "not_locked", "error": r.get("error")}
        rec["t_signed"] = time.time()
        if not H.wait(lambda: H.base_lock(dep, base_id, chain)["exists"], p["sign_s"] + p["step"], 1):
            return {**rec, "status": "not_locked",
                    "error": "the filler did not send the signed lock; the signature has lapsed unused"}
    else:
        for to, sig, args, value in H.base_lock_calls(dep, token, hl, a["payee"], amount, deadline, chain,
                                                      owner=acct.address):
            rc = _tx(rec, chain, f"{sig.split('(')[0]} {token} (buyer)",
                     OUTSIDE[chain].tx(acct, to, sig, args, value_wei=value))
        if not rc["status_ok"]:
            return {**rec, "status": "lock_failed"}
    rec.update(base_lock=hx(base_id), base_deadline=H.base_lock(dep, base_id, chain)["deadline"],
               t_locked=time.time())
    _journal(journal, rec)
    return _finish_buy(acct, dep, rec, o, s, release, wait_delivery, release_delay)


def _finish_buy(acct, dep: dict, rec: dict, o: dict, s: bytes, release: bool = True, wait_delivery: bool = True,
                release_delay: float = 0.0) -> dict:
    """The rest of a buy, once the coin is locked: check the filler's lock, hand over the secret,
    see the trade through."""
    p, legs, deadline = H.plan(o), H.legs(dep, o), rec["base_deadline"]

    # 2. The filler's lock, checked on Bittensor by the buyer itself: right, outliving ours by the
    #    margin, in a final block.
    bt_id = legs["counter"]["id"]
    rec["bt_lock"] = hx(bt_id)
    if not H.wait(lambda: H.bt_lock(dep, bt_id)["state"] != "none", p["lock_by"] + p["step"], 1):
        return {**rec, "status": "no_counter_lock", "error": "the filler did not lock; the coin comes back after "
                                                             "its deadline"}
    err = H.check_bt_lock(dep, bt_id, H.want_bt(o), p["safe"], deadline + p["margin"])
    if not err and not H.wait_final(dep, "bittensor", bt_id, p["release"]):
        err = "the counter lock is not final"
    if not err:  # again once final: a reorg could have put other terms under the same id
        err = H.check_bt_lock(dep, bt_id, H.want_bt(o), p["safe"], deadline + p["margin"])
    if err:
        return {**rec, "status": "bad_counter_lock", "error": err}
    rec["t_counter_locked"] = time.time()
    if not release:
        return {**rec, "status": "counter_locked", "secret": hx(s)}
    time.sleep(release_delay)

    # 3. Hand over the secret: from now on the filler can take the coin, and only by completing
    #    its lock for us (the claim publishes both secrets; the margin is left to use them).
    err = _release(rec, o, s, p["release"])
    if err:
        return {**rec, "status": "not_released", "error": err}
    if not wait_delivery:
        return {**rec, "status": "released"}
    return _await_delivery(acct, dep, rec, o)


def _await_delivery(acct, dep: dict, rec: dict, o: dict) -> dict:
    """Watches the trade end: delivered, or the coin back. If the filler took the coin and its lock
    is not completed soon, the buyer completes it itself, when it has TAO for the gas (a keeper
    does too)."""
    p, chain = H.plan(o), o["chain"]
    bt_id, base_id = b32(rec["bt_lock"]), b32(rec["base_lock"])
    taken_at = None
    while True:
        d = H.delivery(dep, bt_id)
        if d:
            return {**rec, "status": "delivered", "delivered": d["out"], "delivery_block": d["block"],
                    "t_delivered": time.time()}
        base = H.base_lock(dep, base_id, chain)
        if base["claimed_at"]:
            taken_at = taken_at or time.time()
            if time.time() - taken_at > 2 * p["step"]:
                sec = H.claimed_secrets(dep, base_id, chain)
                if sec:
                    _complete_bt(rec, acct, dep, bt_id, sec)
            if H.bt_lock(dep, bt_id)["state"] == "refunded":  # only if nobody completed it for a whole margin
                return {**rec, "status": "lost", "error": "the filler's lock went back after the secrets were public"}
        elif H.base_now(chain) > base["deadline"]:  # the filler never took it: the coin comes back
            if not base["settled"]:
                _try(rec, acct, chain, "refund (buyer)", H.escrow(dep, chain), "refund(bytes32)", (base_id,))
            return {**rec, "status": "refunded", "error": "the filler did not take the coin; it went back"}
        time.sleep(2)


# ---------- selling ----------

def sell(acct, netuid: int, amount: int, stake_hotkey: bytes | None, payout, min_amount: int = 0, rest: bool = False,
         token: str = "USDC", chain: str = "base", release: bool = True, secret: bytes | None = None,
         journal=None) -> dict:
    """A seller sells `amount` of alpha, its EVM key's stake on `stake_hotkey` in `netuid`, or with
    `stake_hotkey` None, `amount` rao of its EVM key's TAO; paid in `token` on `chain` to `payout`
    (an account: a resting seller's MatchServer sends from it there). A resting order returns at
    once: see MatchServer. `release` False stops before handing over the secret. `secret` and
    `journal`: as for buy()."""
    dep = H.deployment()
    s, h = (secret, H.hash_of(secret)) if secret else H.new_secret()
    rec = {"t0": time.time(), "kind": "cash_out", "secret_hash": hx(h)}
    tao = stake_hotkey is None
    blocked = H.token_blocked(dep, chain, token, [payout.address])
    if blocked:
        return {**rec, "status": "rejected", "error": blocked}
    body = {"kind": "cash_out", "netuid": netuid, "seller": acct.address, "payout": payout.address, "chain": chain,
            "token": token, "min_amount": min_amount, "rest": rest, "customer_hash": hx(h)}
    body.update({"asset": "tao", "tao": amount} if tao else {"alpha": amount, "stake_hotkey": hx(stake_hotkey)})
    st, o = http("POST", gateway_url("/orders"), body)
    if st != 200:
        return {**rec, "status": "rejected", "error": o.get("error")}
    rec.update(order=o["id"], terms=body)  # a resting seller's MatchServer checks matches against these
    _journal(journal, rec)
    o = _wait_status(o["id"], ("awarded", "resting", "unfilled"), 60)
    if not o or o["status"] != "awarded":
        return {**rec, "status": o["status"] if o else "no_award"}
    a = rec["award"] = o["award"]
    rec.update(t_awarded=time.time(), o=o)
    _journal(journal, rec)
    err = _ours(o, h) or _sell_award_error(o, body) or subnets.order_risk(o)
    if err:
        return {**rec, "status": "bad_award", "error": err}
    p, hl, hp = H.plan(o), b32(o["hashlock"]), dep["hashpayin"]

    # 1. Lock the alpha or TAO for the filler's coldkey.
    deadline = H.bt_now() + p["customer_life"]
    if tao:
        rc = _tx(rec, "bittensor", "lockTao (seller)", BT.tx(
            acct, hp, H.LOCK_TAO, (hl, 0, b32(a["deliver_to"]), H.ZERO32, 0, deadline), value_wei=amount * WEI_PER_RAO))
    else:
        _tx(rec, "bittensor", "approve alpha (seller)", BT.tx(acct, STAKING, "approve(address,uint256,uint256)",
                                                              (hp, netuid, amount)))
        rc = _tx(rec, "bittensor", "lockAlpha (seller)", BT.tx(
            acct, hp, H.LOCK_ALPHA, (hl, netuid, b32(a["deliver_to"]), H.ZERO32, stake_hotkey, amount, 0, deadline)))
    if not rc["status_ok"]:
        return {**rec, "status": "lock_failed"}
    bt_id = H.legs(dep, o)["customer"]["id"]
    rec.update(bt_lock=hx(bt_id), bt_deadline=H.bt_lock(dep, bt_id)["deadline"], lock_block=rc["block"],
               t_locked=time.time())
    _journal(journal, rec)
    return _finish_sell(acct, payout, dep, rec, o, s, release)


def _finish_sell(acct, payout, dep: dict, rec: dict, o: dict, s: bytes, release: bool = True) -> dict:
    """The rest of a sale, once the alpha or TAO is locked: check the filler's coin lock, hand over
    the secret, see the payment through."""
    p, legs, a, deadline = H.plan(o), H.legs(dep, o), o["award"], rec["bt_deadline"]
    chain, token, hl = o["chain"], o["token"], b32(o["hashlock"])

    # 2. The filler's coin lock, checked by the seller itself: right, outliving ours, final.
    base_id = legs["counter"]["id"]
    rec["base_lock"] = hx(base_id)
    if not H.wait(lambda: H.base_lock(dep, base_id, chain)["exists"], p["lock_by"] + p["step"], 1):
        return {**rec, "status": "no_counter_lock", "error": "the filler did not lock; ours goes back after its "
                                                             "deadline"}
    def check() -> str | None:
        return H.check_base_lock(dep, base_id, payout.address, token, a["amount"], hl, p["safe"], chain=chain,
                                 min_deadline=deadline + p["margin"])

    err = check()
    if not err and not H.wait_final(dep, chain, base_id, p["release"]):
        err = "the counter lock is not final"
    if not err:  # again once final: a reorg could have put other terms under the same id
        err = check()
    if err:
        return {**rec, "status": "bad_counter_lock", "error": err}
    rec["t_counter_locked"] = time.time()
    if not release:
        return {**rec, "status": "counter_locked", "secret": hx(s)}

    # 3. Hand over the secret; the filler takes ours and pays us with the published secrets.
    err = _release(rec, o, s, p["release"])
    if err:
        return {**rec, "status": "not_released", "error": err}
    return _await_payment(acct, payout, dep, rec, o)


def _await_payment(acct, payout, dep: dict, rec: dict, o: dict) -> dict:
    """Watches the sale end: paid, or the alpha or TAO back. If the filler took ours and did not
    pay soon, the payout key claims the coin itself, when it has gas there (a keeper does too)."""
    p, chain, a = H.plan(o), o["chain"], o["award"]
    bt_id, base_id = b32(rec["bt_lock"]), b32(rec["base_lock"])
    taken_at = None
    while True:
        base = H.base_lock(dep, base_id, chain)
        if base["claimed_at"]:
            if H.owed(dep, base_id, chain):  # claimed for us, but the token would not pay the payout then
                _try(rec, payout, chain, "pay what the claim owes (payout)", H.escrow(dep, chain),
                     "pay(bytes32,address)", (base_id, payout.address))
                if H.owed(dep, base_id, chain):
                    return {**rec, "status": "owed", "amount": a["amount"], "t_claimed": time.time(),
                            "error": "claimed for us, but the token does not pay our payout address now: the "
                                     "escrow owes it, and pay(id, address) sends it"}
            return {**rec, "status": "claimed", "amount": a["amount"], "t_claimed": time.time()}
        lk = H.bt_lock(dep, bt_id)
        if lk["state"] in ("revealed", "delivered"):
            taken_at = taken_at or time.time()
            if time.time() - taken_at > 2 * p["step"]:
                sec = H.revealed_secrets(dep, bt_id)
                if sec:
                    _try(rec, payout, chain, "claim (seller)", H.escrow(dep, chain), H.CLAIM, (base_id, *sec))
            if base["settled"]:  # refunded to the filler although the secrets were public
                return {**rec, "status": "lost", "error": "the filler's lock went back after the secrets were public"}
        elif lk["state"] == "refunded" or H.bt_now() > lk["deadline"]:
            if lk["state"] == "locked":
                _try(rec, acct, "bittensor", "refund (seller)", dep["hashpayin"], "refund(bytes32)", (bt_id,))
            if o.get("asset") != "tao":  # refunded alpha waits on the pool hotkey
                _tx(rec, "bittensor", "reclaim alpha (seller)",
                    H.reclaim_alpha(acct, dep, o["netuid"], b32(o["stake_hotkey"])))
            return {**rec, "status": "refunded", "error": "the filler did not take ours; it went back"}
        time.sleep(2)


# ---------- after a restart ----------

def resume_buy(acct, rec: dict, secret: bytes) -> dict:
    """Finishes a buy from its journal record and secret: after a crash or restart, while the
    filler's lock is still open. Safe to run more than once."""
    dep, o = H.deployment(), rec.get("o")
    if not o:
        return {**rec, "status": rec.get("status", "not_locked"), "error": "never awarded: nothing to finish"}
    lg = H.legs(dep, o)
    base = H.base_lock(dep, lg["customer"]["id"], o["chain"])
    if not base["exists"]:
        return {**rec, "status": "not_locked", "error": "the coin was never locked: nothing to finish"}
    rec = {**rec, "base_lock": hx(lg["customer"]["id"]), "bt_lock": hx(lg["counter"]["id"]),
           "base_deadline": base["deadline"]}
    cur = _order(o["id"]) or {}
    if cur.get("customer_secret") or H.bt_lock(dep, lg["counter"]["id"])["state"] in ("revealed", "delivered"):
        return _await_delivery(acct, dep, rec, o)  # handed over before the restart
    return _finish_buy(acct, dep, rec, o, secret)


def resume_sell(acct, payout, rec: dict, secret: bytes) -> dict:
    """Finishes a sale from its journal record and secret."""
    dep, o = H.deployment(), rec.get("o")
    if not o:
        return {**rec, "status": rec.get("status", "not_locked"), "error": "never awarded: nothing to finish"}
    lg = H.legs(dep, o)
    lk = H.bt_lock(dep, lg["customer"]["id"])
    if lk["state"] == "none":
        return {**rec, "status": "not_locked", "error": "nothing was locked: nothing to finish"}
    rec = {**rec, "bt_lock": hx(lg["customer"]["id"]), "base_lock": hx(lg["counter"]["id"]),
           "bt_deadline": lk["deadline"]}
    cur = _order(o["id"]) or {}
    if cur.get("customer_secret") or lk["state"] in ("revealed", "delivered"):
        return _await_payment(acct, payout, dep, rec, o)
    return _finish_sell(acct, payout, dep, rec, o, secret)


def cancel(acct, order_id: str) -> tuple[int, dict]:
    """Withdraws an open or resting order of `acct`'s."""
    return post_signed(acct, f"/orders/{order_id}/cancel", {})


# ---------- a resting seller ----------

class MatchServer:
    """A resting seller online: the filler of each pay-in the gateway matches with its order. It
    sends the buyer's signed lock (from `payout`, which needs gas on the buyer's chain) or waits for
    the buyer's own, checks it, locks its alpha on Bittensor for longer (burned into the buyer's
    Gamma, or sent as alpha), and once the buyer hands over its secret, takes the coin with both
    secrets and completes its own lock for the buyer. Each match is under a new secret of the
    seller's: every online ping carries the hash of a fresh one."""

    KEEP_S = 600  # a secret whose hash was offered but not matched is kept this long

    def __init__(self, name: str, acct, payout, order_id: str, terms: dict):
        """`terms`: the sale as the seller posted it (sell()'s rec["terms"]): every match is
        checked against them, not against the gateway's copy."""
        self.name, self.acct, self.payout, self.order_id, self.terms = name, acct, payout, order_id, terms
        self.sold = 0  # alpha locked for matches so far
        self.records: dict[str, dict] = {}
        self.secrets: dict[str, tuple[bytes, float]] = {}
        self.used: set[str] = set()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)

    def start(self) -> "MatchServer":
        self.thread.start()
        return self

    def _next_hash(self) -> str:
        now = time.time()
        for k in [k for k, (_, t) in self.secrets.items() if now - t > self.KEEP_S and k not in self.used]:
            del self.secrets[k]
        s, h = H.new_secret()
        self.secrets[hx(h)] = (s, now)
        return hx(h)

    def _loop(self) -> None:
        said = 0.0
        while not self.stop.wait(0.3):
            if time.time() - said > 2:  # the gateway matches only sellers it has seen lately
                said = time.time()
                post_signed(self.acct, f"/orders/{self.order_id}/online", {"t": said, "next_hash": self._next_hash()})
            st, r = http("GET", gateway_url("/orders"))
            if st != 200:
                continue
            for o in r["orders"]:
                m = (o.get("award") or {}).get("match")
                if o["kind"] == "pay_in" and o["status"] == "awarded" and m and m["cash_out"] == self.order_id \
                        and o["id"] not in self.records:
                    fh = o["award"]["filler_hash"]
                    if fh in self.used:  # a secret serves one trade: its second would be open to anyone
                        self.records[o["id"]] = {"order": o["id"], "status": "refused",
                                                 "error": "the hash of a secret of ours already used"}
                        continue
                    self.used.add(fh)
                    self.records[o["id"]] = {"order": o["id"], "status": "seen"}
                    threading.Thread(target=self._fill, args=(o,), daemon=True).start()

    def _fill(self, o: dict) -> None:
        rec = self.records[o["id"]]
        try:
            self._fill_inner(o, rec)
        except Exception as e:
            rec.update(status="error", error=repr(e))
            log(self.name, f"match {o['id']} failed: {e!r}")

    def _customer_secret(self, o: dict, deadline: int) -> bytes | None:
        want, p = b32(o["customer_hash"]), H.plan(o)
        while H.base_now(o["chain"]) < deadline - p["safe"]:
            cur = _order(o["id"]) or {}
            sc = cur.get("customer_secret")
            if sc and H.hash_of(b32(sc)) == want:
                return b32(sc)
            if cur.get("status") in ENDED:
                return None
            time.sleep(1)
        return None

    def _match_error(self, o: dict) -> str | None:
        """Why a match breaks the seller's own terms (None if it keeps them): our payout, our
        subnet, coin and stake hotkey, our limit price, and no more alpha than we put up."""
        t, a = self.terms, o["award"]
        if a["payee"].lower() != self.payout.address.lower():
            return "the match pays someone else"
        if (o["netuid"], o["chain"], o["token"]) != (t["netuid"], t["chain"], t["token"]):
            return "the match is for another subnet or coin"
        if b32(a["stake_hotkey"]) != b32(t["stake_hotkey"]) or a["lock_kind"] not in ("alpha", "alpha_to_gamma"):
            return "the match locks other alpha than ours"
        to_us = o["amount"] * (10_000 - CONFIG["escrow"]["fee_bps"]) // 10_000
        if int(a["alpha"]) * int(t["min_amount"]) > to_us * int(t["alpha"]) + int(t["min_amount"]):  # 1 rao rounding
            return "the match is below our limit price"
        if self.sold + int(a["alpha"]) > int(t["alpha"]):
            return "the match takes more alpha than we put up"
        try:
            pool = estimates.sell(o["netuid"], "alpha", int(a["alpha"]), o["chain"], o["token"])["pool_out"]
            least = least_for(int(Decimal(str(pool)) * 10 ** H.decimals(o["chain"], o["token"])))
        except Exception as e:
            return f"cannot read the pool to check the price ({e})"
        if o["amount"] < least:
            return "the match pays more than 2% under the pool"
        return None

    def _fill_inner(self, o: dict, rec: dict) -> None:
        dep, a, hl, netuid, chain = H.deployment(), o["award"], b32(o["hashlock"]), o["netuid"], o["chain"]
        p, legs = H.plan(o), H.legs(dep, o)
        kept = self.secrets.get(a["filler_hash"])
        if not kept or H.lock_hash(b32(a["filler_hash"]), b32(o["customer_hash"])) != hl:
            rec.update(status="not_locked", error="the award is not under a secret of ours")
            return
        sf = kept[0]
        risk = self._match_error(o) or subnets.order_risk(o)
        if risk:
            rec.update(status="not_locked", error=risk)
            return
        self.sold += int(a["alpha"])
        # 1. The buyer's coin lock: from its signed authorization, which we send, or its own.
        base_id = legs["customer"]["id"]

        def locked() -> bool:
            if H.base_lock(dep, base_id, chain)["exists"]:
                return True
            auth = (_order(o["id"]) or {}).get("authorization")
            if auth:
                to, sig, args = H.lock_with_authorization_call(dep, chain, o["token"], o["buyer"], hl, a["payee"],
                                                               o["amount"], auth["deadline"], auth["valid_before"],
                                                               auth)
                _try(rec, self.payout, chain, "send the buyer's signed lock (seller)", to, sig, args)
            return False

        if not H.wait(locked, 3 * p["step"], 1):
            rec.update(status="not_locked", error="the buyer never locked")
            return
        def check() -> str | None:
            return H.check_base_lock(dep, base_id, self.payout.address, o["token"], o["amount"], hl,
                                     p["release"] + p["claim"], chain=chain, max_left_s=p["max_customer_left"])

        err = check()
        if not err and not H.wait_final(dep, chain, base_id, p["step"]):
            err = "the buyer's lock is not final"
        err = err or check() or subnets.order_risk(o)  # again once final: a reorg could change the terms
        if err:
            self.sold -= int(a["alpha"])
            rec.update(status="not_locked", error=err)
            return
        customer_deadline = H.base_lock(dep, base_id, chain)["deadline"]

        # 2. Lock the alpha on Bittensor, for longer than the buyer's lock.
        hp, alpha, shk = dep["hashpayin"], a["alpha"], b32(a["stake_hotkey"])
        deadline = H.counter_deadline(o, customer_deadline)
        _tx(rec, "bittensor", "approve alpha (seller)", BT.tx(self.acct, STAKING, "approve(address,uint256,uint256)",
                                                              (hp, netuid, alpha)))
        gamma = a["lock_kind"] == "alpha_to_gamma"
        rc = BT.tx(self.acct, hp, H.LOCK_ALPHA, (hl, netuid, b32(o["coldkey"]), b32(o["hotkey"]) if gamma else H.ZERO32,
                                                 shk, alpha, a["out"] if gamma else 0, deadline))
        _tx(rec, "bittensor", f"{a['lock_kind']} lock (seller)", rc)
        bt_id = legs["counter"]["id"]
        rec.update(status="locked", bt_lock=hx(bt_id))
        log(self.name, f"locked {alpha} alpha for matched pay_in {o['id']}")

        # 3. The buyer's secret: take the coin with both secrets, then complete our lock for the buyer.
        sc = self._customer_secret(o, customer_deadline)
        if sc is None:
            while H.bt_now() <= deadline:
                time.sleep(2)
            if H.bt_lock(dep, bt_id)["state"] == "locked":  # or a keeper already refunded it
                _try(rec, self.acct, "bittensor", "refund (seller)", hp, "refund(bytes32)", (bt_id,))
            H.reclaim_alpha(self.acct, dep, netuid, shk)  # refunded alpha comes back on the pool hotkey
            rec["status"] = "refunded"
            return
        # Our claim first, confirmed: only then complete our lock for the buyer. A failed claim
        # is tried again while the buyer's lock is open; our own lock goes back if it never lands.
        claimed = False
        while not claimed and H.base_now(chain) < customer_deadline:
            _try(rec, self.payout, chain, "claim (seller)", H.escrow(dep, chain), H.CLAIM, (base_id, sf, sc))
            claimed = bool(H.wait(lambda: H.base_lock(dep, base_id, chain)["claimed_at"], 2 * p["step"], 1))
        if not claimed:
            rec["status"] = "claim_failed"
            return
        _complete_bt(rec, self.acct, dep, bt_id, (sf, sc))
        rec["status"] = "claimed"
        log(self.name, f"claimed the {o['token']} for matched pay_in {o['id']}")
