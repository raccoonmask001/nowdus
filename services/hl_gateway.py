"""Gateway for hash-lock settlement: takes orders, collects filler quotes, picks the best one,
and matches buyers with resting sellers on the same subnet. Works for every subnet.

It holds no funds, signs nothing and has no key: it reads both chains to follow each trade.
The money moves only through the parties' own hash locks (HashEscrow on Base, HashPayIn on
Bittensor); see hashlock.py.

Orders (the customer makes the secret and sends only its hash)
  pay_in   a buyer pays `amount` of a coin on Base (`token`: USDC, USDT, DAI, ETH, ...; default
           USDC) for, on subnet `netuid`:
             gamma  Gamma in its deposit (coldkey, hotkey)    subnets with Gamma on
             alpha  alpha staked on `hotkey` for its coldkey   any subnet
             tao    TAO to its coldkey                        any subnet
           `want` defaults to gamma where the subnet has Gamma on, else alpha.
  cash_out a seller sells alpha (`asset` alpha, the default) or TAO (`asset` tao), locked from its
           EVM key, for a coin (`token`) to `payout` on Base. Only alpha sales can rest for matching.

Pay-in:   open -> awarded -> locked (buyer's coin on Base) -> counter_locked (winner's TAO or
          alpha on Bittensor) -> revealed (buyer took it) -> delivered -> settled (winner claimed).
Cash-out: open -> awarded -> locked (seller's alpha on Bittensor) -> counter_locked (filler's
          coin on Base) -> claimed (seller took it; secret public) -> settled (filler took the alpha).
          A cash-out whose best quote is below the seller's limit rests ("resting") until pay-ins on
          its subnet match it: the seller locks alpha under each buyer's hash.
Ends: settled | unfilled | expired (customer never locked) | no_counter_lock | bad_lock |
      bad_counter_lock | refunded | cancelled | filled (resting order used up).

Before any lock, each side bonds on the other's lock (hashlock.py: plan, legs); the award says
how much. Orders above the size cap are refused. A party that walks away from trades
(`STRIKES` within an hour: a filler that does not lock, a customer that does not lock) is left out
for an hour: its quotes are ignored, or its orders refused. Its bonds already cost it money. A
filler must be a miner of our subnet, registered from the EVM key it quotes with
(identity.py), so a strike can't be shed with a fresh key.

Every request that changes something is signed by the key it speaks for (common.signed): an order
by its buyer or seller, a quote by the filler's key, a cancel by the order's owner. So no one can
quote at another filler's price or earn another party strikes. A resting seller is matched only
while it says, signed, that it is online (`online_s`). The gateway takes no alpha order on a subnet
where alpha could get stuck (subnets.py).
"""

from __future__ import annotations

import json
import secrets
import threading
import time

import hashlock as H
import identity
import subnets
from common import CONFIG, STATE_DIR, JsonServer, b32, hx, log, signer
from eth_utils import to_checksum_address

from nowdus import BT, WEI_PER_RAO, mapped_account, sim_mint_gamma, sim_mint_gamma_with_stake, stake_of

NAME = "hl-gateway"
STATE_FILE = STATE_DIR / "hl-gateway-orders.json"
FEE_BPS = CONFIG["escrow"]["fee_bps"]
STEP_S = H.TIMING["step_s"]
LOCK_WINDOW_S = 3 * STEP_S  # for the customer to lock after the award (both bonds come first)
STRIKES, STRIKE_TTL_S = 3, 3600
strikes: dict[str, list[float]] = {}  # address -> times it walked away
MATCH_TOLERANCE_BPS = 50  # burned Gamma may come in this much below the quote at delivery
DONE = ("settled", "unfilled", "expired", "no_counter_bond", "no_counter_lock", "bad_lock", "bad_counter_lock",
        "refunded", "cancelled", "filled")

ARCHIVE_FILE = STATE_DIR / "hl-gateway-archive.jsonl"
MAX_OPEN = CONFIG["gateway"].get("max_open", 5)  # live orders per address
CHECK_FUNDS = CONFIG["gateway"].get("check_funds", True)  # an order needs the coin and the bond it will lock
LIST_DONE_S = 60  # GET /orders shows finished orders this long; GET /orders/<id> shows them until archived
ARCHIVE_S = 3600  # finished orders older than this leave memory for the archive file

