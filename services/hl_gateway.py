"""Gateway for hash-lock settlement: takes orders, collects filler quotes, picks the best one,
and matches buyers with resting sellers on the same subnet. Works for every subnet. Quotes are
sealed until the auction ends: no one sees another filler's quote while it can still quote.

It holds no funds, signs nothing and has no key: it reads both chains to follow each trade.
The money moves only through the parties' own hash locks (HashEscrow on Base, HashPayIn on
Bittensor); see hashlock.py.

Orders (the customer makes its secret and sends only its hash, `customer_hash`; each filler quotes
with the hash of a secret of its own, `filler_hash`; the award's `hashlock` is made of the two)
  pay_in   a buyer pays `amount` of a coin on Base (`token`: USDC, USDT, DAI, ETH, ...; default
           USDC) for, on subnet `netuid`:
             gamma  Gamma in its deposit (coldkey, hotkey)    subnets with Gamma on
             alpha  alpha staked on `hotkey` for its coldkey   any subnet
             tao    TAO to its coldkey                        any subnet
           `want` defaults to gamma where the subnet has Gamma on, else alpha.
  cash_out a seller sells alpha (`asset` alpha, the default) or TAO (`asset` tao), locked from its
           EVM key, for a coin (`token`) to `payout` on Base. Only alpha sales can rest for matching.

Pay-in:   open -> awarded -> locked (buyer's coin on its chain: from the buyer's signed authorization,
          which the winner sends, or the buyer's own transaction) -> counter_locked (winner's TAO or
          alpha on Bittensor, for longer, final) -> released (the buyer's secret) -> claimed (the
          winner took the coin with both secrets, now public) -> settled (delivered on Bittensor).
Cash-out: open -> awarded -> locked (seller's alpha or TAO on Bittensor) -> counter_locked (filler's
          coin, for longer, final) -> released -> claimed (the filler took the alpha or TAO) ->
          settled (the coin paid to the seller).
          The customer's limit (`min_out`, or a seller's `min_amount`) is the least it takes, and
          never less than the floor: what the pool gives now after the fee, less max_spread_bps
          (default 200: 2%). Fillers price as they like above it.
          A cash-out whose best quote is below the seller's limit rests ("resting") until pay-ins on
          its subnet match it: the seller locks alpha under each buyer's hash.
Ends: settled | unfilled | expired (the customer never locked) | no_counter_lock | bad_lock |
      bad_counter_lock | refunded | cancelled | filled (resting order used up).

No bonds: a customer can only ever get its coin back or what it bought. Orders above the size cap
are refused. A party that walks away from trades (`STRIKES` within an hour: a filler that does
not lock, locks other terms, or does not take the customer's lock once it has the secret; a
customer that does not hand over its secret once the filler's lock is right) is left out for an
hour: its quotes are ignored, or its orders refused. A filler must be a miner of our subnet,
registered from the EVM key it quotes with (identity.py), so a strike can't be shed with a fresh key.

An order needs no signature: until the customer locks (or signs its authorization) it costs no
one anything. A quote is signed by the filler's key, a cancel by the order's owner, an
authorization by the buyer (EIP-712), so no one can quote at another filler's price. The gateway
accepts the customer's secret only once it has seen the filler's lock right and final, and then
shows it in the order, for the filler. A resting seller is matched only while it says, signed,
that it is online (`online_s`), with a fresh hash for its next match. The gateway takes no alpha
order on a subnet where alpha could get stuck (subnets.py).
"""

from __future__ import annotations

import json
import secrets
import threading
import time
from decimal import Decimal

import estimates
import hashlock as H
import identity
import subnets
import validators
from common import CONFIG, STATE_DIR, JsonServer, b32, hx, log, signer
from eth_utils import keccak, to_checksum_address

from nowdus import BT, WEI_PER_RAO, mapped_account, sim_mint_gamma, sim_mint_gamma_with_stake, stake_of

