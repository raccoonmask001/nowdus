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

--never-lock makes a filler that quotes and wins but never locks (the failure test).
"""

from __future__ import annotations

import argparse
import threading
import time
import traceback

import hashlock as H
from common import CONFIG, RAO, USDC, b32, gateway_url, http, hx, log

from nowdus import (ALPHA, BT, OUTSIDE, STAKING, TAO_USD_PRICE, WEI_PER_RAO, eth_call, evm_key, mapped_account,
                    sim_mint_gamma, sim_mint_gamma_with_stake, sim_sell_alpha, stake_of)

FEE_BPS = CONFIG["escrow"]["fee_bps"]
CUSHION_BPS = 50  # extra TAO or alpha locked so the promised minimum holds if the price moves

ap = argparse.ArgumentParser()
ap.add_argument("--name", required=True)
ap.add_argument("--spread-bps", type=int, required=True)
ap.add_argument("--never-lock", action="store_true")
ap.add_argument("--no-inventory", action="store_true", help="always deliver Gamma from TAO")
opt = ap.parse_args()
NAME, SPREAD = opt.name, opt.spread_bps

key = evm_key(NAME)
dep = H.deployment()
mirror = mapped_account(key.address)  # this key's coldkey on the Bittensor chain
send_lock = {name: threading.Lock() for name in ("bt", *OUTSIDE)}
quoted: set[str] = set()
handled: set[str] = set()
plans: dict[str, dict] = {}  # order id -> what it quoted
inventory: dict[int, set[bytes]] = {}  # netuid -> hotkeys it may hold alpha on


def usdc_to_rao(usdc: int) -> int:
    return usdc * RAO * RAO // (USDC * TAO_USD_PRICE)


def rao_to_usdc(rao: int) -> int:
    return rao * TAO_USD_PRICE * USDC // (RAO * RAO)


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
    body = {"filler": NAME, "payee": key.address, "locker": key.address}
    if want == "tao":
        return {**body, "out": rao}
    if want == "alpha":
        out = eth_call(ALPHA, "simSwapTaoForAlpha(uint16,uint64)", (netuid, rao), ("uint256",))
        return {**body, "out": out} if out else None
    if not opt.no_inventory:
        alpha = alpha_worth(netuid, rao)
        for hk in inventory.get(netuid, ()):
            if held(netuid, hk) >= alpha:
                sim = sim_mint_gamma_with_stake(netuid, alpha)
                if sim:
                    return {**body, "out": sim[2], "via": "alpha_to_gamma", "stake_hotkey": hx(hk), "_alpha": alpha}
    sim = sim_mint_gamma(netuid, rao)
    return {**body, "out": sim[2], "_rao": rao} if sim else None


def quote(o: dict) -> None:
    if o["kind"] == "pay_in":
        body = quote_pay_in(o)
    else:
        tao = o["tao"] if o.get("asset") == "tao" else sim_sell_alpha(o["netuid"], o["alpha"])
        out = H.from_usd6(o["token"], rao_to_usdc(tao) * (10_000 - SPREAD) // 10_000, o["chain"]) if tao else 0
        body = None
        if out and out <= H.balance(dep, o["token"], key.address, o["chain"]):
            body = {"filler": NAME, "amount_out": out, "payer": key.address, "deliver_to": hx(mirror)}
    if not body:
        return
    plans[o["id"]] = body
    st, _ = http("POST", gateway_url(f"/orders/{o['id']}/quote"), {k: v for k, v in body.items() if k[0] != "_"})
    log(NAME, f"quoted {o['kind']} {o['id']}: {body.get('out') or body.get('amount_out')} {body.get('via', '')} ({st})")


# ---------- filling ----------

def wait_order(oid: str, statuses: tuple, timeout: float) -> dict | None:
    def f():
        st, o = http("GET", gateway_url(f"/orders/{oid}"))
        return o if st == 200 and o["status"] in statuses else None
    return H.wait(f, timeout, 0.5)


def fill_pay_in(o: dict) -> None:
    a, h, netuid = o["award"], b32(o["hashlock"]), o["netuid"]
    base_id = H.lock_id(o["buyer"], h)
    err = H.check_base_lock(dep, base_id, key.address, o["token"], o["amount"], h, H.COUNTER_DEADLINE_S + H.MARGIN_S,
                            chain=o["chain"])
    if err:
        raise RuntimeError(f"not locking for {o['id']}: {err}")
    deadline = H.bt_now() + H.COUNTER_DEADLINE_S
    hp, kind, out = dep["hashpayin"], a["lock_kind"], a["out"]
    coldkey, hotkey = b32(o["coldkey"]), b32(o["hotkey"]) if o["hotkey"] else H.ZERO32
    usd = H.usd6(o["token"], o["amount"], o["chain"])
    if kind == "tao_to_gamma":
        rao = plans.get(o["id"], {}).get("_rao") or usdc_to_rao(usd)
        for _ in range(6):  # lock enough TAO that the promised Gamma holds with a cushion
            sim = sim_mint_gamma(netuid, rao)
            if sim and sim[2] * 10_000 >= out * (10_000 + CUSHION_BPS):
                break
            rao = rao * (10_000 + CUSHION_BPS) // 10_000 + 1
        rc = bt_tx(hp, H.LOCK_TAO, (h, netuid, coldkey, hotkey, out, deadline), value_wei=rao * WEI_PER_RAO)
        what = f"{rao / RAO:.6f} TAO for {out / RAO:.6f} Gamma"
    elif kind == "alpha_to_gamma":
        shk = b32(a["stake_hotkey"])
        alpha = plans.get(o["id"], {}).get("_alpha") or alpha_worth(netuid, usdc_to_rao(usd))
        for _ in range(6):
            sim = sim_mint_gamma_with_stake(netuid, alpha)
            if sim and sim[2] * 10_000 >= out * (10_000 + CUSHION_BPS):
                break
            alpha = alpha * (10_000 + CUSHION_BPS) // 10_000 + 1
        alpha = min(alpha, held(netuid, shk))
        bt_tx(STAKING, "approve(address,uint256,uint256)", (hp, netuid, alpha))
        rc = bt_tx(hp, H.LOCK_ALPHA, (h, netuid, coldkey, hotkey, shk, alpha, out, deadline))
        what = f"{alpha / RAO:.6f} alpha it holds, for {out / RAO:.6f} Gamma"
    elif kind == "alpha":
        short = out - held(netuid, hotkey)
        if short > 0:  # stake just enough TAO first (a pool trade), with a cushion
            rao = eth_call(ALPHA, "simSwapAlphaForTao(uint16,uint64)", (netuid, short), ("uint256",))
            rao = rao * (10_000 + 4 * CUSHION_BPS) // 10_000 + 1_000
            bt_tx(STAKING, "addStake(bytes32,uint256,uint256)", (hotkey, rao, netuid))
            inventory.setdefault(netuid, set()).add(hotkey)
        bt_tx(STAKING, "approve(address,uint256,uint256)", (hp, netuid, out))
        rc = bt_tx(hp, H.LOCK_ALPHA, (h, netuid, coldkey, H.ZERO32, hotkey, out, 0, deadline))
        what = f"{out / RAO:.6f} alpha"
    else:
        rc = bt_tx(hp, H.LOCK_TAO, (h, 0, coldkey, H.ZERO32, 0, deadline), value_wei=out * WEI_PER_RAO)
        what = f"{out / RAO:.6f} TAO"
    bt_id = H.lock_id(key.address, h)
    log(NAME, f"locked {what} for pay_in {o['id']} on subnet {netuid}: {rc['transactionHash']}")

    # Wait for the buyer's reveal; then claim the coin with the secret before the Base deadline.
    while True:
        s = H.revealed_secret(dep, bt_id, max(0, rc["block"] - 1))
        if s:
            break
        if H.bt_now() > deadline:
            rc = bt_tx(hp, "refund(bytes32)", (bt_id,))
            log(NAME, f"no reveal for {o['id']}: took its lock back {rc['transactionHash']}")
            return
        time.sleep(0.5)
    rc = base_tx(o["chain"], H.escrow(dep, o["chain"]), "claim(bytes32,bytes32)", (base_id, s))
    log(NAME, f"claimed {o['amount']} {o['token']} (base units) for {o['id']}: {rc['transactionHash']} gas {rc['gas']}")
    time.sleep(3)
    if H.bt_lock(dep, bt_id)["state"] == "revealed":  # the buyer has not delivered yet: anyone may
        try:
            bt_tx(hp, "deliver(bytes32)", (bt_id,))
        except RuntimeError as e:
            log(NAME, f"deliver for {o['id']} failed (the buyer may retry, or take the plain fallback): {e}")


def fill_cash_out(o: dict) -> None:
    a, h, netuid = o["award"], b32(o["hashlock"]), o["netuid"]
    bt_id = H.lock_id(o["seller"], h)
    if b32(a["deliver_to"]) != mirror:
        raise RuntimeError(f"not locking for {o['id']}: the award delivers to another coldkey")
    err = H.check_bt_lock(dep, bt_id, H.want_bt(o), H.COUNTER_DEADLINE_S + H.MARGIN_S)
    if err:
        raise RuntimeError(f"not locking for {o['id']}: {err}")
    chain = o["chain"]
    deadline = H.base_now(chain) + H.COUNTER_DEADLINE_S
    for to, sig, args, value in H.base_lock_calls(dep, o["token"], h, o["payout"], a["amount"], deadline, chain):
        rc = base_tx(chain, to, sig, args, value)
    base_id = H.lock_id(key.address, h)
    log(NAME, f"locked {a['amount']} {o['token']} (base units) for cash_out {o['id']}: {rc['transactionHash']}")
    while True:
        s = H.claimed_secret(dep, base_id, chain)
        if s:
            break
        if H.base_now(chain) > deadline:
            rc = base_tx(chain, H.escrow(dep, chain), "refund(bytes32)", (base_id,))
            log(NAME, f"no claim for {o['id']}: took its coin back {rc['transactionHash']}")
            return
        time.sleep(0.5)
    bt_tx(dep["hashpayin"], "reveal(bytes32,bytes32)", (bt_id, s))
    rc = bt_tx(dep["hashpayin"], "deliver(bytes32)", (bt_id,))
    if o.get("asset") == "tao":
        log(NAME, f"took the TAO for {o['id']} with the seller's secret: {rc['transactionHash']}")
        return
    inventory.setdefault(netuid, set()).add(b32(o["stake_hotkey"]))
    log(NAME, f"took the alpha for {o['id']} with the seller's secret: {rc['transactionHash']} "
              f"(holds {held(netuid, b32(o['stake_hotkey'])) / RAO:.6f} alpha on that hotkey)")


def run(job, o: dict) -> None:
    try:
        job(o)
    except Exception as e:
        log(NAME, f"{job.__name__} {o['id']} failed: {e}\n{traceback.format_exc()}")


def main() -> None:
    mode = "NEVER LOCKS (failure test)" if opt.never_lock else "fills"
    log(NAME, f"EVM {key.address}, mirror coldkey {hx(mirror)}, spread {SPREAD} bps, {mode}, hash locks")
    while True:
        time.sleep(0.3)
        st, r = http("GET", gateway_url("/orders"))
        if st != 200:
            continue
        for o in r["orders"]:
            if o["status"] == "open" and o["id"] not in quoted:
                quoted.add(o["id"])
                try:
                    quote(o)
                except Exception as e:
                    log(NAME, f"quote {o['id']} failed: {e}")
            a = o.get("award")
            if opt.never_lock or not a or a["by"] != NAME or o["id"] in handled:
                continue
            job = {("pay_in", "locked"): fill_pay_in, ("cash_out", "locked"): fill_cash_out}.get(
                (o["kind"], o["status"]))
            if job:
                handled.add(o["id"])
                threading.Thread(target=run, args=(job, o), daemon=True).start()


if __name__ == "__main__":
    main()