dep = H.deployment()
orders: dict[str, dict] = {}
mu = threading.RLock()


def _contracts() -> dict:
    return {"hashpayin": dep["hashpayin"], **{c: H.escrow(dep, c) for c in dep["chains"]}}


def load() -> None:
    """Orders and strikes from before a restart, if they are for these contracts. Trades in flight
    carry on: the gateway follows them on the chains."""
    try:
        s = json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return
    if isinstance(s, dict) and s.get("contracts") == _contracts():
        orders.update(s["orders"])
        strikes.update(s["strikes"])
        log(NAME, f"loaded {len(orders)} orders and {len(strikes)} struck addresses from before the restart")


def archive() -> None:
    """Moves orders finished more than ARCHIVE_S ago to the archive file."""
    now = time.time()
    old = [o for o in orders.values() if o["status"] in DONE and now - o["history"][-1]["t"] > ARCHIVE_S]
    if old:
        with ARCHIVE_FILE.open("a") as f:
            for o in old:
                f.write(json.dumps(o) + "\n")
                del orders[o["id"]]


def _key32(v, what: str) -> bytes:
    if not isinstance(v, str):
        raise ValueError(f"{what} must be 32 bytes in hex")
    b = b32(v)
    if len(b) != 32:
        raise ValueError(f"{what} must be 32 bytes in hex")
    return b


def _amount(v, what: str, zero_ok: bool = False) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v < 0 or (v == 0 and not zero_ok) or v >= 2**127:
        raise ValueError(f"{what} must be a {'non-negative' if zero_ok else 'positive'} integer")
    return v


def short_of_funds(o: dict) -> str | None:
    """Why the customer could not lock this order and its bond now, or None: an order costs
    nothing to place, so only orders that could be carried out are taken."""
    p = H.plan(o)
    bond = H.native_wei(p["b"], H.order_usd(o) * H.BONDS["customer_bps"] // 10_000)
    if o["kind"] == "pay_in":
        if H.balance(dep, o["token"], o["buyer"], o["chain"]) < o["amount"]:
            return f"the buyer holds less {o['token']} on {o['chain']} than the order"
        if BT.balance_wei(o["buyer"]) < bond:
            return "the buyer holds too little TAO on Bittensor for its bond"
        return None
    if o["asset"] == "alpha":
        if stake_of(b32(o["stake_hotkey"]), mapped_account(o["seller"]), o["netuid"]) < o["alpha"]:
            return "the seller holds less alpha on that hotkey than the order"
    elif BT.balance_wei(o["seller"]) < o["tao"] * WEI_PER_RAO:
        return "the seller holds less TAO than the order"
    if H.evm(p["b"]).balance_wei(o["seller"]) < bond:
        return f"the seller holds too little of {p['b']}'s native coin for its bond"
    return None


AUTH = CONFIG["gateway"].get("auth", True)  # every request that changes something is signed
ONLINE_S = CONFIG["gateway"].get("online_s", 10)  # a resting seller is matched only if seen this recently


def signed_by(path: str, b: dict, addr: str | None) -> bool:
    """Whether the request was signed by `addr`'s key (always true with auth off, in tests only)."""
    return not AUTH or bool(addr) and signer(path, b) == addr.lower()


def strike(addr: str, why: str) -> None:
    strikes.setdefault(addr.lower(), []).append(time.time())
    log(NAME, f"strike for {addr}: {why}")


def struck_out(addr: str) -> bool:
    now = time.time()
    recent = [t for t in strikes.get(addr.lower(), []) if now - t < STRIKE_TTL_S]
    strikes[addr.lower()] = recent
    return len(recent) >= STRIKES


def save() -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"contracts": _contracts(), "orders": orders, "strikes": strikes}, indent=1))
    tmp.replace(STATE_FILE)


def set_status(o: dict, status: str, **info) -> None:
    o["status"] = status
    o["history"].append({"t": time.time(), "status": status, **info})
    log(NAME, f"{o['kind']} {o['id']} -> {status} {json.dumps(info) if info else ''}")


# ---------- HTTP ----------

