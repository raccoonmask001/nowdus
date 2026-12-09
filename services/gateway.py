"""Gateway: takes orders, collects filler quotes, picks the best one, and matches buyers
with resting sellers on the same subnet.

Orders
  pay_in   a buyer pays USDC (on Base) for Gamma of a subnet, delivered to (coldkey, hotkey).
  cash_out a seller sells alpha (on the Bittensor chain) for USDC paid to an address on Base.

Lifecycle: open (quotes for quote_window_s) -> awarded -> locked (USDC in the Base escrow,
checked on-chain) -> delivered -> settled (claim checked on-chain) | refunded.
An award that is not locked within lock_window_s expires.
A cash_out whose best quote is below the seller's limit rests ("resting") until a pay_in on
its subnet matches it. Sellers who deliver from an EVM key (needed for a match) only rest.

Who locks: for pay_in the buyer locks for the winner (a filler, or the matched seller);
for cash_out the winning filler locks for the seller. The payee claims after delivery.
The gateway holds no funds and signs nothing; it only checks what is on-chain.
"""

from __future__ import annotations

import json
import secrets
import threading
import time

from common import CONFIG, ROOT, JsonServer, addr32, b32, deployment, hx, log, terms_hash
from eth_utils import keccak, to_checksum_address

from nowdus import BASE, BT, sim_mint_gamma_with_stake

NAME = "gateway"
STATE_FILE = ROOT / "runs" / "gateway-orders.json"
LOCK_OUT = ("address", "uint64", "bool", "address", "uint128", "bytes32")
CLAIMED = "0x" + keccak(text="Claimed(bytes32,address,uint128,uint128)").hex()
REFUNDED = "0x" + keccak(text="Refunded(bytes32,address,uint128)").hex()
FEE_BPS = CONFIG["escrow"]["fee_bps"]
MIN_DEADLINE_S = CONFIG["escrow"]["deadline_s"] // 2  # a lock must leave the payee this long to deliver
LOCK_WINDOW_S = CONFIG["gateway"].get("lock_window_s", 60)
MATCH_TOLERANCE_BPS = 50  # the burned Gamma may come in this much below the quote at delivery

dep = deployment()
orders: dict[str, dict] = {}
mu = threading.RLock()


def save() -> None:
    STATE_FILE.write_text(json.dumps(orders, indent=1))


def set_status(o: dict, status: str, **info) -> None:
    o["status"] = status
    o["history"].append({"t": time.time(), "status": status, **info})
    log(NAME, f"{o['kind']} {o['id']} -> {status} {json.dumps(info) if info else ''}")


def escrow_lock(eid: str) -> dict:
    payer, deadline, settled, payee, amount, th = BASE.call(dep["escrow"], "locks(bytes32)", (b32(eid),), LOCK_OUT)
    return {"payer": payer, "deadline": deadline, "settled": settled, "payee": payee, "amount": amount,
            "terms": hx(th)}


def base_now() -> int:
    return int(BASE.rpc_result("eth_getBlockByNumber", ["latest", False])["timestamp"], 16)


# ---------- HTTP ----------

def create(_m, b: dict):
    kind = b.get("kind")
    oid = secrets.token_hex(8)
    o = {"id": oid, "kind": kind, "netuid": int(b["netuid"]), "created": time.time(), "status": "open",
         "quotes": [], "award": None, "history": [], "escrow_id": hx(keccak(text=f"nowdus:{oid}"))}
    if kind == "pay_in":
        o.update(usdc=int(b["usdc"]), coldkey=b["coldkey"], hotkey=b["hotkey"],
                 buyer=to_checksum_address(b["buyer"]), min_gamma=int(b.get("min_gamma", 0)))
    elif kind == "cash_out":
        o.update(alpha=int(b["alpha"]), remaining_alpha=int(b["alpha"]), stake_hotkey=b["stake_hotkey"],
                 payout=to_checksum_address(b["payout"]), min_usdc=int(b.get("min_usdc", 0)),
                 deliver_from=b.get("deliver_from", "native"), matches=[])
        if o["deliver_from"] == "native":
            o["seller_coldkey"] = b["seller_coldkey"]
        elif o["deliver_from"] == "evm":
            o["seller_evm"] = to_checksum_address(b["seller_evm"])
        else:
            return 400, {"error": "deliver_from must be native or evm"}
    else:
        return 400, {"error": "kind must be pay_in or cash_out"}
    with mu:
        orders[oid] = o
        set_status(o, "open")
        save()
    return 200, o


def list_orders(_m, _b):
    with mu:
        return 200, {"orders": list(orders.values())}


def get_order(m, _b):
    with mu:
        o = orders.get(m.group(1))
    return (200, o) if o else (404, {"error": "no such order"})


