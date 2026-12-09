"""Step 4: validator scoring. Off-chain only: no weights are set on-chain.

Reads both chains and scores every completed fill (an escrow lock that was claimed):

  size         USD of the order: the USDC locked in the escrow.
  improvement  what the customer got against what the subnet's pool would have given at the block
               the order was awarded (`after` in the terms, so it is bound to the escrow lock), at
               the chain's TAO/USD price at that block. The price is fixed at the award; the
               delivery comes later, and in a cash-out the seller decides when.
               pay-in:   Gamma delivered vs Gamma from paying the same USD as TAO (simMintGamma).
               cash-out: USDC the seller received vs USD of the TAO the pool pays for the alpha.
  seconds      order created (the gateway's record) to the delivery block's timestamp.
  fee paid     the claim sent the escrow fee to the treasury.
  spent        pay-in only: the share of the delivered Gamma later spent at a service. Spends from
               a deposit use its oldest Gamma first.

  score  = size x max(improvement, 0) x speed x spent_credit, and 0 if the fee was not paid
  speed  = 1 + speed_bonus x max(0, 1 - seconds / speed_window_s)
  spent_credit = unspent_credit + (1 - unspent_credit) x spent share  (cash-out: 1)
  weight = a filler's score / the sum of all fillers' scores

A match fill (a seller's alpha burned into a buyer's Gamma) has no filler; it is listed but gets
no weight. Deliveries are re-checked with the validator's own checks before they are scored.

Usage: score.py [--run DIR] [--base-from N] [--base-to N] [--out FILE]
  DIR holds gateway-orders.json and validator-attestations.jsonl (default: runs/, the live files).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services"))

from common import CONFIG, ROOT, USDC, b32, deployment, hx, terms_hash  # noqa: E402
from eth_abi import decode  # noqa: E402
from eth_utils import keccak  # noqa: E402

from bittensor.evm.addresses import ss58_to_pubkey  # noqa: E402
from nowdus import ALPHA, BASE, GAMMA, RAO, eth_call  # noqa: E402
import validator  # noqa: E402
from validator import Refused, check_alpha, check_gamma, native  # noqa: E402

SCORING = {"speed_bonus": 0.5, "speed_window_s": 120, "unspent_credit": 0.25, **CONFIG.get("scoring", {})}
LOCKED = "0x" + keccak(text="Locked(bytes32,address,address,uint128,uint64,bytes32)").hex()
CLAIMED = "0x" + keccak(text="Claimed(bytes32,address,uint128,uint128)").hex()
REFUNDED = "0x" + keccak(text="Refunded(bytes32,address,uint128)").hex()
TRANSFER = "0x" + keccak(text="Transfer(address,address,uint256)").hex()


def addr(topic: str) -> str:
    return "0x" + topic[-40:]


def tao_usd(block: int) -> int:
    """The chain's accepted TAO/USD price at a block, in USD x 1e9 per TAO."""
    return int(native().query(("SubtensorModule", "TaoUsdPrice"), None, block=block)["accepted"])


def usdc_to_rao(usdc: int, price: int) -> int:
    return usdc * RAO * RAO // (USDC * price)


def rao_to_usdc(rao: int, price: int) -> int:
    return rao * price * USDC // (RAO * RAO)


def services(netuid: int) -> list[bytes]:
    return [b32(ss58_to_pubkey(str(k))) for k, _ in native().query_map(("SubtensorModule", "Services"), [netuid])]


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


def load_records(run: Path) -> tuple[dict, dict]:
    orders = {}
    f = run / "gateway-orders.json"
    if f.exists():
        for o in json.loads(f.read_text()).values():
            orders[o["escrow_id"].lower()] = o
    attests: dict[str, list] = {}
    f = run / "validator-attestations.jsonl"
    if f.exists():
        for line in f.read_text().splitlines():
            r = json.loads(line)
            attests.setdefault(r["escrow_id"].lower(), []).append(r)
    return orders, attests


