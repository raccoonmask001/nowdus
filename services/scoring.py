"""Validator scoring for hash-lock settlement: the scores validator.py turns into weights.

Reads only the chains (HashEscrow on each outside chain: Base, Arbitrum, BSC, ...; HashPayIn on
Bittensor): no gateway record and no attester. A trade is a pair of locks under one hash that both
completed: the outside-chain lock claimed and the Bittensor lock delivered.

  pay-in    the customer's Base lock pays the filler and the filler's Bittensor lock delivers to
            the customer (Base payee = Bittensor locker: a filler uses one key on both chains)
  cash-out  the customer's Bittensor alpha lock delivers to the filler's coldkey and the filler's
            Base lock pays the customer (that coldkey = the Base payer's mirror coldkey)
Whoever locked first is the customer. Only registered fillers (the miners' EVM addresses) get
weight; other pairs, such as a resting seller matched with a buyer, are listed only. A filler is
any EVM address whose mapped account is the coldkey of a miner UID on our subnet (identity.py).

  size         USD value of the coin locked on the outside chain (USDC, USDT, DAI, ETH, BNB, ...:
               config "chains" and "prices_usd"; a lock in an unlisted coin is not scored)
  improvement  what the customer got against the subnet's pool at its own lock (the last
               Bittensor block at or before it), at the chain's TAO/USD price at that block:
                 Gamma pay-in  Gamma delivered vs simMintGamma(the coin's USD as TAO)
                 alpha pay-in  alpha delivered vs simSwapTaoForAlpha(the coin's USD as TAO)
                 TAO pay-in    TAO delivered vs the coin's USD as TAO
                 cash-out      USD of the coin to the seller vs USD of simSwapAlphaForTao(the alpha),
                               or of the TAO sold
  speed        1 + speed_bonus x max(0, 1 - s / speed_window_s), s = the filler's time to lock
               after the customer locked
  credit       only spending at a service ties a fill to real demand:
                 Gamma pay-in  unspent_credit + (1 - unspent_credit) x share of its Gamma spent
                 liquid trades: alpha or TAO pay-ins (and Gamma replaced by plain TAO or alpha),
                               and cash-outs (cash_out_credit "liquid", the default): liquid_credit
  liquid       the customer gets liquid tokens (or sells them), so a filler could trade with
               itself and get its "improvement" back. Two rules make that lose money:
                 - the pool is taken after the fee (what the customer's money buys there once
                   the fee is out), so an honest filler's cost is only the improvement it gives;
                 - improvement counts only up to liquid_improvement_cap.
               A trade then earns at most emission_per_scored_usd x (1 + speed_bonus) x cap x
               liquid_credit of its size (default 2 x 1.5 x 0.15% = 0.45%), less than the fee
               every trade pays (0.5%): trading with oneself always costs more than it earns.
               score() refuses settings where it would not.
               cash_out_credit "none" scores cash-outs 0; "anchored" scores the share of its
               alpha the filler later burned into Gamma that was spent, uncapped (step 6h shows
               why that is not the default: a filler can buy from itself at any price and then
               sell that alpha to real buyers).
  score  = size x max(improvement, 0) x speed x credit (0 if the fee was not paid); for liquid
           trades, the improvement is capped as above
  weight = a filler's score / all fillers' scores

Usage: score_hl.py [--filler NAME ...] [--bt-from N] [--base-to N] [--bt-to N] [--out FILE]
  (no --filler: every miner of our subnet)
"""

from __future__ import annotations

import argparse
import functools
import json
import sys
from pathlib import Path

import hashlock as H
import identity
import prices
from common import CONFIG, USDC, b32, hx
from eth_abi import decode

from bittensor.evm.addresses import ss58_to_pubkey
from chain import ALPHA, BT, GAMMA, OUTSIDE, RAO, WS, eth_call, mapped_account, twox128
from nowdus import evm_key

SCORING = {"speed_bonus": 0.5, "speed_window_s": 120, "unspent_credit": 0.25, "liquid_credit": 1.0,
           "liquid_improvement_cap": 0.0015, "cash_out_credit": "liquid", "emission_per_scored_usd": 2.0,
           **CONFIG.get("scoring", {})}
