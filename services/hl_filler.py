"""Filler bot for hash-lock settlement: quotes every open order and fills the ones it wins with
its own money, on any subnet. One EVM key, the same address on both chains; nobody else's key
is involved and no attester exists.

pay_in   quote what it will lock on Bittensor for the buyer's coin (USDC, USDT, DAI, ETH, ... at its
         USD price, minus the fee and its spread):
           gamma  TAO minted into the buyer's Gamma, or, if it holds alpha on the subnet (bought in
                  cash-outs), that alpha burned into the buyer's Gamma (no pool trade)
           alpha  alpha staked on the buyer's hotkey (from what it holds, or staked just before)
           tao    TAO
         after the buyer's coin is locked for it (checked on Base itself), it locks on Bittensor
         under the buyer's hash, waits for the buyer's reveal there and claims the coin with it.
cash_out quote what the pool would pay for the alpha (or the TAO's USD value), in the coin the seller
         wants, minus its spread; after the seller's alpha or TAO is locked for its coldkey (checked on
         Bittensor itself), it locks the coin on Base
         under the seller's hash; when the seller claims it, the secret is public and the filler
         takes the alpha with it. It keeps that alpha to fill later Gamma pay-ins.
Either way, if the other side stops, its own lock comes back after its deadline (it refunds).
Before locking, the customer and the filler each bond on the other's lock (hashlock.py: plan); a
customer that does not complete in its window pays the filler its bond. It checks the customer's
lock is in a final block, and that the coin is not paused and no party is blacklisted.

A filler is a miner of our subnet: its EVM key's mapped account is the coldkey of a UID there
(identity.py), and validators weight that UID by its fills (validator.py). With --register it
registers its hotkey (--hotkey) from the EVM key if it has no UID, and again if it loses the UID
(deregistered); without one it does not quote, since the gateway would refuse it.

Failure tests: --never-lock quotes and wins but never bonds or locks; --bond-then-walk bonds and
then never locks; --exit-after-lock stops right after locking (a crash: a keeper completes for it);
--cheat-terms locks promising less Gamma than agreed; --quote-without-uid quotes with no miner UID.
"""

from __future__ import annotations

import argparse
import os
import threading
import time
import traceback

import hashlock as H
import identity
import prices
import subnets
from common import CONFIG, RAO, USDC, b32, gateway_url, http, hx, log, post_signed
from keeper import Keeper

from nowdus import (ALPHA, BT, NEURON, OUTSIDE, STAKING, WEI_PER_RAO, eth_call, evm_key, mapped_account,
                    pub, sim_mint_gamma, sim_mint_gamma_with_stake, sim_sell_alpha, ss58_of, stake_of)

FEE_BPS = CONFIG["escrow"]["fee_bps"]
CUSHION_BPS = 50  # extra TAO or alpha locked so the promised minimum holds if the price moves
MIN_STAKE_RAO = 2_100_000  # the chain refuses a stake under 0.002 TAO (AmountTooLow); with room for its fee

ap = argparse.ArgumentParser()
ap.add_argument("--name", required=True)
ap.add_argument("--spread-bps", type=int, required=True)
ap.add_argument("--never-lock", action="store_true")
ap.add_argument("--bond-then-walk", action="store_true")
ap.add_argument("--exit-after-lock", action="store_true")
ap.add_argument("--cheat-terms", action="store_true")
ap.add_argument("--no-inventory", action="store_true", help="always deliver Gamma from TAO")
ap.add_argument("--quote-without-uid", action="store_true", help="failure test: quote with no miner UID")
ap.add_argument("--register", action="store_true",
                help="register on our subnet from the EVM key when it has no miner UID (burns TAO)")
ap.add_argument("--hotkey", help="the hotkey to register: ss58, 0x pubkey, or WALLET/HOTKEY of a local wallet")
opt = ap.parse_args()
NAME, SPREAD = opt.name, opt.spread_bps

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


def bond_on(leg: dict, wei: int, window: int, lock_by: int) -> dict:
    chain = leg["chain"]
    tx = bt_tx if chain == "bittensor" else (lambda *x, **kw: base_tx(chain, *x, **kw))
    return tx(H.contract(dep, chain), H.BOND_SIG, H.bond_args(leg, lock_by, window), value_wei=wei)


def try_tx(chain: str, to: str, sig: str, args: tuple) -> dict | None:
    """Sends a call anyone may make (claim, reveal, deliver, refund, settleBond) if it would succeed
    now, else None: our own keeper, or anyone's, may have made it first. Checked and sent under the
    chain's send lock, which our keeper takes too."""
    ev = H.evm(chain)
    with send_lock["bt" if chain == "bittensor" else chain]:
        if H.call_error(ev, to, key.address, sig, args):
            return None
        try:
            return ev.tx(key, to, sig, args)
        except RuntimeError as e:
            if H.done_by_another(e):
                return None
            raise


