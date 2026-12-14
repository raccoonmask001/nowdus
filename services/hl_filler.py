"""Filler bot for hash-lock settlement: quotes every open order and fills the ones it wins with
its own money, on any subnet. One EVM key, the same address on both chains; nobody else's key
is involved and no attester exists.

Each quote carries the hash of a new secret of its own (`filler_hash`); the trade's locks are made
under the hash of that secret and the customer's (hashlock.py).

pay_in   quote what it will lock on Bittensor for the buyer's coin (USDC, USDT, DAI, ETH, ... at its
         USD price, minus the fee and its spread):
           gamma  TAO minted into the buyer's Gamma, or, if it holds alpha on the subnet (bought in
                  cash-outs), that alpha burned into the buyer's Gamma (no pool trade)
           alpha  alpha staked on the buyer's hotkey (from what it holds, or staked just before)
           tao    TAO
         once it wins, it sends the buyer's signed authorization (paying the gas) or waits for the
         buyer's own lock; once that lock is final and right, it locks on Bittensor for longer;
         when the buyer hands over its secret, it claims the coin with both secrets, and reveals
         and delivers its own lock for the buyer (as anyone could).
cash_out quote what the pool would pay for the alpha (or the TAO's USD value), in the coin the seller
         wants, minus its spread; once the seller's alpha or TAO is locked for its coldkey (final
         and right), it locks the coin for longer; when the seller hands over its secret, it takes
         the alpha or TAO with both secrets, and claims its own lock for the seller (as anyone
         could). It keeps the alpha to fill later Gamma pay-ins.
Either way, if the other side stops, its own lock comes back after its deadline (it refunds). It
checks the customer's lock is in a final block, and that the coin is not paused and no party is
blacklisted. No bonds; the gateway's strikes and its miner UID stand behind its promises.

A filler is a miner of our subnet: its EVM key's mapped account is the coldkey of a UID there
(identity.py), and validators weight that UID by its fills (validator.py). With --register it
registers its hotkey (--hotkey) from the EVM key if it has no UID, and again if it loses the UID
(deregistered); without one it does not quote, since the gateway would refuse it.

Failure tests: --never-lock quotes and wins but never locks (nor sends a signed lock);
--exit-after-lock stops right after locking (a crash: its secret is saved, and a keeper finishes
the customer's side once the secrets are public); --keep-both claims the customer's lock and never
completes its own (a keeper completes it for the customer); --cheat-terms locks promising less
Gamma than agreed; --quote-without-uid quotes with no miner UID.
"""

from __future__ import annotations

import argparse
import json
import os
import threading
import time
import traceback

import hashlock as H
import identity
import prices
import subnets
from common import CONFIG, RAO, STATE_DIR, USDC, b32, gateway_url, http, hx, log, post_signed
from keeper import Keeper

from nowdus import (ALPHA, BT, NEURON, OUTSIDE, STAKING, WEI_PER_RAO, eth_call, evm_key, mapped_account,
                    pub, sim_mint_gamma, sim_mint_gamma_with_stake, sim_sell_alpha, ss58_of, stake_of)

FEE_BPS = CONFIG["escrow"]["fee_bps"]
CUSHION_BPS = 50  # extra TAO or alpha locked so the promised minimum holds if the price moves
MIN_LOCK = 1_000  # HashPayIn.MIN_AMOUNT: the least a lock may hold, in rao or alpha
MIN_STAKE_RAO = 2_100_000  # the chain refuses a stake under 0.002 TAO (AmountTooLow); with room for its fee

ap = argparse.ArgumentParser()
ap.add_argument("--name", required=True)
ap.add_argument("--spread-bps", type=int, required=True,
                help="on Gamma buys, against the pool after the fee: above 0 gives the buyer less than the pool, "
                     "below 0 more; at most max_spread_bps (200: 2%%). Any price within it scores the same; "
                     "the best quote wins the order")
ap.add_argument("--liquid-spread-bps", type=int,
                help="on alpha and TAO buys and on sales, the same way (default: --spread-bps)")
ap.add_argument("--never-lock", action="store_true")
ap.add_argument("--exit-after-lock", action="store_true")
ap.add_argument("--keep-both", action="store_true", help="failure test: claim, then never complete its own lock")
ap.add_argument("--cheat-terms", action="store_true")
ap.add_argument("--no-inventory", action="store_true", help="always deliver Gamma from TAO")
ap.add_argument("--quote-without-uid", action="store_true", help="failure test: quote with no miner UID")
ap.add_argument("--register", action="store_true",
                help="register on our subnet from the EVM key when it has no miner UID (burns TAO)")