def quote(m, b: dict):
    with mu:
        o = orders.get(m.group(1))
        if not o or o["status"] != "open":
            return 409, {"error": "order not open for quotes"}
        q = {"filler": b["filler"], "payee": to_checksum_address(b["payee"]), "t": time.time()}
        if o["kind"] == "pay_in":
            q.update(gamma_out=int(b["gamma_out"]), deliverer=to_checksum_address(b["deliverer"]))
        else:
            q.update(usdc_out=int(b["usdc_out"]), deliver_to=b["deliver_to"])
        o["quotes"] = [x for x in o["quotes"] if x["filler"] != q["filler"]] + [q]
        save()
    return 200, {"ok": True}


def locked(m, b: dict):
    """A participant reports the escrow lock; the gateway checks it on Base."""
    with mu:
        o = orders.get(m.group(1))
        if not o or o["status"] != "awarded":
            return 409, {"error": "order not awaiting a lock"}
        a = o["award"]
        lk = escrow_lock(o["escrow_id"])
        problems = [what for bad, what in (
            (lk["payer"].lower() != a["payer"].lower(), "payer"),
            (lk["payee"].lower() != a["payee"].lower(), "payee"),
            (lk["amount"] != a["usdc"], "amount"),
            (lk["terms"] != hx(terms_hash(a["terms"])), "terms"),
            (lk["settled"], "already settled"),
            (lk["deadline"] < base_now() + MIN_DEADLINE_S, "deadline too short"),
        ) if bad]
        if problems:
            return 409, {"error": f"escrow lock does not match the award: {', '.join(problems)}", "lock": lk}
        o["lock"] = lk
        set_status(o, "locked", deadline=lk["deadline"], tx=b.get("tx"))
        save()
    return 200, o


def cancel(m, _b):
    """Withdraw an order that is still open or resting. Matches already awarded go on.
    (No authentication in the prototype: in production the order's owner signs this.)"""
    with mu:
        o = orders.get(m.group(1))
        if not o or o["status"] not in ("open", "resting"):
            return 409, {"error": "only open or resting orders can be cancelled"}
        set_status(o, "cancelled", remaining_alpha=o.get("remaining_alpha"))
        save()
    return 200, o


def delivered(m, b: dict):
    with mu:
        o = orders.get(m.group(1))
        if not o or o["status"] != "locked":
            return 409, {"error": "order not locked"}
        set_status(o, "delivered", evidence=b.get("evidence"))
        save()
    return 200, o


def settled(m, b: dict):
    """A participant reports the claim or refund transaction; the gateway checks it on Base."""
    with mu:
        o = orders.get(m.group(1))
        if not o or o["status"] not in ("locked", "delivered"):
            return 409, {"error": "order not locked"}
        rc = BASE.receipt(b["tx"])
        topics = [lg["topics"][0] for lg in rc["logs"] if lg["address"].lower() == dep["escrow"].lower()
                  and lg["topics"][1] == o["escrow_id"]] if rc and rc["status_ok"] else []
        if CLAIMED in topics:
            set_status(o, "settled", tx=b["tx"])
        elif REFUNDED in topics:
            set_status(o, "refunded", tx=b["tx"])
        else:
            return 409, {"error": "transaction did not claim or refund this order's lock"}
        if o["kind"] == "pay_in" and o["award"].get("match"):
            co = orders[o["award"]["match"]["cash_out"]]
            for mt in co["matches"]:
                if mt["pay_in"] == o["id"]:
                    mt["status"] = o["status"]
                    if o["status"] == "refunded":
                        co["remaining_alpha"] += mt["alpha"]
        save()
    return 200, o


# ---------- auction and matching ----------