NAME = "hl-gateway"
MIN_LOCK = 1_000  # HashPayIn.MIN_AMOUNT: the least a seller's lock may hold, in rao
STATE_FILE = STATE_DIR / "hl-gateway-orders.json"
FEE_BPS = CONFIG["escrow"]["fee_bps"]
STEP_S = H.TIMING["step_s"]
LOCK_WINDOW_S = 3 * STEP_S  # for the customer to lock (or sign, and the filler to send it) after the award
STRIKES, STRIKE_TTL_S = 3, 3600
strikes: dict[str, list[float]] = {}  # address -> times it walked away
MATCH_TOLERANCE_BPS = 50  # burned Gamma may come in this much below the quote at delivery
DONE = ("settled", "unfilled", "expired", "no_counter_lock", "bad_lock", "bad_counter_lock",
        "refunded", "cancelled", "filled")

ARCHIVE_FILE = STATE_DIR / "hl-gateway-archive.jsonl"
MAX_OPEN = CONFIG["gateway"].get("max_open", 5)  # live orders per address
CHECK_FUNDS = CONFIG["gateway"].get("check_funds", True)  # an order needs the coin it will lock
MAX_SPREAD_BPS = CONFIG["max_spread_bps"]  # no quote more than this under the pool after the fee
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
    """Why the customer could not lock this order now, or None: an order costs nothing to place,
    so only orders that could be carried out are taken."""
    if o["kind"] == "pay_in":
        if H.balance(dep, o["token"], o["buyer"], o["chain"]) < o["amount"]:
            return f"the buyer holds less {o['token']} on {o['chain']} than the order"
        return None
    if o["asset"] == "alpha":
        if stake_of(b32(o["stake_hotkey"]), mapped_account(o["seller"]), o["netuid"]) < o["alpha"]:
            return "the seller holds less alpha on that hotkey than the order"
    elif BT.balance_wei(o["seller"]) < o["tao"] * WEI_PER_RAO:
        return "the seller holds less TAO than the order"
    return None


AUTH = CONFIG["gateway"].get("auth", True)  # every request that changes something is signed
ONLINE_S = CONFIG["gateway"].get("online_s", 10)  # a resting seller is matched only if seen this recently


def hash_used(h: str) -> bool:
    """Whether a secret's hash is already part of a trade: each trade needs new secrets on both
    sides, or the other side of a later trade could know one already."""
    return any(o["customer_hash"] == h or (o.get("award") or {}).get("filler_hash") == h for o in orders.values())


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