ap.add_argument("--hotkey", help="the hotkey to register: ss58, 0x pubkey, or WALLET/HOTKEY of a local wallet")
opt = ap.parse_args()
NAME, SPREAD = opt.name, opt.spread_bps
LIQUID_SPREAD = SPREAD if opt.liquid_spread_bps is None else opt.liquid_spread_bps
if max(SPREAD, LIQUID_SPREAD) > CONFIG["max_spread_bps"]:
    ap.error(f"a spread may be at most max_spread_bps ({CONFIG['max_spread_bps']}): the gateway takes no "
             "worse quote, and validators score none")

key = evm_key(NAME)
dep = H.deployment()
mirror = mapped_account(key.address)  # this key's coldkey on the Bittensor chain
UID = identity.uid_of(key.address)  # its miner UID on our subnet (the gateway checks it)
UID_CHECK_S = 60
send_lock = {name: threading.Lock() for name in ("bt", *OUTSIDE)}
quoted: set[str] = set()
handled: set[str] = set()
plans: dict[str, dict] = {}  # order id -> what it quoted
inventory: dict[int, set[bytes]] = {}  # netuid -> hotkeys it may hold alpha on
SECRETS_FILE = STATE_DIR / f"{NAME}-secrets.json"  # its secrets by hash, kept through a restart
DONE = ("settled", "unfilled", "expired", "no_counter_lock", "bad_lock", "bad_counter_lock", "refunded", "cancelled")


def _secrets() -> dict[str, str]:
    try:
        return json.loads(SECRETS_FILE.read_text())
    except (OSError, ValueError):
        return {}


secret_mu = threading.Lock()


def new_hash() -> str:
    """The hash of a new secret of its own, for one quote; the secret is saved first."""
    s, h = H.new_secret()
    with secret_mu:
        kept = _secrets()
        kept[hx(h)] = hx(s)
        tmp = SECRETS_FILE.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(kept, f)
        tmp.replace(SECRETS_FILE)
    return hx(h)


def my_secret(h: str) -> bytes:
    s = _secrets().get(h.lower())
    if not s:
        raise RuntimeError(f"no secret of ours for {h[:12]}")
    return b32(s)


def usdc_to_rao(usdc: int) -> int:
    """At the chain's TAO/USD price, the one Gamma is minted at (prices.py)."""
    return usdc * RAO * RAO // (USDC * prices.tao_usd())


def rao_to_usdc(rao: int) -> int:
    return rao * prices.tao_usd() * USDC // (RAO * RAO)


def bt_tx(to: str, sig: str, args: tuple, value_wei: int = 0, **kw) -> dict:
    with send_lock["bt"]:
        rc = BT.tx(key, to, sig, args, value_wei=value_wei, **kw)
    if not rc["status_ok"]:
        raise RuntimeError(f"{sig.split('(')[0]} failed on Bittensor: {rc['transactionHash']}")
    return rc


def base_tx(chain: str, to: str, sig: str, args: tuple, value_wei: int = 0) -> dict:
    """A transaction on an outside chain (Base, Arbitrum, BSC, ...), from the same key as on Bittensor."""
    with send_lock[chain]:
        rc = OUTSIDE[chain].tx(key, to, sig, args, value_wei=value_wei)
    if not rc["status_ok"]:
        raise RuntimeError(f"{sig.split('(')[0]} failed on Base: {rc['transactionHash']}")
    return rc


def try_tx(chain: str, to: str, sig: str, args: tuple) -> dict | None:
    """Sends a call anyone may make (claim, reveal, deliver, refund, lockWithAuthorization) if it would
    succeed now, else None: our own keeper, or anyone's, may have made it first. Checked and sent
    under the chain's send lock, which our keeper takes too."""
    return H.try_send(key, chain, to, sig, args, send_lock["bt" if chain == "bittensor" else chain])


def held(netuid: int, hotkey: bytes) -> int:
    return stake_of(hotkey, mirror, netuid)


def alpha_worth(netuid: int, rao: int) -> int:
    """Alpha worth `rao` of TAO at the pool's spot price."""
    spot = eth_call(ALPHA, "getAlphaPrice(uint16)", (netuid,), ("uint256",)) // RAO
    return rao * RAO // spot