def score(run: Path = ROOT / "runs", base_from: int = 0, base_to: int | None = None) -> dict:
    dep = deployment()
    validator.dep = dep  # the checks read the contract addresses of this deployment
    netuid = dep["netuid"]
    fee_bps = BASE.call(dep["escrow"], "feeBps()", (), ("uint16",))
    orders, attests = load_records(run)
    to = hex(base_to) if base_to is not None else "latest"
    logs = BASE.rpc_result("eth_getLogs", [{"address": dep["escrow"], "fromBlock": hex(base_from), "toBlock": to,
                                            "topics": [[LOCKED, CLAIMED, REFUNDED]]}])
    locks, ends = {}, {}
    for lg in logs:
        eid = lg["topics"][1].lower()
        if lg["topics"][0] == LOCKED:
            amount, _deadline, th = decode(["uint128", "uint64", "bytes32"], bytes.fromhex(lg["data"][2:]))
            locks[eid] = {"payer": addr(lg["topics"][2]), "payee": addr(lg["topics"][3]), "amount": amount,
                          "terms_hash": th}
        else:
            ends[eid] = lg
    svcs = services(netuid)
    fills, other = [], []
    for eid, lk in locks.items():
        end = ends.get(eid)
        order = orders.get(eid)
        row = {"escrow_id": eid, "order": order["id"] if order else None, "usd": lk["amount"] / USDC}
        if not end or end["topics"][0] != CLAIMED:
            other.append({**row, "status": "refunded" if end else "open"})
            continue
        to_payee, fee = decode(["uint128", "uint128"], bytes.fromhex(end["data"][2:]))
        rc = BASE.receipt(end["transactionHash"])
        fee_due = lk["amount"] * fee_bps // 10_000
        fee_paid = fee_due > 0 and any(
            lg["address"].lower() == dep["usdc"].lower() and lg["topics"][0] == TRANSFER
            and addr(lg["topics"][1]) == dep["escrow"].lower() and addr(lg["topics"][2]) == dep["treasury"].lower()
            and int(lg["data"], 16) == fee_due for lg in rc["logs"])
        rec = next((r for r in reversed(attests.get(eid, [])) if terms_hash(r["terms"]) == lk["terms_hash"]), None)
        if rec is None:
            other.append({**row, "status": "claimed, but no attestation record with these terms"})
            continue
        t = rec["terms"]
        try:
            d = check_gamma(t, rec["evidence"]) if t["kind"] in ("gamma", "gamma_burn") else check_alpha(t, rec["evidence"])
        except Refused as e:
            other.append({**row, "status": f"claimed, but the delivery does not check out: {e}"})
            continue
        b = d["block"]
        ref_block = int(t["after"])
        price = tao_usd(ref_block)
        by = (order or {}).get("award", {}).get("by")
        is_match = t["kind"] == "gamma_burn" or (by or "").startswith("match:")
        if t["kind"] in ("gamma", "gamma_burn"):
            ref = eth_call(GAMMA, "simMintGamma(uint16,uint64)", (netuid, usdc_to_rao(lk["amount"], price)),
                           ("uint64", "uint64", "uint64"), block=ref_block)[2]
            got = d["gamma"]
            spent = spent_of_fill(netuid, b32(t["b"]), b, got, svcs)
            share = spent / got
            credit = SCORING["unspent_credit"] + (1 - SCORING["unspent_credit"]) * share
            filler = lk["payee"]
            extra = {"gamma": got / RAO, "pool_gamma": ref / RAO, "gamma_spent": spent / RAO,
                     "deposit_hotkey": t["b"], "delivery": rec["evidence"]["evm_tx"]}
        else:
            alpha = d["alpha"]
            ref_rao = eth_call(ALPHA, "simSwapAlphaForTao(uint16,uint64)", (netuid, alpha), ("uint256",),
                               block=ref_block)
            ref, got = rao_to_usdc(ref_rao, price), to_payee
            share, credit = None, 1.0
            filler = lk["payer"]
            extra = {"alpha": alpha / RAO, "seller_usdc": got / USDC, "pool_usdc": ref / USDC,
                     "delivery": f"{rec['evidence']['block_hash']}:{rec['evidence']['extrinsic_idx']}"}
        improvement = got / ref - 1
        secs = d["timestamp"] - order["created"] if order and d.get("timestamp") else None
        speed = 1 + SCORING["speed_bonus"] * max(0.0, 1 - secs / SCORING["speed_window_s"]) if secs is not None else 1.0
        size = lk["amount"] / USDC
        s = size * max(improvement, 0.0) * speed * credit if fee_paid else 0.0
        fills.append({**row, "kind": "pay_in" if t["kind"] != "alpha" else "cash_out", "match": is_match,
                      "filler": None if is_match else filler, "filler_name": None if is_match else by,
                      "bittensor_block": b, "award_block": ref_block, "tao_usd": price / RAO,
                      "improvement_pct": round(improvement * 100, 4),
                      "seconds": round(secs, 1) if secs is not None else None, "speed": round(speed, 4),
                      "fee_paid": fee_paid, "fee_usdc": fee / USDC, "to_payee_usdc": to_payee / USDC,
                      "spent_share": round(share, 4) if share is not None else None, "spent_credit": round(credit, 4),
                      "score": s, "claim_tx": end["transactionHash"], **extra})
    fills.sort(key=lambda f: f["bittensor_block"])
    by_filler: dict[str, dict] = {}
    for f in fills:
        if f["filler"]:
            e = by_filler.setdefault(f["filler"], {"name": f["filler_name"], "fills": 0, "usd": 0.0, "score": 0.0})
            e["fills"] += 1
            e["usd"] += f["usd"]
            e["score"] += f["score"]
    total = sum(e["score"] for e in by_filler.values())
    for e in by_filler.values():
        e["weight"] = e["score"] / total if total else 0.0
    return {"scoring": SCORING, "fee_bps": fee_bps, "netuid": netuid, "base_blocks": [base_from, base_to],
            "fills": fills, "not_scored": other, "weights": by_filler}


