"""Filler bot: quotes every open order and fills the ones it wins with its own money.

pay_in   quote = the Gamma its TAO would mint for the buyer's USDC (minus the escrow fee and
         its spread); after the buyer's USDC is locked for it, it pays in TAO through PayIn
         on the Bittensor chain, gets the validator's attestation and claims the USDC.
cash_out quote = what the pool would pay for the seller's alpha, in USDC, minus its spread;
         when it wins it locks its own USDC for the seller, who delivers the alpha to the
         filler's mirror coldkey and claims.

One EVM key per filler, used on both chains (same address). --never-deliver makes a filler
that quotes and wins but never delivers (the failure test).
"""

from __future__ import annotations

import argparse
import threading
import time
import traceback

from common import (CONFIG, RAO, USDC, b32, deployment, gateway_url, http, hx, log, terms_hash, validator_url)

from nowdus import (BASE, BT, TAO_USD_PRICE, WEI_PER_RAO, evm_key, mapped_account, sim_mint_gamma,
                    sim_sell_alpha)

LOCK_OUT = ("address", "uint64", "bool", "address", "uint128", "bytes32")
FEE_BPS = CONFIG["escrow"]["fee_bps"]

ap = argparse.ArgumentParser()
ap.add_argument("--name", required=True)
ap.add_argument("--spread-bps", type=int, required=True)
ap.add_argument("--never-deliver", action="store_true")
opt = ap.parse_args()
NAME, SPREAD = opt.name, opt.spread_bps

key = evm_key(NAME)
dep = deployment()
mirror = mapped_account(key.address)  # this key's coldkey on the Bittensor chain
send_lock = {"bt": threading.Lock(), "base": threading.Lock()}
quoted: set[str] = set()
handled: set[str] = set()
quote_rao: dict[str, int] = {}


def usdc_to_rao(usdc: int) -> int:
    return usdc * RAO * RAO // (USDC * TAO_USD_PRICE)


def rao_to_usdc(rao: int) -> int:
    return rao * TAO_USD_PRICE * USDC // (RAO * RAO)


def base_now() -> int:
    return int(BASE.rpc_result("eth_getBlockByNumber", ["latest", False])["timestamp"], 16)


def usdc_balance() -> int:
    return BASE.call(dep["usdc"], "balanceOf(address)", (key.address,), ("uint256",))


# ---------- quotes ----------