# ---------- quotes ----------

def quote_pay_in(o: dict) -> dict | None:
    netuid, want = o["netuid"], o["want"]
    spread = SPREAD if want == "gamma" else LIQUID_SPREAD
    rao = usdc_to_rao(H.usd6(o["token"], o["amount"], o["chain"]) * (10_000 - FEE_BPS) * (10_000 - spread) // 10_000**2)
    body = {"filler": NAME, "uid": UID, "payee": key.address, "locker": key.address}
    if want == "tao":
        return {**body, "out": rao}
    risk = subnets.alpha_risk(netuid)  # no alpha lock where alpha could get stuck; Gamma from TAO still works
    if want == "alpha":
        if risk:
            return None
        out = eth_call(ALPHA, "simSwapTaoForAlpha(uint16,uint64)", (netuid, rao), ("uint256",))
        return {**body, "out": out} if out >= MIN_LOCK else None  # under it, the lock would be refused
    # Gamma: it commits to lock at least `lock_amount` (with a cushion).
    if not opt.no_inventory and not risk:
        alpha = alpha_worth(netuid, rao)
        lock = alpha * (10_000 + CUSHION_BPS) // 10_000 + 1
        for hk in inventory.get(netuid, ()) if lock >= MIN_LOCK else ():  # under it, Gamma from TAO
            if held(netuid, hk) >= lock:
                sim = sim_mint_gamma_with_stake(netuid, alpha)
                if sim:
                    return {**body, "out": sim[2], "via": "alpha_to_gamma", "stake_hotkey": hx(hk), "lock_amount": lock}
    sim = sim_mint_gamma(netuid, rao)
    return {**body, "out": sim[2], "lock_amount": rao * (10_000 + CUSHION_BPS) // 10_000 + 1} if sim else None


TERMS = ("kind", "netuid", "chain", "token", "amount", "want", "coldkey", "hotkey", "asset", "alpha", "tao",
         "stake_hotkey", "customer_hash")


def award_is_ours(o: dict) -> str | None:
    """Why the award is not what this filler quoted, or None. Anyone could post a quote under our
    name, so we execute only our own terms, on the order as it was when we quoted."""
    q, a = plans.get(o["id"]), o["award"]
    if not q:
        return "we have no quote for this order"
    if any(o.get(k) != q["_order"].get(k) for k in TERMS):
        return "the order changed since we quoted"
    if a.get("filler_hash") != q["filler_hash"] or \
            b32(o["hashlock"]) != H.lock_hash(b32(q["filler_hash"]), b32(o["customer_hash"])):
        return "the award is not under our secret's hash"
    me = key.address.lower()
    if o["kind"] == "pay_in":
        kind = "alpha_to_gamma" if q.get("via") == "alpha_to_gamma" else \
            {"gamma": "tao_to_gamma", "alpha": "alpha", "tao": "tao"}[o["want"]]
        if a["payee"].lower() != me or a["locker"].lower() != me:
            return "the award names another key"
        if a["out"] > q["out"] or (a.get("lock_amount") or 0) > (q.get("lock_amount") or 0):
            return f"the award promises more than we quoted ({a['out']} > {q['out']})"
        if a["lock_kind"] != kind or (kind == "alpha_to_gamma" and a.get("stake_hotkey") != q["stake_hotkey"]):
            return "the award locks another way than we quoted"
    elif a["payer"].lower() != me or b32(a["deliver_to"]) != mirror or a["amount"] > q["amount_out"]:
        return f"the award pays more, or with another key, than we quoted ({a['amount']} > {q['amount_out']})"
    return None


def quote(o: dict) -> None:
    if H.order_usd(o) > H.MAX_USD * 10**6 or subnets.order_risk(o):
        return
    if o["kind"] == "pay_in":
        body = quote_pay_in(o)
    else:
        tao = o["tao"] if o.get("asset") == "tao" else sim_sell_alpha(o["netuid"], o["alpha"])
        out = H.from_usd6(o["token"], rao_to_usdc(tao) * (10_000 - LIQUID_SPREAD) // 10_000, o["chain"]) if tao else 0
        body = None
        if out and out <= H.balance(dep, o["token"], key.address, o["chain"]):
            body = {"filler": NAME, "uid": UID, "amount_out": out, "payer": key.address, "deliver_to": hx(mirror)}
    if not body:
        return
    body["filler_hash"] = new_hash()
    body["_order"] = {k: o.get(k) for k in TERMS}
    plans[o["id"]] = body
    st, _ = post_signed(key, f"/orders/{o['id']}/quote", {k: v for k, v in body.items() if k[0] != "_"})
    log(NAME, f"quoted {o['kind']} {o['id']}: {body.get('out') or body.get('amount_out')} {body.get('via', '')} ({st})")


def quote_logged(o: dict) -> None:
    try:
        quote(o)
    except Exception as e:
        log(NAME, f"quote {o['id']} failed: {e}")


# ---------- filling ----------

def order_now(oid: str) -> dict | None:
    st, o = http("GET", gateway_url(f"/orders/{oid}"))
    return o if st == 200 else None


def customer_secret(o: dict, deadline: int, chain: str) -> bytes | None:
    """Waits for the customer's secret, which the gateway shows once our lock is right and final;
    None if it does not come while there is still time to use it (before the customer's lock ends,
    with time to claim), or the order ended."""
    want, p = b32(o["customer_hash"]), H.plan(o)
    while H.chain_now(chain) < deadline - p["safe"]:
        cur = order_now(o["id"]) or {}
        sc = cur.get("customer_secret")
        if sc and H.hash_of(b32(sc)) == want:
            return b32(sc)
        if cur.get("status") in DONE:
            return None
        time.sleep(1)
    return None


def deliver(bt_id: bytes) -> dict | None:
    """Delivers a revealed Bittensor lock (anyone may), the plain coin if Gamma can't be minted now."""
    hp = dep["hashpayin"]
    return try_tx("bittensor", hp, "deliver(bytes32)", (bt_id,))


def claim_confirmed(chain: str, base_id: bytes, sf: bytes, sc: bytes, until: int) -> bool:
    """Takes the customer's coin with both secrets, tried again until the claim lands or `until`
    (the lock's deadline) passes. Only then is our own lock completed: never give before taking."""
    while H.base_now(chain) < until:
        rc = try_tx(chain, H.escrow(dep, chain), H.CLAIM, (base_id, sf, sc))  # a keeper may have been first
        if rc:
            log(NAME, f"claimed {base_id.hex()[:10]} on {chain}: {rc['transactionHash']} gas {rc['gas']}")
        if H.wait(lambda: H.base_lock(dep, base_id, chain)["claimed_at"], 2 * H.TIMING["step_s"], 1.0):
            return True
    return False


def fill_pay_in(o: dict) -> None:
    a, h, netuid, chain = o["award"], b32(o["hashlock"]), o["netuid"], o["chain"]
    p, legs = H.plan(o), H.legs(dep, o)
    err = award_is_ours(o)
    if err:
        raise RuntimeError(f"not filling {o['id']}: {err}")
    sf = my_secret(a["filler_hash"])
    blocked = H.token_blocked(dep, chain, o["token"], [o["buyer"], key.address]) or subnets.order_risk(o)
    if blocked:
        raise RuntimeError(f"not filling {o['id']}: {blocked}")
    # 1. The buyer's coin lock: from its signed authorization, which we send (paying the gas), or its
    #    own transaction. Checked on its chain, and final.
    base_id = legs["customer"]["id"]

    def locked() -> bool:
        if H.base_lock(dep, base_id, chain)["exists"]:
            return True
        auth = (order_now(o["id"]) or {}).get("authorization")
        if auth:
            to, sig, args = H.lock_with_authorization_call(dep, chain, o["token"], o["buyer"], h, key.address,
                                                           o["amount"], auth["deadline"], auth["valid_before"], auth)
            rc = try_tx(chain, to, sig, args)
            if rc:
                log(NAME, f"sent the buyer's signed lock for {o['id']} on {chain}: {rc['transactionHash']}")
        return False

    if not H.wait(locked, 3 * p["step"], 1.0):
        log(NAME, f"the buyer never locked for {o['id']}")
        return
    def check() -> str | None:
        return H.check_base_lock(dep, base_id, key.address, o["token"], o["amount"], h, p["release"] + p["claim"],
                                 chain=chain, max_left_s=p["max_customer_left"])

    err = check()
    if not err and not H.wait_final(dep, chain, base_id, p["step"]):
        err = "the buyer's lock is not final"
    err = err or check() or subnets.order_risk(o)  # again once final: a reorg could change the terms
    if err:
        raise RuntimeError(f"not locking for {o['id']}: {err}")
    customer_deadline = H.base_lock(dep, base_id, chain)["deadline"]
    # 2. Lock on Bittensor, for longer than the buyer's lock: once we take the coin (publishing both
    #    secrets), anyone has the margin to complete ours for the buyer.
    deadline = H.counter_deadline(o, customer_deadline)
    hp, kind, out = dep["hashpayin"], a["lock_kind"], a["out"]
    min_gamma = out - 1 if opt.cheat_terms else out
    coldkey, hotkey = b32(o["coldkey"]), b32(o["hotkey"]) if o["hotkey"] else H.ZERO32
    if kind == "tao_to_gamma":
        rao = a["lock_amount"]
        for _ in range(6):  # lock enough TAO that the promised Gamma holds with a cushion
            sim = sim_mint_gamma(netuid, rao)
            if sim and sim[2] * 10_000 >= out * (10_000 + CUSHION_BPS):
                break
            rao = rao * (10_000 + CUSHION_BPS) // 10_000 + 1
        rc = bt_tx(hp, H.LOCK_TAO, (h, netuid, coldkey, hotkey, min_gamma, deadline), value_wei=rao * WEI_PER_RAO)
        what = f"{rao / RAO:.6f} TAO for {out / RAO:.6f} Gamma"
    elif kind == "alpha_to_gamma":
        shk = b32(a["stake_hotkey"])
        alpha = (a.get("lock_amount") or a["alpha"])
        for _ in range(6):
            sim = sim_mint_gamma_with_stake(netuid, alpha)
            if sim and sim[2] * 10_000 >= out * (10_000 + CUSHION_BPS):
                break
            alpha = alpha * (10_000 + CUSHION_BPS) // 10_000 + 1
        alpha = min(alpha, held(netuid, shk))
        sim = sim_mint_gamma_with_stake(netuid, alpha)
        if not sim or sim[2] < out:
            raise RuntimeError(f"not locking for {o['id']}: holds too little alpha now")
        bt_tx(STAKING, "approve(address,uint256,uint256)", (hp, netuid, alpha))
        rc = bt_tx(hp, H.LOCK_ALPHA, (h, netuid, coldkey, hotkey, shk, alpha, min_gamma, deadline))
        what = f"{alpha / RAO:.6f} alpha it holds, for {out / RAO:.6f} Gamma"
    elif kind == "alpha":
        short = out - held(netuid, hotkey)
        if short > 0:  # stake just enough TAO first (a pool trade), with a cushion
            rao = eth_call(ALPHA, "simSwapAlphaForTao(uint16,uint64)", (netuid, short), ("uint256",))
            rao = rao * (10_000 + 4 * CUSHION_BPS) // 10_000 + 1_000
            rao = max(rao, MIN_STAKE_RAO)  # a small top-up of what it holds is below the chain's least stake
            bt_tx(STAKING, "addStake(bytes32,uint256,uint256)", (hotkey, rao, netuid))
            inventory.setdefault(netuid, set()).add(hotkey)
        bt_tx(STAKING, "approve(address,uint256,uint256)", (hp, netuid, out))
        rc = bt_tx(hp, H.LOCK_ALPHA, (h, netuid, coldkey, H.ZERO32, hotkey, out, 0, deadline))
        what = f"{out / RAO:.6f} alpha"
    else:
        rc = bt_tx(hp, H.LOCK_TAO, (h, 0, coldkey, H.ZERO32, 0, deadline), value_wei=out * WEI_PER_RAO)
        what = f"{out / RAO:.6f} TAO"
    bt_id = legs["counter"]["id"]
    log(NAME, f"locked {what} for pay_in {o['id']} on subnet {netuid}: {rc['transactionHash']}")
    if opt.exit_after_lock:
        log(NAME, "stopping right after the lock (crash test)")
        os._exit(0)

    # 3. The buyer's secret, once our lock is right and final: take the coin with both secrets.
    sc = customer_secret(o, customer_deadline, chain)
    if sc is None:
        log(NAME, f"no secret from the buyer for {o['id']}: every lock goes back after its deadline")
        return
    if not claim_confirmed(chain, base_id, sf, sc, customer_deadline):
        log(NAME, f"could not claim the coin for {o['id']}: our lock is not completed, and goes back after its "
                  "deadline")
        return
    log(NAME, f"claimed {o['amount']} {o['token']} (base units) for {o['id']}")
    if opt.keep_both:
        log(NAME, f"not completing our lock for {o['id']} (failure test): a keeper must")
        return
    # 4. Complete our lock for the buyer: reveal and deliver, as anyone may.
    try_tx("bittensor", hp, H.REVEAL, (bt_id, sf, sc))
    if not deliver(bt_id) and H.bt_lock(dep, bt_id)["state"] == "revealed":
        log(NAME, f"deliver for {o['id']} not possible now; our keeper goes on trying (plain after the delay)")


def fill_cash_out(o: dict) -> None:
    a, h, netuid, chain = o["award"], b32(o["hashlock"]), o["netuid"], o["chain"]
    p, legs = H.plan(o), H.legs(dep, o)
    err = award_is_ours(o)
    if err:
        raise RuntimeError(f"not filling {o['id']}: {err}")
    sf = my_secret(a["filler_hash"])
    blocked = H.token_blocked(dep, chain, o["token"], [o["payout"], key.address]) or subnets.order_risk(o)
    if blocked:
        raise RuntimeError(f"not filling {o['id']}: {blocked}")
    # 1. The seller's lock on Bittensor, checked and final.
    bt_id = legs["customer"]["id"]
    if not H.wait(lambda: H.bt_lock(dep, bt_id)["state"] != "none", 3 * p["step"], 1.0):
        log(NAME, f"the seller never locked for {o['id']}")
        return
    def check() -> str | None:
        return H.check_bt_lock(dep, bt_id, H.want_bt(o), p["release"] + p["claim"],
                               max_left_s=p["max_customer_left"])

    err = check()
    if not err and not H.wait_final(dep, "bittensor", bt_id, p["step"]):
        err = "the seller's lock is not final"
    err = err or check() or subnets.order_risk(o)  # again once final: a reorg could change the terms
    if err:
        raise RuntimeError(f"not locking for {o['id']}: {err}")
    customer_deadline = H.bt_lock(dep, bt_id)["deadline"]
    # 2. Lock the coin for the seller, for longer than the seller's lock.
    deadline = H.counter_deadline(o, customer_deadline)
    for to, sig, args, value in H.base_lock_calls(dep, o["token"], h, o["payout"], a["amount"], deadline, chain,
                                                  owner=key.address):
        rc = base_tx(chain, to, sig, args, value)
    base_id = legs["counter"]["id"]
    log(NAME, f"locked {a['amount']} {o['token']} (base units) for cash_out {o['id']}: {rc['transactionHash']}")
    if opt.exit_after_lock:
        log(NAME, "stopping right after the lock (crash test)")
        os._exit(0)
    # 3. The seller's secret: take the alpha or TAO with both secrets, then pay the seller with them.
    sc = customer_secret(o, customer_deadline, "bittensor")
    if sc is None:
        log(NAME, f"no secret from the seller for {o['id']}: every lock goes back after its deadline")
        return
    try_tx("bittensor", dep["hashpayin"], H.REVEAL, (bt_id, sf, sc))  # a keeper may have been first
    deliver(bt_id)
    if not H.wait(lambda: H.bt_lock(dep, bt_id)["state"] == "delivered", 30, 1.0):
        log(NAME, f"the seller's lock for {o['id']} is not delivered yet; our keeper goes on trying")
    if opt.keep_both:
        log(NAME, f"not paying the seller for {o['id']} (failure test): a keeper must")
        return
    rc = try_tx(chain, H.escrow(dep, chain), H.CLAIM, (base_id, sf, sc))
    if rc:
        log(NAME, f"paid the seller {a['amount']} {o['token']} (base units) for {o['id']}: {rc['transactionHash']}")
    if o.get("asset") == "tao":
        log(NAME, f"took the TAO for {o['id']}")
        return
    inventory.setdefault(netuid, set()).add(b32(o["stake_hotkey"]))
    log(NAME, f"took the alpha for {o['id']} (holds {held(netuid, b32(o['stake_hotkey'])) / RAO:.6f} alpha on that "
              "hotkey)")


def finish(o: dict) -> None:
    """Completes a trade of ours the customer has handed its secret for: after a restart, the fill's
    own thread is gone, but our secret is saved. Takes the customer's lock with both secrets, then
    completes ours for the customer (as anyone may)."""
    a, chain = o["award"], o["chain"]
    sf, sc = my_secret(a["filler_hash"]), b32(o["customer_secret"])
    lg = H.legs(dep, o)
    if o["kind"] == "pay_in":
        base_id = lg["customer"]["id"]
        if not claim_confirmed(chain, base_id, sf, sc, H.base_lock(dep, base_id, chain)["deadline"]):
            log(NAME, f"could not claim the coin for {o['id']}; our lock goes back after its deadline")
            return
        try_tx("bittensor", dep["hashpayin"], H.REVEAL, (lg["counter"]["id"], sf, sc))
        deliver(lg["counter"]["id"])
    else:
        try_tx("bittensor", dep["hashpayin"], H.REVEAL, (lg["customer"]["id"], sf, sc))
        deliver(lg["customer"]["id"])
        try_tx(chain, H.escrow(dep, chain), H.CLAIM, (lg["counter"]["id"], sf, sc))
    log(NAME, f"finished {o['kind']} {o['id']} with the customer's secret")


def hotkey_bytes(h: str) -> bytes:
    if h.startswith("0x"):
        return b32(h)
    if "/" in h:
        return pub(ss58_of(*h.split("/", 1)))
    return pub(h)


def ensure_uid() -> int | None:
    """Its miner UID now; with --register, registers when it has none. None: it must not quote."""
    global UID
    uid = identity.uid_of(key.address)
    if uid is None and opt.register:
        if not opt.hotkey:
            raise SystemExit("--register needs --hotkey")
        with send_lock["bt"]:
            rc = BT.tx(key, NEURON, "burnedRegister(uint16,bytes32)", (identity.NETUID, hotkey_bytes(opt.hotkey)))
        uid = identity.uid_of(key.address)
        log(NAME, f"registered on subnet {identity.NETUID}: UID {uid}" if rc["status_ok"] and uid is not None
            else f"registration on subnet {identity.NETUID} failed (tx {rc['transactionHash']})")
    if uid != UID:
        log(NAME, f"miner UID {UID} -> {uid}" + ("" if uid is not None else ": not quoting until it has one"))
    UID = uid
    return uid


def run(job, o: dict) -> None:
    try:
        job(o)
    except Exception as e:
        log(NAME, f"{job.__name__} {o['id']} failed: {e}\n{traceback.format_exc()}")


def main() -> None:
    mode = "NEVER LOCKS (failure test)" if opt.never_lock else "fills"
    log(NAME, f"EVM {key.address}, mirror coldkey {hx(mirror)}, miner UID {UID} on subnet {identity.NETUID}, "
              f"spread {SPREAD} bps on Gamma, {LIQUID_SPREAD} bps on alpha, TAO and sales, {mode}, hash locks")
    # Its own keeper, for its own trades: completes locks with public secrets, refunds, even after a
    # restart and with no one else's keeper running. It sends with the same locks as the fills.
    own = Keeper(f"{NAME}-keeper", key, dep, only={key.address, hx(mirror)},
                 send_locks={"bittensor": send_lock["bt"], **{c: send_lock[c] for c in OUTSIDE}})
    if not opt.keep_both:  # the failure test: once it has the coin, nothing of it acts again
        threading.Thread(target=own.run, daemon=True).start()
    ensure_uid()
    checked = time.time()
    while True:
        time.sleep(0.3)
        if time.time() - checked > UID_CHECK_S:
            checked = time.time()
            try:
                ensure_uid()
            except Exception as e:
                log(NAME, f"UID check failed: {e}")
        st, r = http("GET", gateway_url("/orders"))
        if st != 200:
            continue
        for o in r["orders"]:
            if o["status"] == "open" and o["id"] not in quoted and (UID is not None or opt.quote_without_uid):
                quoted.add(o["id"])
                # each in its own thread: a quote reads the chain a few times, and on a public node
                # one slow quote must not hold the others past the quote window
                threading.Thread(target=quote_logged, args=(o,), daemon=True).start()
            a = o.get("award")
            if opt.never_lock or not a or a["by"] != NAME or o["id"] in handled:
                continue
            job = {("pay_in", "awarded"): fill_pay_in, ("cash_out", "awarded"): fill_cash_out}.get(
                (o["kind"], o["status"]))
            if not job and o["status"] == "released" and not opt.keep_both:
                job = finish  # a trade whose fill thread is gone (a restart): our secret is saved
            if job:
                handled.add(o["id"])
                threading.Thread(target=run, args=(job, o), daemon=True).start()


if __name__ == "__main__":
    main()