GAMMA_KINDS = ("tao_to_gamma", "alpha_to_gamma")


@functools.cache
def native():
    import bittensor as bt
    return bt.Subtensor(WS)


def tao_usd(block: int) -> int:
    """The chain's accepted TAO/USD price at a block, in USD x 1e9 per TAO."""
    return prices.tao_usd(block)


def usdc_to_rao(usdc: int, price: int) -> int:
    return usdc * RAO * RAO // (USDC * price)


def rao_to_usdc(rao: int, price: int) -> int:
    return rao * price * USDC // (RAO * RAO)


def services(netuid: int) -> list[bytes]:
    """The subnet's services (SubtensorModule.Services: Identity netuid, then Blake2_128Concat
    hotkey), read over HTTP: the SDK's query_map costs a websocket and its metadata."""
    prefix = "0x" + (twox128(b"SubtensorModule") + twox128(b"Services") + netuid.to_bytes(2, "little")).hex()
    out, start = [], None
    while True:
        keys = BT.rpc_result("state_getKeysPaged", [prefix, 1000, start]) or []
        out += [bytes.fromhex(k[-64:]) for k in keys]
        if len(keys) < 1000:
            return out
        start = keys[-1]


def spent_total(netuid: int, hotkey: bytes, block: int | None, svcs: list[bytes]) -> int:
    return sum(eth_call(GAMMA, "getGammaSpent(uint16,bytes32,bytes32)", (netuid, s, hotkey), ("uint64",), block=block)
               for s in svcs)


def spent_of_fill(netuid: int, hotkey: bytes, block: int, gamma: int, svcs: list[bytes]) -> int:
    """Gamma of this delivery spent since, oldest Gamma in the deposit first: what the deposit
    spent after the block before the delivery, minus what it held then, up to the delivery."""
    held = eth_call(GAMMA, "getGammaDeposit(uint16,bytes32)", (netuid, hotkey),
                    ("bool", "bytes32", "uint64", "bool", "uint64", "uint64"), block=block - 1)[2]
    since = spent_total(netuid, hotkey, None, svcs) - spent_total(netuid, hotkey, block - 1, svcs)
    return max(0, min(gamma, since - held))


@functools.lru_cache(maxsize=None)
def _ts(chain_name: str, block: int) -> int:
    chain = BT if chain_name == "bt" else OUTSIDE[chain_name]
    return int(chain.rpc_result("eth_getBlockByNumber", [hex(block), False])["timestamp"], 16)