def floor(o: dict) -> int:
    """The least any order takes, whatever its own limit: what the pool gives now after the fee,
    less MAX_SPREAD_BPS. In Gamma, alpha or TAO (rao) for a buy, in the coin for a sale."""
    keep = (10_000 - FEE_BPS) * (10_000 - MAX_SPREAD_BPS)
    if o["kind"] == "pay_in":
        est = estimates.buy(o["netuid"], o["chain"], o["token"], o["amount"], o["want"])
        return int(Decimal(str(est["pool_out"])) * 10**9 * keep // 10**8)
    est = estimates.sell(o["netuid"], o["asset"], o.get("tao") or o["alpha"], o["chain"], o["token"])
    return int(Decimal(str(est["pool_out"])) * 10 ** H.decimals(o["chain"], o["token"]) * keep // 10**8)


def create(_m, b: dict):
    kind, netuid = b.get("kind"), _amount(b["netuid"], "netuid", zero_ok=True)
    if netuid > 65_535:
        raise ValueError("netuid must be at most 65535")
    h = hx(_key32(b["customer_hash"], "customer_hash"))
    with mu:
        if any(o["customer_hash"] == h for o in orders.values()):
            return 409, {"error": "customer_hash already used: make a new secret for every order"}
    chain, token = b.get("chain", "base"), b.get("token", "USDC")
    if chain not in dep["chains"]:
        return 400, {"error": f"chain must be one of {sorted(dep['chains'])}"}
    if token not in dep["chains"][chain]["tokens"]:
        return 400, {"error": f"token on {chain} must be one of {sorted(dep['chains'][chain]['tokens'])}"}
    o = {"id": secrets.token_hex(8), "kind": kind, "netuid": netuid, "created": time.time(), "status": "open",
         "quotes": [], "award": None, "history": [], "customer_hash": h, "hashlock": None, "chain": chain,
         "token": token}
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
        if want == "alpha" and not o["hotkey"]:  # staked with the validator that pays its stakers the most now
            v = validators.best(netuid)
            if not v:
                return 400, {"error": f"no validator on subnet {netuid} pays its stakers now: name the hotkey to stake on"}
            o["hotkey"] = hx(b32(v["hotkey_hex"]))
        if want == "gamma" and not o["hotkey"]:
            return 400, {"error": "hotkey needed: the hotkey of the Gamma deposit"}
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
        if (o.get("tao") or o.get("alpha") or 0) < MIN_LOCK:
            return 400, {"error": f"the seller's lock must hold at least {MIN_LOCK} rao of {o['asset']}"}
    else:
        return 400, {"error": "kind must be pay_in or cash_out"}
    who = o.get("buyer") or o.get("seller")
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
    try:
        least = floor(o)
    except Exception as e:
        return 503, {"error": f"can't read the pool now to price the order ({e}); try again"}
    limit = "min_out" if kind == "pay_in" else "min_amount"
    o.update(floor=least, **{limit: max(o[limit], least)})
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
        return 200, sealed(o)


def list_orders(_m, _b):
    """Live orders, and those that finished in the last LIST_DONE_S."""
    now = time.time()
    with mu:
        return 200, {"orders": [sealed(o) for o in orders.values()
                                if o["status"] not in DONE or now - o["history"][-1]["t"] < LIST_DONE_S]}


def sealed(o: dict) -> dict:
    """An order as anyone sees it. Quotes stay sealed while the auction runs, so each filler sends
    its own best price without seeing the others' (no copying a rival's quote by a hair, no
    last-second race, no signalling a price to hold). Once the auction ends, every quote is shown."""
    return {**o, "quotes": []} if o["status"] == "open" else o


def get_order(m, _b):
    with mu:
        o = orders.get(m.group(1))
        return (200, sealed(o)) if o else (404, {"error": "no such order"})


def quote(m, b: dict):
    """A filler's quote, with `filler_hash`, the hash of a new secret of its own. pay_in: `out`
    (Gamma, alpha or rao of TAO, as the order wants), its Base `payee`, its Bittensor `locker`, and
    `via` alpha_to_gamma with `stake_hotkey` when it delivers Gamma from alpha it holds; cash_out:
    `amount_out` of the order's coin, its Base `payer` and `deliver_to` (the coldkey that gets the alpha)."""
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
        q = {"filler": b["filler"], "uid": b.get("uid"), "t": time.time(),
             "filler_hash": hx(_key32(b["filler_hash"], "filler_hash"))}
        if hash_used(q["filler_hash"]):
            return 409, {"error": "filler_hash already used: make a new secret for every quote"}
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
    time `t` and `next_hash`, the hash of a new secret of its own for the next match. Sellers not
    seen for ONLINE_S are not matched (a buyer's trade would wait for a lock that never comes)."""
    with mu:
        o = orders.get(m.group(1))
        if not o or o["kind"] != "cash_out" or o["status"] not in ("resting", "filled"):
            return 409, {"error": "not a resting order"}
        if not signed_by(f"/orders/{o['id']}/online", b, o["seller"]):
            return 401, {"error": "only the order's seller can say it is online"}
        t = float(b.get("t") or 0)
        if abs(t - time.time()) > 30 or t <= o.get("online_t", 0):
            return 400, {"error": "t must be the current time, later than the last"}
        nh = hx(_key32(b["next_hash"], "next_hash"))
        if hash_used(nh):
            return 409, {"error": "next_hash already used: make a new secret for every match"}
        o.update(online_t=t, online_at=time.time(), next_hash=nh)
    return 200, {"ok": True}


def authorize(m, b: dict):
    """A buyer's signed authorization (EIP-3009) for its lock: {v, r, s, valid_before, deadline}. The
    gateway checks the buyer signed exactly the lock the award calls for, and shows it in the
    order: anyone (the winner) can send it, and it can make no other lock."""
    with mu:
        o = orders.get(m.group(1))
        if not o or o["kind"] != "pay_in" or o["status"] != "awarded":
            return 409, {"error": "not an awarded pay-in"}
        if not H.signs_for(o["chain"], o["token"]):
            return 400, {"error": f"{o['token']} on {o['chain']} takes no signed lock: lock it with a transaction"}
        a = o["award"]
        sig = {"v": int(b["v"]), "r": hx(_key32(b["r"], "r")), "s": hx(_key32(b["s"], "s"))}
        deadline, valid_before = _amount(b["deadline"], "deadline"), _amount(b["valid_before"], "valid_before")
        now = time.time()
        if valid_before <= now or deadline <= now + H.plan(o)["lock_by"]:
            return 400, {"error": "the authorization is out of date"}
        if deadline > H.base_now(o["chain"]) + H.plan(o)["max_customer_left"]:  # would tie up the filler's lock
            return 400, {"error": "the lock's deadline is too far off"}
        typed = H.authorization(dep, o["chain"], o["token"], o["buyer"], b32(o["hashlock"]), a["payee"], o["amount"],
                                deadline, valid_before)
        try:
            who = H.authorization_signer(typed, sig)
        except Exception:
            return 400, {"error": "not a valid signature"}
        if who != o["buyer"].lower():
            return 401, {"error": "the authorization must be signed by the order's buyer, for its lock"}
        o["authorization"] = {**sig, "deadline": deadline, "valid_before": valid_before, "t": now}
        save()
    return 200, {"ok": True}


def release(m, b: dict):
    """The customer's secret, once the gateway has seen the filler's lock right and final: shown in
    the order from then on, for the filler (and anyone) to complete the trade with."""
    with mu:
        o = orders.get(m.group(1))
        if not o or not o.get("award"):
            return 409, {"error": "no such awarded order"}
        s = _key32(b["secret"], "secret")
        if hx(H.hash_of(s)) != o["customer_hash"]:
            return 400, {"error": "not the secret of this order's customer_hash"}
        if o.get("customer_secret"):
            return 200, {"ok": True}
        if o["status"] != "counter_locked":
            return 409, {"error": f"the order is {o['status']}: the secret is taken only once the filler's lock "
                                  "is right and final"}
        o["customer_secret"] = hx(s)
        set_status(o, "released")
        save()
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
                or time.time() - co.get("online_at", 0) > ONLINE_S or not co.get("next_hash")):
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
                    "stake_hotkey": co["stake_hotkey"], "filler_hash": co["next_hash"]}
    return best


def ranked(o: dict, quotes: list[dict], amount: str) -> list[dict]:
    """Quotes, best price first. Equal prices are drawn by lot, not by who quoted first, so a tie
    is no speed race. Tied quotes rank by keccak(draw ‖ filler_hash), where the draw is keccak of the
    order id and every tied filler_hash. Quotes are sealed, so no filler knows the others' hashes
    and none can pick a secret that wins; anyone can check the draw once the quotes are shown."""
    def key(q: dict):
        tied = sorted(b32(x["filler_hash"]) for x in quotes if x[amount] == q[amount])
        draw = keccak(o["id"].encode() + b"".join(tied))
        return -q[amount], keccak(draw + b32(q["filler_hash"]))
    return sorted(quotes, key=key)


def award_pay_in(o: dict) -> None:
    quotes = o["quotes"]
    alpha_risk = subnets.alpha_risk(o["netuid"]) if o["want"] == "gamma" else None
    if alpha_risk:  # Gamma only from TAO: no alpha lock on a subnet where alpha could get stuck
        quotes = [q for q in quotes if q.get("via") != "alpha_to_gamma"]
    fillers = ranked(o, quotes, "out")
    best_filler = fillers[0] if fillers else None
    m = None if alpha_risk else match_candidate(o)
    use_match = bool(m) and (not best_filler or m["out"] >= best_filler["out"])
    if use_match:
        w = {"by": f"match:{m['cash_out']}", "payee": m["payee"], "locker": m["locker"], "out": m["out"],
             "lock_kind": "alpha_to_gamma" if o["want"] == "gamma" else "alpha", "stake_hotkey": m["stake_hotkey"],
             "alpha": m["alpha"], "match": m, "filler_hash": m["filler_hash"]}
    elif best_filler:
        w = {"by": best_filler["filler"], "uid": best_filler.get("uid"), "payee": best_filler["payee"],
             "locker": best_filler["locker"], "filler_hash": best_filler["filler_hash"],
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
             best_filler_out=best_filler["out"] if best_filler else None, match_out=m["out"] if m else None)
    o["award"] = w
    o["hashlock"] = hx(H.lock_hash(b32(w["filler_hash"]), b32(o["customer_hash"])))
    if use_match:
        co = orders[m["cash_out"]]
        co["next_hash"] = None  # each match is under a new secret of the seller's
        co["remaining_alpha"] -= m["alpha"]
        co["matches"].append({"pay_in": o["id"], "alpha": m["alpha"], "status": "awarded"})
    set_status(o, "awarded", by=w["by"], out=w["out"], lock_kind=w["lock_kind"],
               best_filler_out=w["best_filler_out"], match_out=w["match_out"])


def award_cash_out(o: dict) -> None:
    fillers = ranked(o, o["quotes"], "amount_out")
    best = fillers[0] if fillers else None
    if o["rest"] or not best or best["amount_out"] < o["min_amount"]:
        set_status(o, "resting" if o["asset"] == "alpha" else "unfilled",
                   best_filler_amount=best["amount_out"] if best else None)
        return
    o["award"] = {"by": best["filler"], "uid": best.get("uid"), "payer": best["payer"], "payee": o["payout"],
                  "amount": best["amount_out"], "filler_hash": best["filler_hash"],
                  "deliver_to": best["deliver_to"], "locker": o["seller"], "lock_kind": o["asset"],
                  "awarded_at": time.time(), "after": BT.block_number()}
    o["hashlock"] = hx(H.lock_hash(b32(best["filler_hash"]), b32(o["customer_hash"])))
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
    return H.escrow_id(a["payer"], H.token_address(dep, o["chain"], o["token"]), h), H.lock_id(a["locker"], h)


def _final(chain: str, lid: bytes) -> bool:
    """Whether the lock is in a final block now (no waiting)."""
    b = H.lock_block(dep, chain, lid)
    return b is not None and H.final_block(chain) >= b


def _end(o: dict, status: str, reason: str, who: str | None = None, why: str | None = None) -> bool:
    set_status(o, status, reason=reason)
    release_match(o, status)
    if who:
        strike(who, f"{why} for {o['id']}")
    return True


def follow(o: dict) -> bool:
    """Move the order along what the chains show. Returns whether it changed."""
    st, a, now, chain = o["status"], o["award"], time.time(), o["chain"]
    base_id, bt_id = lock_ids(o)
    p = H.plan(o)
    customer = o.get("buyer") or o.get("seller")
    counter = a["locker"] if o["kind"] == "pay_in" else a["payer"]
    pay_in = o["kind"] == "pay_in"
    a_id, b_id = (base_id, bt_id) if pay_in else (bt_id, base_id)
    a_chain, b_chain = (chain, "bittensor") if pay_in else ("bittensor", chain)

    def a_lock():
        return H.base_lock(dep, base_id, chain) if pay_in else H.bt_lock(dep, bt_id)

    def b_lock():
        return H.bt_lock(dep, bt_id) if pay_in else H.base_lock(dep, base_id, chain)

    def made(lk):
        return lk.get("exists") if "exists" in lk else lk["state"] != "none"

    def a_taken(lk):  # the customer's lock paid to the filler: both secrets are public
        return lk["state"] in ("revealed", "delivered") if "state" in lk else bool(lk["claimed_at"])

    def b_done(lk):  # the filler's lock paid to the customer
        return lk["state"] == "delivered" if "state" in lk else bool(lk["claimed_at"])

    def refunded(lk):
        return lk["state"] == "refunded" if "state" in lk else lk["settled"] and not lk["claimed_at"]

    if st == "awarded":
        if not made(a_lock()):
            if now > a["awarded_at"] + LOCK_WINDOW_S:
                risk = subnets.order_risk(o)  # stopping because alpha could get stuck is no fault
                if o.get("authorization") and not risk:
                    return _end(o, "no_counter_lock", "the filler did not send the buyer's signed lock", counter,
                                "did not send the signed lock")
                return _end(o, "expired", f"stopped before locking: {risk}" if risk else "the customer did not lock")
            return False
        if pay_in:
            err = H.check_base_lock(dep, base_id, a["payee"], o["token"], a["amount"], b32(o["hashlock"]),
                                    p["release"] + p["claim"], settled_ok=True, chain=chain,
                                    max_left_s=p["max_customer_left"])
            deadline = H.base_lock(dep, base_id, chain)["deadline"]
        else:
            err = H.check_bt_lock(dep, bt_id, H.want_bt(o), p["release"] + p["claim"], progressed_ok=True,
                                  max_left_s=p["max_customer_left"])
            deadline = H.bt_lock(dep, bt_id)["deadline"]
        if err:  # nobody locks against it; it goes back to the customer after its deadline
            return _end(o, "bad_lock", err)
        a["customer_deadline"] = deadline
        set_status(o, "locked", deadline=deadline)
        return True
    if st == "locked":
        if not made(b_lock()):
            if now > o["history"][-1]["t"] + p["lock_by"]:
                risk = subnets.order_risk(o)
                return _end(o, "no_counter_lock", (f"the other side stopped: {risk}" if risk else
                                                   "the other side did not lock in time") +
                            "; the customer's lock goes back to it after its deadline",
                            None if risk else counter, "did not lock")
            return False
        least = H.counter_deadline(o, a["customer_deadline"]) - p["safe"]
        if pay_in:
            err = H.check_bt_lock(dep, bt_id, H.want_bt(o), 0, least, progressed_ok=True)
        else:
            err = H.check_base_lock(dep, base_id, o["payout"], o["token"], a["amount"], b32(o["hashlock"]), 0,
                                    settled_ok=True, chain=chain, min_deadline=least)
        if err:
            return _end(o, "bad_counter_lock", err, counter, "bad counter lock")
        if not _final(b_chain, b_id):
            return False
        set_status(o, "counter_locked")
        return True
    if st in ("counter_locked", "released", "claimed"):
        al, bl = a_lock(), b_lock()
        if b_done(bl):
            set_status(o, "settled")
            release_match(o, "settled")
            return True
        if a_taken(al):
            if st != "claimed":
                set_status(o, "claimed")
                return True
            if refunded(bl):  # the secrets were public and no one completed the filler's lock in time
                return _end(o, "refunded", "the filler's lock went back after the secrets were public", counter,
                            "kept both sides")
            return False
        if refunded(al):
            if st == "counter_locked":
                return _end(o, "refunded", "the customer did not hand over its secret; every lock goes back",
                            customer, "did not hand over the secret")
            return _end(o, "refunded", "the filler did not take the customer's lock; every lock goes back",
                        counter, "did not complete")
        if st == "counter_locked" and now > o["history"][-1]["t"] + p["release"] + p["safe"]:
            return _end(o, "refunded", "the customer did not hand over its secret; every lock goes back after "
                                       "its deadline", customer, "did not hand over the secret")
        if st == "released" and H.chain_now(a_chain) > a["customer_deadline"]:
            return _end(o, "refunded", "the filler did not take the customer's lock; every lock goes back",
                        counter, "did not complete")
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
        ("POST", r"/orders/(\w+)/authorize"): authorize,
        ("POST", r"/orders/(\w+)/release"): release,
        ("GET", "/strikes"): list_strikes,
    }).serve()