def settle_bonds(legs: dict) -> None:
    """Pays out both bonds of a trade where their outcome is known (anyone may)."""
    for leg in legs.values():
        try:
            try_tx(leg["chain"], H.contract(dep, leg["chain"]), "settleBond(bytes32)",
                   (H.bond_id(leg["depositor"], leg["id"]),))
        except Exception as e:
            log(NAME, f"settleBond on {leg['chain']} failed: {e}")


def held(netuid: int, hotkey: bytes) -> int:
    return stake_of(hotkey, mirror, netuid)


def alpha_worth(netuid: int, rao: int) -> int:
    """Alpha worth `rao` of TAO at the pool's spot price."""
    spot = eth_call(ALPHA, "getAlphaPrice(uint16)", (netuid,), ("uint256",)) // RAO
    return rao * RAO // spot


# ---------- quotes ----------

def quote_pay_in(o: dict) -> dict | None:
    netuid, want = o["netuid"], o["want"]
    rao = usdc_to_rao(H.usd6(o["token"], o["amount"], o["chain"]) * (10_000 - FEE_BPS) * (10_000 - SPREAD) // 10_000**2)
    body = {"filler": NAME, "uid": UID, "payee": key.address, "locker": key.address}
    if want == "tao":
        return {**body, "out": rao}
    risk = subnets.alpha_risk(netuid)  # no alpha lock where alpha could get stuck; Gamma from TAO still works
    if want == "alpha":
        if risk:
            return None
        out = eth_call(ALPHA, "simSwapTaoForAlpha(uint16,uint64)", (netuid, rao), ("uint256",))
        return {**body, "out": out} if out else None
    # Gamma: it commits to lock at least `lock_amount` (with a cushion), named in the buyer's bond.
    if not opt.no_inventory and not risk:
        alpha = alpha_worth(netuid, rao)
        lock = alpha * (10_000 + CUSHION_BPS) // 10_000 + 1
        for hk in inventory.get(netuid, ()):
            if held(netuid, hk) >= lock:
                sim = sim_mint_gamma_with_stake(netuid, alpha)
                if sim:
                    return {**body, "out": sim[2], "via": "alpha_to_gamma", "stake_hotkey": hx(hk), "lock_amount": lock}
    sim = sim_mint_gamma(netuid, rao)
    return {**body, "out": sim[2], "lock_amount": rao * (10_000 + CUSHION_BPS) // 10_000 + 1} if sim else None


TERMS = ("kind", "netuid", "chain", "token", "amount", "want", "coldkey", "hotkey", "asset", "alpha", "tao",
         "stake_hotkey", "hashlock")


def award_is_ours(o: dict) -> str | None:
    """Why the award is not what this filler quoted, or None. Anyone could post a quote under our
    name, so we execute only our own terms, on the order as it was when we quoted."""
    q, a = plans.get(o["id"]), o["award"]
    if not q:
        return "we have no quote for this order"
    if any(o.get(k) != q["_order"].get(k) for k in TERMS):
        return "the order changed since we quoted"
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
        out = H.from_usd6(o["token"], rao_to_usdc(tao) * (10_000 - SPREAD) // 10_000, o["chain"]) if tao else 0
        body = None
        if out and out <= H.balance(dep, o["token"], key.address, o["chain"]):
            body = {"filler": NAME, "uid": UID, "amount_out": out, "payer": key.address, "deliver_to": hx(mirror)}
    if not body:
        return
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

def wait_order(oid: str, statuses: tuple, timeout: float) -> dict | None:
    def f():
        st, o = http("GET", gateway_url(f"/orders/{oid}"))
        return o if st == 200 and o["status"] in statuses else None
    return H.wait(f, timeout, 0.5)


def fill_pay_in(o: dict) -> None:
    a, h, netuid, chain = o["award"], b32(o["hashlock"]), o["netuid"], o["chain"]
    p, legs = H.plan(o), H.legs(dep, o)
    err = award_is_ours(o)
    if err:
        raise RuntimeError(f"not bonding for {o['id']}: {err}")
    # 1. The buyer's bond on Bittensor on our lock to come; 2. ours on the buyer's lock to come.
    ok = H.wait(lambda: H.check_bond(dep, legs["counter"], a["bonds"]["customer"] * 9 // 10, p["customer_window"],
                                     H.bt_now() + p["step"]) is None, p["step"], 0.3)
    if not ok:
        raise RuntimeError(f"not bonding for {o['id']}: {H.check_bond(dep, legs['counter'], 0, p['customer_window'], 0)}")
    blocked = H.token_blocked(dep, chain, o["token"], [o["buyer"], key.address]) or H.bonds_fair(o, "counter") \
        or subnets.order_risk(o)
    if blocked:
        raise RuntimeError(f"not bonding for {o['id']}: {blocked}")
    bond_on(legs["customer"], a["bonds"]["counter"], p["counter_window"], H.base_now(chain) + 2 * p["step"])
    log(NAME, f"bonded on {chain} for pay_in {o['id']}")
    if opt.bond_then_walk:
        log(NAME, f"walking away from {o['id']} after bonding (failure test)")
        return
    # 3. The buyer's coin lock, checked on its chain and final.
    base_id = legs["customer"]["id"]
    if not H.wait(lambda: H.base_lock(dep, base_id, chain)["exists"], 2 * p["step"], 0.3):
        log(NAME, f"the buyer never locked for {o['id']}; our bond comes back")
        return settle_later(legs, p["step"] * 3)
    err = H.check_base_lock(dep, base_id, key.address, o["token"], o["amount"], h, p["counter_life"] + p["margin"],
                            chain=chain)
    if not err and not H.wait_final(dep, chain, base_id, p["step"]):
        err = "the buyer's lock is not final"
    err = err or H.too_late_to_lock(dep, o) or subnets.order_risk(o)
    if err:
        raise RuntimeError(f"not locking for {o['id']}: {err}")
    # 4. Lock on Bittensor, at least what the buyer's bond names.
    deadline = H.bt_now() + p["counter_life"]
    hp, kind, out = dep["hashpayin"], a["lock_kind"], a["out"]
    min_gamma = out - 1 if opt.cheat_terms else out
    coldkey, hotkey = b32(o["coldkey"]), b32(o["hotkey"]) if o["hotkey"] else H.ZERO32
    least = legs["counter"]["min"]
    if kind == "tao_to_gamma":
        rao = least
        for _ in range(6):  # lock enough TAO that the promised Gamma holds with a cushion
            sim = sim_mint_gamma(netuid, rao)
            if sim and sim[2] * 10_000 >= out * (10_000 + CUSHION_BPS):
                break
            rao = rao * (10_000 + CUSHION_BPS) // 10_000 + 1
        rc = bt_tx(hp, H.LOCK_TAO, (h, netuid, coldkey, hotkey, min_gamma, deadline), value_wei=rao * WEI_PER_RAO)
        what = f"{rao / RAO:.6f} TAO for {out / RAO:.6f} Gamma"
    elif kind == "alpha_to_gamma":
        shk = b32(a["stake_hotkey"])
        alpha = least + 1  # a stake move may round down 1 rao
        for _ in range(6):
            sim = sim_mint_gamma_with_stake(netuid, alpha)
            if sim and sim[2] * 10_000 >= out * (10_000 + CUSHION_BPS):
                break
            alpha = alpha * (10_000 + CUSHION_BPS) // 10_000 + 1
        alpha = min(alpha, held(netuid, shk))
        if alpha <= least:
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

    # 5. Wait for the buyer's reveal; then claim the coin with the secret before the deadline.
    while True:
        s = H.revealed_secret(dep, bt_id, max(0, rc["block"] - 1))
        if s:
            break
        if H.bt_now() > deadline:
            settle_bonds(legs)  # the buyer walked away: its bond is ours
            lk = H.bt_lock(dep, bt_id)
            rc = try_tx("bittensor", hp, "refund(bytes32)", (bt_id,))
            if rc:
                log(NAME, f"no reveal for {o['id']}: took its lock back {rc['transactionHash']}")
            if kind in ("alpha", "alpha_to_gamma") and H.reclaim_alpha(key, dep, netuid, lk["stake_hotkey"]):
                log(NAME, f"moved the refunded alpha back to {hx(lk['stake_hotkey'])[:12]}")
            return
        time.sleep(0.5)
    rc = try_tx(chain, H.escrow(dep, chain), "claim(bytes32,bytes32)", (base_id, s))  # a keeper may have been first
    if rc:
        log(NAME, f"claimed {o['amount']} {o['token']} (base units) for {o['id']}: {rc['transactionHash']} "
                  f"gas {rc['gas']}")
    settle_bonds(legs)
    time.sleep(3)
    if H.bt_lock(dep, bt_id)["state"] == "revealed" and not try_tx("bittensor", hp, "deliver(bytes32)", (bt_id,)):
        log(NAME, f"deliver for {o['id']} not possible now (the buyer may retry, or take the plain fallback)")


def settle_later(legs: dict, after_s: float) -> None:
    time.sleep(after_s)
    settle_bonds(legs)


def fill_cash_out(o: dict) -> None:
    a, h, netuid, chain = o["award"], b32(o["hashlock"]), o["netuid"], o["chain"]
    p, legs = H.plan(o), H.legs(dep, o)
    err = award_is_ours(o)
    if err:
        raise RuntimeError(f"not bonding for {o['id']}: {err}")
    # 1. The seller's bond on the coin's chain on our lock to come; 2. ours on Bittensor on its lock.
    ok = H.wait(lambda: H.check_bond(dep, legs["counter"], a["bonds"]["customer"] * 9 // 10, p["customer_window"],
                                     H.base_now(chain) + p["step"]) is None, p["step"], 0.3)
    if not ok:
        raise RuntimeError(f"not bonding for {o['id']}: {H.check_bond(dep, legs['counter'], 0, p['customer_window'], 0)}")
    blocked = H.token_blocked(dep, chain, o["token"], [o["payout"], key.address]) or \
        H.bonds_fair(o, "counter", a["amount"]) or subnets.order_risk(o)
    if blocked:
        raise RuntimeError(f"not bonding for {o['id']}: {blocked}")
    bond_on(legs["customer"], a["bonds"]["counter"], p["counter_window"], H.bt_now() + 2 * p["step"])
    log(NAME, f"bonded on Bittensor for cash_out {o['id']}")
    if opt.bond_then_walk:
        log(NAME, f"walking away from {o['id']} after bonding (failure test)")
        return
    # 3. The seller's lock on Bittensor, checked and final.
    bt_id = legs["customer"]["id"]
    if not H.wait(lambda: H.bt_lock(dep, bt_id)["state"] != "none", 2 * p["step"], 0.3):
        log(NAME, f"the seller never locked for {o['id']}; our bond comes back")
        return settle_later(legs, p["step"] * 3)
    err = H.check_bt_lock(dep, bt_id, H.want_bt(o), p["counter_life"] + p["margin"])
    if not err and not H.wait_final(dep, "bittensor", bt_id, p["step"]):
        err = "the seller's lock is not final"
    err = err or H.too_late_to_lock(dep, o) or subnets.order_risk(o)
    if err:
        raise RuntimeError(f"not locking for {o['id']}: {err}")
    # 4. Lock the coin for the seller.
    deadline = H.base_now(chain) + p["counter_life"]
    for to, sig, args, value in H.base_lock_calls(dep, o["token"], h, o["payout"], a["amount"], deadline, chain):
        rc = base_tx(chain, to, sig, args, value)
    base_id = legs["counter"]["id"]
    log(NAME, f"locked {a['amount']} {o['token']} (base units) for cash_out {o['id']}: {rc['transactionHash']}")
    if opt.exit_after_lock:
        log(NAME, "stopping right after the lock (crash test)")
        os._exit(0)
    # 5. When the seller claims, the secret is public: take the alpha or TAO with it.
    while True:
        s = H.claimed_secret(dep, base_id, chain)
        if s:
            break
        if H.base_now(chain) > deadline:
            settle_bonds(legs)  # the seller walked away: its bond is ours
            rc = try_tx(chain, H.escrow(dep, chain), "refund(bytes32)", (base_id,))
            if rc:
                log(NAME, f"no claim for {o['id']}: took its coin back {rc['transactionHash']}")
            return
        time.sleep(0.5)
    hp = dep["hashpayin"]
    try_tx("bittensor", hp, "reveal(bytes32,bytes32)", (bt_id, s))  # a keeper may have been first
    try_tx("bittensor", hp, "deliver(bytes32)", (bt_id,))
    if not H.wait(lambda: H.bt_lock(dep, bt_id)["state"] == "delivered", 30, 0.5):
        raise RuntimeError(f"the seller's lock for {o['id']} is not delivered yet; our keeper goes on trying")
    settle_bonds(legs)
    if o.get("asset") == "tao":
        log(NAME, f"took the TAO for {o['id']} with the seller's secret")
        return
    inventory.setdefault(netuid, set()).add(b32(o["stake_hotkey"]))
    log(NAME, f"took the alpha for {o['id']} with the seller's secret "
              f"(holds {held(netuid, b32(o['stake_hotkey'])) / RAO:.6f} alpha on that hotkey)")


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
              f"spread {SPREAD} bps, {mode}, hash locks")
    # Its own keeper, for its own trades: claims with public secrets, refunds, bonds, even after a
    # restart and with no one else's keeper running. It sends with the same locks as the fills.
    own = Keeper(f"{NAME}-keeper", key, dep, only={key.address, hx(mirror)},
                 send_locks={"bittensor": send_lock["bt"], **{c: send_lock[c] for c in OUTSIDE}})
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
            if job:
                handled.add(o["id"])
                threading.Thread(target=run, args=(job, o), daemon=True).start()


if __name__ == "__main__":
    main()