def bt_block_at(ts: int) -> int:
    """The last Bittensor block at or before a timestamp. It brackets the answer around a guess at
    12 s a block, then bisects: a few reads of recent blocks, not two dozen across the whole chain
    (a public node limits reads of old blocks). Block times only grow, so the answer is the same."""
    head = BT.block_number()
    if _ts("bt", head) <= ts:
        return head
    guess = min(head, max(1, head - (_ts("bt", head) - ts) // 12))
    lo, step = max(1, guess - 32), 64
    while lo > 1 and _ts("bt", lo) > ts:
        lo, step = max(1, lo - step), step * 2
    hi, step = min(head, guess + 32), 64
    while hi < head and _ts("bt", hi) <= ts:
        hi, step = min(head, hi + step), step * 2
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _ts("bt", mid) <= ts:
            lo = mid
        else:
            hi = mid - 1
    return lo


def coin_locks(dep: dict, base_to: int | None) -> dict:
    """The HashEscrow locks on every outside chain, keyed "chain:id". `base_to` caps Base only."""
    out = {}
    for chain in dep["chains"]:
        to_block = base_to if chain == "base" else None
        locks = {}
        for lg in H.logs(dep, chain, [H.LOCKED_BASE], to_block=to_block):
            token, amount, deadline, h = decode(["address", "uint128", "uint64", "bytes32"],
                                                bytes.fromhex(lg["data"][2:]))
            sym = H.symbol_of(dep, token, chain)  # None: a coin validators do not price
            block = int(lg["blockNumber"], 16)
            try:  # the coin's price at the lock's block; a stale one leaves the trade unscored
                usd = H.usd6(sym, amount, chain, block) if sym else 0
            except prices.StalePrice:
                usd = 0
            locks[lg["topics"][1].lower()] = {
                "id": lg["topics"][1].lower(), "chain": chain, "payer": "0x" + lg["topics"][2][-40:],
                "payee": "0x" + lg["topics"][3][-40:], "token": sym, "amount": amount,
                "usd6": usd, "hashlock": hx(h),
                "block": int(lg["blockNumber"], 16), "claimed": None}
        for lg in H.logs(dep, chain, [H.CLAIMED], to_block=to_block):
            lk = locks.get(lg["topics"][1].lower())
            if lk:
                to_payee, fee = decode(["uint128", "uint128", "bytes32", "bytes32"], bytes.fromhex(lg["data"][2:]))[:2]
                lk["claimed"] = {"to_payee": to_payee, "fee": fee, "tx": lg["transactionHash"]}
        for lid, lk in locks.items():
            lk["ts"] = _ts(chain, lk["block"])
            out[f"{chain}:{lid}"] = lk
    return out


def bt_locks(dep: dict, to_block: int | None) -> dict:
    out = {}
    for lg in H.logs(dep, "bittensor", [H.LOCKED_BT], to_block=to_block):
        kind, netuid, h, amount, deadline = decode(["uint8", "uint16", "bytes32", "uint64", "uint64"],
                                                   bytes.fromhex(lg["data"][2:]))
        lid = lg["topics"][1].lower()
        full = H.bt_lock(dep, b32(lid))  # the recipient's keys; they never change
        out[lid] = {"id": lid, "locker": "0x" + lg["topics"][2][-40:], "kind": H.KINDS[kind], "netuid": netuid,
                    "hashlock": hx(h), "amount": amount, "block": int(lg["blockNumber"], 16),
                    "coldkey": full["coldkey"], "hotkey": full["hotkey"], "stake_hotkey": full["stake_hotkey"],
                    "delivered": None}
    for lg in H.logs(dep, "bittensor", [H.DELIVERED_BT], to_block=to_block):
        lk = out.get(lg["topics"][1].lower())
        if lk:
            amount, plain = decode(["uint64", "bool"], bytes.fromhex(lg["data"][2:]))
            lk["delivered"] = {"amount": amount, "plain": plain, "block": int(lg["blockNumber"], 16),
                               "tx": lg["transactionHash"]}
    for lk in out.values():
        lk["ts"] = _ts("bt", lk["block"])
    return out


def pair(base: dict, bt: dict, fillers: dict[str, str]) -> tuple[list, list]:
    """Completed pairs (outside-chain lock claimed, Bittensor lock delivered, same hash), and the rest.
    When a pair fits both a pay-in and a cash-out (a seller using one address on both chains,
    say), the side that is a registered filler decides; failing that, whoever locked first."""
    by_hash: dict[str, dict] = {}
    for lk in base.values():
        by_hash.setdefault(lk["hashlock"], {"base": [], "bt": []})["base"].append(lk)
    for lk in bt.values():
        by_hash.setdefault(lk["hashlock"], {"base": [], "bt": []})["bt"].append(lk)
    pairs, rest = [], []
    for h, g in by_hash.items():
        used = set()
        for b in g["base"]:
            if not b["claimed"] or not b["token"]:
                rest.append({"hashlock": h, "usd": b["usd6"] / USDC, "status": f"{b['chain']} lock not claimed "
                             "(refunded or open)" if b["token"] else f"a coin validators do not price ({b['chain']})"})
                continue
            mirror = mapped_account(b["payer"])
            found = None
            for t in g["bt"]:
                if t["id"] in used or not t["delivered"]:
                    continue
                pay_in = b["payee"].lower() == t["locker"].lower()
                cash_out = t["kind"] in ("alpha", "tao") and t["coldkey"] == mirror
                if pay_in and cash_out:
                    as_pay_in, as_cash_out = t["locker"].lower() in fillers, b["payer"].lower() in fillers
                    if as_pay_in != as_cash_out:
                        pay_in, cash_out = as_pay_in, as_cash_out
                    else:  # whoever locked first is the customer
                        pay_in = (b["ts"], 0) <= (t["ts"], 1)
                        cash_out = not pay_in
                if pay_in or cash_out:
                    found = (t, "pay_in" if pay_in else "cash_out")
                    break
            if not found:
                rest.append({"hashlock": h, "usd": b["usd6"] / USDC,
                             "status": "claimed, but no delivered Bittensor lock under the hash from its filler"})
                continue
            used.add(found[0]["id"])
            pairs.append({"hashlock": h, "base": b, "bt": found[0], "kind": found[1]})
    return pairs, rest


def miner_registry(coins: dict, bts: dict, miners: dict[bytes, int]) -> dict[str, str]:
    """Every address in the locks whose mapped account is a miner's coldkey -> "uid N"."""
    addrs = {a for lk in coins.values() for a in (lk["payer"], lk["payee"])} | {lk["locker"] for lk in bts.values()}
    out = {}
    for a in addrs:
        uid = miners.get(mapped_account(a))
        if uid is not None:
            out[a.lower()] = f"uid {uid}"
    return out


def score(fillers: dict[str, str] | None = None, base_to: int | None = None, bt_to: int | None = None,
          scoring: dict | None = None, bt_from: int | None = None) -> dict:
    """`fillers`: registered filler EVM address (lowercase) -> name; None: every miner of our subnet.
    Only trades whose Bittensor lock is in blocks [bt_from, bt_to] are scored. `scoring` overrides
    SCORING."""
    sc = {**SCORING, **(scoring or {})}
    dep = H.deployment()
    fee_bps = {c: OUTSIDE[c].call(H.escrow(dep, c), "feeBps()", (), ("uint16",)) for c in dep["chains"]}
    check_liquid(sc, fee_bps)
    coins, bts = coin_locks(dep, base_to), bt_locks(dep, bt_to)
    miners = identity.miners()
    if fillers is None:
        fillers = miner_registry(coins, bts, miners)
    pairs, rest = pair(coins, bts, fillers)
    if bt_from is not None:
        pairs = [p for p in pairs if p["bt"]["block"] >= bt_from]
    svcs: dict[int, list] = {}
    fills = []
    for p in pairs:
        b, t = p["base"], p["bt"]
        netuid, d = t["netuid"], t["delivered"]
        if p["kind"] == "pay_in":
            filler, ref_block = t["locker"].lower(), bt_block_at(b["ts"])
            secs = t["ts"] - b["ts"]
        else:
            filler, ref_block = b["payer"].lower(), t["block"]
            secs = b["ts"] - t["ts"]
        price = tao_usd(ref_block)
        rao = usdc_to_rao(b["usd6"], price)
        row = {"hashlock": p["hashlock"], "kind": p["kind"], "lock_kind": t["kind"], "netuid": netuid,
               "chain": b["chain"], "token": b["token"], "usd": b["usd6"] / USDC, "filler": filler, "filler_name": fillers.get(filler),
               "ref_block": ref_block, "tao_usd": price / RAO, "delivery_block": d["block"], "plain": d["plain"],
               "claim_tx": b["claimed"]["tx"], "delivery_tx": d["tx"], "bt_lock_block": t["block"]}
        if p["kind"] == "cash_out":
            sold_tao = t["kind"] == "tao"
            ref_rao = t["amount"] if sold_tao else eth_call(ALPHA, "simSwapAlphaForTao(uint16,uint64)",
                                                            (netuid, t["amount"]), ("uint256",), block=ref_block)
            got = H.usd6(b["token"], b["claimed"]["to_payee"], b["chain"], b["block"]) if b["usd6"] else 0
            ref = rao_to_usdc(ref_rao, price)
            if sc["cash_out_credit"] == "liquid":  # the pool after the fee the seller pays
                ref = ref * (10_000 - fee_bps[b["chain"]]) // 10_000
                row["liquid"] = True
            row.update(seller_usd=got / USDC, pool_usd=ref / USDC, credit_basis="cash-out lot",
                       **({"tao": t["amount"] / RAO, "alpha_received": 0} if sold_tao else
                          {"alpha": t["amount"] / RAO, "alpha_received": d["amount"] / RAO,
                           "stake_hotkey": hx(t["stake_hotkey"])}))
            credit = None  # set from the filler's later alpha_to_gamma pay-ins
        elif t["kind"] in GAMMA_KINDS and not d["plain"]:
            ref = eth_call(GAMMA, "simMintGamma(uint16,uint64)", (netuid, rao), ("uint64", "uint64", "uint64"),
                           block=ref_block)[2]
            got = d["amount"]
            svcs.setdefault(netuid, services(netuid))
            spent = spent_of_fill(netuid, t["hotkey"], d["block"], got, svcs[netuid])
            share = spent / got if got else 0.0
            credit = sc["unspent_credit"] + (1 - sc["unspent_credit"]) * share
            row.update(gamma=got / RAO, pool_gamma=ref / RAO, gamma_spent=spent / RAO, spent_share=round(share, 4),
                       deposit_hotkey=hx(t["hotkey"]), credit_basis="Gamma spent")
            if t["kind"] == "alpha_to_gamma":
                row.update(alpha_burned=t["amount"], stake_hotkey=hx(t["stake_hotkey"]))
        else:  # liquid: the pool for the customer's money after the fee
            net = usdc_to_rao(b["usd6"] * (10_000 - fee_bps[b["chain"]]) // 10_000, price)
            tao_out = t["kind"] == "tao" or (d["plain"] and t["kind"] == "tao_to_gamma")
            if tao_out:
                got, ref = d["amount"], net
                row["tao"] = got / RAO
            else:
                got = d["amount"]
                ref = eth_call(ALPHA, "simSwapTaoForAlpha(uint16,uint64)", (netuid, net), ("uint256",), block=ref_block)
                row["alpha"] = got / RAO
            row.update(pool_out=ref / RAO, liquid=True, credit_basis="liquid (tokens the customer can sell)")
            credit = sc["liquid_credit"]
        due = b["amount"] * fee_bps[b["chain"]] // 10_000
        fee_paid = due > 0 and b["claimed"]["fee"] == due
        improvement = got / ref - 1 if ref else 0.0
        counted = max(improvement, 0.0)
        if row.get("liquid"):
            counted = min(counted, sc["liquid_improvement_cap"])
        speed = 1 + sc["speed_bonus"] * max(0.0, 1 - secs / sc["speed_window_s"])
        row.update(improvement_pct=round(improvement * 100, 4), counted_pct=round(counted * 100, 4),
                   seconds=secs, speed=round(speed, 4),
                   fee_paid=fee_paid, fee_usd=(H.usd6(b["token"], b["claimed"]["fee"], b["chain"], b["block"]) if b["usd6"] else 0) / USDC, credit=credit,
                   raw=b["usd6"] / USDC * counted * speed if fee_paid else 0.0)
        fills.append(row)
    fills.sort(key=lambda f: f["bt_lock_block"])
    anchor_cash_outs(fills, sc["cash_out_credit"], sc["liquid_credit"])
    by_filler: dict[str, dict] = {}
    for f in fills:
        f["score"] = f["raw"] * f["credit"]
        if f["filler_name"]:
            e = by_filler.setdefault(f["filler"], {"name": f["filler_name"], "fills": 0, "usd": 0.0, "score": 0.0})
            e["fills"] += 1
            e["usd"] += f["usd"]
            e["score"] += f["score"]
    total = sum(e["score"] for e in by_filler.values())
    for addr, e in by_filler.items():
        e["weight"] = e["score"] / total if total else 0.0
        e["uid"] = miners.get(mapped_account(addr))  # weights go to the miner UID whose coldkey is the filler's EVM key
    return {"scoring": sc, "fee_bps": fee_bps, "chains_to": {"base": base_to, "bittensor": bt_to}, "bt_from": bt_from,
            "fills": fills, "not_scored": rest, "weights": by_filler}


def check_liquid(sc: dict, fee_bps: dict[str, int]) -> None:
    """Refuses settings under which a liquid trade could earn as much emission as the fee it
    pays: a filler trading with itself would then profit."""
    fees = [f for f in fee_bps.values() if f > 0]
    most = sc["emission_per_scored_usd"] * (1 + sc["speed_bonus"]) * sc["liquid_improvement_cap"] * sc["liquid_credit"]
    if fees and most >= min(fees) / 10_000:
        raise ValueError(f"unsafe scoring: a liquid trade could earn {most:.3%} of its size in emission, not less "
                         f"than the {min(fees) / 100:.2f}% fee, so trading with oneself would pay")


def anchor_cash_outs(fills: list, mode: str, liquid_credit: float = 1.0) -> None:
    """Each cash-out's anchored share: the share of its alpha that the same filler later burned
    into Gamma (alpha_to_gamma pay-ins on the same subnet and hotkey, oldest alpha first),
    weighted by the share of that Gamma spent at a service. It is the cash-out's credit in mode
    "anchored"; in mode "liquid" the credit is liquid_credit (its improvement capped); in mode
    "none" it is 0."""
    lots: dict[tuple, list] = {}
    for f in fills:  # in Bittensor block order
        key = (f["filler"], f["netuid"], f.get("stake_hotkey"))
        if f["kind"] == "cash_out":
            f["anchored_alpha"] = 0.0
            lots.setdefault(key, []).append([f, f["alpha_received"]])
        elif f["lock_kind"] == "alpha_to_gamma" and f["kind"] == "pay_in" and not f["plain"]:
            need = f["alpha_burned"] / RAO
            for lot in lots.get(key, []):
                if need <= 0:
                    break
                take = min(lot[1], need)
                lot[1] -= take
                need -= take
                lot[0]["anchored_alpha"] += take * f["spent_share"]
    for f in fills:
        if f["kind"] == "cash_out":
            f["anchored_share"] = min(1.0, f["anchored_alpha"] / f["alpha_received"]) if f["alpha_received"] else 0.0
            f["credit"] = f["anchored_share"] if mode == "anchored" else liquid_credit if mode == "liquid" else 0.0


def registry(names: list[str]) -> dict[str, str]:
    return {evm_key(n).address.lower(): n for n in names}


def show(r: dict) -> None:
    print(f"{'filler':10} {'kind':8} {'lock':15} {'chain':8} {'net':>3} {'USD':>8} {'improv%':>8} {'secs':>5} {'speed':>5} "
          f"{'credit':>6} {'score':>8}")
    for f in r["fills"]:
        who = f["filler_name"] or f"({f['filler'][:8]})"
        print(f"{who:10} {f['kind']:8} {f['lock_kind']:15} {f['chain']:8} {f['netuid']:3} {f['usd']:8.2f} {f['improvement_pct']:+8.3f} "
              f"{f['seconds']:5} {f['speed']:5.2f} {f['credit']:6.2f} {f['score']:8.4f}")
    for o in r["not_scored"]:
        print(f"not scored: {o['hashlock'][:12]}… {o['usd']:.2f} USD: {o['status']}")
    print("weights: " + (", ".join(f"{e['name']} (UID {e.get('uid')}) {e['weight']:.4f} (score {e['score']:.4f}, "
                                    f"{e['fills']} fills, {e['usd']:.2f} USD)" for e in r["weights"].values()) or "none"))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--filler", action="append", help="local filler key name (default: every miner of our subnet)")
    ap.add_argument("--bt-from", type=int)
    ap.add_argument("--base-to", type=int)
    ap.add_argument("--bt-to", type=int)
    ap.add_argument("--out", type=Path)
    a = ap.parse_args()
    r = score(registry(a.filler) if a.filler else None, a.base_to, a.bt_to, bt_from=a.bt_from)
    show(r)
    if a.out:
        a.out.write_text(json.dumps(r, indent=1, default=hx))
    return 0


if __name__ == "__main__":
    sys.exit(main())