def create(_m, b: dict):
    kind, netuid = b.get("kind"), _amount(b["netuid"], "netuid", zero_ok=True)
    if netuid > 65_535:
        raise ValueError("netuid must be at most 65535")
    h = hx(_key32(b["hashlock"], "hashlock"))
    with mu:
        if any(o["hashlock"] == h for o in orders.values()):
            return 409, {"error": "hashlock already used: make a new secret for every order"}
    chain, token = b.get("chain", "base"), b.get("token", "USDC")
    if chain not in dep["chains"]:
        return 400, {"error": f"chain must be one of {sorted(dep['chains'])}"}
    if token not in dep["chains"][chain]["tokens"]:
        return 400, {"error": f"token on {chain} must be one of {sorted(dep['chains'][chain]['tokens'])}"}
    o = {"id": secrets.token_hex(8), "kind": kind, "netuid": netuid, "created": time.time(), "status": "open",
         "quotes": [], "award": None, "history": [], "hashlock": h, "chain": chain, "token": token}
    if kind == "pay_in":
        want = b.get("want") or ("gamma" if H.gamma_on(netuid) else "alpha")
        if want not in ("gamma", "alpha", "tao"):
            return 400, {"error": "want must be gamma, alpha or tao"}
        if want == "gamma" and not H.gamma_on(netuid):
            return 400, {"error": f"subnet {netuid} has Gamma off: want alpha or tao"}
        o.update(amount=_amount(b["amount"], "amount"), buyer=to_checksum_address(b["buyer"]),
                 coldkey=hx(_key32(b["coldkey"], "coldkey")),
                 hotkey=hx(_key32(b["hotkey"], "hotkey")) if b.get("hotkey") else None, want=want,
                 min_out=_amount(b.get("min_out", 0), "min_out", zero_ok=True))
        if want != "tao" and not o["hotkey"]:
            return 400, {"error": "hotkey needed: the deposit (gamma) or the hotkey to stake on (alpha)"}
        err = H.delivery_error(want, netuid, b32(o["coldkey"]), b32(o["hotkey"]) if o["hotkey"] else None)
        if err:
            return 400, {"error": err}
    elif kind == "cash_out":
        o.update(asset=b.get("asset", "alpha"), seller=to_checksum_address(b["seller"]),
                 payout=to_checksum_address(b["payout"]), min_amount=_amount(b.get("min_amount", 0), "min_amount", True),
                 rest=bool(b.get("rest")), matches=[])
        if o["asset"] == "tao" and not o["rest"]:
            o.update(tao=_amount(b["tao"], "tao"), remaining_alpha=0)
        elif o["asset"] == "alpha":
            alpha = _amount(b["alpha"], "alpha")
            o.update(alpha=alpha, remaining_alpha=alpha, stake_hotkey=hx(_key32(b["stake_hotkey"], "stake_hotkey")))
        else:
            return 400, {"error": "asset must be alpha or tao; a TAO sale cannot rest"}
    else:
        return 400, {"error": "kind must be pay_in or cash_out"}
    who = o.get("buyer") or o.get("seller")
    if not signed_by("/orders", b, who):  # no one can place an order, and earn it strikes, in another's name
        return 401, {"error": "the order must be signed by its buyer's or seller's key"}
    if struck_out(who):
        return 403, {"error": "this address walked away from recent trades; try again later"}
    usd = H.order_usd(o)
    if usd > H.MAX_USD * 10**6:
        return 400, {"error": f"order is {usd / 1e6:,.2f} USD; the limit is {H.MAX_USD:,} USD per order"}
    risk = subnets.order_risk(o)
    if risk:
        return 400, {"error": f"{risk}; try TAO or Gamma, or later"}
    if kind == "pay_in" and o["want"] == "gamma":
        # the chain mints no Gamma from a few cents of TAO (AmountTooLow): no filler could fill it
        rao = H.usd_to_rao(usd * (10_000 - CONFIG["escrow"]["fee_bps"]) // 10_000)
        if not sim_mint_gamma(netuid, rao):
            return 400, {"error": f"too small: {usd / 1e6:,.2f} USD is {rao / 1e9:.4f} TAO, and subnet {netuid} mints "
                                  "no Gamma from that little now; order a bigger amount"}
    with mu:
        live = sum(1 for x in orders.values() if (x.get("buyer") or x.get("seller")) == who and x["status"] not in DONE)
    if live >= MAX_OPEN:
        return 429, {"error": f"this address has {live} live orders; the limit is {MAX_OPEN}"}
    short = short_of_funds(o) if CHECK_FUNDS else None
    if short:
        return 400, {"error": short}
    with mu:
        o["created"] = time.time()  # the quote window starts once fillers can see it, not before the checks
        orders[o["id"]] = o
        set_status(o, "open")
        save()
    return 200, o


def list_orders(_m, _b):
    """Live orders, and those that finished in the last LIST_DONE_S."""
    now = time.time()
    with mu:
        return 200, {"orders": [o for o in orders.values()
                                if o["status"] not in DONE or now - o["history"][-1]["t"] < LIST_DONE_S]}


def get_order(m, _b):
    with mu:
        o = orders.get(m.group(1))
    return (200, o) if o else (404, {"error": "no such order"})


def quote(m, b: dict):
    """A filler's quote. pay_in: `out` (Gamma, alpha or rao of TAO, as the order wants), its Base
    `payee`, its Bittensor `locker`, and `via` alpha_to_gamma with `stake_hotkey` when it delivers
    Gamma from alpha it holds; cash_out: `amount_out` of the order's coin, its Base `payer` and `deliver_to`
    (the coldkey that gets the alpha)."""
    with mu:
        o = orders.get(m.group(1))
        if not o or o["status"] != "open":
            return 409, {"error": "order not open for quotes"}
        addr = b.get("locker") or b.get("payer")
        if not signed_by(f"/orders/{o['id']}/quote", b, addr):  # no quote in another filler's name
            return 401, {"error": "the quote must be signed by the key that locks (pay_in) or pays (cash_out)"}
        if addr and struck_out(addr):
            return 403, {"error": "this filler walked away from recent trades; quotes ignored for now"}
        # A filler is a miner of the service's subnet, registered from the EVM key it locks with,
        # so walking away costs a registration, not just a fresh key.
        err = identity.check(addr, b.get("uid")) if identity.REQUIRED and addr else None
        if err:
            return 403, {"error": err}
        q = {"filler": b["filler"], "uid": b.get("uid"), "t": time.time()}
        if o["kind"] == "pay_in":
            q.update(out=_amount(b["out"], "out"), payee=to_checksum_address(b["payee"]),
                     locker=to_checksum_address(b["locker"]), via=b.get("via", ""),
                     stake_hotkey=hx(_key32(b["stake_hotkey"], "stake_hotkey")) if b.get("stake_hotkey") else None,
                     lock_amount=_amount(b.get("lock_amount") or 0, "lock_amount", zero_ok=True))
        else:
            q.update(amount_out=_amount(b["amount_out"], "amount_out"), payer=to_checksum_address(b["payer"]),
                     deliver_to=hx(_key32(b["deliver_to"], "deliver_to")))
        o["quotes"] = [x for x in o["quotes"] if x["filler"] != q["filler"]] + [q]
        save()
    return 200, {"ok": True}


def list_strikes(_m, _b):
    with mu:  # only the last hour's: older strikes are dropped when the address next trades
        now = time.time()
        recent = {k: sum(1 for t in v if now - t < STRIKE_TTL_S) for k, v in strikes.items()}
        return 200, {"strikes": {k: n for k, n in recent.items() if n}, "limit": STRIKES, "window_s": STRIKE_TTL_S}


def cancel(m, _b):
    """Withdraw an order that is still open or resting; signed by its buyer or seller."""
    with mu:
        o = orders.get(m.group(1))
        if not o or o["status"] not in ("open", "resting"):
            return 409, {"error": "only open or resting orders can be cancelled"}
        if not signed_by(f"/orders/{o['id']}/cancel", _b, o.get("buyer") or o.get("seller")):
            return 401, {"error": "only the order's buyer or seller can cancel it"}
        set_status(o, "cancelled", remaining_alpha=o.get("remaining_alpha"))
        save()
    return 200, o


def online(m, b: dict):
    """A resting seller says it is online to lock for matches: signed by the seller, with a fresh
    time `t`. Sellers not seen for ONLINE_S are not matched (a buyer's trade would wait for a lock
    that never comes)."""
    with mu:
        o = orders.get(m.group(1))
        if not o or o["kind"] != "cash_out" or o["status"] not in ("resting", "filled"):
            return 409, {"error": "not a resting order"}
        if not signed_by(f"/orders/{o['id']}/online", b, o["seller"]):
            return 401, {"error": "only the order's seller can say it is online"}
        t = float(b.get("t") or 0)
        if abs(t - time.time()) > 30 or t <= o.get("online_t", 0):
            return 400, {"error": "t must be the current time, later than the last"}
        o.update(online_t=t, online_at=time.time())
    return 200, {"ok": True}


# ---------- auction and matching ----------

def match_candidate(o: dict) -> dict | None:
    """The best resting seller on the subnet, for a buyer who wants Gamma or alpha: the seller
    locks alpha (burned into the buyer's Gamma, or sent as alpha) and is paid the buyer's coin
    minus the fee, at the seller's limit price (in the same coin). No pool trade."""
    if o["want"] == "tao":
        return None
    best = None
    to_seller = o["amount"] * (10_000 - FEE_BPS) // 10_000
    for co in orders.values():
        if (co["kind"] != "cash_out" or co["status"] != "resting" or co["netuid"] != o["netuid"]
                or co["chain"] != o["chain"] or co["token"] != o["token"] or not co["min_amount"]
                or time.time() - co.get("online_at", 0) > ONLINE_S):
            continue
        if o["want"] == "alpha" and co["stake_hotkey"] != o["hotkey"]:
            continue
        alpha = -(-to_seller * co["alpha"] // co["min_amount"])  # the seller's limit price, rounded for the seller
        if alpha > co["remaining_alpha"]:
            continue
        if o["want"] == "gamma":
            sim = sim_mint_gamma_with_stake(o["netuid"], alpha)
            if not sim:
                continue
            out = sim[2] * (10_000 - MATCH_TOLERANCE_BPS) // 10_000
        else:
            out = alpha
        if not best or out > best["out"]:
            best = {"cash_out": co["id"], "alpha": alpha, "out": out, "payee": co["payout"], "locker": co["seller"],
                    "stake_hotkey": co["stake_hotkey"]}
    return best


def award_pay_in(o: dict) -> None:
    quotes = o["quotes"]
    alpha_risk = subnets.alpha_risk(o["netuid"]) if o["want"] == "gamma" else None
    if alpha_risk:  # Gamma only from TAO: no alpha lock on a subnet where alpha could get stuck
        quotes = [q for q in quotes if q.get("via") != "alpha_to_gamma"]
    fillers = sorted(quotes, key=lambda q: -q["out"])
    best_filler = fillers[0] if fillers else None
    m = None if alpha_risk else match_candidate(o)
    use_match = bool(m) and (not best_filler or m["out"] >= best_filler["out"])
    if use_match:
        w = {"by": f"match:{m['cash_out']}", "payee": m["payee"], "locker": m["locker"], "out": m["out"],
             "lock_kind": "alpha_to_gamma" if o["want"] == "gamma" else "alpha", "stake_hotkey": m["stake_hotkey"],
             "alpha": m["alpha"], "match": m}
    elif best_filler:
        w = {"by": best_filler["filler"], "uid": best_filler.get("uid"), "payee": best_filler["payee"],
             "locker": best_filler["locker"],
             "out": best_filler["out"], "via": best_filler["via"], "lock_amount": best_filler["lock_amount"],
             "lock_kind": {"gamma": "tao_to_gamma", "alpha": "alpha", "tao": "tao"}[o["want"]]}
        if best_filler["via"] == "alpha_to_gamma" and o["want"] == "gamma":  # Gamma from alpha the filler holds
            w.update(lock_kind="alpha_to_gamma", stake_hotkey=best_filler["stake_hotkey"])
    else:
        set_status(o, "unfilled", reason="no quotes")
        return
    if w["out"] < o["min_out"]:
        set_status(o, "unfilled", reason="no quote reached min_out")
        return
    w.update(payer=o["buyer"], amount=o["amount"], awarded_at=time.time(), after=BT.block_number(),
             best_filler_out=best_filler["out"] if best_filler else None, match_out=m["out"] if m else None,
             bonds=H.bond_sizes(o))
    o["award"] = w
    if use_match:
        co = orders[m["cash_out"]]
        co["remaining_alpha"] -= m["alpha"]
        co["matches"].append({"pay_in": o["id"], "alpha": m["alpha"], "status": "awarded"})
    set_status(o, "awarded", by=w["by"], out=w["out"], lock_kind=w["lock_kind"],
               best_filler_out=w["best_filler_out"], match_out=w["match_out"])


def award_cash_out(o: dict) -> None:
    fillers = sorted(o["quotes"], key=lambda q: -q["amount_out"])
    best = fillers[0] if fillers else None
    if o["rest"] or not best or best["amount_out"] < o["min_amount"]:
        set_status(o, "resting" if o["asset"] == "alpha" else "unfilled",
                   best_filler_amount=best["amount_out"] if best else None)
        return
    o["award"] = {"by": best["filler"], "uid": best.get("uid"), "payer": best["payer"], "payee": o["payout"],
                  "amount": best["amount_out"],
                  "deliver_to": best["deliver_to"], "locker": o["seller"], "lock_kind": o["asset"],
                  "awarded_at": time.time(), "after": BT.block_number(),
                  "bonds": H.bond_sizes(o, best["amount_out"])}
    set_status(o, "awarded", by=best["filler"], amount_out=best["amount_out"])


def release_match(o: dict, status: str) -> None:
    m = (o.get("award") or {}).get("match")
    if not m:
        return
    co = orders[m["cash_out"]]
    for mt in co["matches"]:
        if mt["pay_in"] == o["id"]:
            mt["status"] = status
            if status != "settled":
                co["remaining_alpha"] += mt["alpha"]
                if co["status"] == "filled":
                    set_status(co, "resting")


# ---------- following each trade on the chains ----------

def lock_ids(o: dict) -> tuple[bytes, bytes]:
    """(Base lock id, Bittensor lock id)."""
    a, h = o["award"], b32(o["hashlock"])
    return H.lock_id(a["payer"], h), H.lock_id(a["locker"], h)


def follow(o: dict) -> bool:
    """Move the order along what the chains show. Returns whether it changed."""
    st, a, now, chain = o["status"], o["award"], time.time(), o["chain"]
    base_id, bt_id = lock_ids(o)
    p = H.plan(o)
    customer = o.get("buyer") or o.get("seller")
    counter = a["locker"] if o["kind"] == "pay_in" else a["payer"]
    first, second = ("base", "bt") if o["kind"] == "pay_in" else ("bt", "base")
    if st == "awarded":
        exists = H.base_lock(dep, base_id, chain)["exists"] if first == "base" else H.bt_lock(dep, bt_id)["state"] != "none"
        if not exists:
            if now > a["awarded_at"] + LOCK_WINDOW_S:
                # Whose fault: the customer locks only after both bonds are up.
                legs = H.legs(dep, o)
                bonded = {k: H.get_bond(dep, leg["chain"], H.bond_id(leg["depositor"], leg["id"]))["exists"]
                          for k, leg in legs.items()}
                risk = subnets.order_risk(o)  # stopping because alpha could get stuck is no fault
                if risk:
                    set_status(o, "expired", reason=f"stopped before locking: {risk}")
                elif bonded["counter"] and not bonded["customer"]:
                    set_status(o, "no_counter_bond", reason="the other side did not bond, so the customer did not lock")
                    strike(counter, f"did not bond for {o['id']}")
                else:
                    set_status(o, "expired", reason="the customer did not lock in time")
                    strike(customer, f"did not lock for {o['id']}")
                release_match(o, o["status"])
                return True
            return False
        if first == "base":
            err = H.check_base_lock(dep, base_id, a["payee"], o["token"], a["amount"], b32(o["hashlock"]),
                                    p["counter_life"] + p["margin"], settled_ok=True, chain=chain)
            deadline = H.base_lock(dep, base_id, chain)["deadline"]
        else:
            err = H.check_bt_lock(dep, bt_id, H.want_bt(o), p["counter_life"] + p["margin"], progressed_ok=True)
            deadline = H.bt_lock(dep, bt_id)["deadline"]
        if err:
            set_status(o, "bad_lock", reason=err)
            release_match(o, "bad_lock")
            strike(customer, f"bad lock for {o['id']}")
        else:
            a["customer_deadline"] = deadline
            set_status(o, "locked", deadline=deadline)
        return True
    if st == "locked":
        if second == "bt":
            exists = H.bt_lock(dep, bt_id)["state"] != "none"
        else:
            exists = H.base_lock(dep, base_id, chain)["exists"]
        if not exists:
            if now > o["history"][-1]["t"] + p["lock_by"]:
                risk = subnets.order_risk(o)
                set_status(o, "no_counter_lock", reason=(f"the other side stopped: {risk}" if risk else
                                                         "the other side did not lock in time") +
                           "; the customer's lock goes back to it after its deadline")
                release_match(o, "no_counter_lock")
                if not risk:
                    strike(counter, f"did not lock for {o['id']}")
                return True
            return False
        if second == "bt":
            err = H.check_bt_lock(dep, bt_id, H.want_bt(o), p["safe"], a["customer_deadline"] - p["margin"],
                                  progressed_ok=True)
        else:
            err = H.check_base_lock(dep, base_id, o["payout"], o["token"], a["amount"], b32(o["hashlock"]), p["safe"],
                                    settled_ok=True, chain=chain)
            if not err and H.base_lock(dep, base_id, chain)["deadline"] > a["customer_deadline"] - p["margin"]:
                err = f"the {chain} lock outlives the customer's lock"
        if err:
            set_status(o, "bad_counter_lock", reason=err)
            release_match(o, "bad_counter_lock")
            strike(counter, f"bad counter lock for {o['id']}")
        else:
            set_status(o, "counter_locked")
        return True
    if st in ("counter_locked", "revealed", "claimed", "delivered"):
        bl, kl = H.base_lock(dep, base_id, chain), H.bt_lock(dep, bt_id)
        if kl["state"] == "refunded" or (bl["settled"] and H.claimed_secret(dep, base_id, chain) is None):
            if st == "counter_locked":  # both locks were good and the customer, who holds the secret, walked away
                strike(customer, f"did not complete {o['id']}")
            set_status(o, "refunded")
            release_match(o, "refunded")
            return True
        done = bl["settled"] and kl["state"] == "delivered"
        nxt = {"pay_in": {"locked": "counter_locked", "revealed": "revealed", "delivered": "delivered"},
               "cash_out": {}}[o["kind"]].get(kl["state"], st)
        if o["kind"] == "cash_out" and bl["settled"]:
            nxt = "claimed"
        if done:
            nxt = "settled"
        if nxt != st:
            set_status(o, nxt)
            if nxt == "settled":
                release_match(o, "settled")
            return True
    return False


def auction_loop() -> None:
    window = CONFIG["gateway"]["quote_window_s"]
    last_archive = time.time()
    while True:
        time.sleep(0.3)
        try:
            with mu:
                changed = False
                for o in list(orders.values()):
                    if o["status"] == "open" and time.time() >= o["created"] + window:
                        (award_pay_in if o["kind"] == "pay_in" else award_cash_out)(o)
                        changed = True
                    elif o["status"] == "resting" and o["remaining_alpha"] <= 0:
                        set_status(o, "filled")
                        changed = True
                    elif o["award"] and o["status"] not in DONE:
                        changed |= follow(o)
                if time.time() - last_archive > 60:
                    last_archive = time.time()
                    archive()
                    changed = True
                if changed:
                    save()
        except Exception as e:  # keep the auction running
            log(NAME, f"auction error: {e!r}")


if __name__ == "__main__":
    g = CONFIG["gateway"]
    load()
    threading.Thread(target=auction_loop, daemon=True).start()
    log(NAME, f"hash-lock settlement; HashEscrow {dep['escrow']} on Base, HashPayIn {dep['hashpayin']} on Bittensor "
              f"(all subnets); the gateway holds no key")
    JsonServer(NAME, g["host"], g["port"], {
        ("POST", "/orders"): create,
        ("GET", "/orders"): list_orders,
        ("GET", r"/orders/(\w+)"): get_order,
        ("POST", r"/orders/(\w+)/quote"): quote,
        ("POST", r"/orders/(\w+)/cancel"): cancel,
        ("POST", r"/orders/(\w+)/online"): online,
        ("GET", "/strikes"): list_strikes,
    }).serve()