def quote(o: dict) -> None:
    if o["kind"] == "pay_in":
        rao = usdc_to_rao(o["usdc"] * (10_000 - FEE_BPS) * (10_000 - SPREAD) // 10_000**2)
        sim = sim_mint_gamma(o["netuid"], rao)
        if not sim:
            return
        quote_rao[o["id"]] = rao
        body = {"filler": NAME, "payee": key.address, "deliverer": key.address, "gamma_out": sim[2]}
    else:
        tao = sim_sell_alpha(o["netuid"], o["alpha"])
        if not tao:
            return
        usdc_out = rao_to_usdc(tao) * (10_000 - SPREAD) // 10_000
        if usdc_out > usdc_balance():
            return
        body = {"filler": NAME, "payee": key.address, "usdc_out": usdc_out, "deliver_to": hx(mirror)}
    st, r = http("POST", gateway_url(f"/orders/{o['id']}/quote"), body)
    log(NAME, f"quoted {o['kind']} {o['id']}: {body.get('gamma_out') or body.get('usdc_out')} ({st})")


# ---------- filling ----------

def verify_lock(o: dict) -> None:
    """Check on Base, not via the gateway, that the USDC is locked for us on the awarded terms."""
    a = o["award"]
    payer, deadline, settled, payee, amount, th = BASE.call(dep["escrow"], "locks(bytes32)", (b32(o["escrow_id"]),),
                                                            LOCK_OUT)
    if not (payee.lower() == key.address.lower() and amount == a["usdc"] and th == terms_hash(a["terms"])
            and not settled and deadline >= base_now() + 60):
        raise RuntimeError("escrow lock does not match the award; not delivering")


def deliver_pay_in(o: dict) -> None:
    verify_lock(o)
    t = o["award"]["terms"]
    rao = quote_rao.get(o["id"]) or usdc_to_rao(o["usdc"])
    for _ in range(4):  # the price may have moved since the quote: top up the TAO to reach the quote
        sim = sim_mint_gamma(o["netuid"], rao)
        if sim and sim[2] >= t["amount"]:
            break
        rao = (rao * t["amount"] // sim[2] * 1_002 // 1_000 + 1) if sim else rao * 101 // 100
    with send_lock["bt"]:
        rc = BT.tx(key, dep["payin"], "payIn(bytes32,bytes32,uint64)", (b32(t["a"]), b32(t["b"]), t["amount"]),
                   value_wei=rao * WEI_PER_RAO)
    if not rc["status_ok"]:
        raise RuntimeError(f"payIn failed: {rc['transactionHash']}")
    log(NAME, f"delivered {o['id']}: payIn {rc['transactionHash']} ({rao / RAO:.6f} TAO, gas {rc['gas']})")
    evidence = {"evm_tx": rc["transactionHash"]}
    http("POST", gateway_url(f"/orders/{o['id']}/delivered"), {"evidence": evidence})
    claim(o, evidence)


def claim(o: dict, evidence: dict) -> None:
    for _ in range(3):
        st, att = http("POST", validator_url("/attest"),
                       {"escrow_id": o["escrow_id"], "terms": o["award"]["terms"], "evidence": evidence})
        if st == 200:
            break
        log(NAME, f"attestation refused for {o['id']}: {att.get('error')}")
        time.sleep(2)
    else:
        return
    with send_lock["base"]:
        rc = BASE.tx(key, dep["escrow"], "claim(bytes32,bytes)", (b32(o["escrow_id"]), b32(att["signature"])))
    log(NAME, f"claimed {o['id']}: {rc['transactionHash']} ok={rc['status_ok']} gas {rc['gas']}")
    http("POST", gateway_url(f"/orders/{o['id']}/settled"), {"tx": rc["transactionHash"]})


def lock_cash_out(o: dict) -> None:
    a = o["award"]
    deadline = base_now() + CONFIG["escrow"]["deadline_s"]
    with send_lock["base"]:
        BASE.tx(key, dep["usdc"], "approve(address,uint256)", (dep["escrow"], a["usdc"]))
        rc = BASE.tx(key, dep["escrow"], "lock(bytes32,address,uint128,uint64,bytes32)",
                     (b32(o["escrow_id"]), a["payee"], a["usdc"], deadline, terms_hash(a["terms"])))
    if not rc["status_ok"]:
        raise RuntimeError(f"lock failed: {rc['transactionHash']}")
    st, r = http("POST", gateway_url(f"/orders/{o['id']}/locked"), {"tx": rc["transactionHash"]})
    log(NAME, f"locked {a['usdc'] / USDC:,.2f} USDC for cash_out {o['id']}: {rc['transactionHash']} ({st})")


def run(job, o: dict) -> None:
    try:
        job(o)
    except Exception as e:
        log(NAME, f"{job.__name__} {o['id']} failed: {e}\n{traceback.format_exc()}")


def main() -> None:
    mode = "NEVER DELIVERS (failure test)" if opt.never_deliver else "fills"
    log(NAME, f"EVM {key.address}, mirror coldkey {hx(mirror)}, spread {SPREAD} bps, {mode}")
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
            if opt.never_deliver or not a or a["by"] != NAME or o["id"] in handled:
                continue
            job = {("pay_in", "locked"): deliver_pay_in, ("cash_out", "awarded"): lock_cash_out}.get(
                (o["kind"], o["status"]))
            if job:
                handled.add(o["id"])
                threading.Thread(target=run, args=(job, o), daemon=True).start()


if __name__ == "__main__":
    main()