def match_candidate(o: dict) -> dict | None:
    """The best resting seller on the subnet: the seller burns alpha into the buyer's deposit
    (no pool trade) and is paid the buyer's USDC minus the fee, at the seller's limit price."""
    best = None
    to_seller = o["usdc"] * (10_000 - FEE_BPS) // 10_000
    for co in orders.values():
        if co["kind"] != "cash_out" or co["status"] != "resting" or co["netuid"] != o["netuid"]:
            continue
        if co["deliver_from"] != "evm" or not co["min_usdc"]:
            continue
        alpha = -(-to_seller * co["alpha"] // co["min_usdc"])  # the seller's limit price, rounded for the seller
        if alpha > co["remaining_alpha"]:
            continue
        sim = sim_mint_gamma_with_stake(o["netuid"], alpha)
        if not sim:
            continue
        gamma_out = sim[2] * (10_000 - MATCH_TOLERANCE_BPS) // 10_000
        if not best or gamma_out > best["gamma_out"]:
            best = {"cash_out": co["id"], "alpha": alpha, "gamma_quote": sim[2], "gamma_out": gamma_out,
                    "payee": co["payout"], "seller_evm": co["seller_evm"], "stake_hotkey": co["stake_hotkey"]}
    return best


def award_pay_in(o: dict) -> None:
    fillers = sorted(o["quotes"], key=lambda q: -q["gamma_out"])
    best_filler = fillers[0] if fillers else None
    m = match_candidate(o)
    use_match = bool(m) and (not best_filler or m["gamma_out"] >= best_filler["gamma_out"])
    if use_match:
        winner = {"by": f"match:{m['cash_out']}", "payee": m["payee"], "gamma_out": m["gamma_out"], "match": m}
        kind, deliverer = "gamma_burn", m["seller_evm"]
    elif best_filler:
        winner = {"by": best_filler["filler"], "payee": best_filler["payee"], "gamma_out": best_filler["gamma_out"]}
        kind, deliverer = "gamma", best_filler["deliverer"]
    else:
        set_status(o, "unfilled", reason="no quotes")
        return
    if winner["gamma_out"] < o["min_gamma"]:
        set_status(o, "unfilled", reason="no quote reached min_gamma")
        return
    winner.update(payer=o["buyer"], usdc=o["usdc"], awarded_at=time.time(),
                  best_filler_gamma=best_filler["gamma_out"] if best_filler else None,
                  match_gamma=m["gamma_out"] if m else None,
                  terms={"kind": kind, "netuid": o["netuid"], "a": o["coldkey"], "b": o["hotkey"],
                         "c": addr32(deliverer), "amount": winner["gamma_out"], "after": BT.block_number()})
    o["award"] = winner
    if use_match:
        co = orders[m["cash_out"]]
        co["remaining_alpha"] -= m["alpha"]
        co["matches"].append({"pay_in": o["id"], "alpha": m["alpha"], "min_gamma": m["gamma_out"],
                              "coldkey": o["coldkey"], "hotkey": o["hotkey"], "escrow_id": o["escrow_id"],
                              "usdc": o["usdc"], "status": "awarded"})
    set_status(o, "awarded", by=winner["by"], gamma_out=winner["gamma_out"],
               best_filler_gamma=winner["best_filler_gamma"], match_gamma=winner["match_gamma"])


def award_cash_out(o: dict) -> None:
    fillers = sorted(o["quotes"], key=lambda q: -q["usdc_out"])
    best = fillers[0] if fillers else None
    if o["deliver_from"] == "evm" or not best or best["usdc_out"] < o["min_usdc"]:
        set_status(o, "resting", best_filler_usdc=best["usdc_out"] if best else None)
        return
    o["award"] = {"by": best["filler"], "payer": best["payee"], "payee": o["payout"], "usdc": best["usdc_out"],
                  "awarded_at": time.time(),
                  "terms": {"kind": "alpha", "netuid": o["netuid"], "a": best["deliver_to"], "b": o["stake_hotkey"],
                            "c": o["seller_coldkey"], "amount": o["alpha"], "after": BT.block_number()}}
    set_status(o, "awarded", by=best["filler"], usdc_out=best["usdc_out"])


def expire(o: dict) -> None:
    set_status(o, "expired", reason="not locked in time")
    m = o["award"].get("match")
    if m:
        co = orders[m["cash_out"]]
        co["remaining_alpha"] += m["alpha"]
        for mt in co["matches"]:
            if mt["pay_in"] == o["id"]:
                mt["status"] = "expired"


def auction_loop() -> None:
    window = CONFIG["gateway"]["quote_window_s"]
    while True:
        time.sleep(0.2)
        try:
            with mu:
                changed = False
                for o in list(orders.values()):
                    if o["status"] == "open" and time.time() >= o["created"] + window:
                        (award_pay_in if o["kind"] == "pay_in" else award_cash_out)(o)
                        changed = True
                    elif o["status"] == "awarded" and time.time() > o["award"]["awarded_at"] + LOCK_WINDOW_S:
                        expire(o)
                        changed = True
                if changed:
                    save()
        except Exception as e:  # keep the auction running
            log(NAME, f"auction error: {e!r}")


if __name__ == "__main__":
    g = CONFIG["gateway"]
    threading.Thread(target=auction_loop, daemon=True).start()
    log(NAME, f"fee policy: {CONFIG['fee_policy']} (fees collected in USDC to the treasury {dep['treasury']})")
    JsonServer(NAME, g["host"], g["port"], {
        ("POST", "/orders"): create,
        ("GET", "/orders"): list_orders,
        ("GET", r"/orders/(\w+)"): get_order,
        ("POST", r"/orders/(\w+)/quote"): quote,
        ("POST", r"/orders/(\w+)/locked"): locked,
        ("POST", r"/orders/(\w+)/cancel"): cancel,
        ("POST", r"/orders/(\w+)/delivered"): delivered,
        ("POST", r"/orders/(\w+)/settled"): settled,
    }).serve()