def show(r: dict) -> None:
    print(f"{'filler':10} {'kind':8} {'USD':>8} {'improv%':>8} {'secs':>5} {'speed':>5} {'fee':>3} "
          f"{'spent':>6} {'credit':>6} {'score':>8}")
    for f in r["fills"]:
        who = "match" if f["match"] else (f["filler_name"] or f["filler"][:10])
        spent = "" if f["spent_share"] is None else f"{f['spent_share'] * 100:.0f}%"
        print(f"{who:10} {f['kind']:8} {f['usd']:8.2f} {f['improvement_pct']:+8.3f} {f['seconds'] or 0:5.1f} "
              f"{f['speed']:5.2f} {'yes' if f['fee_paid'] else 'NO':>3} {spent:>6} {f['spent_credit']:6.2f} "
              f"{f['score']:8.4f}")
    for o in r["not_scored"]:
        print(f"not scored: {o['escrow_id'][:12]}… {o['usd']:.2f} USD: {o['status']}")
    print("weights: " + (", ".join(f"{e['name'] or a[:10]} {e['weight']:.4f} (score {e['score']:.4f}, "
                                    f"{e['fills']} fills, {e['usd']:.2f} USD)" for a, e in r["weights"].items())
                         or "none"))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--run", type=Path, default=ROOT / "runs")
    ap.add_argument("--base-from", type=int, default=0)
    ap.add_argument("--base-to", type=int)
    ap.add_argument("--out", type=Path)
    a = ap.parse_args()
    r = score(a.run, a.base_from, a.base_to)
    show(r)
    if a.out:
        a.out.write_text(json.dumps(r, indent=1, default=hx))
    return 0


if __name__ == "__main__":
    sys.exit(main())
